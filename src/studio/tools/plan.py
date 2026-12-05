"""plan_card, including apply_edits and approve."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from studio.context import open_context
from studio.errors import ToolError
from studio.geometry import (
    assert_downscale,
    cover_fit,
    crop_for_source,
    fit_down,
    split_panels,
)
from studio.matching import TRUST_SCORE
from studio.paths import MUSIC_LIBRARY
from studio.project import blank_segment, log_event, segment_by_id, utc_now
from studio.registry import register, schema
from studio.render.audio import detect_drop
from studio.render.engine import frame_bounds
from studio.render.levels import (
    audio_note,
    clip_sound,
    drop_on_timeline,
    key_moment,
    setting,
    song_drop,
)

_TIME = re.compile(r"(?:(\d+):)?(\d+(?:\.\d+)?)")


def _parse_time(text: str) -> float:
    raw = text.strip()
    if ":" in raw:
        minutes, seconds = raw.split(":", 1)
        return int(minutes) * 60 + float(seconds)
    return float(raw)


def _fmt(seconds: float) -> str:
    seconds = max(0.0, float(seconds))
    minutes = int(seconds // 60)
    remain = seconds - minutes * 60
    return f"{minutes}:{remain:04.1f}"


def _reference(project: dict) -> dict | None:
    for source in project["sources"]:
        if source.get("role") == "reference":
            return source
    return None


def _suggest_track(template: dict) -> str:
    asked = str((template.get("music") or {}).get("file") or "")
    if asked:
        direct = Path(asked)
        if direct.is_file():
            return str(direct)
        in_library = MUSIC_LIBRARY / asked
        if in_library.is_file():
            return str(in_library)
    tracks = sorted(MUSIC_LIBRARY.glob("*.mp3")) + sorted(MUSIC_LIBRARY.glob("*.wav"))
    return str(tracks[0]) if tracks else ""


def _shot_for(segment: dict, shots: list[dict], fps: float) -> dict | None:
    start, end = frame_bounds(segment, fps)
    best = None
    best_overlap = 0
    span = max(1, end - start)
    for shot in shots:
        if not shot.get("source_id"):
            continue
        overlap = max(
            0,
            min(end, int(shot["ref_frame_end"])) - max(start, int(shot["ref_frame"])),
        )
        score = float(shot.get("score") or (shot.get("match_score") or {}).get("median") or 0)
        if overlap > best_overlap and score >= TRUST_SCORE:
            best = shot
            best_overlap = overlap
    if best is not None and best_overlap >= 0.35 * span:
        return best
    return None


def _fit_segment(project: dict, segment: dict) -> None:
    if segment.get("layout") == "still" or segment.get("fill") == "starfield":
        segment["crop"] = None
        segment["out_size"] = None
        return
    source = next(
        (item for item in project["sources"] if item["id"] == segment.get("src")),
        None,
    )
    if not source or not source.get("width"):
        return
    width = int(project["size"][0])
    video_h = int(project["video_h"])
    reference = source.get("role") == "reference"
    layout = segment.get("layout") or "land"
    if layout == "split":
        segment["panels"] = split_panels(
            int(source["width"]),
            int(source["height"]),
            width,
            video_h,
            reference=reference,
        )
        segment["crop"] = None
        segment["out_size"] = segment["panels"][0]["out_size"]
        return
    crop = crop_for_source(
        layout, int(source["width"]), int(source["height"]), reference=reference
    )
    if crop is None:
        return
    segment["crop"] = crop
    segment["out_size"] = list(fit_down(crop[2], crop[3], width, video_h))


def _sync_timing(segment: dict, fps: float) -> None:
    if segment.get("frame_in") is None:
        segment["frame_in"] = int(round(float(segment["ref_in"]) * fps))
        segment["frame_out"] = int(round(float(segment["ref_out"]) * fps))
    else:
        segment["ref_in"] = int(segment["frame_in"]) / fps
        segment["ref_out"] = int(segment["frame_out"]) / fps
    offset = segment.get("match_offset_frames")
    if offset is None:
        segment["in"] = None
        segment["out"] = None
        return
    segment["in"] = (int(segment["frame_in"]) + float(offset)) / fps
    segment["out"] = (int(segment["frame_out"]) + float(offset)) / fps


def _captions_from(segments: list[dict]) -> list[dict]:
    captions = []
    for segment in segments:
        start = float(segment["ref_in"])
        end = float(segment["ref_out"])
        if segment.get("title"):
            captions.append(
                {
                    "at": start,
                    "to": end,
                    "he": segment["title"],
                    "kind": "title",
                    "segment": segment["id"],
                }
            )
        for line in segment.get("lines") or []:
            if line:
                captions.append(
                    {
                        "at": start,
                        "to": end,
                        "he": line,
                        "kind": "line",
                        "segment": segment["id"],
                    }
                )
        if segment.get("credit"):
            captions.append(
                {
                    "at": start,
                    "to": end,
                    "he": segment["credit"],
                    "kind": "credit",
                    "segment": segment["id"],
                }
            )
    return captions


def _counters_from(segments: list[dict]) -> list[dict]:
    counters = []
    for segment in segments:
        stat = segment.get("stat")
        if not stat:
            continue
        counters.append(
            {
                "segment": segment["id"],
                "at": float(segment["ref_in"]),
                "to": float(segment["ref_out"]),
                **stat,
            }
        )
    return counters


def apply_template(project: dict, template: dict) -> None:
    """Copy template data onto the project and attach traced originals."""
    fps = float(template.get("fps") or project["fps"])
    project["fps"] = fps
    if template.get("aspect"):
        project["aspect"] = template["aspect"]
    if template.get("size"):
        project["size"] = list(template["size"])
    if template.get("video_h"):
        project["video_h"] = int(template["video_h"])
    project["template_data"] = {
        "intro": template.get("intro") or {},
        "closing": template.get("closing") or {},
        "fade_black": template.get("fade_black") or {},
        "fade_stars": template.get("fade_stars") or {},
        "progress_gaps": template.get("progress_gaps") or [],
        "through_line": template.get("through_line") or "6-stage progress bar",
        "endcard": template.get("endcard") or {},
        "name": template.get("name") or "highlight",
    }
    project["overlays"]["progress"] = {
        "stages": list(template.get("stages") or []),
        "rules": list(template.get("stage_rules") or []),
        "show_from": float(template.get("show_progress_from") or 3.4),
    }
    music = dict(template.get("music") or {})
    file_name = _suggest_track(template)
    project["music"].update(music)
    if file_name:
        project["music"]["file"] = file_name
    project["music"]["note"] = "Ducking only, no stem separation."
    project["music"].setdefault("versions", ["music_from_start", "drop_aligned"])
    reference = _reference(project)
    shots = (project.get("trace") or {}).get("shots") or []
    built: list[dict] = []
    for spec in template.get("segments") or []:
        segment = blank_segment(
            spec["id"],
            float(spec.get("ref_in") or 0),
            float(spec.get("ref_out") or 0),
        )
        for key in (
            "layout", "audio", "title", "credit", "stage", "stat", "lines",
            "no_original_reason",
        ):
            if key in spec:
                segment[key] = spec[key]
        segment["lines"] = list(spec.get("lines") or [])
        if spec.get("crop_schedule"):
            segment["crop_schedule_1080"] = list(spec["crop_schedule"])
        segment["no_original"] = bool(spec.get("no_original"))
        if spec.get("frame_in") is not None:
            segment["frame_in"] = int(spec["frame_in"])
            segment["frame_out"] = int(spec["frame_out"])
        if segment["layout"] == "still" or spec.get("fill") == "starfield":
            segment["fill"] = "starfield"
            segment["layout"] = "still"
            segment["no_original"] = True
            reason = spec.get("no_original_reason") or "intro graphic, no footage"
            segment["no_original_reason"] = reason
            segment["src"] = ""
        elif segment["no_original"] or not shots:
            if reference:
                segment["src"] = reference["id"]
            segment["no_original"] = True
            segment["match_offset_frames"] = 0
            if not segment["no_original_reason"]:
                segment["no_original_reason"] = "no matching original"
        else:
            shot = _shot_for(segment, shots, fps)
            if shot is None:
                if reference:
                    segment["src"] = reference["id"]
                segment["no_original"] = True
                segment["match_offset_frames"] = 0
                reason = spec.get("no_original_reason") or "no matching original"
                segment["no_original_reason"] = reason
            else:
                segment["src"] = shot["source_id"]
                segment["visual_offset_frames"] = shot.get("offset_frames")
                segment["av_pull_frames"] = None
                segment["match_offset_frames"] = shot.get("offset_frames")
                segment["match_score"] = shot.get("match_score") or {
                    "median": shot.get("score"),
                    "min": shot.get("min_score"),
                }
                segment["drift"] = bool(shot.get("drift"))
                segment["drift_frames"] = float(shot.get("drift_frames") or 0)
                segment["no_original"] = False
        _sync_timing(segment, fps)
        _fit_segment(project, segment)
        _scale_schedule(project, segment)
        built.append(segment)
    project["segments"] = built
    project["captions"] = _captions_from(built)
    project["overlays"]["counters"] = _counters_from(built)
    _ensure_music_source(project)


def _scale_schedule(project: dict, segment: dict) -> None:
    """Turn a template's 1080p-coordinate crop schedule into source pixels.

    Only for originals: a recap segment keeps its single crop. Every scheduled
    crop must stay a downscale once cover-fitted to the picture area.
    """
    schedule = segment.pop("crop_schedule_1080", None)
    if not schedule or segment.get("no_original"):
        return
    source = next((s for s in project["sources"] if s["id"] == segment.get("src")), None)
    if not source or not source.get("width"):
        return
    scale = float(source["width"]) / 1920.0
    box = (int(project["size"][0]), int(project["video_h"]))
    scaled = []
    for entry in schedule:
        crop = [int(round(float(v) * scale)) for v in entry["crop"]]
        fitted = cover_fit(crop, box[0], box[1])
        assert_downscale(fitted, [box[0], box[1]])
        scaled.append({"from": float(entry["from"]), "to": float(entry["to"]), "crop": crop})
    segment["crop_schedule"] = scaled


def _ensure_music_source(project: dict) -> None:
    path = project["music"].get("file") or ""
    if not path:
        return
    for source in project["sources"]:
        if source.get("role") == "music" and source.get("local_path") == path:
            return
    project["sources"] = [s for s in project["sources"] if s.get("role") != "music"]
    project["sources"].append(
        {
            "id": "music_bed",
            "kind": "file",
            "url": "",
            "post_id": "",
            "owner": "library",
            "handle": "",
            "text": "",
            "variant": None,
            "variants": [],
            "local_path": path,
            "kbps": None,
            "width": None,
            "height": None,
            "fps": None,
            "fps_kind": "",
            "fps_normalized_from": None,
            "duration": None,
            "role": "music",
            "low_bitrate": False,
            "bits_per_pixel": None,
            "overlays": [],
            "watermark": False,
            "credit": Path(path).name,
        }
    )


def _source_name(project: dict, source_id: str) -> str:
    for source in project["sources"]:
        if source.get("id") == source_id:
            return source.get("owner") or source.get("handle") or source_id
    return source_id or "—"


def _dedupe(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out = []
    for item in items:
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _ensure_drop(project: dict) -> float | None:
    """Detect the song's drop once, when a track is set, so the card can place it."""
    music = project["music"]
    drop = song_drop(music)
    if drop is not None:
        return drop
    path = music.get("file") or ""
    if not path or not Path(path).is_file():
        return None
    try:
        music["drop_s"] = detect_drop(path)
    except Exception:  # noqa: BLE001 — the card must still render without a drop
        return None
    return float(music["drop_s"])


