"""Grayscale thumbnail signatures cached as ``.npy`` arrays."""

from __future__ import annotations

from pathlib import Path

import numpy as np

from studio.ffmpeg_util import decode_gray_frames

THUMB_W = 64
THUMB_H = 36


def thumb_cache_path(cache_dir: Path, key: str) -> Path:
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in key)
    return cache_dir / f"thumb_{safe}_{THUMB_W}x{THUMB_H}.npy"


def load_thumbs(
    media: str | Path,
    cache_dir: Path,
    key: str,
    *,
    crop: tuple[int, int, int, int] | None = None,
    fps: float | None = None,
    max_frames: int | None = None,
) -> np.ndarray:
    """Return ``(n, THUMB_H, THUMB_W)`` uint8 frames, cached on disk.

    ``crop`` is ``x, y, w, h`` in source pixels. ``fps`` applies the fps filter
    before the crop so indexes match the render reader. The cache key must
    include the crop and the fps filter; callers put that into ``key``.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = thumb_cache_path(cache_dir, key)
    if path.is_file() and max_frames is None:
        return np.load(path)
    raw = decode_gray_frames(
        media,
        width=THUMB_W,
        height=THUMB_H,
        crop=crop,
        fps=fps,
        max_frames=max_frames,
    )
    frame_bytes = THUMB_W * THUMB_H
    if len(raw) < frame_bytes:
        raise ValueError(f"no frames decoded from {media}")
    usable = len(raw) - (len(raw) % frame_bytes)
    frames = np.frombuffer(raw[:usable], dtype=np.uint8).reshape(-1, THUMB_H, THUMB_W)
    if max_frames is None:
        np.save(path, frames)
    return frames


def normalize(
    frames: np.ndarray,
    row0: int = 0,
    row1: int | None = None,
) -> np.ndarray:
    """Mean-removed, L2-normalized thumb vectors.

    ``row0:row1`` drops letterbox or a HUD band. The default keeps every row.
    """
    if len(frames) == 0:
        return np.zeros((0, 1), dtype=np.float32)
    if row1 is None:
        row1 = frames.shape[1]
    row1 = min(row1, frames.shape[1])
    row0 = min(row0, max(0, row1 - 1))
    flat = frames[:, row0:row1, :].reshape(len(frames), -1).astype(np.float32)
    flat -= flat.mean(axis=1, keepdims=True)
    flat /= np.linalg.norm(flat, axis=1, keepdims=True) + 1e-6
    return flat
