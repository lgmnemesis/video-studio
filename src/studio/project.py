"""Project JSON: load, atomic save, and validation.

One ``project.json`` is the source of truth for a video. See
``docs/project-schema.md``.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from studio.errors import ToolError

SCHEMA_VERSION = 1

SOURCE_ROLES = {"reference", "original", "music"}
SOURCE_KINDS = {"x_post", "url", "file"}
LAYOUTS = {"land", "full", "split", "portrait", "still"}
AUDIO_MODES = {"original", "music", "mute"}
PLAN_STATES = {"draft", "approved"}
ASPECTS = {"16:9", "9:16", "1:1"}
CAPTION_KINDS = {"title", "line", "credit", "stat"}
HIS_EVENTS = {
    "first_link",
    "plan_approved",
    "draft_sent",
    "notes_received",
    "export_approved",
}


def utc_now() -> str:
    """Current time as an ISO-8601 string with a Z suffix."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def new_project(project_id: str, *, fps: float = 30.0) -> dict[str, Any]:
    """Empty composer project in the highlight template."""
    width, height = 1920, 1080
    return {
        "schema_version": SCHEMA_VERSION,
        "id": project_id,
        "mode": "composer",
        "template": "highlight",
        "aspect": "16:9",
        "fps": fps,
        "size": [width, height],
        "video_h": 850,
        "sources": [],
        "segments": [],
        "captions": [],
        "overlays": {
            "progress": {"stages": [], "rules": [], "show_from": 3.4},
            "counters": [],
        },
        "template_data": {},
        "trace": {"shots": []},
        "music": {
            "file": "",
            "start_s": 0.0,
            "duck_db": -16.0,
            "duck_at": 0.0,
            "fade_in_s": 1.5,
            "fade_out_s": 3.0,
            "lufs": -14.0,
            "true_peak": -1.0,
            "drop_s": None,
            "drop_override_s": None,
            "key_moment_s": 0.0,
            "versions": ["music_from_start", "drop_aligned"],
            "note": "Ducking only, no stem separation.",
        },
        "plan": {
            "status": "draft",
            "card": {},
            "markdown": "",
            "edits": [],
            "approved_at": None,
        },
        "qc": {"runs": []},
        "his_time": {"events": [], "minutes": None, "his_minutes": None},
        "archive": {"local": True, "drive": True},
        "exports": [],
    }


def project_file(directory: Path) -> Path:
    """Path to ``project.json`` inside a project directory."""
    return directory / "project.json"


def load_project(directory: Path) -> dict[str, Any]:
    """Read and validate a project. Raises ToolError if it is missing."""
    path = project_file(directory)
    if not path.is_file():
        raise ToolError(f"no project.json in {directory}")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ToolError(f"project.json is not valid JSON: {exc}") from exc
    errors = validate_project(data)
    if errors:
        raise ToolError("project.json failed validation", errors=errors)
    return data


