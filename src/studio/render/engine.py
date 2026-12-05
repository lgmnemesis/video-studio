"""Render the highlight picture.

ffmpeg crops and scales (passthrough, exact frame counts). Python draws the
footer, captions, and counters on each 1080p frame so a slow composite cannot
drop source frames the way a naive encode did on Nov 15.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw

from studio.errors import ToolError
from studio.ffmpeg_util import FFMPEG_THREADS, count_frames, ffmpeg, probe_media
from studio.geometry import assert_downscale, fit_down, max_zoom, schedule_pieces
from studio.log import log
from studio.templates.highlight import (
    NAVY,
    build_overlay,
    composite,
    ease_in_out,
    starfield_cached,
)

_LOGS: list[object] = []


def close_logs() -> None:
    while _LOGS:
        handle = _LOGS.pop()
        try:
            handle.close()
        except Exception:
            pass


def _log_file(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = open(path, "w", encoding="utf-8")
    _LOGS.append(handle)
    return handle


def frame_bounds(segment: dict[str, Any], fps: float) -> tuple[int, int]:
    """Half-open frame range on the reference timeline."""
    if segment.get("frame_in") is not None and segment.get("frame_out") is not None:
        return int(segment["frame_in"]), int(segment["frame_out"])
    start = int(round(float(segment["ref_in"]) * fps))
    end = int(round(float(segment["ref_out"]) * fps))
    return start, end


def iter_ranges(
    project: dict[str, Any], max_seconds: float | None
) -> list[tuple[dict[str, Any], int, int]]:
    """Segments clipped to ``max_seconds``, in timeline order."""
    fps = float(project["fps"])
    limit = None if max_seconds is None else int(round(float(max_seconds) * fps))
    ordered = sorted(project["segments"], key=lambda seg: frame_bounds(seg, fps)[0])
    ranges: list[tuple[dict[str, Any], int, int]] = []
    for segment in ordered:
        start, end = frame_bounds(segment, fps)
        if limit is not None:
            if start >= limit:
                break
            end = min(end, limit)
        if end > start:
            ranges.append((segment, start, end))
    if not ranges:
        raise ToolError("nothing to render: the timeline has no frames")
    cursor = ranges[0][1]
    if cursor != 0:
        raise ToolError(f"timeline does not start at frame 0 (starts at {cursor})")
    for _segment, start, end in ranges:
        if start != cursor:
            raise ToolError(f"gap or overlap in the timeline at frame {cursor} (next is {start})")
        cursor = end
    return ranges


def _source(project: dict[str, Any], segment: dict[str, Any]) -> dict[str, Any]:
    src_id = segment.get("src") or ""
    for source in project["sources"]:
        if source.get("id") == src_id:
            return source
    raise ToolError(f"segment {segment.get('id')} has no source")


def _src_start(segment: dict[str, Any], frame_in: int) -> int:
    offset = int(round(float(segment.get("match_offset_frames") or 0)))
    return frame_in + offset


def _zoom_expr(segment: dict[str, Any], count: int, fps: float) -> str | None:
    zoom = segment.get("zoom") or {}
    z0 = float(zoom.get("start") or 1.0)
    z1 = float(zoom.get("end") or 1.0)
    if abs(z0 - 1.0) < 1e-3 and abs(z1 - 1.0) < 1e-3:
        return None
    dur = max(count / fps, 1e-3)
    progress = f"(t/{dur:.6f})"
    if zoom.get("ease") == "ease_in_out":
        progress = f"({progress}*{progress}*(3-2*{progress}))"
    return f"({z0:.5f}+({z1 - z0:.5f})*{progress})"


def _pad_color() -> str:
    return "0x{:02x}{:02x}{:02x}".format(*NAVY)


def _timeline_head(source: dict[str, Any], project: dict[str, Any], start: int, count: int) -> str:
    """fps filter (when the file is not project fps) then an exact frame trim."""
    native = source.get("fps")
    target = float(project["fps"])
    parts: list[str] = []
    if native and abs(float(native) - target) >= 0.02:
        parts.append(f"fps={target:g}")
    parts.append(f"trim=start_frame={start}:end_frame={start + count}")
    parts.append("setpts=PTS-STARTPTS")
    return ",".join(parts)


def _reject_zoom(segment: dict[str, Any]) -> None:
    crop = segment.get("crop")
    out = segment.get("out_size")
    if not crop or not out:
        return
    limit = max_zoom([float(v) for v in crop], [int(out[0]), int(out[1])])
    zoom = segment.get("zoom") or {}
    start = float(zoom.get("start") or 1.0)
    end = float(zoom.get("end") or 1.0)
    if start > limit + 1e-3 or end > limit + 1e-3:
        raise ToolError(
            f"segment {segment.get('id')} zoom {max(start, end):.3f} "
            f"would upscale (limit {limit:.3f})",
            zoom=[start, end],
            limit=limit,
        )


def _land_filter(
    segment: dict[str, Any],
    start: int,
    count: int,
    project: dict[str, Any],
    source: dict[str, Any],
) -> str:
    crop = segment.get("crop")
    out = segment.get("out_size")
    if not crop or not out:
        raise ToolError(f"segment {segment.get('id')} has no crop")
    assert_downscale(crop, [int(out[0]), int(out[1])])
    _reject_zoom(segment)
    width, height = project["size"]
    video_h = int(project["video_h"])
    x_pos, y_pos, crop_w, crop_h = [int(round(v)) for v in crop]
    out_w, out_h = int(out[0]), int(out[1])
    pad_x = max(0, (width - out_w) // 2)
    pad_y = max(0, (video_h - out_h) // 2)
    chain = [
        _timeline_head(source, project, start, count),
        f"crop={crop_w}:{crop_h}:{x_pos}:{y_pos}",
    ]
    zoom = _zoom_expr(segment, count, float(project["fps"]))
    if zoom:
        chain.append(
            f"crop=w='iw/{zoom}':h='ih/{zoom}':x='(in_w-out_w)/2':y='(in_h-out_h)/2'"
        )
    chain.append(f"scale={out_w}:{out_h}:flags=lanczos")
    chain.append(f"pad={width}:{height}:{pad_x}:{pad_y}:color={_pad_color()}")
    chain.append("setsar=1")
    return ",".join(chain)


def _rounded_mask(path: Path, width: int, height: int, radius: int = 14) -> None:
    if path.is_file():
        return
    mask = Image.new("L", (width, height), 0)
    ImageDraw.Draw(mask).rounded_rectangle(
        (0, 0, width - 1, height - 1), radius=radius, fill=255
    )
    path.parent.mkdir(parents=True, exist_ok=True)
    mask.save(path)


def render_segment_video(
    project: dict[str, Any],
    segment: dict[str, Any],
    frame_in: int,
    frame_out: int,
    work: Path,
    *,
    draft: bool,
) -> Path:
    """Silent picture for one segment, with overlays burned in."""
    count = frame_out - frame_in
    width, height = project["size"]
    dest = work / f"seg_{segment['id']}_{frame_in}_{frame_out}.mp4"
    layout = segment.get("layout") or "land"
    if segment.get("crop_schedule") and layout in {"full", "land"}:
        return _render_scheduled(project, segment, frame_in, frame_out, work, dest, draft)
    if layout == "still" or segment.get("fill") == "starfield":
        _render_still(project, segment, frame_in, count, dest, draft=draft)
        return dest
    source = _source(project, segment)
    media = source.get("local_path")
    if not media:
        raise ToolError(f"source {source.get('id')} has no local file")
    src_frame = _src_start(segment, frame_in)
    if src_frame < 0:
        raise ToolError(
            f"segment {segment['id']} offset lands before the source "
            f"(frame {src_frame})"
        )
    if layout == "split":
        _render_split(
            project,
            segment,
            source,
            media,
            src_frame,
            frame_in,
            count,
            dest,
            work,
            draft=draft,
        )
    elif layout == "portrait":
        _render_filtered(
            project,
            segment,
            media,
            _portrait_filter(segment, src_frame, count, project, source, work),
            frame_in,
            count,
            dest,
            draft=draft,
            extra_inputs=[],
        )
    else:
        _render_filtered(
            project,
            segment,
            media,
            _land_filter(segment, src_frame, count, project, source),
            frame_in,
            count,
            dest,
            draft=draft,
            extra_inputs=[],
        )
    got = count_frames(dest)
    if got != count:
        raise ToolError(
            f"segment {segment['id']} wrote {got} frames, expected {count}"
        )
    return dest


def _render_scheduled(project, segment, frame_in, frame_out, work, dest, draft) -> Path:
    """Render a segment whose crop changes over time, one hard-cut piece per crop.

    Each piece is its own downscale-only crop (``geometry.schedule_pieces``); the
    pieces are stream-concatenated, then the total frame count is checked.
    """
    fps = float(project["fps"])
    box = (int(project["size"][0]), int(project["video_h"]))
    parts: list[Path] = []
    for start, end, crop, out in schedule_pieces(segment, frame_in, frame_out, fps, box):
        piece = dict(segment)
        piece.pop("crop_schedule", None)
        piece["crop"] = crop
        piece["out_size"] = out
        piece["id"] = f"{segment['id']}_{start}"
        parts.append(render_segment_video(project, piece, start, end, work, draft=draft))
    if len(parts) == 1:
        parts[0].replace(dest)
    else:
        concat_parts(parts, dest, int(round(fps)))
    got = count_frames(dest)
    if got != frame_out - frame_in:
        raise ToolError(
            f"segment {segment['id']} wrote {got} frames, expected {frame_out - frame_in}"
        )
    return dest


def _encode_flags(draft: bool, fps: float) -> list[str]:
    preset = "veryfast" if draft else "medium"
    crf = "26" if draft else "17"
    return [
        "-c:v",
        "libx264",
        "-preset",
        preset,
        "-crf",
        crf,
        "-pix_fmt",
        "yuv420p",
        "-r",
        str(fps),
        "-fps_mode",
        "cfr",
        "-video_track_timescale",
        str(int(round(fps))),
    ]


def _open_writer(path: Path, width: int, height: int, fps: float, draft: bool):
    log_handle = _log_file(path.with_suffix(".writer.log"))
    cmd = [
        "nice",
        "-n",
        "10",
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-threads",
        FFMPEG_THREADS,
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "-r",
        str(fps),
        "-i",
        "pipe:0",
        *_encode_flags(draft, fps),
        "-an",
        str(path),
    ]
    return subprocess.Popen(cmd, stdin=subprocess.PIPE, stderr=log_handle)


def _open_reader(cmd: list[str], log_path: Path):
    log_handle = _log_file(log_path)
    return subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=log_handle)


def _read_frame(stream, width: int, height: int) -> Image.Image | None:
    needed = width * height * 3
    buf = bytearray()
    while len(buf) < needed:
        chunk = stream.read(needed - len(buf))
        if not chunk:
            if not buf:
                return None
            raise ToolError(f"short frame read ({len(buf)}/{needed})")
        buf += chunk
    return Image.frombytes("RGB", (width, height), bytes(buf))


def _finish(writer, reader) -> None:
    if writer.stdin:
        writer.stdin.close()
    code = writer.wait()
    if reader is not None:
        reader.kill()
        reader.wait()
    if code != 0:
        raise ToolError(f"encoder exited {code}")


def _apply_tail_fade(frame: Image.Image, t: float, project: dict[str, Any]) -> Image.Image:
    """Apply the short star dissolve, then the end fade to black.

    ``fade_stars`` is only the part-1 handoff (about half a second). It must
    not stay latched, or every later frame is replaced by the starfield.
    ``fade_black`` holds through the last frame.
    """
    data = project.get("template_data") or {}
    stars = data.get("fade_stars") or {}
    s0 = stars.get("at")
    sdur = float(stars.get("dur") or 0.0)
    if s0 is not None and sdur > 0 and float(s0) <= t < float(s0) + sdur:
        mix = ease_in_out((t - float(s0)) / sdur)
        field = starfield_cached(*project["size"])
        return Image.blend(frame, field, max(0.0, min(1.0, mix)))
    fade = data.get("fade_black") or {}
    start = fade.get("at")
    dur = float(fade.get("dur") or 0.0)
    if start is None or dur <= 0 or t < float(start):
        return frame
    mix = ease_in_out((t - float(start)) / dur)
    black = Image.new("RGB", frame.size, (0, 0, 0))
    return Image.blend(frame, black, max(0.0, min(1.0, mix)))


def _burn(
    project: dict[str, Any],
    reader,
    writer,
    frame_in: int,
    count: int,
    *,
    still: Image.Image | None = None,
) -> None:
    width, height = project["size"]
    fps = float(project["fps"])
    for index in range(count):
        if still is not None:
            base = still.copy()
        else:
            base = _read_frame(reader.stdout, width, height)
            if base is None:
                raise ToolError(f"picture ended early at frame {frame_in + index}")
        t = (frame_in + index) / fps
        overlay = build_overlay(t, project)
        frame = composite(base, overlay)
        frame = _apply_tail_fade(frame, t, project)
        writer.stdin.write(frame.tobytes())
        if index % 300 == 0:
            log(f"  frame {frame_in + index} t={t:.2f}")


def _render_still(project, segment, frame_in, count, dest, *, draft: bool) -> None:
    width, height = project["size"]
    field = starfield_cached(width, height)
    writer = _open_writer(dest, width, height, float(project["fps"]), draft)
    try:
        _burn(project, None, writer, frame_in, count, still=field)
        _finish(writer, None)
    except Exception:
        writer.kill()
        raise
    got = count_frames(dest)
    if got != count:
        raise ToolError(f"still segment wrote {got} frames, expected {count}")


def _reader_cmd(media: str, vf: str, count: int, width: int, height: int) -> list[str]:
    return [
        "nice",
        "-n",
        "10",
        "ffmpeg",
        "-v",
        "error",
        "-threads",
        FFMPEG_THREADS,
        "-i",
        media,
        "-vf",
        vf,
        "-frames:v",
        str(count),
        "-fps_mode",
        "passthrough",
        "-f",
        "rawvideo",
        "-pix_fmt",
        "rgb24",
        "-s",
        f"{width}x{height}",
        "pipe:1",
    ]


def _render_filtered(
    project, segment, media, vf, frame_in, count, dest, *, draft, extra_inputs
) -> None:
    del extra_inputs
    width, height = project["size"]
    complex_filter = vf.lstrip().startswith("[") or "split" in vf
    if complex_filter:
        cmd = [
            "nice", "-n", "10", "ffmpeg", "-v", "error", "-threads", FFMPEG_THREADS,
            "-i", media,
            "-filter_complex", vf,
            "-frames:v", str(count),
            "-fps_mode", "passthrough",
            "-f", "rawvideo", "-pix_fmt", "rgb24",
            "pipe:1",
        ]
    else:
        cmd = _reader_cmd(media, vf, count, width, height)
    reader = _open_reader(cmd, dest.with_suffix(".reader.log"))
    writer = _open_writer(dest, width, height, float(project["fps"]), draft)
    try:
        _burn(project, reader, writer, frame_in, count)
        _finish(writer, reader)
    except Exception:
        writer.kill()
        reader.kill()
        raise


def _portrait_field(project: dict[str, Any], work: Path) -> Path:
    """Top of the starfield (the picture area), saved once per project size."""
    width, height = project["size"]
    video_h = int(project["video_h"])
    path = work / f"starfield_{width}x{video_h}.png"
    if not path.is_file():
        starfield_cached(width, height).crop((0, 0, width, video_h)).save(path)
    return path


def _portrait_filter(segment, start, count, project, source, work: Path) -> str:
    """Portrait shot centred over a dark blurred cover blended with the starfield.

    Same look as the seed's ``compose_portrait``: the cover is the crop, blurred and
    darkened to 40 %, then blended 45 % with the starfield. The cover is a downscale
    of the crop followed by a cheap scale-up of the already-small blur, so the
    foreground itself is never upscaled.
    """
    crop = segment.get("crop")
    out = segment.get("out_size")
    if not crop or not out:
        raise ToolError(f"segment {segment.get('id')} has no portrait crop")
    assert_downscale(crop, [int(out[0]), int(out[1])])
    width, height = project["size"]
    video_h = int(project["video_h"])
    x_pos, y_pos, crop_w, crop_h = [int(round(v)) for v in crop]
    out_w, out_h = int(out[0]), int(out[1])
    fg_x = max(0, (width - out_w) // 2)
    fg_y = max(0, (video_h - out_h) // 2)
    head = _timeline_head(source, project, start, count)
    field = _portrait_field(project, work)
    rate = f"{float(project['fps']):g}"
    return (
        f"[0:v]{head},"
        f"crop={crop_w}:{crop_h}:{x_pos}:{y_pos},split[fg][bg];"
        f"[bg]scale={max(2, width // 4)}:{max(2, video_h // 4)},"
        f"gblur=sigma=10,scale={width}:{video_h}:flags=bilinear,"
        "colorchannelmixer=rr=0.4:gg=0.4:bb=0.4,format=rgb24[b];"
        f"movie={field},loop=loop=-1:size=1,fps={rate},format=rgb24[sf];"
        "[b][sf]blend=all_expr='A*0.55+B*0.45':shortest=1[cover];"
        f"[fg]scale={out_w}:{out_h}:flags=lanczos[f];"
        f"[cover][f]overlay={fg_x}:{fg_y},"
        f"pad={width}:{height}:0:0:color={_pad_color()},setsar=1"
    )


def _render_split(
    project, segment, source, media, src_frame, frame_in, count, dest, work, *, draft: bool
) -> None:
    panels = segment.get("panels") or []
    if len(panels) != 2:
        raise ToolError(f"segment {segment.get('id')} split layout needs two panels")
    for panel in panels:
        assert_downscale(panel["crop"], panel["out_size"])
    width, height = project["size"]
    video_h = int(project["video_h"])
    field = starfield_cached(width, height).crop((0, 0, width, video_h))
    canvas_base = Image.new("RGB", (width, height), NAVY)
    canvas_base.paste(field, (0, 0))
    base_path = work / "split_base.png"
    if not base_path.is_file():
        canvas_base.save(base_path)
    masks = []
    for index, panel in enumerate(panels):
        out_w, out_h = panel["out_size"]
        mask_path = work / f"round_{out_w}x{out_h}.png"
        _rounded_mask(mask_path, int(out_w), int(out_h))
        masks.append(mask_path)
    left, right = panels
    lx, ly, lw, lh = [int(round(v)) for v in left["crop"]]
    rx, ry, rw, rh = [int(round(v)) for v in right["crop"]]
    low, loh = left["out_size"]
    row, roh = right["out_size"]
    head = _timeline_head(source, project, src_frame, count)
    # The canvas is the overlay's main input, so its rate is the output rate.
    # A looped PNG defaults to 25 fps and then holds the last video frame.
    rate = f"{float(project['fps']):g}"
    vf = (
        f"[0:v]{head},split[a][b];"
        f"[a]crop={lw}:{lh}:{lx}:{ly},scale={low}:{loh}:flags=lanczos,format=rgba[lrgb];"
        f"[b]crop={rw}:{rh}:{rx}:{ry},scale={row}:{roh}:flags=lanczos,format=rgba[rrgb];"
        f"[2:v]scale={low}:{loh},format=gray[lm];"
        f"[3:v]scale={row}:{roh},format=gray[rm];"
        f"[lrgb][lm]alphamerge[left];"
        f"[rrgb][rm]alphamerge[right];"
        f"[1:v][left]overlay={int(left['at'][0])}:{int(left['at'][1])}:eof_action=pass[mid];"
        f"[mid][right]overlay={int(right['at'][0])}:{int(right['at'][1])}:eof_action=pass,"
        f"fps={rate},setsar=1"
    )
    cmd = [
        "nice", "-n", "10", "ffmpeg", "-v", "error", "-threads", FFMPEG_THREADS,
        "-i", media,
        "-loop", "1", "-framerate", rate, "-i", str(base_path),
        "-loop", "1", "-framerate", rate, "-i", str(masks[0]),
        "-loop", "1", "-framerate", rate, "-i", str(masks[1]),
        "-filter_complex", vf,
        "-frames:v", str(count),
        "-fps_mode", "passthrough",
        "-f", "rawvideo", "-pix_fmt", "rgb24",
        "pipe:1",
    ]
    reader = _open_reader(cmd, dest.with_suffix(".reader.log"))
    writer = _open_writer(dest, width, height, float(project["fps"]), draft)
    try:
        _burn(project, reader, writer, frame_in, count)
        _finish(writer, reader)
    except Exception:
        writer.kill()
        reader.kill()
        raise


def concat_parts(parts: list[Path], dest: Path, timescale: int = 30) -> None:
    """Concatenate same-codec parts with the concat demuxer (stream copy)."""
    listing = dest.with_suffix(".txt")
    listing.write_text("".join(f"file '{path}'\n" for path in parts), encoding="utf-8")
    ffmpeg(
        [
            "-f",
            "concat",
            "-safe",
            "0",
            "-i",
            str(listing),
            "-c",
            "copy",
            # Same timescale as the segment writer: a part concatenated here can
            # itself be a part of the program concat, and mixed timescales under
            # stream copy break the timestamps (a 7 s part read as hours).
            "-video_track_timescale",
            str(timescale),
            str(dest),
        ]
    )


def render_picture(
    project: dict[str, Any],
    work: Path,
    *,
    draft: bool = False,
    max_seconds: float | None = None,
) -> Path:
    """Render every segment and concatenate. Returns a silent mp4."""
    ranges = iter_ranges(project, max_seconds)
    work.mkdir(parents=True, exist_ok=True)
    parts: list[Path] = []
    try:
        for segment, start, end in ranges:
            log(f"render {segment['id']} frames {start}-{end} ({segment.get('layout')})")
            parts.append(
                render_segment_video(
                    project, segment, start, end, work, draft=draft
                )
            )
        dest = work / ("picture_draft.mp4" if draft else "picture.mp4")
        if len(parts) == 1:
            if dest.exists():
                dest.unlink()
            parts[0].replace(dest)
        else:
            concat_parts(parts, dest, int(round(float(project["fps"]))))
        expected = ranges[-1][2] - ranges[0][1]
        got = count_frames(dest)
        if got != expected:
            raise ToolError(f"picture has {got} frames, timeline expects {expected}")
        # Frame count alone missed broken timestamps once (right count, hours long).
        seconds = float(probe_media(dest).get("duration") or 0.0)
        if abs(seconds - expected / float(project["fps"])) > 0.5:
            raise ToolError(f"picture lasts {seconds:.1f} s for {expected} frames")
        return dest
    finally:
        close_logs()


def timeline_duration(project: dict[str, Any], max_seconds: float | None) -> float:
    ranges = iter_ranges(project, max_seconds)
    fps = float(project["fps"])
    return (ranges[-1][2] - ranges[0][1]) / fps


def ensure_fitted(segment: dict[str, Any], project: dict[str, Any]) -> None:
    """Fill out_size from the crop when a caller left it empty. Never upscales."""
    width = int(project["size"][0])
    video_h = int(project["video_h"])
    crop = segment.get("crop")
    if crop and not segment.get("out_size"):
        segment["out_size"] = list(fit_down(crop[2], crop[3], width, video_h))