def _crop_text(segment: dict) -> str:
    crop = segment.get("crop")
    if crop:
        return f"{int(crop[0])},{int(crop[1])} {int(crop[2])}x{int(crop[3])}"
    return "panels" if segment.get("panels") else "—"


def _segment_row(project: dict, segment: dict, fps: float) -> dict:
    start, end = frame_bounds(segment, fps)
    src_in = segment.get("in")
    src_out = segment.get("out")
    has_src = src_in is not None and src_out is not None
    source = next((s for s in project["sources"] if s["id"] == segment.get("src")), None)
    return {
        "id": segment["id"],
        "title": segment.get("title") or segment["id"],
        "ref": [_fmt(start / fps), _fmt(end / fps)],
        "source_name": _source_name(project, segment.get("src") or ""),
        "source_tc": f"{_fmt(src_in)}–{_fmt(src_out)}" if has_src else "—",
        "layout": segment.get("layout"),
        "crop": segment.get("crop"),
        "crop_text": _crop_text(segment),
        "panels": segment.get("panels"),
        "offset_frames": segment.get("match_offset_frames"),
        "no_original": bool(segment.get("no_original")),
        "no_original_reason": segment.get("no_original_reason") or "",
        "low_bitrate": bool(source and source.get("low_bitrate")),
        "clip_sound": clip_sound(project, segment),
        "audio_note": audio_note(project, segment),
        "lines": list(segment.get("lines") or []),
        "credit": segment.get("credit") or "",
    }


