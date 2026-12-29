"""Hybrid Turkish TTS engine: local cache -> Edge TTS -> Piper offline fallback + subtle robot filter."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import subprocess
import tempfile
import threading
import wave
from pathlib import Path
from typing import Iterable

log = logging.getLogger("bipbop.tts")

MAX_CACHE_FILES = 200

# Subtle, warm robot filter keeping Turkish 100% intelligible for 4-year-olds
# IMPORTANT: resample to 44100 Hz FIRST so asetrate doesn't speed up 24kHz edge-tts / 22.05kHz piper!
ROBOT_FILTER = (
    "aresample=44100,"
    "asetrate=44100*1.05,"
    "aresample=44100,"
    "atempo=0.88,"
    "flanger=delay=1.8:depth=0.9:regen=6:width=25:speed=3,"
    "volume=1.18"
)
CLEAN_FILTER = "aresample=44100,atempo=0.92,volume=1.15"


class TTSEngine:
    def __init__(
        self,
        cache_dir: str,
        model_dir: str,
        voice: str = "tr-TR-EmelNeural",
        piper_model: str = "tr_TR-dfki-medium.onnx",
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.model_dir = Path(model_dir)
        self.voice = voice
        self.piper_model_path = self.model_dir / piper_model
        self._piper_voice = None
        self._piper_lock = threading.Lock()
        self._cache_lock = threading.Lock()
        self._active_keys: set[str] = set()

    def _cache_key(self, text: str, robot_effect: bool) -> str:
        norm = " ".join(text.strip().split())
        raw = f"{norm}|{self.voice}|robot={int(robot_effect)}|v2"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def cache_path(self, text: str, robot_effect: bool) -> Path:
        return self.cache_dir / f"{self._cache_key(text, robot_effect)}.wav"

    def piper_cache_path(self, text: str, robot_effect: bool) -> Path:
        return self.cache_dir / f"{self._cache_key(text, robot_effect)}_piper.wav"

    def set_active_texts(self, texts: Iterable[str], robot_effect: bool = True) -> None:
        """Store cache keys for all active presets so eviction never deletes them."""
        keys: set[str] = set()
        for t in texts:
            clean = " ".join((t or "").strip().split())
            if clean:
                keys.add(self._cache_key(clean, robot_effect))
        with self._cache_lock:
            self._active_keys = keys

    def evict_cache(self, keep_keys: set[str] | None = None, max_files: int = MAX_CACHE_FILES) -> int:
        """Evict oldest cached WAV files beyond max_files, skipping active preset keys."""
        with self._cache_lock:
            keep = set(self._active_keys)
            if keep_keys:
                keep.update(keep_keys)
            wavs: list[tuple[float, Path]] = []
            for p in self.cache_dir.glob("*.wav"):
                if p.name.endswith(".tmp.wav"):
                    continue
                try:
                    wavs.append((p.stat().st_mtime, p))
                except OSError:
                    continue
            if len(wavs) <= max_files:
                return 0
            wavs.sort(key=lambda item: item[0])
            removed = 0
            to_remove = len(wavs) - max_files
            for _, p in wavs:
                if removed >= to_remove:
                    break
                stem_key = p.stem.removesuffix("_piper")
                if stem_key in keep:
                    continue
                try:
                    p.unlink(missing_ok=True)
                    removed += 1
                except OSError:
                    pass
        if removed:
            log.info("Evicted %d old TTS cache file(s)", removed)
        return removed

    def synthesize(
        self,
        text: str,
        robot_effect: bool = True,
        allow_online: bool = True,
    ) -> tuple[str | None, str]:
        """Return (wav_path, engine_used). Engine is 'cache', 'edge', 'piper', 'piper-cache', or 'error'."""
        clean_text = " ".join(text.strip().split())
        if not clean_text:
            return None, "error"

        out_path = self.cache_path(clean_text, robot_effect)
        if out_path.exists() and out_path.stat().st_size > 1000:
            try:
                os.utime(out_path, None)
            except OSError:
                pass
            return str(out_path), "cache"

        # 1) Try Edge TTS (online, natural Turkish)
        if allow_online and self._try_edge_tts(clean_text, out_path, robot_effect):
            self.evict_cache()
            return str(out_path), "edge"

        # 2) Fallback to offline Piper TTS
        fallback_path = self.piper_cache_path(clean_text, robot_effect)
        if fallback_path.exists() and fallback_path.stat().st_size > 1000:
            try:
                os.utime(fallback_path, None)
            except OSError:
                pass
            return str(fallback_path), "piper-cache"

        if self._try_piper_tts(clean_text, fallback_path, robot_effect):
            self.evict_cache()
            return str(fallback_path), "piper"

        return None, "error"

    def _convert_to_wav(self, src_path: Path, dst_path: Path, robot_effect: bool) -> bool:
        af = ROBOT_FILTER if robot_effect else CLEAN_FILTER
        with tempfile.NamedTemporaryFile(dir=dst_path.parent, suffix=".tmp.wav", delete=False) as tf:
            tmp_dst = Path(tf.name)

        try:
            def run_ffmpeg(audio_filter: str) -> bool:
                cmd = [
                    "ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
                    "-i", str(src_path),
                    "-ar", "44100", "-ac", "1",
                    "-af", audio_filter,
                    "-c:a", "pcm_s16le",
                    str(tmp_dst),
                ]
                res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
                if res.returncode != 0:
                    log.warning("ffmpeg failed (%s): %s", audio_filter, res.stderr.strip())
                    return False
                return tmp_dst.exists() and tmp_dst.stat().st_size > 1000

            ok = run_ffmpeg(af)
            if not ok and robot_effect:
                log.info("Retrying ffmpeg without robot filter")
                ok = run_ffmpeg(CLEAN_FILTER)
            if ok:
                os.replace(tmp_dst, dst_path)
                return True
            return False
        except Exception as exc:
            log.warning("ffmpeg conversion error: %s", exc)
            return False
        finally:
            tmp_dst.unlink(missing_ok=True)

    def _try_edge_tts(self, text: str, out_path: Path, robot_effect: bool) -> bool:
        try:
            import edge_tts

            with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
                mp3_path = Path(tf.name)
            try:
                async def _run() -> None:
                    communicate = edge_tts.Communicate(text=text, voice=self.voice, rate="-8%")
                    await communicate.save(str(mp3_path))

                asyncio.run(asyncio.wait_for(_run(), timeout=15.0))
                if not mp3_path.exists() or mp3_path.stat().st_size < 500:
                    return False
                ok = self._convert_to_wav(mp3_path, out_path, robot_effect)
                if ok:
                    log.info("Synthesized via edge-tts (%s): %r", "robot" if robot_effect else "clean", text)
                return ok
            finally:
                mp3_path.unlink(missing_ok=True)
        except Exception as exc:
            log.warning("edge-tts failed, will try offline fallback: %s", exc)
            return False

    def _load_piper(self):
        if self._piper_voice is not None:
            return self._piper_voice
        if not self.piper_model_path.exists():
            log.warning("Piper model missing at %s", self.piper_model_path)
            return None
        from piper import PiperVoice

        log.info("Loading offline Piper model: %s", self.piper_model_path)
        self._piper_voice = PiperVoice.load(str(self.piper_model_path))
        return self._piper_voice

    def _try_piper_tts(self, text: str, out_path: Path, robot_effect: bool) -> bool:
        try:
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                raw_wav = Path(tf.name)
            try:
                with self._piper_lock:
                    voice = self._load_piper()
                    if voice is None:
                        return False
                    with wave.open(str(raw_wav), "wb") as wf:
                        if hasattr(voice, "synthesize_wav"):
                            voice.synthesize_wav(text, wf)
                        else:
                            voice.synthesize(text, wf)
                if not raw_wav.exists() or raw_wav.stat().st_size < 1000:
                    return False
                ok = self._convert_to_wav(raw_wav, out_path, robot_effect)
                if ok:
                    log.info("Synthesized via offline Piper: %r", text)
                return ok
            finally:
                raw_wav.unlink(missing_ok=True)
        except Exception as exc:
            log.warning("Piper TTS failed: %s", exc)
            return False

    def precache_texts(self, texts: Iterable[str], robot_effect: bool = True) -> None:
        cleaned = [" ".join((t or "").strip().split()) for t in texts]
        cleaned = [t for t in cleaned if t]
        active_keys = {self._cache_key(t, robot_effect) for t in cleaned}
        online_ok = True

        for t in cleaned:
            target = self.cache_path(t, robot_effect)
            if target.exists() and target.stat().st_size > 1000:
                continue
            piper_target = self.piper_cache_path(t, robot_effect)
            if not online_ok and piper_target.exists() and piper_target.stat().st_size > 1000:
                continue
            _, engine = self.synthesize(t, robot_effect=robot_effect, allow_online=online_ok)
            if online_ok and engine != "edge" and engine != "cache":
                # Back off online attempts for the rest of this batch so offline startup doesn't stall
                online_ok = False
                log.info("Backing off online TTS for remaining precache items")

        self.evict_cache(keep_keys=active_keys)
