"""Beat times of a music track, so a highlight reel can cut on the beat.

Pop/dance tracks hold one tempo, so this fits a single beat grid: decode to
mono with ffmpeg, take the spectral flux (how much louder each moment gets,
per frequency band), find the tempo by autocorrelation, then the period and
phase whose grid lands on the most onsets. Each grid beat is finally nudged
to the strongest onset within 60 ms. No librosa needed - numpy only.
"""
from __future__ import annotations

import subprocess
from pathlib import Path

import numpy as np

SR = 11025
HOP = 128  # ~11.6 ms per onset frame


def decode(path: Path, sr: int = SR) -> np.ndarray:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-i", str(path), "-ac", "1", "-ar", str(sr), "-f", "f32le", "-"],
                         capture_output=True, check=True).stdout
    return np.frombuffer(raw, dtype=np.float32)


def onset_envelope(y: np.ndarray, hop: int = HOP, n_fft: int = 1024) -> np.ndarray:
    n = 1 + max(0, len(y) - n_fft) // hop
    frames = np.lib.stride_tricks.as_strided(y, (n, n_fft), (y.strides[0] * hop, y.strides[0]))
    mag = np.log1p(100 * np.abs(np.fft.rfft(frames * np.hanning(n_fft), axis=1)))
    flux = np.maximum(0, np.diff(mag, axis=0)).sum(axis=1)
    flux -= np.convolve(flux, np.ones(41) / 41, mode="same")  # remove the slow loudness trend
    return np.maximum(flux, 0)


def _grid_score(env: np.ndarray, period: float, phase: float) -> float:
    idx = np.round(np.arange(phase, len(env) - 1, period)).astype(int)
    return float(env[idx].mean())


def beat_times(path: Path, bpm_range: tuple[float, float] = (80, 160)) -> dict:
    """{"bpm", "beats": [seconds], "energy": [per-second loudness 0-1]}."""
    y = decode(path)
    env = onset_envelope(y)
    fps = SR / HOP
    ac = np.correlate(env, env, mode="full")[len(env) - 1:]
    lo, hi = int(fps * 60 / bpm_range[1]), int(fps * 60 / bpm_range[0])
    lag = lo + int(np.argmax(ac[lo:hi + 1]))
    best = (-1.0, float(lag), 0.0)
    for period in np.linspace(lag - 1.5, lag + 1.5, 61):  # sub-frame period, so the grid doesn't drift
        for phase in np.arange(0, period, 0.5):
            s = _grid_score(env, period, phase)
            if s > best[0]:
                best = (s, period, phase)
    _, period, phase = best
    win = int(0.06 * fps)
    beats = []
    for b in np.arange(phase, len(env) - 1, period):
        i = int(round(b))
        a, z = max(0, i - win), min(len(env), i + win + 1)
        j = a + int(np.argmax(env[a:z])) if env[a:z].max() > 2 * env.mean() else i
        beats.append(round(j / fps, 3))
    sec = len(y) // SR
    rms = np.sqrt((y[:sec * SR].reshape(sec, SR) ** 2).mean(axis=1))
    return {"bpm": round(60 * fps / period, 2), "beats": beats,
            "energy": [round(float(v), 3) for v in rms / (rms.max() or 1)]}