def _card_credits(project: dict) -> list[str]:
    credits = []
    for source in project["sources"]:
        if source.get("credit") and source.get("role") != "music":
            credits.append(source["credit"])
        if source.get("watermark") and source.get("credit"):
            credits.append(f"watermark kept: {source['credit']}")
    for segment in project["segments"]:
        credits.append(segment.get("credit") or "")
    return _dedupe(credits)


def build_card(project: dict) -> tuple[dict, str]:
    """Structured card (full detail) plus a ~12-line markdown summary for chat."""
    fps = float(project["fps"])
    rows = [_segment_row(project, segment, fps) for segment in project["segments"]]
    music = project["music"]
    drop = _ensure_drop(project)
    duration = max((frame_bounds(seg, fps)[1] for seg in project["segments"]), default=0) / fps
    key = key_moment(project)
    landings = {}
    for version in music.get("versions") or ["music_from_start", "drop_aligned"]:
        landing = drop_on_timeline(project, version)
        inside = landing is not None and 0.0 <= landing <= duration
        landings[version] = {"lands_at_s": landing, "inside_video": inside}
    no_original = [
        f"{row['id']}: {row['no_original_reason'] or 'kept as-is'}"
        for row in rows
        if row["no_original"]
    ]
    low = [row["id"] for row in rows if row["low_bitrate"]]
    silent = [row["id"] for row in rows if not row["clip_sound"]]
    credits = _card_credits(project)
    card = {
        "template": project["template"],
        "aspect": project["aspect"],
        "fps": fps,
        "duration_s": duration,
        "through_line": project["template_data"].get("through_line"),
        "segments": rows,
        "captions": [
            {"he": cap["he"], "kind": cap["kind"], "at": cap["at"]}
            for cap in project.get("captions") or []
        ],
        "track": music.get("file"),
        "duck_db": music.get("duck_db"),
        "duck_at": music.get("duck_at"),
        "under_clip_db": setting(music, "under_clip_db"),
        "clip_gain_db": setting(music, "clip_gain_db"),
        "key_moment_s": key,
        "key_moment_segment": music.get("key_moment_segment"),
        "versions": music.get("versions"),
        "drop_s": drop,
        "drop_song_s": drop,
        "drop_landing": landings,
        "drop_lift": {
            "db": setting(music, "drop_lift_db"),
            "pre_s": setting(music, "drop_lift_pre_s"),
            "hold_s": setting(music, "drop_lift_s"),
        },
        "no_clip_sound": {row["id"]: row["audio_note"] for row in rows if not row["clip_sound"]},
        "note": "Ducking only, no stem separation.",
        "credits": credits,
        "no_original": no_original,
        "low_bitrate": low,
        "status": project["plan"]["status"],
    }
    return card, _card_markdown(project, card, rows, silent)


