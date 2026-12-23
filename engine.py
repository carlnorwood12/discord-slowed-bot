"""
Audiophile Slowed + Reverb DSP Engine for Discord Bot
-----------------------------------------------------
Built directly from slowed_reverb.py (48 kHz / 32-bit float end-to-end):
  1. FFmpeg asetrate + 33-bit Chebyshev libsoxr tape varispeed -> 48 kHz float32
  2. Cached 48 kHz stereo velvet-noise IRs + Spotify Pedalboard mastering chain
  3. Smart Discord size-fitting encode (320k MP3 with automatic step-down only
     if a track exceeds the server's upload limit) OR lossless 48 kHz WAV for VC.
"""

from __future__ import annotations

import gc
import io
import math
import os
import queue
import re
import subprocess
import tempfile
import threading
from pathlib import Path
from typing import Optional

import numpy as np
import pedalboard as pb
from pedalboard.io import AudioFile

INTERNAL_SR = 48000
STREAM_CHUNK_FRAMES = INTERNAL_SR * 4  # 4 s stereo float32 (~1.5 MB per chunk)
FAST_CLOUD_MODE = bool(os.getenv("RENDER"))

AUDIO_EXTS = {".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".opus"}

PRESETS: dict[str, dict] = {
    "car-bass": {
        "label": "Midnight Car - Bass",
        "vibe": "Clean deep 808 sub punch (0.91x warmer vocal)",
        "speed": 0.91,        # ~ -1.6 semitones (natural warm vocal, not too deep)
        "dry_db": -3.2,       # generous clean pre-EQ headroom
        "wet_db": -8.8,       # tight lush cabin space, never muddy
        "rt60": 2.0,
        "predelay_ms": 20.0,
        "wet_hp": 260,        # keeps sub-bass ultra tight & clean
        "wet_lp": 5600,
        "bass_db": 3.8,       # deep clean 62Hz sub-bass chest thump
        "bass_hz": 62,
        "mud_hz": 225,        # carves boxiness so vocals stay glossy
        "mud_db": -1.5,
        "air_db": 1.8,        # restores clean high-end shimmer
        "wet_chorus": True,
        "ir_style": "room",
    },
    "classic": {
        "label": "Classic",
        "vibe": "Lush R&B sweet spot",
        "speed": 0.85,
        "dry_db": -2.0,
        "wet_db": -6.2,
        "rt60": 2.8,
        "predelay_ms": 24.0,
        "wet_hp": 180,
        "wet_lp": 5600,
        "bass_db": 1.5,
        "bass_hz": 68,
        "mud_hz": 240,
        "mud_db": -1.0,
        "air_db": 1.5,
        "wet_chorus": True,
        "ir_style": "hall",
    },
    "subtle": {
        "label": "Subtle",
        "vibe": "Gentle chill room",
        "speed": 0.90,
        "dry_db": -1.5,
        "wet_db": -9.5,
        "rt60": 2.1,
        "predelay_ms": 18.0,
        "wet_hp": 160,
        "wet_lp": 6500,
        "bass_db": 1.0,
        "bass_hz": 72,
        "mud_hz": 240,
        "mud_db": -0.8,
        "air_db": 1.2,
        "ir_style": "hall",
    },
    "dreamy": {
        "label": "Dreamy",
        "vibe": "Deep late-night hall",
        "speed": 0.80,
        "dry_db": -2.6,
        "wet_db": -4.4,
        "rt60": 3.6,
        "predelay_ms": 30.0,
        "wet_hp": 195,
        "wet_lp": 4800,
        "bass_db": 2.0,
        "bass_hz": 66,
        "mud_hz": 260,
        "mud_db": -1.2,
        "air_db": 1.6,
        "wet_chorus": True,
        "ir_style": "hall",
    },
    "rnb-hall": {
        "label": "Late-Night R&B Hall",
        "vibe": "Valhalla-style vocal bloom",
        "speed": 0.82,
        "dry_db": -2.0,
        "wet_db": -5.2,
        "rt60": 4.2,
        "predelay_ms": 32.0,
        "wet_hp": 220,
        "wet_lp": 5600,
        "bass_db": 1.8,
        "bass_hz": 68,
        "mud_hz": 440,
        "mud_db": -1.6,
        "air_db": 1.8,
        "wet_chorus": True,
        "ir_style": "hall",
    },
    "bathroom": {
        "label": "Bathroom at a Party",
        "vibe": "Muffled through a closed door",
        "speed": 0.85,
        "dry_db": -2.2,
        "wet_db": -5.5,
        "rt60": 1.7,
        "predelay_ms": 8.0,
        "wet_hp": 150,
        "wet_lp": 1700,
        "dry_lp": 860,
        "stereo_width": 0.45,
        "bass_db": 2.4,
        "bass_hz": 75,
        "air_db": 0.0,
        "ir_style": "tile",
    },
    "8d-audio": {
        "label": "8D Audio",
        "vibe": "Normal speed 360° binaural headphone orbit",
        "speed": 1.00,
        "dry_db": -2.2,
        "wet_db": -6.4,
        "rt60": 2.6,
        "predelay_ms": 22.0,
        "wet_hp": 190,
        "wet_lp": 6400,
        "bass_db": 1.4,
        "bass_hz": 65,
        "mud_hz": 240,
        "mud_db": -1.0,
        "air_db": 1.8,
        "stereo_width": 1.30,
        "autopan_hz": 0.14,
        "autopan_depth": 0.88,
        "binaural_itd_ms": 0.55,
        "wet_chorus": True,
        "ir_style": "hall",
    },
    "8d-slowed": {
        "label": "8D Slowed + Reverb",
        "vibe": "Slowed 360° binaural headphone orbit",
        "speed": 0.85,
        "dry_db": -2.0,
        "wet_db": -5.6,
        "rt60": 3.2,
        "predelay_ms": 25.0,
        "wet_hp": 180,
        "wet_lp": 5800,
        "bass_db": 1.5,
        "bass_hz": 68,
        "mud_hz": 240,
        "mud_db": -1.0,
        "air_db": 1.6,
        "stereo_width": 1.25,
        "autopan_hz": 0.125,
        "autopan_depth": 0.82,
        "binaural_itd_ms": 0.55,
        "wet_chorus": True,
        "ir_style": "hall",
    },
    "vhs-tape": {
        "label": "VHS - Cassette Tape",
        "vibe": "Warm analog wow & flutter",
        "speed": 0.84,
        "dry_db": -2.0,
        "wet_db": -6.8,
        "rt60": 2.4,
        "predelay_ms": 16.0,
        "wet_hp": 200,
        "wet_lp": 4200,
        "master_lp": 5200,
        "wow_hz": 0.42,
        "wow_depth_ms": 1.6,
        "bass_db": 1.8,
        "bass_hz": 90,
        "air_db": 0.0,
        "ir_style": "plate",
    },
    "screwed": {
        "label": "Houston Screwed",
        "vibe": "DJ Screw syrupy drop",
        "speed": 0.75,
        "dry_db": -2.5,
        "wet_db": -10.0,
        "rt60": 1.6,
        "predelay_ms": 15.0,
        "wet_hp": 220,
        "wet_lp": 4200,
        "bass_db": 3.2,
        "bass_hz": 62,
        "mud_hz": 230,
        "mud_db": -1.5,
        "air_db": 1.8,
        "ir_style": "room",
    },
    "cathedral": {
        "label": "Cathedral - Ethereal",
        "vibe": "Massive modulated cloud",
        "speed": 0.78,
        "dry_db": -3.2,
        "wet_db": -3.0,
        "rt60": 5.2,
        "predelay_ms": 45.0,
        "wet_hp": 210,
        "wet_lp": 6000,
        "bass_db": 1.6,
        "bass_hz": 65,
        "mud_hz": 280,
        "mud_db": -1.2,
        "air_db": 1.6,
        "wet_chorus": True,
        "ir_style": "hall",
    },
    "rainy-night": {
        "label": "Rainy Night (3 AM)",
        "vibe": "Cozy hall + gentle stereo rain",
        "speed": 0.83,
        "dry_db": -2.2,
        "wet_db": -5.8,
        "rt60": 3.0,
        "predelay_ms": 24.0,
        "wet_hp": 190,
        "wet_lp": 4800,
        "master_lp": 7600,
        "bass_db": 1.6,
        "bass_hz": 70,
        "mud_hz": 250,
        "mud_db": -1.0,
        "air_db": 0.8,
        "rain_level": 0.065,
        "wet_chorus": True,
        "ir_style": "hall",
    },
}

EXT_MAP = {"mp3": ".mp3", "alac": ".m4a", "aac": ".m4a", "flac": ".flac", "wav": ".wav"}
MP3_BITRATE_LADDER = ["320k", "256k", "192k", "160k", "128k", "96k"]


def _one_pole_lp_vec(x: np.ndarray, cutoff_arr: np.ndarray, sr: int) -> np.ndarray:
    """Fast time-varying 1-pole low-pass filter using block-wise filtering."""
    n = len(x)
    blocks = 64
    out = np.empty_like(x)
    prev = 0.0
    for b in range(blocks):
        s = (b * n) // blocks
        e = ((b + 1) * n) // blocks
        if s >= e:
            continue
        fc = float(cutoff_arr[(s + e) // 2])
        a = 1.0 - math.exp(-2.0 * math.pi * fc / sr)
        seg = x[s:e]
        y = np.empty_like(seg)
        v = prev
        for i in range(len(seg)):
            v += a * (seg[i] - v)
            y[i] = v
        out[s:e] = y
        prev = v
    return out


def synthesize_velvet_ir(
    out_wav: Path,
    sr: int = INTERNAL_SR,
    rt60: float = 2.8,
    style: str = "hall",
    seed: int = 42,
) -> Path:
    """Synthesize a high-density 48 kHz / 32-bit float stereo Impulse Response."""
    duration = min(max(rt60 * 1.35, 1.8), 6.2)
    n = int(sr * duration)
    t = np.arange(n, dtype=np.float64) / sr
    decay_rate = math.log(1000.0) / rt60

    rng = np.random.default_rng(seed)

    if style == "tile":
        early_taps = [
            (0.0025, 0.48, 0.22), (0.0060, 0.20, 0.46),
            (0.0105, 0.40, 0.25), (0.0155, 0.24, 0.38),
            (0.0220, 0.32, 0.19), (0.0290, 0.18, 0.28),
        ]
        bloom_s = 0.012
        lp_hi, lp_lo = 5600.0, 1700.0
        cross = 0.22
    elif style == "plate":
        early_taps = [
            (0.0015, 0.30, 0.28), (0.0045, 0.25, 0.29),
            (0.0085, 0.26, 0.23), (0.0130, 0.21, 0.25),
        ]
        bloom_s = 0.014
        lp_hi, lp_lo = 6400.0, 1600.0
        cross = 0.15
    elif style == "room":
        early_taps = [
            (0.0035, 0.34, 0.16), (0.0085, 0.17, 0.32),
            (0.0145, 0.26, 0.19), (0.0215, 0.18, 0.24),
            (0.0290, 0.20, 0.15),
        ]
        bloom_s = 0.025
        lp_hi, lp_lo = 6200.0, 1400.0
        cross = 0.16
    else:  # hall
        early_taps = [
            (0.0040, 0.32, 0.12), (0.0095, 0.13, 0.30),
            (0.0165, 0.25, 0.16), (0.0245, 0.15, 0.24),
            (0.0330, 0.21, 0.13), (0.0420, 0.12, 0.20),
            (0.0520, 0.17, 0.13), (0.0640, 0.11, 0.15),
        ]
        bloom_s = 0.060
        lp_hi, lp_lo = 7400.0, 1350.0
        cross = 0.11

    env = np.exp(-decay_rate * t)
    bloom = np.clip(t / max(bloom_s, 1e-4), 0.0, 1.0)
    env *= 0.15 + 0.85 * bloom * bloom

    nl = rng.standard_normal(n)
    nr = rng.standard_normal(n)

    cutoff = lp_hi * ((lp_lo / lp_hi) ** np.clip(t / max(duration, 1e-3), 0.0, 1.0))
    fl = _one_pole_lp_vec(nl, cutoff, sr)
    fr = _one_pole_lp_vec(nr, cutoff, sr)

    ir_l = (fl * (1.0 - cross) + fr * cross) * env
    ir_r = (fr * (1.0 - cross) + fl * cross) * env

    for dt_s, gl, gr in early_taps:
        idx = int(sr * dt_s)
        if 2 <= idx < n - 2:
            k = np.array([0.15, 0.35, 0.35, 0.15])
            ir_l[idx - 1 : idx + 3] += gl * k
            ir_r[idx - 1 : idx + 3] += gr * k

    fade_n = min(int(sr * 0.12), n // 4)
    fade = np.linspace(1.0, 0.0, fade_n) ** 2
    ir_l[-fade_n:] *= fade
    ir_r[-fade_n:] *= fade

    ir_l /= max(float(np.linalg.norm(ir_l)), 1e-9)
    ir_r /= max(float(np.linalg.norm(ir_r)), 1e-9)

    ir_stereo = np.vstack([ir_l, ir_r]).astype(np.float32)
    with AudioFile(str(out_wav), "w", samplerate=sr, num_channels=2) as af:
        af.write(ir_stereo)
    return out_wav


class IRCache:
    """Thread-safe cache of synthesized 48 kHz velvet IR WAV files."""

    def __init__(self, cache_dir: Optional[Path] = None) -> None:
        self._temp_dir = None
        if cache_dir is None:
            self._temp_dir = tempfile.TemporaryDirectory(prefix="slowed_ir_cache_")
            self.cache_dir = Path(self._temp_dir.name)
        else:
            self.cache_dir = Path(cache_dir)
            self.cache_dir.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._paths: dict[tuple[str, float], Path] = {}

    def get_ir(self, style: str, rt60: float) -> Path:
        key = (style, round(float(rt60), 2))
        with self._lock:
            existing = self._paths.get(key)
            if existing is not None and existing.exists():
                return existing
            ir_path = self.cache_dir / f"velvet_ir_{key[0]}_{key[1]:.2f}s_48k.wav"
            if not ir_path.exists():
                synthesize_velvet_ir(ir_path, sr=INTERNAL_SR, rt60=key[1], style=key[0])
            self._paths[key] = ir_path
            return ir_path

    def warm_presets(self) -> int:
        seen: set[tuple[str, float]] = set()
        for cfg in PRESETS.values():
            key = (cfg.get("ir_style", "hall"), round(float(cfg["rt60"]), 2))
            if key not in seen:
                self.get_ir(key[0], key[1])
                seen.add(key)
        gc.collect()
        return len(seen)

    def cleanup(self) -> None:
        if self._temp_dir is not None:
            self._temp_dir.cleanup()
            self._temp_dir = None


def synthesize_rain_tile(sr: int = INTERNAL_SR, seed: int = 77) -> np.ndarray:
    """Synthesize a seamless 10-second loopable stereo rain tile in float32 (~3.8 MB)."""
    rng = np.random.default_rng(seed)
    tile_n = int(sr * 10.0)
    xf = int(sr * 0.6)
    raw = rng.standard_normal((2, tile_n + xf)).astype(np.float32)

    rain_eq = pb.Pedalboard([
        pb.HighpassFilter(cutoff_frequency_hz=320),
        pb.LowpassFilter(cutoff_frequency_hz=2600),
        pb.LowShelfFilter(cutoff_frequency_hz=700, gain_db=3.5, q=0.7),
    ])
    shaped = rain_eq(raw, sr)

    t_drop = np.arange(360, dtype=np.float32) / sr
    for _ in range(180):
        pos = int(rng.integers(0, tile_n - 400))
        pan = float(rng.random())
        amp = float(rng.uniform(0.05, 0.18))
        freq = float(rng.uniform(1100.0, 2700.0))
        dec = float(rng.uniform(0.004, 0.014))
        drop = (amp * np.exp(-t_drop / dec) * np.sin(2.0 * math.pi * freq * t_drop)).astype(np.float32)
        shaped[0, pos : pos + 360] += drop * math.cos(pan * math.pi * 0.5)
        shaped[1, pos : pos + 360] += drop * math.sin(pan * math.pi * 0.5)

    ramp = np.linspace(0.0, 1.0, xf, dtype=np.float32)
    tile = shaped[:, :tile_n].copy()
    tile[:, :xf] = tile[:, :xf] * ramp + shaped[:, tile_n : tile_n + xf] * (1.0 - ramp)

    rms = float(np.sqrt(np.mean(tile * tile))) + 1e-9
    return ((tile / rms) * 0.16).astype(np.float32)


def synthesize_rain_bed(n_samples: int, sr: int = INTERNAL_SR, seed: int = 77) -> np.ndarray:
    """Synthesize a smooth, cozy stereo gentle rain bed in float32 (2, n_samples)."""
    tile = synthesize_rain_tile(sr=sr, seed=seed)
    tile_n = tile.shape[1]
    reps = int(math.ceil(n_samples / tile_n))
    full = np.tile(tile, (1, reps))[:, :n_samples]

    fin = min(int(sr * 1.2), n_samples // 4)
    full[:, :fin] *= np.linspace(0.0, 1.0, fin, dtype=np.float32)
    full[:, -fin:] *= np.linspace(1.0, 0.0, fin, dtype=np.float32)
    return full


def _mix_rain_chunk(
    chunk: np.ndarray,
    rain_tile: np.ndarray,
    rain_level: float,
    offset: int,
    total_frames: int,
    sr: int,
) -> np.ndarray:
    """Mix a loopable rain tile slice into a chunk with track-level fade-in/out."""
    n = chunk.shape[1]
    tile_n = rain_tile.shape[1]
    idx = (np.arange(n, dtype=np.int64) + offset) % tile_n
    rain_slice = rain_tile[:, idx] * rain_level

    fin = min(int(sr * 1.2), total_frames // 4)
    if fin > 0:
        if offset < fin:
            end_in = min(n, fin - offset)
            pos = np.arange(offset, offset + end_in, dtype=np.float32)
            rain_slice[:, :end_in] *= pos / max(fin - 1, 1)
        fade_out_start = total_frames - fin
        if offset + n > fade_out_start:
            start_out = max(0, fade_out_start - offset)
            pos = np.arange(offset + start_out, offset + n, dtype=np.float32)
            gain = np.clip((total_frames - 1 - pos) / max(fin - 1, 1), 0.0, 1.0)
            rain_slice[:, start_out:] *= gain

    chunk += rain_slice
    return chunk


def apply_stereo_width(audio: np.ndarray, width: float) -> np.ndarray:
    mid = 0.5 * (audio[0] + audio[1])
    side = 0.5 * (audio[0] - audio[1]) * width
    return np.vstack([mid + side, mid - side]).astype(np.float32)


def apply_8d_autopan(
    audio: np.ndarray, sr: int, rate_hz: float, depth: float, offset: int = 0
) -> np.ndarray:
    n = audio.shape[1]
    t = (np.arange(n, dtype=np.float32) + float(offset)) / sr
    pan = 0.5 + 0.5 * depth * np.sin(2.0 * math.pi * rate_hz * t)
    gl = np.cos(pan * (math.pi * 0.5)) * math.sqrt(2.0)
    gr = np.sin(pan * (math.pi * 0.5)) * math.sqrt(2.0)
    return np.vstack([audio[0] * gl, audio[1] * gr]).astype(np.float32)


def _apply_8d_binaural_chunk(
    chunk: np.ndarray,
    prev_tail: Optional[np.ndarray],
    sr: int,
    rate_hz: float,
    depth: float,
    itd_ms: float,
    offset: int,
) -> tuple[np.ndarray, np.ndarray]:
    """
    Streaming 360° binaural 8D orbit:
      - Constant-power ILD (left/right level sweep)
      - Dynamic binaural ITD (up to ~0.55 ms far-ear Haas delay for out-of-head localization)
      - Subtle front/back depth shading as the orbit passes behind the listener
    """
    n = chunk.shape[1]
    max_itd_samples = max(0.0, (itd_ms / 1000.0) * sr)
    lookback = int(math.ceil(max_itd_samples)) + 4

    if prev_tail is None:
        buf = chunk
        tail_len = 0
    else:
        buf = np.concatenate([prev_tail, chunk], axis=1)
        tail_len = prev_tail.shape[1]

    theta = (2.0 * math.pi * rate_hz / sr) * (np.arange(n, dtype=np.float64) + float(offset))
    x = np.sin(theta)  # -1 = left, +1 = right
    z = np.cos(theta)  # +1 = front, -1 = behind

    pan = 0.5 + 0.5 * depth * x
    rear_shade = 1.0 - 0.14 * np.clip(-z, 0.0, 1.0)
    gl = (np.cos(pan * (math.pi * 0.5)) * math.sqrt(2.0) * rear_shade).astype(np.float32)
    gr = (np.sin(pan * (math.pi * 0.5)) * math.sqrt(2.0) * rear_shade).astype(np.float32)

    if max_itd_samples > 0.0:
        local_idx = np.arange(n, dtype=np.float64) + float(tail_len)
        max_pos = buf.shape[1] - 1.0001
        # Far ear gets subtle binaural arrival delay
        delay_l = max_itd_samples * depth * np.clip(x, 0.0, 1.0)
        delay_r = max_itd_samples * depth * np.clip(-x, 0.0, 1.0)

        pos_l = np.clip(local_idx - delay_l, 0.0, max_pos)
        i0_l = pos_l.astype(np.int64)
        frac_l = (pos_l - i0_l).astype(np.float32)
        sig_l = buf[0, i0_l] * (1.0 - frac_l) + buf[0, i0_l + 1] * frac_l

        pos_r = np.clip(local_idx - delay_r, 0.0, max_pos)
        i0_r = pos_r.astype(np.int64)
        frac_r = (pos_r - i0_r).astype(np.float32)
        sig_r = buf[1, i0_r] * (1.0 - frac_r) + buf[1, i0_r + 1] * frac_r
    else:
        sig_l = chunk[0]
        sig_r = chunk[1]

    out = np.vstack([sig_l * gl, sig_r * gr]).astype(np.float32)
    next_tail = buf[:, -lookback:].copy()
    return out, next_tail


def apply_tape_wow(audio: np.ndarray, sr: int, rate_hz: float, depth_ms: float) -> np.ndarray:
    n = audio.shape[1]
    idx = np.arange(n, dtype=np.float64)
    depth_samples = (depth_ms / 1000.0) * sr
    mod = depth_samples * (0.5 + 0.5 * np.sin(2.0 * math.pi * rate_hz * (idx / sr)))
    read_pos = np.clip(idx - mod, 0.0, n - 1.0001)
    i0 = read_pos.astype(np.int64)
    frac = (read_pos - i0).astype(np.float32)
    out = np.empty_like(audio)
    for ch in range(audio.shape[0]):
        out[ch] = audio[ch, i0] * (1.0 - frac) + audio[ch, i0 + 1] * frac
    return out


def _apply_tape_wow_chunk(
    chunk: np.ndarray,
    prev_tail: Optional[np.ndarray],
    sr: int,
    rate_hz: float,
    depth_ms: float,
    offset: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Streaming tape wow & flutter using a small lookback tail (~100 samples)."""
    n = chunk.shape[1]
    depth_samples = (depth_ms / 1000.0) * sr
    lookback = int(math.ceil(depth_samples)) + 4

    if prev_tail is None:
        buf = chunk
        tail_len = 0
    else:
        buf = np.concatenate([prev_tail, chunk], axis=1)
        tail_len = prev_tail.shape[1]

    global_idx = np.arange(n, dtype=np.float64) + float(offset)
    mod = depth_samples * (0.5 + 0.5 * np.sin(2.0 * math.pi * rate_hz * (global_idx / sr)))
    local_idx = np.arange(n, dtype=np.float64) + float(tail_len)
    read_pos = np.clip(local_idx - mod, 0.0, buf.shape[1] - 1.0001)
    i0 = read_pos.astype(np.int64)
    frac = (read_pos - i0).astype(np.float32)

    out = np.empty_like(chunk)
    for ch in range(chunk.shape[0]):
        out[ch] = buf[ch, i0] * (1.0 - frac) + buf[ch, i0 + 1] * frac

    next_tail = buf[:, -lookback:].copy()
    return out, next_tail


def clean_track_name(filename: str) -> str:
    stem = Path(filename).stem
    stem = re.sub(r"[\s_-]*KLICKAUD\s*(\(\d+\))?$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"\s*\(\d+\)$", "", stem)
    stem = stem.replace("_", " ")
    stem = re.sub(r"[\\/:*?\"<>|]", "", stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    return stem or "Track"


def probe_audio(path: Path) -> dict:
    import json

    cmd = [
        "ffprobe", "-v", "quiet",
        "-print_format", "json",
        "-show_format", "-show_streams",
        str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True, check=True)
    data = json.loads(res.stdout)
    fmt = data.get("format", {})
    tags = {k.lower(): v for k, v in fmt.get("tags", {}).items()}
    has_audio = any(s.get("codec_type") == "audio" for s in data.get("streams", []))
    has_cover = any(
        s.get("codec_type") == "video"
        and s.get("disposition", {}).get("attached_pic") == 1
        and s.get("codec_name") == "mjpeg"
        for s in data.get("streams", [])
    )
    return {
        "duration": float(fmt.get("duration", 0.0)),
        "tags": tags,
        "has_audio": has_audio,
        "has_cover": has_cover,
    }


def extract_cover_thumbnail(src: Path, dst_jpg: Path) -> Optional[Path]:
    """Extract embedded cover artwork as a crisp 256x256 square JPEG thumbnail for Discord embeds."""
    try:
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(src),
                "-an", "-map", "0:v:0",
                "-frames:v", "1",
                "-vf", "scale=256:256:force_original_aspect_ratio=increase,crop=256:256",
                "-q:v", "4",
                str(dst_jpg),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
        )
        if dst_jpg.exists() and dst_jpg.stat().st_size > 200:
            return dst_jpg
    except Exception:
        pass
    return None


def build_pedalboard_chain(cfg: dict, ir_wav: Path) -> pb.Pedalboard:
    """Build the 48 kHz 32-bit float Spotify Pedalboard mastering chain."""
    dry_plugins: list[pb.Plugin] = []
    if cfg.get("dry_lp"):
        dry_plugins.append(pb.LowpassFilter(cutoff_frequency_hz=cfg["dry_lp"]))
        dry_plugins.append(pb.LowpassFilter(cutoff_frequency_hz=cfg["dry_lp"]))
    dry_plugins.append(pb.Gain(gain_db=cfg["dry_db"]))

    wet_plugins: list[pb.Plugin] = [
        pb.HighpassFilter(cutoff_frequency_hz=cfg["wet_hp"]),
        pb.LowpassFilter(cutoff_frequency_hz=cfg["wet_lp"]),
    ]
    if cfg.get("predelay_ms", 0.0) > 0:
        wet_plugins.append(
            pb.Delay(delay_seconds=cfg["predelay_ms"] / 1000.0, feedback=0.0, mix=1.0)
        )
    wet_plugins.append(pb.Convolution(str(ir_wav), mix=1.0))
    if cfg.get("wet_chorus"):
        wet_plugins.append(
            pb.Chorus(rate_hz=0.35, depth=0.18, centre_delay_ms=7.0, feedback=0.08, mix=0.28)
        )
    wet_plugins.append(pb.Gain(gain_db=cfg["wet_db"]))

    chain: list[pb.Plugin] = [
        pb.HighpassFilter(cutoff_frequency_hz=28.0),
        pb.Mix([pb.Chain(dry_plugins), pb.Chain(wet_plugins)]),
    ]

    if cfg.get("bass_db"):
        chain.append(
            pb.LowShelfFilter(
                cutoff_frequency_hz=cfg.get("bass_hz", 65),
                gain_db=cfg["bass_db"],
                q=0.68,
            )
        )
    if cfg.get("mud_hz") and cfg.get("mud_db"):
        chain.append(
            pb.PeakFilter(
                cutoff_frequency_hz=cfg["mud_hz"],
                gain_db=cfg["mud_db"],
                q=1.3,
            )
        )
    if cfg.get("air_db"):
        chain.append(
            pb.HighShelfFilter(
                cutoff_frequency_hz=9200.0,
                gain_db=cfg["air_db"],
                q=0.65,
            )
        )
    if cfg.get("master_lp"):
        chain.append(pb.LowpassFilter(cutoff_frequency_hz=cfg["master_lp"]))

    chain.extend([
        pb.Compressor(threshold_db=-14.0, ratio=1.6, attack_ms=25.0, release_ms=150.0),
        pb.Limiter(threshold_db=-1.2, release_ms=110.0),
    ])
    return pb.Pedalboard(chain)


def _render_master_wav(
    src: Path,
    proc_wav: Path,
    ir_wav: Path,
    cfg: dict,
    work_dir: Path,
) -> tuple[dict, float, float]:
    """
    Run Stage 1 (libsoxr varispeed) + Stage 2 (streaming Pedalboard DSP) -> 48kHz float32 WAV.
    Processes audio in 4-second chunks (~1.5 MB) to keep peak RAM tiny on 512 MB cloud tiers.
    """
    info = probe_audio(src)
    if not info["has_audio"]:
        raise ValueError("Uploaded file does not contain a valid audio stream.")

    slowed_sr = int(round(44100 * cfg["speed"]))
    tail_pad = min(max(cfg["rt60"] * 1.25, 2.5), 5.5)
    slow_wav = work_dir / "slow_48k_f32.wav"
    stage_wav = work_dir / "stage_48k_f32.wav"

    soxr_opts = "resampler=soxr:precision=24" if FAST_CLOUD_MODE else "resampler=soxr:precision=33:cheby=1"
    varispeed_af = (
        f"aformat=sample_rates=44100:channel_layouts=stereo,"
        f"asetrate={slowed_sr},"
        f"aresample={INTERNAL_SR}:{soxr_opts},"
        f"apad=pad_dur={tail_pad:.2f}"
    )
    subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-i", str(src),
            "-vn", "-af", varispeed_af,
            "-c:a", "pcm_f32le", str(slow_wav),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
    )

    board = build_pedalboard_chain(cfg, ir_wav)
    rain_level = float(cfg["rain_level"]) if cfg.get("rain_level") else 0.0
    rain_tile = synthesize_rain_tile(sr=INTERNAL_SR) if rain_level > 0.0 else None
    use_wow = bool(cfg.get("wow_hz") and cfg.get("wow_depth_ms"))
    stereo_width = cfg.get("stereo_width")
    autopan_hz = cfg.get("autopan_hz")
    autopan_depth = cfg.get("autopan_depth", 0.78)
    binaural_itd_ms = float(cfg.get("binaural_itd_ms", 0.0))

    running_peak = 0.0
    sum_sq = 0.0
    total_samples = 0
    offset = 0
    wow_tail: Optional[np.ndarray] = None
    pan_tail: Optional[np.ndarray] = None

    with AudioFile(str(slow_wav)) as af_in:
        sr = af_in.samplerate
        total_frames = af_in.frames
        with AudioFile(str(stage_wav), "w", samplerate=sr, num_channels=2) as af_out:
            while af_in.tell() < total_frames:
                chunk = af_in.read(STREAM_CHUNK_FRAMES)
                if chunk.size == 0:
                    break
                if chunk.ndim == 1:
                    chunk = np.vstack([chunk, chunk])

                processed = board(chunk, sr, reset=False)

                if use_wow:
                    processed, wow_tail = _apply_tape_wow_chunk(
                        processed, wow_tail, sr, cfg["wow_hz"], cfg["wow_depth_ms"], offset
                    )
                if stereo_width is not None:
                    processed = apply_stereo_width(processed, stereo_width)
                if autopan_hz:
                    processed, pan_tail = _apply_8d_binaural_chunk(
                        processed, pan_tail, sr, autopan_hz, autopan_depth, binaural_itd_ms, offset
                    )
                if rain_tile is not None:
                    processed = _mix_rain_chunk(
                        processed, rain_tile, rain_level, offset, total_frames, sr
                    )

                processed = processed.astype(np.float32, copy=False)
                chunk_peak = float(np.max(np.abs(processed)))
                if chunk_peak > running_peak:
                    running_peak = chunk_peak
                sum_sq += float(np.sum(processed.astype(np.float64) ** 2))
                total_samples += processed.size
                offset += processed.shape[1]

                af_out.write(processed)

    slow_wav.unlink(missing_ok=True)
    del board, rain_tile, wow_tail, pan_tail

    peak = running_peak + 1e-12
    if peak > 0.891:
        limited_wav = work_dir / "limited_48k_f32.wav"
        safety_limiter = pb.Limiter(threshold_db=-1.0, release_ms=100.0)
        new_peak = 0.0
        sum_sq = 0.0
        total_samples = 0
        with AudioFile(str(stage_wav)) as af_in:
            sr = af_in.samplerate
            with AudioFile(str(limited_wav), "w", samplerate=sr, num_channels=2) as af_out:
                while af_in.tell() < af_in.frames:
                    chunk = af_in.read(STREAM_CHUNK_FRAMES)
                    if chunk.size == 0:
                        break
                    lim = safety_limiter(chunk, sr, reset=False).astype(np.float32, copy=False)
                    cp = float(np.max(np.abs(lim)))
                    if cp > new_peak:
                        new_peak = cp
                    sum_sq += float(np.sum(lim.astype(np.float64) ** 2))
                    total_samples += lim.size
                    af_out.write(lim)
        stage_wav.unlink(missing_ok=True)

        peak = new_peak + 1e-12
        if peak > 0.912:
            scale = np.float32(0.912 / peak)
            with AudioFile(str(limited_wav)) as af_in:
                sr = af_in.samplerate
                with AudioFile(str(proc_wav), "w", samplerate=sr, num_channels=2) as af_out:
                    while af_in.tell() < af_in.frames:
                        chunk = af_in.read(STREAM_CHUNK_FRAMES)
                        if chunk.size == 0:
                            break
                        af_out.write((chunk * scale).astype(np.float32, copy=False))
            limited_wav.unlink(missing_ok=True)
            sum_sq *= float(scale) ** 2
            peak = 0.912
        else:
            limited_wav.replace(proc_wav)
    else:
        stage_wav.replace(proc_wav)

    rms = math.sqrt(sum_sq / max(total_samples, 1))
    rms_db = 20.0 * math.log10(rms + 1e-12)
    peak_db = 20.0 * math.log10(peak)
    gc.collect()

    return info, rms_db, peak_db


def _encode_final(
    proc_wav: Path,
    src: Path,
    dst: Path,
    info: dict,
    out_format: str,
    bitrate: str,
    tag_title: str,
) -> None:
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(proc_wav), "-i", str(src), "-map", "0:a:0"]
    if info["has_cover"] and out_format in {"mp3", "alac", "aac", "flac"}:
        cmd += ["-map", "1:v:0", "-c:v", "copy", "-disposition:v:0", "attached_pic"]

    cmd += ["-map_metadata", "1", "-metadata", f"title={tag_title}"]

    if out_format == "mp3":
        # -compression_level 2 is LAME's high-quality fast mode (~3x faster than 0 at same bitrate)
        cmd += ["-c:a", "libmp3lame", "-b:a", bitrate, "-compression_level", "2", "-id3v2_version", "3"]
    elif out_format == "alac":
        cmd += ["-c:a", "alac"]
    elif out_format == "aac":
        cmd += ["-c:a", "aac", "-b:a", bitrate]
    elif out_format == "flac":
        cmd += ["-c:a", "flac", "-compression_level", "5"]
    elif out_format == "wav":
        cmd += ["-c:a", "pcm_s24le"]

    cmd.append(str(dst))
    subprocess.run(cmd, check=True, stdin=subprocess.DEVNULL)


def _starting_mp3_ladder(est_dur_s: float, max_bytes: int, has_cover: bool) -> list[str]:
    """Skip MP3 bitrates guaranteed to exceed Discord's upload limit so we encode once."""
    if est_dur_s <= 0:
        return MP3_BITRATE_LADDER
    overhead = 350_000 if has_cover else 80_000
    usable_bytes = max(max_bytes - overhead, int(max_bytes * 0.85))
    max_kbps = (usable_bytes * 8.0) / (est_dur_s * 1000.0)
    filtered = [br for br in MP3_BITRATE_LADDER if int(br[:-1]) <= max_kbps + 8]
    return filtered or [MP3_BITRATE_LADDER[-1]]


def make_output_filename(src_name: str, preset_key: str, cfg: dict, out_format: str) -> tuple[str, str]:
    """Build clean track suffix label and output filename."""
    base_label = "Slowed + Reverb" if preset_key in {"classic", "subtle", "dreamy"} else cfg["label"]
    speed_str = f"{cfg['speed']:.2f}x"
    if preset_key == "car-bass":
        suffix_label = f"Car Bass {speed_str}"
    elif preset_key == "8d-audio" and abs(cfg["speed"] - 1.0) < 1e-3:
        suffix_label = "8D Audio"
    else:
        suffix_label = f"{base_label} {speed_str}"
    safe_suffix = re.sub(r"\s*/\s*", " - ", suffix_label)
    filename = f"{clean_track_name(src_name)} ({safe_suffix}){EXT_MAP[out_format]}"
    return suffix_label, filename


def process_for_discord(
    src: Path,
    out_dir: Path,
    ir_cache: IRCache,
    preset_key: str = "car-bass",
    speed: Optional[float] = None,
    bass_db: Optional[float] = None,
    wet_db: Optional[float] = None,
    rt60: Optional[float] = None,
    out_format: str = "mp3",
    max_bytes: int = 9_800_000,
) -> dict:
    """
    Process a track with the audiophile DSP chain and auto-fit within Discord's upload limit.
    If MP3 at 320k exceeds max_bytes, re-encodes directly from the rendered 48kHz master WAV
    at progressively lower bitrates without repeating DSP.
    """
    cfg = dict(PRESETS[preset_key])
    if speed is not None:
        cfg["speed"] = float(speed)
    if bass_db is not None:
        cfg["bass_db"] = float(bass_db)
    if wet_db is not None:
        cfg["wet_db"] = float(wet_db)
    if rt60 is not None:
        cfg["rt60"] = float(rt60)

    ir_wav = ir_cache.get_ir(cfg.get("ir_style", "hall"), cfg["rt60"])
    suffix_label, out_filename = make_output_filename(src.name, preset_key, cfg, out_format)
    dst = out_dir / out_filename

    with tempfile.TemporaryDirectory(prefix="slowed_job_") as td:
        work_dir = Path(td)
        proc_wav = work_dir / "proc_48k_f32.wav"
        info, rms_db, peak_db = _render_master_wav(src, proc_wav, ir_wav, cfg, work_dir)

        clean_title = clean_track_name(src.name)
        orig_title = info["tags"].get("title", "").strip()
        tag_title = f"{orig_title or clean_title} ({suffix_label})"

        chosen_format = out_format
        chosen_bitrate = "320k" if out_format in {"mp3", "aac"} else "lossless"
        fell_back_from_lossless = False

        est_dur = (info["duration"] / max(cfg["speed"], 0.1)) + min(max(cfg["rt60"] * 1.25, 2.5), 5.5)
        mp3_ladder = _starting_mp3_ladder(est_dur, max_bytes, info["has_cover"])

        if out_format == "mp3":
            for br in mp3_ladder:
                chosen_bitrate = br
                _encode_final(proc_wav, src, dst, info, "mp3", br, tag_title)
                if dst.stat().st_size <= max_bytes:
                    break
        else:
            _encode_final(proc_wav, src, dst, info, out_format, "320k", tag_title)
            if dst.stat().st_size > max_bytes:
                # Fall back to MP3 so Discord doesn't reject the upload
                fell_back_from_lossless = True
                chosen_format = "mp3"
                _, mp3_filename = make_output_filename(src.name, preset_key, cfg, "mp3")
                dst.unlink(missing_ok=True)
                dst = out_dir / mp3_filename
                for br in mp3_ladder:
                    chosen_bitrate = br
                    _encode_final(proc_wav, src, dst, info, "mp3", br, tag_title)
                    if dst.stat().st_size <= max_bytes:
                        break

    out_info = probe_audio(dst)
    size_bytes = dst.stat().st_size
    if size_bytes > max_bytes:
        raise ValueError(
            f"Rendered file ({size_bytes / (1024 * 1024):.1f} MB) still exceeds this server's "
            f"{max_bytes / (1024 * 1024):.1f} MB upload limit even at {chosen_bitrate} MP3."
        )

    cover_path = extract_cover_thumbnail(src, out_dir / "cover.jpg") if info["has_cover"] else None
    clean_title = clean_track_name(src.name)
    display_title = info["tags"].get("title", "").strip() or clean_title
    display_artist = info["tags"].get("artist", "").strip()

    return {
        "preset_key": preset_key,
        "cfg": cfg,
        "src": src.name,
        "title": display_title,
        "artist": display_artist,
        "dst": dst.name,
        "dst_path": dst,
        "cover_path": cover_path,
        "format": chosen_format,
        "bitrate": chosen_bitrate,
        "fell_back_from_lossless": fell_back_from_lossless,
        "orig_dur": round(info["duration"], 1),
        "new_dur": round(out_info["duration"], 1),
        "mean_db": round(rms_db, 1),
        "max_db": round(peak_db, 1),
        "size_mb": round(size_bytes / (1024 * 1024), 2),
        "semitones": round(12.0 * math.log2(cfg["speed"]), 2),
    }


def process_for_voice(
    src: Path,
    dst_wav: Path,
    ir_cache: IRCache,
    preset_key: str = "car-bass",
    speed: Optional[float] = None,
    bass_db: Optional[float] = None,
    wet_db: Optional[float] = None,
    rt60: Optional[float] = None,
) -> dict:
    """Render directly to 48 kHz 16-bit stereo PCM WAV for lossless Discord Voice playback."""
    cfg = dict(PRESETS[preset_key])
    if speed is not None:
        cfg["speed"] = float(speed)
    if bass_db is not None:
        cfg["bass_db"] = float(bass_db)
    if wet_db is not None:
        cfg["wet_db"] = float(wet_db)
    if rt60 is not None:
        cfg["rt60"] = float(rt60)

    ir_wav = ir_cache.get_ir(cfg.get("ir_style", "hall"), cfg["rt60"])
    with tempfile.TemporaryDirectory(prefix="slowed_vc_") as td:
        work_dir = Path(td)
        proc_wav = work_dir / "proc_48k_f32.wav"
        info, rms_db, peak_db = _render_master_wav(src, proc_wav, ir_wav, cfg, work_dir)
        subprocess.run(
            [
                "ffmpeg", "-y", "-v", "error",
                "-i", str(proc_wav),
                "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le",
                str(dst_wav),
            ],
            check=True,
            stdin=subprocess.DEVNULL,
        )

    out_info = probe_audio(dst_wav)
    return {
        "preset_key": preset_key,
        "cfg": cfg,
        "src": src.name,
        "title": clean_track_name(src.name),
        "dst_path": dst_wav,
        "orig_dur": round(info["duration"], 1),
        "new_dur": round(out_info["duration"], 1),
        "mean_db": round(rms_db, 1),
        "max_db": round(peak_db, 1),
        "semitones": round(12.0 * math.log2(cfg["speed"]), 2),
    }


def resolve_preset_cfg(
    preset_key: str = "car-bass",
    speed: Optional[float] = None,
    bass_db: Optional[float] = None,
    wet_db: Optional[float] = None,
    rt60: Optional[float] = None,
) -> dict:
    cfg = dict(PRESETS[preset_key])
    if speed is not None:
        cfg["speed"] = float(speed)
    if bass_db is not None:
        cfg["bass_db"] = float(bass_db)
    if wet_db is not None:
        cfg["wet_db"] = float(wet_db)
    if rt60 is not None:
        cfg["rt60"] = float(rt60)
    return cfg


class StreamingVoiceDSP(io.RawIOBase):
    """
    Real-time streaming DSP pipe for Discord Voice (/play).
    Streams ffmpeg libsoxr varispeed -> Pedalboard + 8D/wow/rain in 2s chunks -> 48kHz s16le PCM.
    Starts emitting audio after the very first chunk (~1-3s) instead of waiting for the full song.
    """

    CHUNK_FRAMES = INTERNAL_SR * 2  # 2 seconds per chunk

    def __init__(self, src: Path, ir_cache: IRCache, cfg: dict, est_total_frames: int) -> None:
        super().__init__()
        self._src = src
        self._ir_cache = ir_cache
        self._cfg = cfg
        self._est_total_frames = max(est_total_frames, INTERNAL_SR * 4)
        self._queue: queue.Queue[Optional[bytes]] = queue.Queue(maxsize=10)  # up to 20s lookahead
        self._stop = threading.Event()
        self._first_ready = threading.Event()
        self._proc: Optional[subprocess.Popen[bytes]] = None
        self._buf = bytearray()
        self._eof = False
        self._error: Optional[Exception] = None
        self._thread = threading.Thread(target=self._producer, daemon=True, name="voice-dsp-stream")
        self._thread.start()

    def readable(self) -> bool:
        return True

    def prime(self, timeout: float = 15.0) -> None:
        """Wait until the first 2-second chunk is rendered and queued (or error/EOF)."""
        self._first_ready.wait(timeout=timeout)
        if self._error is not None:
            raise self._error

    def _producer(self) -> None:
        try:
            cfg = self._cfg
            ir_wav = self._ir_cache.get_ir(cfg.get("ir_style", "hall"), cfg["rt60"])
            slowed_sr = int(round(44100 * cfg["speed"]))
            tail_pad = min(max(cfg["rt60"] * 1.25, 2.5), 5.5)
            soxr_opts = (
                "resampler=soxr:precision=24"
                if FAST_CLOUD_MODE
                else "resampler=soxr:precision=33:cheby=1"
            )
            varispeed_af = (
                f"aformat=sample_rates=44100:channel_layouts=stereo,"
                f"asetrate={slowed_sr},"
                f"aresample={INTERNAL_SR}:{soxr_opts},"
                f"apad=pad_dur={tail_pad:.2f}"
            )
            self._proc = subprocess.Popen(
                [
                    "ffmpeg", "-v", "error",
                    "-i", str(self._src),
                    "-vn", "-af", varispeed_af,
                    "-f", "f32le", "-ar", str(INTERNAL_SR), "-ac", "2",
                    "pipe:1",
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
            )

            board = build_pedalboard_chain(cfg, ir_wav)
            safety_limiter = pb.Limiter(threshold_db=-1.0, release_ms=100.0)
            rain_level = float(cfg["rain_level"]) if cfg.get("rain_level") else 0.0
            rain_tile = synthesize_rain_tile(sr=INTERNAL_SR) if rain_level > 0.0 else None
            use_wow = bool(cfg.get("wow_hz") and cfg.get("wow_depth_ms"))
            stereo_width = cfg.get("stereo_width")
            autopan_hz = cfg.get("autopan_hz")
            autopan_depth = cfg.get("autopan_depth", 0.78)
            binaural_itd_ms = float(cfg.get("binaural_itd_ms", 0.0))

            wow_tail: Optional[np.ndarray] = None
            pan_tail: Optional[np.ndarray] = None
            offset = 0
            chunk_bytes = self.CHUNK_FRAMES * 2 * 4  # stereo float32
            stdout = self._proc.stdout
            assert stdout is not None

            while not self._stop.is_set():
                # Read up to chunk_bytes from ffmpeg stdout
                parts = []
                got = 0
                while got < chunk_bytes and not self._stop.is_set():
                    data = stdout.read(chunk_bytes - got)
                    if not data:
                        break
                    parts.append(data)
                    got += len(data)
                if not parts or self._stop.is_set():
                    break

                raw = b"".join(parts)
                usable = (len(raw) // 8) * 8
                if usable == 0:
                    break
                interleaved = np.frombuffer(raw[:usable], dtype=np.float32).reshape(-1, 2)
                chunk = np.ascontiguousarray(interleaved.T)

                processed = board(chunk, INTERNAL_SR, reset=False)
                if use_wow:
                    processed, wow_tail = _apply_tape_wow_chunk(
                        processed, wow_tail, INTERNAL_SR, cfg["wow_hz"], cfg["wow_depth_ms"], offset
                    )
                if stereo_width is not None:
                    processed = apply_stereo_width(processed, stereo_width)
                if autopan_hz:
                    processed, pan_tail = _apply_8d_binaural_chunk(
                        processed, pan_tail, INTERNAL_SR, autopan_hz, autopan_depth, binaural_itd_ms, offset
                    )
                if rain_tile is not None:
                    processed = _mix_rain_chunk(
                        processed, rain_tile, rain_level, offset, self._est_total_frames, INTERNAL_SR
                    )

                processed = safety_limiter(processed, INTERNAL_SR, reset=False)
                np.clip(processed, -0.98, 0.98, out=processed)
                pcm16 = (processed.T * 32767.0).astype("<i2").tobytes()
                offset += processed.shape[1]

                while not self._stop.is_set():
                    try:
                        self._queue.put(pcm16, timeout=0.2)
                        self._first_ready.set()
                        break
                    except queue.Full:
                        continue
        except Exception as exc:
            self._error = exc
        finally:
            self._first_ready.set()
            self._terminate_proc()
            # Signal EOF without blocking if stopped
            try:
                self._queue.put_nowait(None)
            except queue.Full:
                pass

    def _terminate_proc(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=1.5)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass

    def read(self, size: int = -1) -> bytes:
        if self._stop.is_set():
            return b""
        if size is None or size < 0:
            size = 16384
        while len(self._buf) < size and not self._eof:
            if self._stop.is_set():
                return b""
            try:
                item = self._queue.get(timeout=0.25)
            except queue.Empty:
                continue
            if item is None:
                self._eof = True
                break
            self._buf.extend(item)
        if not self._buf:
            return b""
        out = bytes(self._buf[:size])
        del self._buf[:size]
        return out

    def close(self) -> None:
        self._stop.set()
        self._terminate_proc()
        while True:
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break
        try:
            self._queue.put_nowait(None)
        except queue.Full:
            pass
        super().close()