def save_project(directory: Path, data: dict[str, Any]) -> None:
    """Atomically write ``project.json`` (temp file in the same directory + rename)."""
    errors = validate_project(data)
    if errors:
        raise ToolError("refusing to save an invalid project", errors=errors)
    directory.mkdir(parents=True, exist_ok=True)
    target = project_file(directory)
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=".project-", suffix=".json.tmp", dir=directory
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def validate_project(data: object) -> list[str]:
    """Return a list of human-readable schema problems. Empty means valid."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return ["project must be a JSON object"]
    _req(data, "schema_version", int, errors)
    if data.get("schema_version") != SCHEMA_VERSION:
        errors.append(
            f"schema_version must be {SCHEMA_VERSION}, "
            f"got {data.get('schema_version')!r}"
        )
    _req(data, "id", str, errors)
    if data.get("mode") != "composer":
        errors.append("mode must be 'composer'")
    if data.get("template") != "highlight":
        errors.append("template must be 'highlight' in M1")
    if data.get("aspect") not in ASPECTS:
        errors.append(f"aspect must be one of {sorted(ASPECTS)}")
    if not isinstance(data.get("fps"), (int, float)) or data.get("fps", 0) <= 0:
        errors.append("fps must be a positive number")
    size = data.get("size")
    if (
        not isinstance(size, list)
        or len(size) != 2
        or not all(isinstance(v, int) and v > 0 for v in size)
    ):
        errors.append("size must be [width, height] of positive integers")
    if not isinstance(data.get("video_h"), int):
        errors.append("video_h must be an integer")
    _list_of(data, "sources", dict, errors)
    _list_of(data, "segments", dict, errors)
    _list_of(data, "captions", dict, errors)
    if not isinstance(data.get("music"), dict):
        errors.append("music must be an object")
    plan = data.get("plan")
    if not isinstance(plan, dict):
        errors.append("plan must be an object")
    elif plan.get("status") not in PLAN_STATES:
        errors.append("plan.status must be draft or approved")
    qc = data.get("qc")
    if not isinstance(qc, dict) or not isinstance(qc.get("runs"), list):
        errors.append("qc.runs must be a list")
    his = data.get("his_time")
    if not isinstance(his, dict) or not isinstance(his.get("events"), list):
        errors.append("his_time.events must be a list")
    archive = data.get("archive")
    if not isinstance(archive, dict):
        errors.append("archive must be an object")
    else:
        for key in ("local", "drive"):
            if not isinstance(archive.get(key), bool):
                errors.append(f"archive.{key} must be a boolean")
    if not isinstance(data.get("exports"), list):
        errors.append("exports must be a list")
    for index, source in enumerate(data.get("sources") or []):
        if isinstance(source, dict):
            _validate_source(source, index, errors)
    known_sources = {
        s.get("id")
        for s in data.get("sources") or []
        if isinstance(s, dict)
    }
    for index, segment in enumerate(data.get("segments") or []):
        if isinstance(segment, dict):
            _validate_segment(segment, index, known_sources, errors)
    for index, caption in enumerate(data.get("captions") or []):
        if isinstance(caption, dict):
            _validate_caption(caption, index, errors)
    return errors


def _req(data: dict, key: str, kind: type, errors: list[str]) -> None:
    if not isinstance(data.get(key), kind):
        errors.append(f"{key} must be a {kind.__name__}")


def _list_of(
    data: dict, key: str, kind: type, errors: list[str]
) -> None:
    value = data.get(key)
    if not isinstance(value, list):
        errors.append(f"{key} must be a list")
        return
    for index, item in enumerate(value):
        if not isinstance(item, kind):
            errors.append(f"{key}[{index}] must be a {kind.__name__}")


def _validate_source(source: dict, index: int, errors: list[str]) -> None:
    prefix = f"sources[{index}]"
    if not isinstance(source.get("id"), str) or not source.get("id"):
        errors.append(f"{prefix}.id is required")
    if source.get("kind") not in SOURCE_KINDS:
        errors.append(f"{prefix}.kind must be x_post, url, or file")
    if source.get("role") not in SOURCE_ROLES:
        errors.append(f"{prefix}.role must be reference, original, or music")


def _validate_segment(
    segment: dict,
    index: int,
    known_sources: set,
    errors: list[str],
) -> None:
    prefix = f"segments[{index}]"
    if not isinstance(segment.get("id"), str) or not segment.get("id"):
        errors.append(f"{prefix}.id is required")
    for key in ("ref_in", "ref_out"):
        if not isinstance(segment.get(key), (int, float)):
            errors.append(f"{prefix}.{key} must be a number")
    layout = segment.get("layout", "land")
    if layout not in LAYOUTS:
        errors.append(f"{prefix}.layout must be one of {sorted(LAYOUTS)}")
    audio = segment.get("audio", "music")
    if audio not in AUDIO_MODES:
        errors.append(f"{prefix}.audio must be original, music, or mute")
    src = segment.get("src")
    if src and known_sources and src not in known_sources:
        errors.append(f"{prefix}.src {src!r} is not a known source")
    crop = segment.get("crop")
    if crop is not None:
        if (
            not isinstance(crop, list)
            or len(crop) != 4
            or not all(isinstance(v, (int, float)) for v in crop)
        ):
            errors.append(f"{prefix}.crop must be [x, y, w, h]")
        elif crop[2] <= 0 or crop[3] <= 0:
            errors.append(f"{prefix}.crop width and height must be positive")
    out_size = segment.get("out_size")
    if out_size is not None:
        if (
            not isinstance(out_size, list)
            or len(out_size) != 2
            or not all(isinstance(v, int) and v > 0 for v in out_size)
        ):
            errors.append(f"{prefix}.out_size must be [width, height]")
        elif isinstance(crop, list) and len(crop) == 4:
            if out_size[0] > crop[2] or out_size[1] > crop[3]:
                errors.append(
                    f"{prefix} upscales: out_size {out_size} > crop "
                    f"{crop[2]}x{crop[3]}"
                )


def _validate_caption(caption: dict, index: int, errors: list[str]) -> None:
    prefix = f"captions[{index}]"
    for key in ("at", "to"):
        if not isinstance(caption.get(key), (int, float)):
            errors.append(f"{prefix}.{key} must be a number")
    if not isinstance(caption.get("he"), str):
        errors.append(f"{prefix}.he must be a string")
    if caption.get("kind") not in CAPTION_KINDS:
        errors.append(f"{prefix}.kind must be title, line, credit, or stat")


def log_event(
    project: dict[str, Any],
    event: str,
    *,
    simulated: bool = False,
    machine_after: bool = False,
    note: str = "",
) -> None:
    """Append a his_time event and recompute minutes.

    ``machine_after`` marks the gap from this event to the next as machine
    time, which is not charged to his minutes.
    """
    if event not in HIS_EVENTS:
        raise ToolError(f"unknown his_time event {event}")
    project["his_time"]["events"].append(
        {
            "event": event,
            "at": utc_now(),
            "simulated": simulated,
            "machine_after": machine_after,
            "note": note,
        }
    )
    recompute_his_time(project)


def recompute_his_time(project: dict[str, Any]) -> None:
    """Set minutes (first event to last) and his_minutes (machine gaps removed)."""
    events = project["his_time"]["events"]
    if len(events) < 2:
        project["his_time"]["minutes"] = None
        project["his_time"]["his_minutes"] = None
        return
    stamps = [_parse_iso(item["at"]) for item in events]
    total = (stamps[-1] - stamps[0]).total_seconds() / 60.0
    machine = 0.0
    for index, item in enumerate(events[:-1]):
        if item.get("machine_after"):
            gap = (stamps[index + 1] - stamps[index]).total_seconds() / 60.0
            machine += max(0.0, gap)
    project["his_time"]["minutes"] = round(total, 3)
    project["his_time"]["his_minutes"] = round(max(0.0, total - machine), 3)


def _parse_iso(value: str) -> datetime:
    text = value.replace("Z", "+00:00")
    return datetime.fromisoformat(text)


def source_by_id(project: dict[str, Any], source_id: str) -> dict[str, Any]:
    """Return a source or raise ToolError."""
    for source in project["sources"]:
        if source.get("id") == source_id:
            return source
    raise ToolError(f"unknown source {source_id}")


def segment_by_id(project: dict[str, Any], segment_id: str) -> dict[str, Any]:
    """Return a segment or raise ToolError."""
    for segment in project["segments"]:
        if segment.get("id") == segment_id:
            return segment
    raise ToolError(f"unknown segment {segment_id}")


def blank_segment(segment_id: str, ref_in: float, ref_out: float) -> dict[str, Any]:
    """A segment with the fields the renderer and the plan card expect."""
    return {
        "id": segment_id,
        "src": "",
        "ref_in": ref_in,
        "ref_out": ref_out,
        "in": None,
        "out": None,
        "match_offset_frames": None,
        "match_score": {},
        "drift": False,
        "drift_frames": 0.0,
        "crop": None,
        "out_size": None,
        "zoom": {"start": 1.0, "end": 1.0, "ease": "linear"},
        "audio": "music",
        "layout": "land",
        "no_original": False,
        "no_original_reason": "",
        "title": "",
        "lines": [],
        "credit": "",
        "stat": None,
        "stage": None,
    }