def _card_markdown(project: dict, card: dict, rows: list[dict], silent: list[str]) -> str:
    name = project["template_data"].get("name", "highlight")
    originals = [row for row in rows if row["source_name"] and not row["no_original"]]
    crops = _dedupe([f"{row['layout']} {row['crop_text']}" for row in rows if row["crop_text"]])
    # Consecutive segments can share a title (the three return shots); name it once.
    titles = [row["title"] for row in rows if row["title"] != row["id"]]
    story = " › ".join(t for i, t in enumerate(titles) if i == 0 or t != titles[i - 1])
    scheduled = [seg["id"] for seg in project["segments"] if seg.get("crop_schedule")]
    if scheduled:
        crops.append(f"time-varying on {', '.join(scheduled)}")
    drop = card["drop_song_s"]
    landing = (card["drop_landing"].get("drop_aligned") or {}).get("lands_at_s")
    if drop is None or landing is None:
        drop_text = "Drop: detected at mix"
    else:
        key_seg = card.get("key_moment_segment") or "key moment"
        lift = card["drop_lift"]
        drop_text = (
            f"Drop (drop_aligned): song drop {_fmt(drop)}, lands at {_fmt(landing)} "
            f"({key_seg}); music un-ducked there {lift['pre_s'] + lift['hold_s']:g} s"
        )
    no_orig = ", ".join(item.split(":")[0] for item in card["no_original"]) or "none"
    lines = [
        f"**Highlight plan · {name}** · {card['aspect']} · {card['fps']:g} fps · "
        f"{_fmt(card['duration_s'])}",
        f"Through-line: {card['through_line'] or 'progress bar'} · Hebrew-only captions",
        f"Story: {story}" if story else "Story: (no titles)",
        f"Originals: {len(originals)} of {len(rows)} segments, downscale only",
        f"No original (kept, credited): {no_orig}",
        "Low bitrate: " + (", ".join(card["low_bitrate"]) or "none"),
        "Crops: " + " · ".join(crops),
        f"Clip sound +{card['clip_gain_db']:g} dB on {len(rows) - len(silent)} segments"
        + (f"; none on {', '.join(silent)}" if silent else ""),
        f"Track: {Path(card['track'] or '').name or '(none)'} (swappable) · "
        f"{card['under_clip_db']:g} dB under clips, {card['duck_db']} dB from "
        f"{_fmt(float(card['duck_at'] or 0))}",
        drop_text,
        "Versions: music_from_start, drop_aligned · fades · Ducking only, no stem separation.",
        "Credits: " + ("; ".join(card["credits"]) if card["credits"] else "(missing)"),
    ]
    return "\n".join(lines)


