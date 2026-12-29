"""Main Robot BipBop daemon: Firebase RTDB SSE listener + TTS + Bluetooth audio + Sense HAT face."""

from __future__ import annotations

import json
import logging
import math
import queue
import signal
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

DEFAULT_SETTINGS: dict[str, Any] = {
    "robot_effect": True,
    "intro_beep": True,
    "volume": 65,
}
FIREBASE_DISCONNECT_TIMEOUT_S = 15.0
FIREBASE_MAX_PUT_FAILURES = 3


def _coerce_float(val: Any, default: float, min_val: float, max_val: float) -> float:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(min_val, min(max_val, num))


def _coerce_int(val: Any, default: int, min_val: int, max_val: int) -> int:
    try:
        num = float(val)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(num):
        return default
    return max(min_val, min(max_val, int(round(num))))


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

        self.settings: dict[str, Any] = dict(DEFAULT_SETTINGS)
        self._settings_has_volume = False
        self._presets: dict[str, dict[str, Any]] = {}
        self.last_command_id: str | None = None
        self.cmd_queue: queue.Queue[dict[str, Any]] = queue.Queue()

        self.status_lock = threading.Lock()
        self._status_dirty = threading.Event()
        self._status_thread: threading.Thread | None = None
        self._prev_bt_connected = False
        self._last_firebase_ok = 0.0
        self._consecutive_put_failures = 0
        self.firebase_connected = False
        self.is_awake = False
        self.has_announced = False
        self.last_engine = ""
        self.last_ack_id = ""
        self.last_error = ""

        self._resp_lock = threading.Lock()
        self._active_resp: requests.Response | None = None

        self._shutdown_lock = threading.Lock()
        self._shutdown_done = False

        # Coalesced volume worker state
        self._vol_req_lock = threading.Lock()
        self._pending_volume: int | None = None
        self._vol_dirty = threading.Event()

        # Single serialized precache worker state
        self._precache_lock = threading.Lock()
        self._precache_texts: list[str] = []
        self._precache_robot = True
        self._precache_dirty = threading.Event()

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

    def _set_error(self, msg: str) -> None:
        with self.status_lock:
            self.last_error = msg
        self._publish_status_async()

    def _mark_ack(self, cmd_id: str, error: str = "") -> None:
        with self.status_lock:
            self.last_ack_id = cmd_id
            self.last_error = error
        self._publish_status_async()

    def _mark_firebase_ok(self) -> None:
        with self.status_lock:
            self._last_firebase_ok = time.monotonic()
            self._consecutive_put_failures = 0
            self.firebase_connected = True

    def _record_firebase_failure(self, exc: Exception, force: bool = False) -> None:
        with self.status_lock:
            self._consecutive_put_failures += 1
            since_ok = time.monotonic() - self._last_firebase_ok if self._last_firebase_ok > 0 else FIREBASE_DISCONNECT_TIMEOUT_S
            should_disconnect = (
                force
                or self._consecutive_put_failures >= FIREBASE_MAX_PUT_FAILURES
                or since_ok >= FIREBASE_DISCONNECT_TIMEOUT_S
            )
            if should_disconnect:
                if self.firebase_connected:
                    log.warning(
                        "Firebase disconnected (failures=%d, since_ok=%.1fs): %s",
                        self._consecutive_put_failures,
                        since_ok,
                        exc,
                    )
                self.firebase_connected = False
            else:
                log.debug(
                    "Transient Firebase error (failures=%d, since_ok=%.1fs): %s",
                    self._consecutive_put_failures,
                    since_ok,
                    exc,
                )

    def _publish_status(self) -> None:
        with self.status_lock:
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
                "last_ack_id": self.last_ack_id,
                "last_error": self.last_error,
                "updated_at": {".sv": "timestamp"},
            }
        try:
            resp = requests.put(f"{self.base_url}/status.json", json=payload, timeout=3.5)
            resp.raise_for_status()
            self._mark_firebase_ok()
        except Exception as exc:
            self._record_firebase_failure(exc)

    def _publish_status_async(self) -> None:
        self._status_dirty.set()

    def _status_publisher_loop(self) -> None:
        while not self.stop_event.is_set():
            triggered = self._status_dirty.wait(timeout=1.0)
            if self.stop_event.is_set():
                break
            if triggered:
                self._status_dirty.clear()
                self._publish_status()

    def _heartbeat_loop(self) -> None:
        while not self.stop_event.wait(5.0):
            self._publish_status_async()

    def _schedule_volume(self, raw_val: Any, cmd_id: str = "") -> None:
        val = _coerce_int(raw_val, self.audio.volume, 0, 100)
        with self._vol_req_lock:
            self._pending_volume = val
        if cmd_id:
            with self.status_lock:
                self.last_ack_id = cmd_id
                self.last_error = ""
        self._vol_dirty.set()

    def _volume_worker_loop(self) -> None:
        while not self.stop_event.is_set():
            triggered = self._vol_dirty.wait(timeout=1.0)
            if self.stop_event.is_set():
                break
            if not triggered:
                continue
            self._vol_dirty.clear()
            with self._vol_req_lock:
                val = self._pending_volume
                self._pending_volume = None
            if val is not None:
                self.audio.set_volume(val)
                self._publish_status_async()

    def _schedule_precache(self, texts: list[str], robot_effect: bool) -> None:
        if not texts:
            return
        with self._precache_lock:
            # Deduplicate while preserving order
            seen = set(self._precache_texts)
            for t in texts:
                clean = (t or "").strip()
                if clean and clean not in seen:
                    seen.add(clean)
                    self._precache_texts.append(clean)
            self._precache_robot = robot_effect
        self._precache_dirty.set()

    def _precache_worker_loop(self) -> None:
        while not self.stop_event.is_set():
            triggered = self._precache_dirty.wait(timeout=2.0)
            if self.stop_event.is_set():
                break
            if not triggered:
                continue
            self._precache_dirty.clear()
            with self._precache_lock:
                batch = self._precache_texts
                self._precache_texts = []
                robot_on = self._precache_robot
            if batch:
                try:
                    self.tts.precache_texts(batch, robot_effect=robot_on)
                except Exception as exc:
                    log.warning("Precache batch error: %s", exc)

    def _drain_cmd_queue(self, keep_bt_reconnect: bool = False) -> None:
        kept: list[dict[str, Any]] = []
        while True:
            try:
                item = self.cmd_queue.get_nowait()
            except queue.Empty:
                break
            if keep_bt_reconnect and item.get("type") == "bt_reconnect":
                kept.append(item)
        for item in kept:
            self.cmd_queue.put(item)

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
        cmd_id = str(cmd.get("id", "-"))
        log.info("Executing command: %s (%s)", ctype, cmd_id)

        if ctype == "stop":
            self.audio.stop()
            if self.is_awake:
                self.face.set_idle()
            self._mark_ack(cmd_id)
            return

        if ctype == "volume":
            self._schedule_volume(cmd.get("value", self.audio.volume), cmd_id=cmd_id)
            return

        if ctype == "bt_reconnect":
            connected = self.audio.ensure_bt_connected()
            err = "" if connected else "Bluetooth hoparlöre bağlanılamadı."
            self._mark_ack(cmd_id, error=err)
            return

        if not self.is_awake or not self.audio.bt_connected:
            msg = "Robot uykuda veya Bluetooth hoparlör bağlı değil."
            log.info("Skipping %s (%s): %s", ctype, cmd_id, msg)
            self._mark_ack(cmd_id, error=msg)
            return

        if ctype == "face":
            expr = str(cmd.get("expression", "happy"))
            dur = _coerce_float(cmd.get("duration", 4.5), 4.5, 0.5, 30.0)
            self.face.show_expression(expr, duration=dur)
            self._mark_ack(cmd_id)
            return

        if ctype == "sfx":
            name = str(cmd.get("name", "bip_bop"))
            wav_path = self.sfx_paths.get(name)
            if not wav_path:
                log.warning("Unknown SFX: %s", name)
                self._mark_ack(cmd_id, error=f"Bilinmeyen ses efekti: {name}")
                return
            self.audio.clear_stop_flag()
            expr = SFX_EXPRESSIONS.get(name, "happy")
            self.face.show_expression(expr, duration=3.0)
            self._mark_ack(cmd_id)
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
                self._mark_ack(cmd_id, error="Ses oluşturulamadı.")
                return
            if self.audio.stop_requested or not self.is_awake or not self.audio.bt_connected:
                self._mark_ack(cmd_id)
                return

            if intro_beep and self.sfx_paths.get("intro_beep"):
                self.face.show_expression("happy", duration=1.0)
                self.audio.play_wav(self.sfx_paths["intro_beep"], mark_speaking=True)
                if self.audio.stop_requested or not self.is_awake or not self.audio.bt_connected:
                    if self.is_awake:
                        self.face.set_idle()
                    self._mark_ack(cmd_id)
                    return

            envelope = compute_rms_envelope(wav_path, fps=FaceController.FPS)

            def on_start() -> None:
                self.face.start_talking(envelope, fps=FaceController.FPS, after_expression=after_expr)
                self._mark_ack(cmd_id)

            self.audio.play_wav(wav_path, on_start=on_start, mark_speaking=True)
            self.face.stop_talking()
            self._publish_status_async()

    def _enqueue_command(self, cmd: Any) -> None:
        if not isinstance(cmd, dict):
            return
        cmd_id = str(cmd.get("id", ""))
        if not cmd_id or cmd_id == self.last_command_id:
            return
        ts = cmd.get("ts")
        skew_ms: int | None = None
        if isinstance(ts, (int, float)) and math.isfinite(ts):
            ts_s = ts / 1000.0 if ts > 1e11 else ts
            skew_ms = int((time.time() - ts_s) * 1000)
        self.last_command_id = cmd_id
        ctype = cmd.get("type", "")
        log.info("Received command: %s (%s) clock_skew_ms=%s", ctype, cmd_id, skew_ms)

        # Instant commands bypass audio queue
        if ctype == "stop":
            self.audio.stop()
            if self.is_awake:
                self.face.set_idle()
            self._drain_cmd_queue(keep_bt_reconnect=False)
            self._mark_ack(cmd_id)
            return
        if ctype == "face":
            if not self.is_awake or not self.audio.bt_connected:
                self._mark_ack(cmd_id, error="Robot uykuda veya Bluetooth hoparlör bağlı değil.")
                return
            expr = str(cmd.get("expression", "happy"))
            dur = _coerce_float(cmd.get("duration", 4.5), 4.5, 0.5, 30.0)
            self.face.show_expression(expr, duration=dur)
            self._mark_ack(cmd_id)
            return
        if ctype == "volume":
            self._schedule_volume(cmd.get("value", self.audio.volume), cmd_id=cmd_id)
            return

        self.cmd_queue.put(cmd)

    def _active_preset_texts(self) -> list[str]:
        texts: list[str] = []
        for item in self._presets.values():
            if isinstance(item, dict) and item.get("text"):
                clean = str(item["text"]).strip()
                if clean:
                    texts.append(clean)
        return texts

    def _sync_active_preset_keys(self) -> list[str]:
        texts = self._active_preset_texts()
        robot_on = bool(self.settings.get("robot_effect", True))
        self.tts.set_active_texts(texts, robot_effect=robot_on)
        return texts

    def _apply_setting(self, key: str, value: Any) -> None:
        if not key:
            return
        if value is None:
            if key == "volume":
                self._settings_has_volume = False
            if key in DEFAULT_SETTINGS:
                self.settings[key] = DEFAULT_SETTINGS[key]
            else:
                self.settings.pop(key, None)
            if key == "robot_effect":
                self._sync_active_preset_keys()
            return
        self.settings[key] = value
        if key == "volume":
            self._settings_has_volume = True
            self._schedule_volume(value)
        elif key == "robot_effect":
            self._sync_active_preset_keys()

    def _precache_from_presets(self, presets: Any, is_patch: bool = False) -> None:
        if is_patch and isinstance(presets, dict):
            new_texts: list[str] = []
            for k, v in presets.items():
                if v is None:
                    self._presets.pop(k, None)
                elif isinstance(v, dict):
                    self._presets[k] = dict(v)
                    if v.get("text"):
                        new_texts.append(str(v["text"]))
            self._sync_active_preset_keys()
            if new_texts:
                robot_on = bool(self.settings.get("robot_effect", True))
                self._schedule_precache(new_texts, robot_on)
            return

        if isinstance(presets, dict):
            self._presets = {k: dict(v) for k, v in presets.items() if isinstance(v, dict)}
        else:
            self._presets = {}
        texts = self._sync_active_preset_keys()
        if texts:
            robot_on = bool(self.settings.get("robot_effect", True))
            self._schedule_precache(texts, robot_on)

    def _handle_sse_event(self, event: str, raw_data: str, is_first_put: bool) -> bool:
        """Process one SSE event. Returns False if the stream must reconnect."""
        if event == "keep-alive":
            self._mark_firebase_ok()
            return True
        if event in ("cancel", "auth_revoked"):
            log.warning("Firebase SSE event '%s' — reconnecting stream", event)
            with self.status_lock:
                self.firebase_connected = False
            return False
        if event not in ("put", "patch") or not raw_data or raw_data == "null":
            return True
        try:
            payload = json.loads(raw_data)
        except json.JSONDecodeError:
            return True

        self._mark_firebase_ok()
        path = payload.get("path", "/")
        data = payload.get("data")

        if path == "/":
            if isinstance(data, dict):
                if isinstance(data.get("settings"), dict):
                    for k, v in data["settings"].items():
                        self._apply_setting(k, v)
                if "presets" in data:
                    self._precache_from_presets(data.get("presets"), is_patch=(event == "patch"))
                elif event == "put":
                    self._precache_from_presets(None, is_patch=False)
                cmd = data.get("command")
                if is_first_put:
                    # On initial snapshot, record last_command_id and skip execution unconditionally
                    if isinstance(cmd, dict) and cmd.get("id"):
                        self.last_command_id = str(cmd["id"])
                        log.info("Initial snapshot: skipping existing command %s", self.last_command_id)
                elif cmd:
                    self._enqueue_command(cmd)
        elif path == "/command":
            self._enqueue_command(data)
        elif path == "/settings":
            if isinstance(data, dict):
                for k, v in data.items():
                    self._apply_setting(k, v)
            elif data is None:
                self.settings = dict(DEFAULT_SETTINGS)
                self._settings_has_volume = False
                self._sync_active_preset_keys()
        elif path.startswith("/settings/"):
            key = path[len("/settings/") :]
            if key:
                self._apply_setting(key, data)
        elif path == "/presets":
            self._precache_from_presets(data, is_patch=(event == "patch"))
        elif path.startswith("/presets/"):
            sub = path[len("/presets/") :].split("/", 1)
            preset_id = sub[0]
            if len(sub) == 1:
                if data is None:
                    self._presets.pop(preset_id, None)
                    self._sync_active_preset_keys()
                elif isinstance(data, dict):
                    if event == "patch" and isinstance(self._presets.get(preset_id), dict):
                        self._presets[preset_id].update(data)
                    else:
                        self._presets[preset_id] = dict(data)
                    self._sync_active_preset_keys()
                    text = self._presets[preset_id].get("text")
                    if text:
                        robot_on = bool(self.settings.get("robot_effect", True))
                        self._schedule_precache([str(text)], robot_on)
            elif sub[1] == "text":
                if data is None:
                    if preset_id in self._presets:
                        self._presets[preset_id].pop("text", None)
                    self._sync_active_preset_keys()
                elif isinstance(data, str):
                    self._presets.setdefault(preset_id, {})["text"] = data
                    self._sync_active_preset_keys()
                    if data.strip():
                        robot_on = bool(self.settings.get("robot_effect", True))
                        self._schedule_precache([data], robot_on)
        return True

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
                    timeout=(10, 65),
                ) as resp:
                    resp.raise_for_status()
                    resp.encoding = "utf-8"
                    with self._resp_lock:
                        self._active_resp = resp
                    self._mark_firebase_ok()
                    log.info("Firebase RTDB stream connected!")
                    self._publish_status_async()

                    event_name = ""
                    data_lines: list[str] = []
                    first_put = True
                    for raw_line in resp.iter_lines(chunk_size=64, decode_unicode=False):
                        if self.stop_event.is_set():
                            break
                        if raw_line is None:
                            continue
                        line = raw_line.decode("utf-8", errors="replace")
                        if line == "":
                            if event_name:
                                keep_going = self._handle_sse_event(event_name, "\n".join(data_lines), first_put)
                                if event_name == "put":
                                    first_put = False
                                if not keep_going:
                                    break
                                backoff = 1.0
                            event_name = ""
                            data_lines = []
                        elif line.startswith("event:"):
                            event_name = line[6:].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line[5:].strip())
            except Exception as exc:
                if not self.stop_event.is_set():
                    self._record_firebase_failure(exc)
                    log.warning("Stream disconnected (%s). Reconnecting in %.1fs...", exc, backoff)
                    self.stop_event.wait(backoff)
                    backoff = min(backoff * 2.0, 5.0)
            else:
                if not self.stop_event.is_set():
                    log.warning("Stream closed cleanly (EOF). Reconnecting in %.1fs...", backoff)
                    self.stop_event.wait(backoff)
                    backoff = min(backoff * 2.0, 5.0)
            finally:
                with self._resp_lock:
                    self._active_resp = None

    def _connection_monitor_loop(self) -> None:
        log.info("Sleeping until both Bluetooth speaker and Firebase are connected...")
        if not self.audio.bt_connected:
            self.audio.ensure_bt_connected()

        while not self.stop_event.is_set():
            bt_now = bool(self.audio.bt_connected)
            if bt_now and not self._prev_bt_connected and self._settings_has_volume:
                self._schedule_volume(self.settings["volume"])
            self._prev_bt_connected = bt_now

            ready_now = bool(bt_now and self.firebase_connected)

            if self.is_awake and not ready_now:
                reason = []
                if not self.audio.bt_connected:
                    reason.append("bluetooth")
                if not self.firebase_connected:
                    reason.append("hotspot/firebase")
                log.warning("Connection lost (%s) — going to sleep!", ", ".join(reason))
                self.is_awake = False
                self._drain_cmd_queue(keep_bt_reconnect=True)
                if not self.audio.bt_connected:
                    self.audio.stop()
                self.face.set_sleeping()
                self._publish_status_async()

            elif not self.is_awake and ready_now:
                log.info("Both Bluetooth speaker and Firebase are ready — waking up!")
                self.is_awake = True
                if self._settings_has_volume:
                    self._schedule_volume(self.settings["volume"])
                self.face.show_waking(duration=2.0)
                self._publish_status_async()
                if self.stop_event.wait(1.6):
                    return
                if not (self.audio.bt_connected and self.firebase_connected and self.is_awake):
                    log.info("Connection dropped during wake animation; skipping wake audio")
                    continue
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
        self.audio.start_background(on_status_change=self._publish_status_async)

        self._status_thread = threading.Thread(target=self._status_publisher_loop, name="status-publisher", daemon=True)
        threads = [
            threading.Thread(target=self._worker_loop, name="cmd-worker", daemon=True),
            self._status_thread,
            threading.Thread(target=self._heartbeat_loop, name="status-heartbeat", daemon=True),
            threading.Thread(target=self._volume_worker_loop, name="vol-worker", daemon=True),
            threading.Thread(target=self._precache_worker_loop, name="tts-precache", daemon=True),
            threading.Thread(target=self._connection_monitor_loop, name="conn-monitor", daemon=True),
            threading.Thread(target=self._stream_loop, name="firebase-sse", daemon=True),
        ]
        for t in threads:
            t.start()

        while not self.stop_event.is_set():
            self.stop_event.wait(0.5)

    def shutdown(self) -> None:
        with self._shutdown_lock:
            if self._shutdown_done:
                return
            self._shutdown_done = True

        log.info("Shutting down Robot BipBop...")
        self.stop_event.set()
        self._status_dirty.set()
        self._vol_dirty.set()
        self._precache_dirty.set()

        with self._resp_lock:
            resp = self._active_resp
            self._active_resp = None
        if resp is not None:
            try:
                resp.close()
            except Exception:
                pass

        if self._status_thread is not None and self._status_thread is not threading.current_thread():
            self._status_thread.join(timeout=4.0)

        try:
            requests.put(
                f"{self.base_url}/status.json",
                json={"online": False, "updated_at": {".sv": "timestamp"}},
                timeout=3.0,
            )
        except Exception:
            pass
        self.audio.shutdown()
        self.face.stop()


def main() -> None:
    config = load_config()
    robot = BipBopRobot(config)

    def _sig_handler(_signum: int, _frame: Any) -> None:
        robot.stop_event.set()

    signal.signal(signal.SIGTERM, _sig_handler)
    signal.signal(signal.SIGINT, _sig_handler)

    try:
        robot.run()
    except (KeyboardInterrupt, SystemExit):
        robot.stop_event.set()
    finally:
        robot.shutdown()


if __name__ == "__main__":
    main()
