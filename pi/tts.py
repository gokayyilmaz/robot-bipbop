"""Hybrid Turkish TTS engine: local cache -> Edge TTS -> Piper offline fallback + subtle robot filter."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import subprocess
import tempfile
import wave
from pathlib import Path
from typing import Iterable

log = logging.getLogger("bipbop.tts")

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

    def _cache_key(self, text: str, robot_effect: bool) -> str:
        norm = " ".join(text.strip().split())
        raw = f"{norm}|{self.voice}|robot={int(robot_effect)}|v2"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]

    def cache_path(self, text: str, robot_effect: bool) -> Path:
        return self.cache_dir / f"{self._cache_key(text, robot_effect)}.wav"

    def synthesize(self, text: str, robot_effect: bool = True) -> tuple[str | None, str]:
        """Return (wav_path, engine_used). Engine is 'cache', 'edge', 'piper', or 'error'."""
        clean_text = " ".join(text.strip().split())
        if not clean_text:
            return None, "error"

        out_path = self.cache_path(clean_text, robot_effect)
        if out_path.exists() and out_path.stat().st_size > 1000:
            return str(out_path), "cache"

        # 1) Try Edge TTS (online, natural Turkish)
        if self._try_edge_tts(clean_text, out_path, robot_effect):
            return str(out_path), "edge"

        # 2) Fallback to offline Piper TTS
        fallback_path = self.cache_dir / f"{self._cache_key(clean_text, robot_effect)}_piper.wav"
        if fallback_path.exists() and fallback_path.stat().st_size > 1000:
            return str(fallback_path), "piper-cache"

        if self._try_piper_tts(clean_text, fallback_path, robot_effect):
            return str(fallback_path), "piper"

        return None, "error"

    def _convert_to_wav(self, src_path: Path, dst_path: Path, robot_effect: bool) -> bool:
        tmp_dst = dst_path.with_suffix(".tmp.wav")
        af = ROBOT_FILTER if robot_effect else CLEAN_FILTER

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
            tmp_dst.replace(dst_path)
            return True
        if tmp_dst.exists():
            tmp_dst.unlink(missing_ok=True)
        return False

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
            voice = self._load_piper()
            if voice is None:
                return False
            with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tf:
                raw_wav = Path(tf.name)
            try:
                with wave.open(str(raw_wav), "wb") as wf:
                    voice.synthesize_wav(text, wf)
                if not raw_wav.exists() or raw_wav.stat().st_size < 1000:
                    # Older piper API fallback
                    with wave.open(str(raw_wav), "wb") as wf:
                        voice.synthesize(text, wf)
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
        for text in texts:
            t = (text or "").strip()
            if not t:
                continue
            target = self.cache_path(t, robot_effect)
            if target.exists() and target.stat().st_size > 1000:
                continue
            self.synthesize(t, robot_effect=robot_effect)