def _store_card(ctx) -> dict[str, Any]:
    card, markdown = build_card(ctx.project)
    ctx.project["plan"]["card"] = card
    ctx.project["plan"]["markdown"] = markdown
    ctx.save()
    return {
        "card": card,
        "markdown": markdown,
        "buttons": _buttons(ctx.project),
    }


def _buttons(project: dict) -> list[dict[str, str]]:
    """Approve the plan first. Export approval is the second touchpoint."""
    if project["plan"]["status"] == "approved":
        return [{"id": "approve_export"}, {"id": "edit"}]
    return [{"id": "approve"}, {"id": "edit"}]


@register(
    "plan_card",
    "Draft the highlight plan card, apply the owner's edits, or approve it. "
    "Actions: draft (default), apply_edits, approve, approve_export.",
    schema(
        {
            "action": {"type": "string"},
            "template": {"type": "string"},
            "edits": {},
            "text": {"type": "string"},
            "simulated": {"type": "boolean"},
        }
    ),
)
def plan_card(args: dict[str, Any]) -> dict[str, Any]:
    """Draft, edit, or approve. Returns the card, markdown, and buttons."""
    action = str(args.get("action") or "draft")
    if action == "apply_edits":
        return apply_edits(args)
    if action == "approve":
        return approve(args)
    if action == "approve_export":
        return approve_export(args)
    ctx = open_context(args)
    if args.get("template"):
        template = json.loads(Path(str(args["template"])).read_text(encoding="utf-8"))
        apply_template(ctx.project, template)
    elif not ctx.project["segments"]:
        raise ToolError("plan_card needs a template path or existing segments")
    ctx.project["plan"]["status"] = "draft"
    return _store_card(ctx)


def _apply_text(project: dict, text: str) -> None:
    raw = text.strip()
    swap = re.fullmatch(r"swap track to (.+)", raw, re.I)
    if swap:
        name = swap.group(1).strip()
        path = Path(name)
        if not path.is_file():
            path = MUSIC_LIBRARY / name
        if not path.is_file():
            raise ToolError(f"track not found: {name}")
        project["music"]["file"] = str(path)
        _ensure_music_source(project)
        return
    drop = re.fullmatch(r"drop segment (\S+)", raw, re.I)
    if drop:
        segment_id = drop.group(1)
        project["segments"] = [s for s in project["segments"] if s["id"] != segment_id]
        project["captions"] = [c for c in project["captions"] if c.get("segment") != segment_id]
        return
    duck = re.fullmatch(r"duck (-?\d+(?:\.\d+)?) at (\S+)", raw, re.I)
    if duck:
        project["music"]["duck_db"] = float(duck.group(1))
        project["music"]["duck_at"] = _parse_time(duck.group(2))
        return
    caption = re.fullmatch(r"caption (\S+):\s*(.+)", raw)
    if caption:
        segment = segment_by_id(project, caption.group(1))
        segment["title"] = caption.group(2).strip()
        project["captions"] = _captions_from(project["segments"])
        return
    trim = re.fullmatch(r"trim (\S+) (in|out) (\S+)", raw, re.I)
    if trim:
        segment = segment_by_id(project, trim.group(1))
        value = _parse_time(trim.group(3))
        key = "ref_in" if trim.group(2).lower() == "in" else "ref_out"
        segment[key] = value
        fps = float(project["fps"])
        segment["frame_in"] = int(round(float(segment["ref_in"]) * fps))
        segment["frame_out"] = int(round(float(segment["ref_out"]) * fps))
        _sync_timing(segment, fps)
        return
    raise ToolError(f"could not read edit: {raw}")


