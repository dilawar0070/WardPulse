"""Low-level audio helpers shared by the machine monitor and the speech pipeline.

Everything here works on mono float32 audio at 16 kHz (``SR``).
Only numpy / scipy / soundfile are used, so it runs on any Python 3.10+.
"""
from __future__ import annotations

import io
from math import gcd

import numpy as np
import soundfile as sf
from scipy.signal import resample_poly

SR = 16_000
EPS = 1e-12


def decode_audio_file(data: bytes) -> np.ndarray:
    """Decode WAV / FLAC / OGG bytes into mono float32 at 16 kHz."""
    audio, sr = sf.read(io.BytesIO(data), dtype="float32", always_2d=True)
    audio = audio.mean(axis=1)
    return to_16k(audio, sr)


def to_16k(audio: np.ndarray, sr: int) -> np.ndarray:
    audio = np.asarray(audio, dtype=np.float32)
    if sr == SR or audio.size == 0:
        return audio
    g = gcd(int(sr), SR)
    return resample_poly(audio, SR // g, int(sr) // g).astype(np.float32)


def pcm16_to_float(buf: bytes) -> np.ndarray:
    return np.frombuffer(buf, dtype="<i2").astype(np.float32) / 32768.0


def to_wav_bytes(audio: np.ndarray, sr: int = SR, normalize: bool = False) -> bytes:
    audio = np.asarray(audio, dtype=np.float32)
    if normalize:
        peak = float(np.max(np.abs(audio))) if audio.size else 0.0
        if peak > 1e-6:
            audio = audio / peak * 0.85
    out = io.BytesIO()
    sf.write(out, np.clip(audio, -1, 1), sr, format="WAV", subtype="PCM_16")
    return out.getvalue()


def rms_db(audio: np.ndarray) -> float:
    if audio.size == 0:
        return -120.0
    return float(10 * np.log10(np.mean(np.square(audio, dtype=np.float64)) + EPS))


NFFT = 1024                      # 64 ms analysis window, 15.6 Hz per bin
FREQS = np.fft.rfftfreq(NFFT, 1 / SR)
_WIN = np.hanning(NFFT).astype(np.float64)
_WIN_SUM = _WIN.sum()


def frame_power(frames: np.ndarray) -> np.ndarray:
    """Power spectrum of frames shaped (n, NFFT) -> (NFFT//2+1, n)."""
    spec = np.fft.rfft(frames * _WIN, axis=1) / _WIN_SUM
    return (np.abs(spec) ** 2).T


def power_spectrogram(audio: np.ndarray, hop: int = 256):
    """Return (times, power[f, t]) using a 1024-point Hann STFT at 16 kHz."""
    audio = np.asarray(audio, dtype=np.float64)
    if audio.size < NFFT:
        audio = np.pad(audio, (0, NFFT - audio.size))
    n = 1 + (audio.size - NFFT) // hop
    idx = np.arange(NFFT)[None, :] + hop * np.arange(n)[:, None]
    times = (np.arange(n) * hop + NFFT / 2) / SR
    return times, frame_power(audio[idx])


def db(x):
    return 10 * np.log10(np.asarray(x) + EPS)


def envelope_db(spec_db: np.ndarray, width_bins: int = 31) -> np.ndarray:
    """Smooth spectral envelope (running median over frequency) used to find tonal peaks."""
    from scipy.ndimage import median_filter
    return median_filter(spec_db, size=width_bins, mode="nearest")


def waveform_preview(audio: np.ndarray, points: int = 400) -> list[float]:
    """Min/max-preserving downsample for drawing a waveform in the browser."""
    if audio.size == 0:
        return []
    step = max(1, audio.size // points)
    trimmed = audio[: (audio.size // step) * step].reshape(-1, step)
    peaks = np.where(np.abs(trimmed.max(axis=1)) > np.abs(trimmed.min(axis=1)),
                     trimmed.max(axis=1), trimmed.min(axis=1))
    return [round(float(v), 4) for v in peaks]
