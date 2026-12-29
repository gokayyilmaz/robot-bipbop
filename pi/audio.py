"""Audio playback (PipeWire pw-play), Bluetooth watchdog, and RMS envelope extraction."""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import threading
import time
import wave
from pathlib import Path
from typing import Callable

import numpy as np

log = logging.getLogger("bipbop.audio")


def compute_rms_envelope(wav_path: str | os.PathLike[str], fps: int = 15) -> list[float]:
    """Compute a normalized [0..1] amplitude envelope for mouth sync."""
    try:
        with wave.open(str(wav_path), "rb") as wf:
            n_channels = wf.getnchannels()
            sampwidth = wf.getsampwidth()
            framerate = wf.getframerate()
            raw = wf.readframes(wf.getnframes())
        if sampwidth != 2 or framerate <= 0 or not raw:
            return []
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
        if n_channels > 1:
            samples = samples.reshape(-1, n_channels).mean(axis=1)
        win = max(1, int(framerate / fps))
        if len(samples) < win:
            rms = np.array([float(np.sqrt(np.mean(samples * samples)))], dtype=np.float32)
        else:
            n_frames = len(samples) // win
            trimmed = samples[: n_frames * win].reshape(n_frames, win)
            rms = np.sqrt(np.mean(trimmed * trimmed, axis=1))
        peak = float(np.percentile(rms, 95)) if len(rms) > 0 else 0.0
        if peak < 1e-4:
            return [0.0] * len(rms)
        norm = np.clip(rms / peak, 0.0, 1.0)
        return [round(float(v), 3) for v in norm]
    except Exception as exc:
        log.warning("Failed to compute RMS envelope for %s: %s", wav_path, exc)
        return []


