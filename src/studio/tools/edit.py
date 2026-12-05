"""Timeline edits: reframe, trim, zoom, captions, audio, concat."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from studio.context import open_context
from studio.errors import ToolError
from studio.geometry import assert_downscale, fit_down, max_zoom
from studio.paths import MUSIC_LIBRARY
from studio.project import segment_by_id
from studio.registry import register, schema
from studio.render.engine import concat_parts
from studio.text import font, render_line
from studio.tools.plan import _captions_from, _ensure_music_source, _sync_timing

_PROPS = {
    "segment": {"type": "string"},
    "crop": {"type": "array"},
    "out_size": {"type": "array"},
    "in": {"type": "number"},
    "out": {"type": "number"},
    "order": {"type": "array"},
    "pack": {"type": "boolean"},
    "start": {"type": "number"},
    "end": {"type": "number"},
    "ease": {"type": "string"},
    "text": {"type": "string"},
    "he": {"type": "string"},
    "at": {"type": "number"},
    "to": {"type": "number"},
    "kind": {"type": "string"},
    "file": {"type": "string"},
    "path": {"type": "string"},
    "files": {"type": "array"},
    "dest": {"type": "string"},
    "list": {"type": "boolean"},
    "preview": {"type": "boolean"},
}


def _segment(project: dict, args: dict) -> dict:
    segment_id = str(args.get("segment") or args.get("id") or "")
    if not segment_id:
        raise ToolError("segment id is required")
    return segment_by_id(project, segment_id)


@register(
    "reframe",
    "Set a segment crop and output size. Refuses any upscale.",
    schema(_PROPS),
)
def reframe(args: dict[str, Any]) -> dict[str, Any]:
    """Crop and fit. Output pixels may not exceed the crop on either axis."""
    ctx = open_context(args)
    segment = _segment(ctx.project, args)
    crop = args.get("crop")
    if crop is None:
        raise ToolError("reframe needs a crop [x, y, w, h]")
    if len(crop) != 4:
        raise ToolError("crop must be [x, y, w, h]")
    segment["crop"] = [float(value) for value in crop]
    width = int(ctx.project["size"][0])
    video_h = int(ctx.project["video_h"])
    if args.get("out_size"):
        out = [int(args["out_size"][0]), int(args["out_size"][1])]
        assert_downscale(segment["crop"], out)
        segment["out_size"] = out
    else:
        segment["out_size"] = list(fit_down(crop[2], crop[3], width, video_h))
    ctx.save()
    return {
        "segment": segment["id"],
        "crop": segment["crop"],
        "out_size": segment["out_size"],
    }


@register(
    "caption_track",
    "Rebuild Hebrew captions from the segments, or replace them. RAQM only.",
    schema({"preview": {"type": "boolean"}, "captions": {"type": "array"}}),
)
def caption_track(args: dict[str, Any]) -> dict[str, Any]:
    """Sync the caption list and optionally write a PNG per line."""
    ctx = open_context(args)
    if args.get("captions"):
        ctx.project["captions"] = list(args["captions"])
    else:
        ctx.project["captions"] = _captions_from(ctx.project["segments"])
    previews: list[str] = []
    if args.get("preview"):
        folder = ctx.work_dir / "captions"
        folder.mkdir(parents=True, exist_ok=True)
        face = font(32, 500)
        for index, caption in enumerate(ctx.project["captions"]):
            image = render_line(str(caption.get("he") or ""), face, width=1200, height=80)
            path = folder / f"{index:02d}.png"
            image.save(path)
            previews.append(str(path))
    ctx.save()
    return {"captions": ctx.project["captions"], "previews": previews}


@register(
    "trim",
    "Set in and out points on a segment (timeline seconds).",
    schema(_PROPS),
)
def trim(args: dict[str, Any]) -> dict[str, Any]:
    """Update ref_in/ref_out and the frame bounds together."""
    ctx = open_context(args)
    segment = _segment(ctx.project, args)
    if "in" in args:
        segment["ref_in"] = float(args["in"])
    if "ref_in" in args:
        segment["ref_in"] = float(args["ref_in"])
    if "out" in args:
        segment["ref_out"] = float(args["out"])
    if "ref_out" in args:
        segment["ref_out"] = float(args["ref_out"])
    if segment["ref_out"] <= segment["ref_in"]:
        raise ToolError("out must be after in")
    fps = float(ctx.project["fps"])
    segment["frame_in"] = int(round(float(segment["ref_in"]) * fps))
    segment["frame_out"] = int(round(float(segment["ref_out"]) * fps))
    _sync_timing(segment, fps)
    ctx.save()
    return {
        "segment": segment["id"],
        "ref_in": segment["ref_in"],
        "ref_out": segment["ref_out"],
        "in": segment.get("in"),
        "out": segment.get("out"),
    }


@register(
    "arrange",
    "Order segments on the timeline. pack=true lays them back to back from 0.",
    schema(_PROPS),
)
def arrange(args: dict[str, Any]) -> dict[str, Any]:
    """Reorder, and optionally repack so the timeline has no gaps."""
    ctx = open_context(args)
    segments = list(ctx.project["segments"])
    order = args.get("order") or args.get("ids")
    if order:
        by_id = {segment["id"]: segment for segment in segments}
        missing = [segment_id for segment_id in order if segment_id not in by_id]
        if missing:
            raise ToolError(f"unknown segments: {missing}")
        segments = [by_id[segment_id] for segment_id in order]
    if args.get("pack"):
        fps = float(ctx.project["fps"])
        cursor = 0
        for segment in segments:
            start, end = 0, 0
            if segment.get("frame_in") is not None:
                start = int(segment["frame_in"])
                end = int(segment["frame_out"])
            else:
                start = int(round(float(segment["ref_in"]) * fps))
                end = int(round(float(segment["ref_out"]) * fps))
            length = max(1, end - start)
            segment["frame_in"] = cursor
            segment["frame_out"] = cursor + length
            _sync_timing(segment, fps)
            cursor += length
    ctx.project["segments"] = segments
    ctx.project["captions"] = _captions_from(segments)
    ctx.save()
    return {"order": [segment["id"] for segment in segments]}


@register(
    "concat",
    "Concatenate rendered parts with the ffmpeg concat demuxer (stream copy).",
    schema({"files": {"type": "array"}, "dest": {"type": "string"}}),
)
def concat(args: dict[str, Any]) -> dict[str, Any]:
    """Stream-copy a list of same-codec files into one."""
    files = [Path(str(item)) for item in (args.get("files") or [])]
    if len(files) < 2:
        raise ToolError("concat needs at least two files")
    for path in files:
        if not path.is_file():
            raise ToolError(f"missing file: {path}")
    dest = Path(str(args.get("dest") or ""))
    if not dest:
        raise ToolError("concat needs dest")
    dest.parent.mkdir(parents=True, exist_ok=True)
    concat_parts(files, dest)
    return {"path": str(dest), "parts": [str(path) for path in files]}


@register(
    "zoom",
    "Smooth zoom on a segment (start/end scale). Still downscale-only.",
    schema(_PROPS),
)
def zoom(args: dict[str, Any]) -> dict[str, Any]:
    """Set an eased zoom. Raises if the zoom would enlarge past the crop."""
    ctx = open_context(args)
    segment = _segment(ctx.project, args)
    crop = segment.get("crop")
    out = segment.get("out_size")
    if not crop or not out:
        raise ToolError(f"segment {segment['id']} has no crop to zoom")
    start = float(args.get("start") if args.get("start") is not None else 1.0)
    end = float(args.get("end") if args.get("end") is not None else start)
    limit = max_zoom([float(v) for v in crop], [int(out[0]), int(out[1])])
    if start > limit + 1e-3 or end > limit + 1e-3:
        raise ToolError(
            f"zoom {max(start, end):.3f} would upscale (limit {limit:.3f})",
            limit=limit,
        )
    segment["zoom"] = {
        "start": start,
        "end": end,
        "ease": str(args.get("ease") or "ease_in_out"),
    }
    ctx.save()
    return {"segment": segment["id"], "zoom": segment["zoom"], "limit": limit}


@register(
    "add_text",
    "Overlay a title or lower-third. Hebrew uses the same RAQM path.",
    schema(_PROPS),
)
def add_text(args: dict[str, Any]) -> dict[str, Any]:
    """Append one caption. The string is logical Hebrew, not pre-reversed."""
    ctx = open_context(args)
    text = str(args.get("he") or args.get("text") or "")
    if not text:
        raise ToolError("add_text needs text")
    if "at" not in args or "to" not in args:
        raise ToolError("add_text needs at and to")
    kind = str(args.get("kind") or "title")
    caption = {"at": float(args["at"]), "to": float(args["to"]), "he": text, "kind": kind}
    if args.get("segment"):
        caption["segment"] = str(args["segment"])
    ctx.project["captions"].append(caption)
    ctx.save()
    return {"caption": caption, "count": len(ctx.project["captions"])}


def _library_tracks() -> list[str]:
    tracks = sorted(MUSIC_LIBRARY.glob("*.mp3")) + sorted(MUSIC_LIBRARY.glob("*.wav"))
    return [str(path) for path in tracks]


def _resolve_track(raw: str) -> Path:
    path = Path(raw)
    if path.is_file():
        return path
    library = MUSIC_LIBRARY / raw
    if library.is_file():
        return library
    raise ToolError(f"track not found: {raw}")


@register(
    "add_audio",
    "Add or replace the music bed. list=true lists the library and suggests one.",
    schema(_PROPS),
)
def add_audio(args: dict[str, Any]) -> dict[str, Any]:
    """Point the project at a music file. Suggests a library track when asked."""
    tracks = _library_tracks()
    if args.get("list") or args.get("action") == "list":
        return {"tracks": tracks, "suggested": tracks[0] if tracks else ""}
    ctx = open_context(args)
    raw = str(args.get("file") or args.get("path") or "")
    if not raw:
        if not tracks:
            raise ToolError("music library is empty")
        chosen = Path(tracks[0])
    else:
        chosen = _resolve_track(raw)
    ctx.project["music"]["file"] = str(chosen)
    _ensure_music_source(ctx.project)
    ctx.save()
    return {
        "file": str(chosen),
        "suggested": tracks[0] if tracks else "",
        "tracks": tracks,
    }


register(
    "music",
    "Alias of add_audio. Lists or sets the music bed from the library.",
    schema(_PROPS),
)(add_audio)
