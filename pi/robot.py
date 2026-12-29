"""Main Robot BipBop daemon: Firebase RTDB SSE listener + TTS + Bluetooth audio + Sense HAT face."""

from __future__ import annotations

import json
import logging
import os
import queue
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

import requests

from audio import AudioManager, compute_rms_envelope
from face import FaceController
from sfx import SFX_EXPRESSIONS, ensure_sfx_files
from tts import TTSEngine

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("bipbop.main")


def load_config() -> dict[str, Any]:
    candidates = [
        Path(__file__).resolve().parent / "config.json",
        Path.home() / "robot-bipbop" / "config.json",
    ]
    for p in candidates:
        if p.exists():
            with p.open("r", encoding="utf-8") as f:
                return json.load(f)
    raise FileNotFoundError(f"config.json not found in {candidates}")


class BipBopRobot:
    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.db_url = config["firebase_db_url"].rstrip("/")
        self.pin_hash = config["pin_hash"].strip()
        self.base_url = f"{self.db_url}/bots/{self.pin_hash}"
        self.stop_event = threading.Event()

        self.settings: dict[str, Any] = {
            "robot_effect": True,
            "intro_beep": True,
            "volume": 65,
        }
        self.last_command_id: str | None = None
        self.cmd_queue: queue.Queue[dict[str, Any]] = queue.Queue()
        self.status_lock = threading.Lock()
        self.firebase_connected = False
        self.is_awake = False
        self.has_announced = False
        self.last_engine = ""

        # Initialize hardware and engines — start with sleeping face until BT + hotspot are ready
        self.face = FaceController(rotation=int(config.get("sense_rotation", 0)))
        self.face.set_sleeping()

        self.sfx_paths = ensure_sfx_files(config.get("sfx_dir", str(Path.home() / "robot-bipbop" / "sfx")))
        self.audio = AudioManager(
            bt_mac=config["bt_mac"],
            keepalive_wav=self.sfx_paths.get("silent_keepalive"),
        )
        self.tts = TTSEngine(
            cache_dir=config.get("cache_dir", str(Path.home() / "robot-bipbop" / "cache")),
            model_dir=config.get("model_dir", str(Path.home() / "robot-bipbop" / "models")),
            voice=config.get("voice", "tr-TR-EmelNeural"),
            piper_model=config.get("piper_model", "tr_TR-dfki-medium.onnx"),
        )

    def _publish_status(self) -> None:
        payload = {
            "online": True,
            "bt_connected": self.audio.bt_connected,
            "bt_battery": self.audio.bt_battery,
            "asleep": not self.is_awake,
            "speaking": self.audio.is_speaking,
            "volume": self.audio.volume,
            "robot_effect": bool(self.settings.get("robot_effect", True)),
            "intro_beep": bool(self.settings.get("intro_beep", True)),
            "last_engine": self.last_engine,
            "updated_at": int(time.time() * 1000),
        }
        with self.status_lock:
            try:
                requests.put(f"{self.base_url}/status.json", json=payload, timeout=3.5)
                self.firebase_connected = True
            except Exception as exc:
                if self.firebase_connected:
                    log.warning("Firebase status heartbeat failed — marking disconnected: %s", exc)
                self.firebase_connected = False

    def _publish_status_async(self) -> None:
        threading.Thread(target=self._publish_status, daemon=True).start()

    def _heartbeat_loop(self) -> None:
        while not self.stop_event.wait(5.0):
            self._publish_status()

    def _worker_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                cmd = self.cmd_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._execute_command(cmd)
            except Exception as exc:
                log.exception("Error executing command %s: %s", cmd, exc)

    def _execute_command(self, cmd: dict[str, Any]) -> None:
        ctype = cmd.get("type", "")
        log.info("Executing command: %s (%s)", ctype, cmd.get("id", "-"))

        if ctype == "stop":
            self.audio.stop()
            self.face.set_idle()
            self._publish_status_async()
            return

        if ctype == "volume":
            val = cmd.get("value", 65)
            self.audio.set_volume(int(val))
            self._publish_status_async()
            return

        if ctype == "bt_reconnect":
            self.audio.ensure_bt_connected()
            self._publish_status_async()
            return

        if ctype == "face":
            expr = str(cmd.get("expression", "happy"))
            dur = float(cmd.get("duration", 4.5))
            self.face.show_expression(expr, duration=dur)
            return

        if ctype == "sfx":
            name = str(cmd.get("name", "bip_bop"))
            wav_path = self.sfx_paths.get(name)
            if not wav_path:
                log.warning("Unknown SFX: %s", name)
                return
            self.audio.clear_stop_flag()
            expr = SFX_EXPRESSIONS.get(name, "happy")
            self.face.show_expression(expr, duration=3.0)
            self._publish_status_async()
            self.audio.play_wav(wav_path, mark_speaking=True)
            self._publish_status_async()
            return

        if ctype == "speak":
            text = str(cmd.get("text", "")).strip()
            if not text:
                return
            robot_effect = bool(cmd.get("robot_effect", self.settings.get("robot_effect", True)))
            intro_beep = bool(cmd.get("intro_beep", self.settings.get("intro_beep", True)))
            after_expr = cmd.get("expression") or None

            self.audio.clear_stop_flag()
            wav_path, engine = self.tts.synthesize(text, robot_effect=robot_effect)
            self.last_engine = engine
            if not wav_path:
                log.error("Could not synthesize text: %r", text)
                return
            if self.audio.stop_requested:
                return

            if intro_beep and self.sfx_paths.get("intro_beep"):
                self.face.show_expression("happy", duration=1.0)
                self.audio.play_wav(self.sfx_paths["intro_beep"], mark_speaking=True)
                if self.audio.stop_requested:
                    self.face.set_idle()
                    return

            envelope = compute_rms_envelope(wav_path, fps=FaceController.FPS)

            def on_start() -> None:
                self.face.start_talking(envelope, fps=FaceController.FPS, after_expression=after_expr)
                self._publish_status_async()

            self.audio.play_wav(wav_path, on_start=on_start, mark_speaking=True)
            self.face.stop_talking()
            self._publish_status_async()

    def _enqueue_command(self, cmd: Any, allow_stale: bool = False) -> None:
        if not isinstance(cmd, dict):
            return
        cmd_id = str(cmd.get("id", ""))
        if not cmd_id or cmd_id == self.last_command_id:
            return
        ts = cmd.get("ts")
        lat_ms: int | None = None
        if isinstance(ts, (int, float)):
            ts_s = ts / 1000.0 if ts > 1e11 else ts
            age_s = time.time() - ts_s
            lat_ms = int(age_s * 1000)
            if not allow_stale and age_s > 30.0:
                log.info("Ignoring stale command %s (age=%.1fs)", cmd_id, age_s)
                self.last_command_id = cmd_id
                return
        self.last_command_id = cmd_id
        ctype = cmd.get("type", "")
        log.info("Received command: %s (%s) lat_ms=%s", ctype, cmd_id, lat_ms)

        # Instant commands bypass audio queue
        if ctype == "stop":
            self.audio.stop()
            self.face.set_idle()
            while not self.cmd_queue.empty():
                try:
                    self.cmd_queue.get_nowait()
                except queue.Empty:
                    break
            self._publish_status_async()
            return
        if ctype == "face":
            expr = str(cmd.get("expression", "happy"))
            dur = float(cmd.get("duration", 4.5))
            self.face.show_expression(expr, duration=dur)
            return
        if ctype == "volume":
            val = cmd.get("value", 65)
            threading.Thread(
                target=lambda: (self.audio.set_volume(int(val)), self._publish_status_async()),
                daemon=True,
            ).start()
            return

        self.cmd_queue.put(cmd)

    def _precache_from_presets(self, presets: Any) -> None:
        if not isinstance(presets, dict):
            return
        texts: list[str] = []
        for item in presets.values():
            if isinstance(item, dict) and item.get("text"):
                texts.append(str(item["text"]))
        if texts:
            robot_on = bool(self.settings.get("robot_effect", True))
            threading.Thread(
                target=self.tts.precache_texts,
                args=(texts, robot_on),
                name="tts-precache",
                daemon=True,
            ).start()

    def _handle_sse_event(self, event: str, raw_data: str, is_first_put: bool) -> None:
        if event not in ("put", "patch") or not raw_data or raw_data == "null":
            return
        try:
            payload = json.loads(raw_data)
        except json.JSONDecodeError:
            return
        path = payload.get("path", "/")
        data = payload.get("data")

        if path == "/":
            if isinstance(data, dict):
                if isinstance(data.get("settings"), dict):
                    self.settings.update(data["settings"])
                if data.get("presets"):
                    self._precache_from_presets(data["presets"])
                if data.get("command"):
                    # Ignore stale commands on initial snapshot
                    self._enqueue_command(data["command"], allow_stale=False)
        elif path == "/command":
            self._enqueue_command(data, allow_stale=False)
        elif path.startswith("/settings"):
            if path == "/settings" and isinstance(data, dict):
                self.settings.update(data)
            elif isinstance(path, str):
                key = path.split("/", 2)[-1]
                self.settings[key] = data
        elif path.startswith("/presets"):
            if path == "/presets":
                self._precache_from_presets(data)
            elif isinstance(data, dict) and data.get("text"):
                robot_on = bool(self.settings.get("robot_effect", True))
                threading.Thread(
                    target=self.tts.precache_texts,
                    args=([str(data["text"])], robot_on),
                    daemon=True,
                ).start()

    def _stream_loop(self) -> None:
        backoff = 1.0
        url = f"{self.base_url}.json"
        while not self.stop_event.is_set():
            try:
                log.info("Connecting to Firebase RTDB stream...")
                with requests.get(
                    url,
                    headers={"Accept": "text/event-stream"},
                    stream=True,
                    timeout=(10, 35),
                ) as resp:
                    resp.raise_for_status()
                    self.firebase_connected = True
                    backoff = 1.0
                    log.info("Firebase RTDB stream connected!")
                    self._publish_status()

                    event_name = ""
                    data_lines: list[str] = []
                    first_put = True
                    for raw_line in resp.iter_lines(chunk_size=1, decode_unicode=True):
                        if self.stop_event.is_set():
                            break
                        if raw_line is None:
                            continue
                        if raw_line == "":
                            if event_name and data_lines:
                                self._handle_sse_event(event_name, "\n".join(data_lines), first_put)
                                if event_name == "put":
                                    first_put = False
                            event_name = ""
                            data_lines = []
                        elif raw_line.startswith("event:"):
                            event_name = raw_line[6:].strip()
                        elif raw_line.startswith("data:"):
                            data_lines.append(raw_line[5:].strip())
            except Exception as exc:
                self.firebase_connected = False
                if not self.stop_event.is_set():
                    log.warning("Stream disconnected (%s). Reconnecting in %.1fs...", exc, backoff)
                    self.stop_event.wait(backoff)
                    backoff = min(backoff * 2.0, 20.0)

    def _connection_monitor_loop(self) -> None:
        log.info("Sleeping until both Bluetooth speaker and Firebase are connected...")
        # Initial fast BT check
        if not self.audio.bt_connected:
            self.audio.ensure_bt_connected()

        while not self.stop_event.is_set():
            ready_now = bool(self.audio.bt_connected and self.firebase_connected)

            if self.is_awake and not ready_now:
                reason = []
                if not self.audio.bt_connected:
                    reason.append("bluetooth")
                if not self.firebase_connected:
                    reason.append("hotspot/firebase")
                log.warning("Connection lost (%s) — going to sleep!", ", ".join(reason))
                self.is_awake = False
                if not self.audio.bt_connected:
                    self.audio.stop()
                self.face.set_sleeping()
                self._publish_status_async()

            elif not self.is_awake and ready_now:
                log.info("Both Bluetooth speaker and Firebase are ready — waking up!")
                self.is_awake = True
                self.face.show_waking(duration=2.0)
                self._publish_status_async()
                if self.stop_event.wait(1.6):
                    return
                if not self.has_announced:
                    self.has_announced = True
                    msg = str(self.config.get("startup_announcement", "Merhaba çocuklar, ben Bipbop")).strip()
                    if msg:
                        self.cmd_queue.put({
                            "id": f"startup-{int(time.time())}",
                            "type": "speak",
                            "text": msg,
                            "robot_effect": True,
                            "intro_beep": True,
                            "expression": "happy",
                        })
                elif self.sfx_paths.get("intro_beep"):
                    self.cmd_queue.put({
                        "id": f"rewake-{int(time.time())}",
                        "type": "sfx",
                        "name": "intro_beep",
                    })

            self.stop_event.wait(2.0)

    def run(self) -> None:
        # Start sleeping face immediately; connect BT + Firebase in parallel
        self.audio.start_background(on_status_change=self._publish_status_async)

        t_worker = threading.Thread(target=self._worker_loop, name="cmd-worker", daemon=True)
        t_hb = threading.Thread(target=self._heartbeat_loop, name="status-heartbeat", daemon=True)
        t_mon = threading.Thread(target=self._connection_monitor_loop, name="conn-monitor", daemon=True)
        t_worker.start()
        t_hb.start()
        t_mon.start()

        self._stream_loop()

    def shutdown(self) -> None:
        log.info("Shutting down Robot BipBop...")
        self.stop_event.set()
        try:
            requests.put(
                f"{self.base_url}/status.json",
                json={"online": False, "updated_at": int(time.time() * 1000)},
                timeout=3.0,
            )
        except Exception:
            pass
        self.audio.shutdown()
        self.face.stop()


def main() -> None:
    config = load_config()
    robot = BipBopRobot(config)

    def _sig_handler(signum: int, _frame: Any) -> None:
        log.info("Received signal %s", signum)
        robot.shutdown()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    try:
        robot.run()
    finally:
        robot.shutdown()


if __name__ == "__main__":
    main()