def _apply_json(project: dict, patch: dict) -> None:
    fps = float(project["fps"])
    segments = patch.get("segments") or {}
    for segment_id, fields in segments.items():
        segment = segment_by_id(project, segment_id)
        incoming = dict(fields)
        if "out" in incoming and "ref_out" not in incoming:
            incoming["ref_out"] = incoming.pop("out")
        if "in" in incoming and "ref_in" not in incoming:
            incoming["ref_in"] = incoming.pop("in")
        segment.update(incoming)
        if "ref_in" in segment and "ref_out" in segment:
            segment["frame_in"] = int(round(float(segment["ref_in"]) * fps))
            segment["frame_out"] = int(round(float(segment["ref_out"]) * fps))
            _sync_timing(segment, fps)
        _fit_segment(project, segment)
    if "music" in patch:
        project["music"].update(patch["music"])
        if "file" in patch["music"]:
            _ensure_music_source(project)
    if "captions" in patch:
        project["captions"] = patch["captions"]


@register(
    "apply_edits",
    "Apply a JSON patch or a one-line edit (swap track, drop segment, duck, caption, trim).",
    schema({"edits": {}, "text": {"type": "string"}}),
    listed=False,
)
def apply_edits(args: dict[str, Any]) -> dict[str, Any]:
    """Mutate the plan and return the updated card."""
    ctx = open_context(args)
    if args.get("text"):
        _apply_text(ctx.project, str(args["text"]))
    edits = args.get("edits")
    if isinstance(edits, str):
        stripped = edits.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            edits = json.loads(stripped)
        elif stripped:
            _apply_text(ctx.project, stripped)
            edits = None
    patched_captions = isinstance(edits, dict) and "captions" in edits
    if isinstance(edits, dict):
        _apply_json(ctx.project, edits)
    ctx.project["plan"]["edits"].append(
        {"at": utc_now(), "text": args.get("text"), "edits": args.get("edits")}
    )
    if not patched_captions:
        ctx.project["captions"] = _captions_from(ctx.project["segments"])
    if not any(event["event"] == "notes_received" for event in ctx.project["his_time"]["events"]):
        log_event(
            ctx.project,
            "notes_received",
            simulated=bool(args.get("simulated")),
            note="simulated" if args.get("simulated") else "",
        )
    return _store_card(ctx)


@register(
    "approve",
    "Mark the plan approved and log his_time plan_approved.",
    schema({"simulated": {"type": "boolean"}}),
    listed=False,
)
def approve(args: dict[str, Any]) -> dict[str, Any]:
    """Set plan.status to approved."""
    ctx = open_context(args)
    if not ctx.project["segments"]:
        raise ToolError("nothing to approve")
    ctx.project["plan"]["status"] = "approved"
    ctx.project["plan"]["approved_at"] = utc_now()
    log_event(
        ctx.project,
        "plan_approved",
        simulated=bool(args.get("simulated")),
        machine_after=True,
        note="simulated" if args.get("simulated") else "",
    )
    result = _store_card(ctx)
    result["approved_at"] = ctx.project["plan"]["approved_at"]
    return result


@register(
    "approve_export",
    "Log his_time export_approved after the owner accepts the draft. Does not render.",
    schema({"simulated": {"type": "boolean"}}),
    listed=False,
)
def approve_export(args: dict[str, Any]) -> dict[str, Any]:
    """Record the second touchpoint. A simulated call is marked as such."""
    ctx = open_context(args)
    if ctx.project["plan"]["status"] != "approved":
        raise ToolError("approve the plan before approve_export")
    seen = any(
        event["event"] == "export_approved" for event in ctx.project["his_time"]["events"]
    )
    if not seen:
        log_event(
            ctx.project,
            "export_approved",
            simulated=bool(args.get("simulated")),
            note="simulated" if args.get("simulated") else "",
        )
    result = _store_card(ctx)
    result["his_time"] = ctx.project["his_time"]
    return result
