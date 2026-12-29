"""Synthesize cute robot sound effects as 44.1 kHz 16-bit mono WAV files."""

from __future__ import annotations

import os
import tempfile
import wave
from pathlib import Path

import numpy as np

SAMPLE_RATE = 44100


def _write_wav(path: Path, samples: np.ndarray) -> None:
    clipped = np.clip(samples, -1.0, 1.0)
    pcm = (clipped * 32767.0).astype("<i2")
    with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".tmp.wav", delete=False) as tf:
        tmp_path = Path(tf.name)
    try:
        with wave.open(str(tmp_path), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(SAMPLE_RATE)
            wf.writeframes(pcm.tobytes())
        os.replace(tmp_path, path)
    finally:
        tmp_path.unlink(missing_ok=True)


def _envelope(n: int, attack: float = 0.01, release: float = 0.03) -> np.ndarray:
    env = np.ones(n, dtype=np.float32)
    a = max(1, int(attack * SAMPLE_RATE))
    r = max(1, int(release * SAMPLE_RATE))
    a = min(a, n // 2)
    r = min(r, n // 2)
    if a > 0:
        env[:a] = np.linspace(0.0, 1.0, a, dtype=np.float32)
    if r > 0:
        env[-r:] = np.linspace(1.0, 0.0, r, dtype=np.float32)
    return env


def _tone(freq_start: float, freq_end: float, duration: float, amp: float = 0.35, wave_type: str = "sine") -> np.ndarray:
    n = max(1, int(duration * SAMPLE_RATE))
    t = np.linspace(0.0, duration, n, endpoint=False, dtype=np.float32)
    freqs = np.linspace(freq_start, freq_end, n, dtype=np.float32)
    phase = 2.0 * np.pi * np.cumsum(freqs) / SAMPLE_RATE
    if wave_type == "triangle":
        sig = 2.0 / np.pi * np.arcsin(np.sin(phase))
    elif wave_type == "soft_square":
        sig = np.tanh(2.5 * np.sin(phase))
    else:
        sig = np.sin(phase)
    return (sig * _envelope(n, attack=0.008, release=0.025) * amp).astype(np.float32)


def _silence(duration: float) -> np.ndarray:
    return np.zeros(max(1, int(duration * SAMPLE_RATE)), dtype=np.float32)


def _make_intro_beep() -> np.ndarray:
    return np.concatenate([
        _tone(780, 980, 0.09, amp=0.25, wave_type="sine"),
        _silence(0.03),
        _tone(1040, 1320, 0.11, amp=0.28, wave_type="sine"),
    ])


def _make_bip_bop() -> np.ndarray:
    return np.concatenate([
        _tone(880, 1320, 0.11, amp=0.30, wave_type="triangle"),
        _silence(0.03),
        _tone(1560, 1180, 0.12, amp=0.28, wave_type="sine"),
        _silence(0.04),
        _tone(660, 990, 0.14, amp=0.30, wave_type="triangle"),
        _silence(0.03),
        _tone(1320, 1760, 0.10, amp=0.26, wave_type="sine"),
        _silence(0.03),
        _tone(1100, 1480, 0.22, amp=0.32, wave_type="sine"),
    ])


def _make_laugh() -> np.ndarray:
    chunks = []
    pitches = [(720, 980), (780, 1080), (850, 1180), (820, 1100), (760, 1020)]
    for i, (f0, f1) in enumerate(pitches):
        chunks.append(_tone(f0, f1, 0.10, amp=0.30, wave_type="triangle"))
        chunks.append(_silence(0.05 if i < len(pitches) - 1 else 0.02))
    return np.concatenate(chunks)


def _make_applause() -> np.ndarray:
    rng = np.random.default_rng(42)
    duration = 1.6
    n = int(duration * SAMPLE_RATE)
    out = np.zeros(n, dtype=np.float32)

    # Rhythmic soft claps with filtered noise bursts
    clap_times = np.linspace(0.05, 1.35, 18) + rng.uniform(-0.025, 0.025, 18)
    for ct in clap_times:
        start = max(0, int(ct * SAMPLE_RATE))
        clap_len = int(0.08 * SAMPLE_RATE)
        end = min(n, start + clap_len)
        if end <= start:
            continue
        length = end - start
        noise = rng.normal(0.0, 1.0, length).astype(np.float32)
        # Simple band-ish smoothing
        kernel = np.array([0.2, 0.6, 0.2], dtype=np.float32)
        noise = np.convolve(noise, kernel, mode="same")
        decay = np.exp(-np.linspace(0.0, 7.0, length, dtype=np.float32))
        out[start:end] += noise * decay * float(rng.uniform(0.18, 0.30))

    # Cheerful chime overlay
    chime = np.concatenate([
        _tone(523.25, 523.25, 0.18, amp=0.14),
        _tone(659.25, 659.25, 0.18, amp=0.14),
        _tone(783.99, 783.99, 0.22, amp=0.14),
        _tone(1046.50, 1046.50, 0.55, amp=0.16),
    ])
    m = min(n, len(chime))
    out[:m] += chime[:m]
    return np.clip(out * 0.9, -1.0, 1.0)


def _make_tada() -> np.ndarray:
    part1 = _tone(523.25, 523.25, 0.16, amp=0.28, wave_type="triangle")
    gap = _silence(0.05)
    dur = 0.72
    n = int(dur * SAMPLE_RATE)
    t = np.linspace(0.0, dur, n, endpoint=False, dtype=np.float32)
    env = _envelope(n, attack=0.015, release=0.35)
    chord = (
        0.34 * np.sin(2.0 * np.pi * 523.25 * t)
        + 0.30 * np.sin(2.0 * np.pi * 659.25 * t)
        + 0.30 * np.sin(2.0 * np.pi * 783.99 * t)
        + 0.24 * np.sin(2.0 * np.pi * 1046.50 * t)
    ).astype(np.float32) * env * 0.38
    return np.concatenate([part1, gap, chord])


def _make_bell() -> np.ndarray:
    def ding(freq: float, dur: float, amp: float) -> np.ndarray:
        n = int(dur * SAMPLE_RATE)
        t = np.linspace(0.0, dur, n, endpoint=False, dtype=np.float32)
        decay = np.exp(-t * 4.5)
        sig = (
            0.70 * np.sin(2.0 * np.pi * freq * t)
            + 0.22 * np.sin(2.0 * np.pi * freq * 2.0 * t)
            + 0.08 * np.sin(2.0 * np.pi * freq * 3.0 * t)
        )
        return (sig * decay * amp).astype(np.float32)

    return np.concatenate([
        ding(1318.5, 0.35, 0.35),  # E6
        ding(987.8, 0.55, 0.35),   # B5
    ])


SFX_GENERATORS = {
    "intro_beep": _make_intro_beep,
    "bip_bop": _make_bip_bop,
    "laugh": _make_laugh,
    "applause": _make_applause,
    "tada": _make_tada,
    "bell": _make_bell,
    "silent_keepalive": lambda: _silence(0.3),
}

SFX_EXPRESSIONS = {
    "bip_bop": "happy",
    "laugh": "happy",
    "applause": "party",
    "tada": "star",
    "bell": "surprised",
}


def ensure_sfx_files(sfx_dir: str | os.PathLike[str]) -> dict[str, str]:
    target = Path(sfx_dir)
    target.mkdir(parents=True, exist_ok=True)
    paths: dict[str, str] = {}
    for name, generator in SFX_GENERATORS.items():
        wav_path = target / f"{name}.wav"
        if not wav_path.exists() or wav_path.stat().st_size < 100:
            _write_wav(wav_path, generator())
        paths[name] = str(wav_path)
    return paths
