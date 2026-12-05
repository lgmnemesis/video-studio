"""ffmpeg and ffprobe helpers.

Heavy commands are wrapped with ``nice -n 10`` and ``-threads 6``. Frame
readers use ``-fps_mode passthrough`` so a slow consumer does not drop frames.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from studio.errors import ToolError
from studio.log import log

FFMPEG_THREADS = "6"


def run_cmd(
    args: list[str],
    *,
    nice: bool = True,
    check: bool = True,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command. stdout/stderr are captured so MCP stdout stays clean."""
    command = ["nice", "-n", "10", *args] if nice else list(args)
    try:
        result = subprocess.run(
            command,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise ToolError(f"command timed out: {args[0]}") from exc
    if check and result.returncode != 0:
        tail = (result.stderr or result.stdout or "")[-2000:]
        raise ToolError(
            f"command failed ({result.returncode}): {args[0]}",
            stderr=tail,
        )
    return result


def ffmpeg(args: list[str], *, timeout: float | None = None) -> None:
    """Run ffmpeg with quiet logging and a thread cap. ``args`` follow the binary."""
    run_cmd(
        ["ffmpeg", "-y", "-v", "error", "-threads", FFMPEG_THREADS, *args],
        timeout=timeout,
    )


def ffprobe(path: str | Path) -> dict[str, Any]:
    """Return ffprobe's JSON document for one media file."""
    result = run_cmd(
        [
            "ffprobe",
            "-v",
            "error",
            "-print_format",
            "json",
            "-show_format",
            "-show_streams",
            str(path),
        ],
        nice=False,
    )
    try:
        return json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise ToolError(f"ffprobe returned non-JSON for {path}") from exc


def first_stream(probe: dict[str, Any], codec_type: str) -> dict[str, Any] | None:
    """First stream of a given codec type, if any."""
    for stream in probe.get("streams") or []:
        if stream.get("codec_type") == codec_type:
            return stream
    return None


def rate_to_float(rate: str | None) -> float | None:
    """Parse an ffprobe fraction such as ``30000/1001`` or ``30/1``."""
    if not rate or rate in {"0/0", "N/A"}:
        return None
    if "/" in rate:
        num, den = rate.split("/", 1)
        if float(den) == 0:
            return None
        return float(num) / float(den)
    return float(rate)


def probe_media(path: str | Path) -> dict[str, Any]:
    """Compact video/audio facts used by sources and QC."""
    doc = ffprobe(path)
    video = first_stream(doc, "video")
    audio = first_stream(doc, "audio")
    fmt = doc.get("format") or {}
    width = int(video["width"]) if video and video.get("width") else None
    height = int(video["height"]) if video and video.get("height") else None
    fps = rate_to_float(video.get("avg_frame_rate") if video else None)
    if fps is None and video:
        fps = rate_to_float(video.get("r_frame_rate"))
    duration = None
    if fmt.get("duration") is not None:
        duration = float(fmt["duration"])
    elif video and video.get("duration") is not None:
        duration = float(video["duration"])
    bitrate = None
    if video and video.get("bit_rate"):
        bitrate = int(video["bit_rate"])
    elif fmt.get("bit_rate"):
        bitrate = int(fmt["bit_rate"])
    nb_frames = None
    if video and video.get("nb_frames") and str(video["nb_frames"]).isdigit():
        nb_frames = int(video["nb_frames"])
    fps_kind = classify_fps(fps)
    bpp = None
    if bitrate and width and height and fps:
        bpp = bitrate / (width * height * fps)
    low = bool(
        width
        and height
        and width >= 1920
        and height >= 1080
        and bitrate is not None
        and bitrate < 4_000_000
    )
    return {
        "path": str(path),
        "width": width,
        "height": height,
        "fps": fps,
        "fps_kind": fps_kind,
        "duration": duration,
        "bitrate": bitrate,
        "kbps": (bitrate / 1000.0) if bitrate else None,
        "bits_per_pixel": bpp,
        "nb_frames": nb_frames,
        "has_audio": audio is not None,
        "low_bitrate": low,
        "sample_rate": int(audio["sample_rate"]) if audio and audio.get("sample_rate") else None,
    }


def classify_fps(fps: float | None) -> str:
    """Label 29.97, 30, or other. 29.97 is the drift case called out in the brief."""
    if fps is None:
        return "unknown"
    if abs(fps - 29.97002997) < 0.02 or abs(fps - 29.97) < 0.02:
        return "29.97"
    if abs(fps - 30.0) < 0.02:
        return "30"
    if abs(fps - 24.0) < 0.02:
        return "24"
    if abs(fps - 25.0) < 0.02:
        return "25"
    if abs(fps - 60.0) < 0.05:
        return "60"
    return "other"


def count_frames(path: str | Path) -> int:
    """Count video frames. Uses the container count when it is present."""
    info = probe_media(path)
    if info["nb_frames"]:
        return int(info["nb_frames"])
    result = run_cmd(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "v:0",
            "-count_frames",
            "-show_entries",
            "stream=nb_read_frames",
            "-of",
            "json",
            str(path),
        ],
        nice=True,
    )
    doc = json.loads(result.stdout or "{}")
    streams = doc.get("streams") or [{}]
    raw = streams[0].get("nb_read_frames")
    if raw is None:
        raise ToolError(f"could not count frames in {path}")
    return int(raw)


def normalize_fps(
    src: str | Path,
    dest: str | Path,
    fps: float,
) -> None:
    """Re-time a source onto ``fps`` with the fps filter. Logs the conversion."""
    log(f"normalize fps -> {fps}: {src}")
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    ffmpeg(
        [
            "-i",
            str(src),
            "-vf",
            f"fps={fps}",
            "-af",
            "aresample=async=1:first_pts=0",
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            "-b:a",
            "192k",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(dest),
        ]
    )


def decode_gray_frames(
    path: str | Path,
    *,
    width: int,
    height: int,
    crop: tuple[int, int, int, int] | None = None,
    fps: float | None = None,
    max_frames: int | None = None,
) -> bytes:
    """Decode gray rawvideo. Crop is ``x, y, w, h`` in source pixels."""
    filters: list[str] = []
    # fps before crop so frame indexes match the render reader's fps-then-trim.
    if fps:
        filters.append(f"fps={fps}")
    if crop is not None:
        x_pos, y_pos, crop_w, crop_h = crop
        filters.append(f"crop={crop_w}:{crop_h}:{x_pos}:{y_pos}")
    filters.append(f"scale={width}:{height}:flags=area")
    filters.append("format=gray")
    args = ["ffmpeg", "-v", "error", "-threads", FFMPEG_THREADS, "-i", str(path)]
    args += ["-vf", ",".join(filters)]
    if max_frames is not None:
        args += ["-frames:v", str(max_frames)]
    args += ["-fps_mode", "passthrough", "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1"]
    result = subprocess.run(
        ["nice", "-n", "10", *args],
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        raise ToolError(
            f"thumbnail decode failed for {path}",
            stderr=result.stderr.decode("utf-8", "replace")[-1500:],
        )
    return result.stdout