class AudioManager:
    """Manages PipeWire playback, Bluetooth reconnection, volume, and speaker keep-alive."""

    def __init__(self, bt_mac: str, keepalive_wav: str | None = None) -> None:
        self.bt_mac = bt_mac.upper()
        self.keepalive_wav = keepalive_wav
        self._proc_lock = threading.Lock()
        self._play_lock = threading.Lock()
        self._bt_lock = threading.Lock()
        self._vol_lock = threading.Lock()
        self._on_status_change: Callable[[], None] | None = None
        self._current_proc: subprocess.Popen[bytes] | None = None
        self._speaking = False
        self._stop_requested = False
        self._last_audio_time = time.monotonic()
        self._stop_event = threading.Event()
        self._threads: list[threading.Thread] = []

        self.bt_connected = False
        self.bt_battery: int | None = None
        self.volume = self.get_volume()

    @property
    def is_speaking(self) -> bool:
        return self._speaking

    def start_background(self, on_status_change: Callable[[], None] | None = None) -> None:
        self._on_status_change = on_status_change
        t_bt = threading.Thread(target=self._bt_watchdog_loop, name="bt-watchdog", daemon=True)
        t_ka = threading.Thread(target=self._keepalive_loop, name="bt-keepalive", daemon=True)
        t_bt.start()
        t_ka.start()
        self._threads.extend([t_bt, t_ka])

    def shutdown(self) -> None:
        self._stop_event.set()
        self.stop()

    def _run_cmd(self, cmd: list[str], timeout: float = 10.0) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
            )
            return proc.returncode, (proc.stdout + "\n" + proc.stderr).strip()
        except Exception as exc:
            return 1, str(exc)

    def refresh_bt_status(self) -> tuple[bool, int | None]:
        rc, out = self._run_cmd(["bluetoothctl", "info", self.bt_mac], timeout=5.0)
        connected = rc == 0 and "Connected: yes" in out
        battery: int | None = None
        m = re.search(r"Battery Percentage:.*\((\d+)\)", out)
        if m:
            battery = max(0, min(100, int(m.group(1))))
        self.bt_connected = connected
        self.bt_battery = battery
        return connected, battery

    def set_default_bt_sink(self) -> None:
        mac_colon = self.bt_mac.lower()
        mac_under = mac_colon.replace(":", "_")

        # 1) Prefer exact MAC match via pactl if available
        if shutil.which("pactl"):
            rc, out = self._run_cmd(["pactl", "list", "short", "sinks"], timeout=5.0)
            if rc == 0 and out:
                target_name: str | None = None
                for line in out.splitlines():
                    parts = line.split()
                    if len(parts) < 2:
                        continue
                    sink_name = parts[1]
                    low = sink_name.lower()
                    if mac_under in low or mac_colon in low:
                        target_name = sink_name
                        break
                if target_name:
                    rc_def, cur_def = self._run_cmd(["pactl", "get-default-sink"], timeout=4.0)
                    if rc_def != 0 or cur_def.strip() != target_name:
                        rc_set, _ = self._run_cmd(["pactl", "set-default-sink", target_name], timeout=5.0)
                        if rc_set == 0:
                            log.info("Set default Pulse/PipeWire sink to %s", target_name)
                    return

        # 2) Fallback to wpctl status, preferring configured BT MAC via inspect
        rc, out = self._run_cmd(["wpctl", "status"], timeout=5.0)
        if rc != 0:
            return
        in_sinks = False
        fallback_match: tuple[str, bool] | None = None
        for line in out.splitlines():
            if "Sinks:" in line:
                in_sinks = True
                continue
            if in_sinks and (
                "Sink endpoints:" in line
                or "Streams:" in line
                or "Settings" in line
                or "Sources:" in line
                or "Filters:" in line
                or "Video" in line
                or re.match(r"^[│├└─\s]*[A-Z][A-Za-z ]+:\s*$", line)
            ):
                break
            if not in_sinks:
                continue
            m = re.search(r"(\d+)\.\s+", line)
            if not m:
                continue
            sink_id = m.group(1)
            is_default = "*" in line[: m.start(1)]
            low = line.lower()

            if mac_under in low or mac_colon in low:
                if not is_default:
                    self._run_cmd(["wpctl", "set-default", sink_id], timeout=5.0)
                    log.info("Set default PipeWire sink to %s (MAC match)", sink_id)
                return

            rc_ins, ins_out = self._run_cmd(["wpctl", "inspect", sink_id], timeout=4.0)
            if rc_ins == 0:
                ins_low = ins_out.lower()
                if mac_under in ins_low or mac_colon in ins_low:
                    if not is_default:
                        self._run_cmd(["wpctl", "set-default", sink_id], timeout=5.0)
                        log.info("Set default PipeWire sink to %s (inspect MAC match)", sink_id)
                    return

            if fallback_match is None and ("mi bluetooth" in low or "bluez" in low):
                fallback_match = (sink_id, is_default)

        if fallback_match is not None:
            sink_id, is_default = fallback_match
            if not is_default:
                self._run_cmd(["wpctl", "set-default", sink_id], timeout=5.0)
                log.info("Set default PipeWire sink to %s (bluez fallback)", sink_id)

    def ensure_bt_connected(self) -> bool:
        if not self._bt_lock.acquire(blocking=False):
            return self.bt_connected
        try:
            self._run_cmd(["/usr/sbin/rfkill", "unblock", "bluetooth"], timeout=5.0)
            self._run_cmd(["bluetoothctl", "power", "on"], timeout=5.0)
            connected, _ = self.refresh_bt_status()
            if not connected:
                log.info("Bluetooth speaker %s disconnected; attempting reconnect...", self.bt_mac)
                self._run_cmd(["bluetoothctl", "connect", self.bt_mac], timeout=12.0)
                time.sleep(1.5)
                connected, _ = self.refresh_bt_status()
            if connected:
                self.set_default_bt_sink()
                self.volume = self.get_volume()
            return connected
        finally:
            self._bt_lock.release()

    def get_volume(self) -> int:
        rc, out = self._run_cmd(["wpctl", "get-volume", "@DEFAULT_AUDIO_SINK@"], timeout=4.0)
        if rc == 0:
            if "[MUTED]" in out:
                return 0
            m = re.search(r"Volume:\s*([0-9.]+)", out)
            if m:
                return max(0, min(100, int(round(float(m.group(1)) * 100))))
        return 60

    def set_volume(self, percent: int) -> int:
        clamped = max(0, min(100, int(percent)))
        vol_float = f"{clamped / 100.0:.2f}"
        with self._vol_lock:
            if clamped > 0:
                self._run_cmd(["wpctl", "set-mute", "@DEFAULT_AUDIO_SINK@", "0"], timeout=4.0)
            rc, out = self._run_cmd(["wpctl", "set-volume", "@DEFAULT_AUDIO_SINK@", vol_float], timeout=4.0)
            if rc == 0:
                self.volume = clamped
                log.info("Volume set to %d%%", clamped)
            else:
                log.warning("Failed to set volume to %d%% (rc=%d): %s", clamped, rc, out)
            return self.volume

    def stop(self) -> None:
        self._stop_requested = True
        with self._proc_lock:
            proc = self._current_proc
            if proc is not None and proc.poll() is None:
                try:
                    proc.terminate()
                    proc.wait(timeout=1.5)
                except Exception:
                    try:
                        proc.kill()
                        proc.wait(timeout=1.0)
                    except Exception:
                        pass
            self._current_proc = None
        self._speaking = False

    def clear_stop_flag(self) -> None:
        self._stop_requested = False

    @property
    def stop_requested(self) -> bool:
        return self._stop_requested

    def play_wav(
        self,
        wav_path: str | os.PathLike[str],
        on_start: Callable[[], None] | None = None,
        mark_speaking: bool = True,
        _lock_held: bool = False,
    ) -> bool:
        if not Path(wav_path).exists():
            log.error("WAV file does not exist: %s", wav_path)
            return False

        acquired = False
        if not _lock_held:
            self._play_lock.acquire()
            acquired = True

        proc: subprocess.Popen[bytes] | None = None
        if mark_speaking:
            self._speaking = True
        try:
            with self._proc_lock:
                if self._stop_requested and mark_speaking:
                    return False
                proc = subprocess.Popen(
                    ["pw-play", str(wav_path)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.PIPE,
                )
                self._current_proc = proc
                if on_start is not None:
                    on_start()

            _, stderr = proc.communicate(timeout=120)
            self._last_audio_time = time.monotonic()
            if proc.returncode != 0 and not self._stop_requested:
                log.warning("pw-play exited with %s: %s", proc.returncode, stderr.decode(errors="ignore").strip())
                return False
            return proc.returncode == 0
        except subprocess.TimeoutExpired:
            self.stop()
            return False
        finally:
            if proc is not None:
                if proc.stderr is not None:
                    try:
                        proc.stderr.close()
                    except Exception:
                        pass
                with self._proc_lock:
                    if self._current_proc is proc:
                        self._current_proc = None
            if mark_speaking:
                self._speaking = False
            if acquired:
                self._play_lock.release()

    def _bt_watchdog_loop(self) -> None:
        last_reconnect_attempt = 0.0
        last_sink_check = 0.0
        while not self._stop_event.wait(4.0):
            prev_connected = self.bt_connected
            prev = (self.bt_connected, self.bt_battery)
            connected, _ = self.refresh_bt_status()
            now = time.monotonic()
            if not connected:
                if now - last_reconnect_attempt >= 15.0:
                    last_reconnect_attempt = now
                    self.ensure_bt_connected()
                    if self.bt_connected:
                        last_sink_check = now
            elif not prev_connected or (now - last_sink_check >= 30.0):
                last_sink_check = now
                self.set_default_bt_sink()
            curr = (self.bt_connected, self.bt_battery)
            if curr != prev and self._on_status_change:
                self._on_status_change()

    def _keepalive_loop(self) -> None:
        while not self._stop_event.wait(30.0):
            if (
                self.keepalive_wav
                and self.bt_connected
                and not self._speaking
                and (time.monotonic() - self._last_audio_time) >= 240.0
            ):
                if not self._play_lock.acquire(blocking=False):
                    continue
                try:
                    log.debug("Playing silent keep-alive to prevent Bluetooth speaker sleep")
                    self.play_wav(self.keepalive_wav, mark_speaking=False, _lock_held=True)
                finally:
                    self._play_lock.release()
