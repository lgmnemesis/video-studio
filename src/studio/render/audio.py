"""Music bed, ducked under original audio, loudness-normalized.

Two versions, both with fades: music from the start of the timeline, and the
same bed shifted so the detected drop lands on the key moment. Ducking only:
this module does not separate stems.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import numpy as np

from studio.errors import ToolError
from studio.ffmpeg_util import ffmpeg, probe_media, run_cmd
from studio.log import log
from studio.render.levels import (
    clip_sound,
    db_to_gain,
    music_gain_points,
    music_offset,
    setting,
    source_for,
    volume_expr,
)

TARGET_LUFS = -14.0
TARGET_TP = -1.0
# The mix is normalized to a lower peak than the spec's -1 dBTP: the AAC encode
# in the mux overshoots true peak by up to about 1 dB on dense, boosted clip
# sound, and the -1 dBTP limit is judged on the exported file.
MIX_TP = -2.0


def detect_drop(path: str | Path, *, sr: int = 8000) -> float:
    """Time of the strongest energy rise, skipping the opening second.

    A drop is an onset: short-term energy jumps and stays high. The returned
    time is in seconds from the start of the file.
    """
    raw = _pcm(path, sr)
    if raw.size < sr:
        return 0.0
    win = int(sr * 0.05)
    hop = win
    count = raw.size // hop
    energy = np.empty(count, dtype=np.float64)
    for index in range(count):
        chunk = raw[index * hop : (index + 1) * hop]
        energy[index] = float(np.sqrt(np.mean(chunk * chunk) + 1e-12))
    kernel = np.ones(8) / 8.0
    smooth = np.convolve(energy, kernel, mode="same")
    # Rise over ~0.4 s (8 hops of 50 ms).
    rise = np.zeros_like(smooth)
    span = 8
    rise[span:] = smooth[span:] - smooth[:-span]
    start = int(1.0 / 0.05)
    if start >= len(rise) - span:
        return 0.0
    peak = start + int(np.argmax(rise[start:]))
    return round(peak * 0.05, 3)


def reference_av_pull(
    reference: str,
    source: str,
    ref_s: float,
    src_s: float,
    fps: float,
) -> int:
    """Frames to add so source audio meets the reference soundtrack.

    Positive means the matching source audio is later than ``src_s``, so the
    picture offset moves forward. Returns 0 when the correlation is weak.
    The Nov 15 recap is about 4 frames late against the SpaceX clip.
    """
    if not reference or not source or not Path(reference).is_file() or not Path(source).is_file():
        return 0
    if ref_s < 0.15 or src_s < 0.15:
        return 0
    try:
        left = _window(reference, ref_s, 2.5)
        right = _window(source, max(0.0, src_s - 0.4), 3.3)
    except ToolError:
        return 0
    if left.size < 4000 or right.size < 4000:
        return 0
    left = left - left.mean()
    right = right - right.mean()
    sr = 8000
    origin = int(0.4 * sr)
    best_lag = 0
    best = -1.0
    norm_left = float(np.linalg.norm(left)) + 1e-6
    for lag in range(-int(0.35 * sr), int(0.35 * sr) + 1, 8):
        start = origin + lag
        if start < 0 or start + left.size > right.size:
            continue
        chunk = right[start : start + left.size]
        score = float(np.dot(left, chunk))
        if score > best:
            best = score
            best_lag = lag
    center = best_lag
    for lag in range(center - 12, center + 13):
        start = origin + lag
        if start < 0 or start + left.size > right.size:
            continue
        score = float(np.dot(left, right[start : start + left.size]))
        if score > best:
            best = score
            best_lag = lag
    start = origin + best_lag
    chunk = right[start : start + left.size]
    corr = best / (norm_left * (float(np.linalg.norm(chunk)) + 1e-6))
    if corr < 0.35:
        log(f"av pull skipped, correlation {corr:.2f}")
        return 0
    frames = int(round(best_lag / sr * float(fps)))
    return max(-8, min(8, frames))


def _window(path: str, start: float, dur: float, sr: int = 8000) -> np.ndarray:
    """Envelope of one accurate slice. ``atrim`` keeps the timestamp honest."""
    import subprocess

    audio_filter = (
        f"atrim=start={start:.4f}:duration={dur:.4f},asetpts=PTS-STARTPTS,"
        f"highpass=f=200,lowpass=f=4000,aresample={sr},aformat=sample_fmts=flt"
    )
    proc = subprocess.run(
        [
            "nice", "-n", "10", "ffmpeg", "-v", "error",
            "-i", path,
            "-af", audio_filter,
            "-ac", "1",
            "-f", "f32le",
            "pipe:1",
        ],
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0 or len(proc.stdout) < 16:
        raise ToolError(f"could not decode audio {path}")
    usable = len(proc.stdout) - (len(proc.stdout) % 4)
    samples = np.frombuffer(proc.stdout[:usable], dtype=np.float32).astype(np.float64)
    win = max(1, int(sr * 0.01))
    kernel = np.ones(win) / win
    return np.abs(np.convolve(samples, kernel, mode="same"))


def _pcm(path: str | Path, sr: int) -> np.ndarray:
    import subprocess

    proc = subprocess.run(
        [
            "nice",
            "-n",
            "10",
            "ffmpeg",
            "-v",
            "error",
            "-i",
            str(path),
            "-ac",
            "1",
            "-ar",
            str(sr),
            "-f",
            "f32le",
            "pipe:1",
        ],
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0:
        raise ToolError(f"could not decode audio {path}")
    usable = len(proc.stdout) - (len(proc.stdout) % 4)
    return np.frombuffer(proc.stdout[:usable], dtype=np.float32).copy()


def _measure(path: Path) -> dict[str, float]:
    result = run_cmd(
        [
            "ffmpeg",
            "-v",
            "info",
            "-i",
            str(path),
            "-vn",
            "-af",
            "loudnorm=I=-14:TP=-1.0:LRA=11:print_format=json",
            "-f",
            "null",
            "-",
        ],
        check=False,
    )
    text = result.stderr or ""
    match = None
    for block in re.finditer(r"\{[^{}]+\}", text, re.S):
        try:
            parsed = json.loads(block.group(0))
        except json.JSONDecodeError:
            continue
        if "input_i" in parsed:
            match = parsed
    if match is None:
        raise ToolError("loudnorm did not report measurements", stderr=text[-1500:])
    return {
        "i": float(match["input_i"]),
        "tp": float(match["input_tp"]),
        "lra": float(match["input_lra"]),
        "thresh": float(match["input_thresh"]),
        "offset": float(match.get("target_offset") or 0.0),
    }


def loudnorm_file(src: Path, dest: Path) -> dict[str, float]:
    """Bring a mix to -14 LUFS with true peak under MIX_TP.

    The boosted clip sound (rocket roar, crowd) peaks several dB over full
    scale in the float mix, so a linear loudnorm cannot reach -14 LUFS under
    the peak limit and its dynamic fallback lands quiet. Instead: a linear gain
    to the target, then a 4x-oversampled limiter at MIX_TP, measured again and
    corrected once, since limiting takes a little loudness off.
    """
    measured = _measure(src)
    log(f"loudnorm pass 1: I={measured['i']:.2f} TP={measured['tp']:.2f}")
    gain = TARGET_LUFS - measured["i"]
    check = measured
    for attempt in range(3):
        _gain_and_limit(src, dest, gain)
        check = _measure(dest)
        log(f"loudness pass {attempt + 2}: I={check['i']:.2f} TP={check['tp']:.2f}")
        miss = TARGET_LUFS - check["i"]
        if abs(miss) <= 0.2:
            break
        gain += miss
    return check


def _gain_and_limit(src: Path, dest: Path, gain_db: float) -> None:
    limit = 10 ** (MIX_TP / 20.0)
    ffmpeg(
        [
            "-i",
            str(src),
            "-af",
            f"volume={gain_db:.2f}dB,aresample=192000,"
            f"alimiter=limit={limit:.4f}:attack=1:release=50:level=false,"
            "aresample=48000",
            "-ac",
            "2",
            "-c:a",
            "pcm_f32le",
            str(dest),
        ]
    )


def _original_ranges(project: dict[str, Any]) -> list[tuple[float, float, str, float]]:
    """Timeline ranges that play a source's own audio: start, end, path, src in.

    Every segment with clip sound (see ``levels.clip_sound``) is included, not
    only the ones the template marked ``original``: each clip keeps its sound.
    """
    fps = float(project["fps"])
    ranges = []
    for segment in project["segments"]:
        if not clip_sound(project, segment):
            continue
        src = source_for(project, segment)
        if segment.get("frame_in") is not None:
            frame_in = int(segment["frame_in"])
            frame_out = int(segment["frame_out"])
        else:
            frame_in = int(round(float(segment["ref_in"]) * fps))
            frame_out = int(round(float(segment["ref_out"]) * fps))
        offset = float(segment.get("match_offset_frames") or 0.0)
        src_in = (frame_in + offset) / fps
        start = frame_in / fps
        end = frame_out / fps
        if end > start and src_in >= -0.05:
            ranges.append((start, end, src["local_path"], max(0.0, src_in)))
    ranges.sort()
    return ranges


def build_original_stem(project: dict[str, Any], dest: Path, duration: float) -> None:
    """Silence, with each original-audio segment boosted and laid on the timeline."""
    ranges = [
        (start, min(end, duration), path, src_in)
        for start, end, path, src_in in _original_ranges(project)
        if start < duration - 0.05
    ]
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not ranges:
        ffmpeg(
            [
                "-f",
                "lavfi",
                "-i",
                f"anullsrc=r=48000:cl=stereo:d={duration:.3f}",
                "-c:a",
                "pcm_f32le",
                str(dest),
            ]
        )
        return
    music = project.get("music") or {}
    clip_gain = db_to_gain(setting(music, "clip_gain_db"))
    end_fade = setting(music, "end_fade_s")
    inputs = ["-f", "lavfi", "-i", f"anullsrc=r=48000:cl=stereo:d={duration:.3f}"]
    filters = []
    mix_inputs = ["[0:a]"]
    for index, (start, end, path, src_in) in enumerate(ranges, start=1):
        inputs += ["-i", path]
        delay_ms = int(round(start * 1000))
        length = max(0.05, end - start)
        filters.append(
            f"[{index}:a]atrim=start={src_in:.4f}:duration={length:.4f},"
            f"asetpts=PTS-STARTPTS,volume={clip_gain:.4f},"
            f"adelay={delay_ms}|{delay_ms},apad=whole_dur={duration:.3f}[a{index}]"
        )
        mix_inputs.append(f"[a{index}]")
    count = len(ranges) + 1
    filters.append(
        "".join(mix_inputs)
        + f"amix=inputs={count}:duration=first:dropout_transition=0:normalize=0"
        + (
            f",afade=t=out:st={duration - end_fade:.3f}:d={end_fade:.3f}"
            if 0 < end_fade < duration
            else ""
        )
        + "[out]"
    )
    ffmpeg(
        [
            *inputs,
            "-filter_complex",
            ";".join(filters),
            "-map",
            "[out]",
            "-c:a",
            "pcm_f32le",
            "-ar",
            "48000",
            "-ac",
            "2",
            str(dest),
        ]
    )


def _music_chain(
    project: dict[str, Any],
    version: str,
    duration: float,
) -> str:
    """Music bed: placed by version, gain curve from ``levels``, fades in and out."""
    music = project["music"]
    fade_in = float(music.get("fade_in_s") or 0.0)
    fade_out = float(music.get("fade_out_s") or 0.0)
    delta = music_offset(project, version)
    trim = 0.0
    delay_ms = 0
    if delta >= 0:
        delay_ms = int(round(delta * 1000))
    else:
        trim = -delta
    points = music_gain_points(project, version, duration)
    volume = f"volume='{volume_expr(points)}':eval=frame"
    fades = []
    if fade_in > 0:
        fades.append(f"afade=t=in:st={max(0.0, delta):.3f}:d={fade_in:.3f}")
    if fade_out > 0 and duration > fade_out:
        fades.append(f"afade=t=out:st={duration - fade_out:.3f}:d={fade_out:.3f}")
    parts = [
        f"atrim=start={trim:.3f}:duration={duration:.3f}",
        "asetpts=PTS-STARTPTS",
        f"adelay={delay_ms}|{delay_ms}",
        f"apad=whole_dur={duration:.3f}",
        volume,
        *fades,
        "aformat=sample_rates=48000:channel_layouts=stereo",
    ]
    return ",".join(parts)


def mix_version(
    project: dict[str, Any],
    version: str,
    work: Path,
    duration: float,
) -> tuple[Path, dict[str, float]]:
    """Build one loudness-normalized mix and return its wav plus measurements."""
    music_path = project["music"].get("file") or ""
    if not music_path or not Path(music_path).is_file():
        raise ToolError("music.file is missing; add a track before mixing")
    stem = work / f"stem_{version}.wav"
    original = work / "stem_original.wav"
    raw_mix = work / f"mix_{version}_raw.wav"
    final = work / f"mix_{version}.wav"
    # Always rebuild: a stale stem would keep an old segment map.
    build_original_stem(project, original, duration)
    chain = _music_chain(project, version, duration)
    log(f"mix {version}")
    ffmpeg(
        [
            "-i",
            music_path,
            "-i",
            str(original),
            "-filter_complex",
            f"[0:a]{chain}[m];[m][1:a]amix=inputs=2:duration=first:"
            "dropout_transition=0:normalize=0[out]",
            "-map",
            "[out]",
            "-t",
            f"{duration:.3f}",
            "-c:a",
            "pcm_f32le",
            str(raw_mix),
        ]
    )
    measured = loudnorm_file(raw_mix, final)
    stem.unlink(missing_ok=True)
    return final, measured


def mux_audio(video: Path, audio: Path, dest: Path) -> None:
    """Attach a wav to a silent picture. Video is stream-copied.

    The picture sets the length. ``-shortest`` used to cut the last frames
    whenever the AAC stream ended a hair early (4906 -> 4904 frames), so the
    audio is padded with silence and the output is cut at the picture's
    exact duration instead.
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    info = probe_media(video)
    frames = int(info.get("nb_frames") or 0)
    fps = float(info.get("fps") or 0.0)
    duration = frames / fps if frames and fps else float(info.get("duration") or 0.0)
    ffmpeg(
        [
            "-i",
            str(video),
            "-i",
            str(audio),
            "-map",
            "0:v:0",
            "-map",
            "1:a:0",
            "-c:v",
            "copy",
            "-af",
            "apad",
            "-c:a",
            "aac",
            "-b:a",
            "256k",
            "-ar",
            "48000",
            "-ac",
            "2",
            "-t",
            f"{duration:.6f}",
            "-movflags",
            "+faststart",
            str(dest),
        ]
    )
