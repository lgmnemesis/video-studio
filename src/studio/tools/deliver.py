"""mix_audio, qc_report, and export. Export never uploads."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

from studio import paths
from studio.context import open_context
from studio.errors import ToolError
from studio.log import log
from studio.project import log_event
from studio.qc_run import run_qc
from studio.registry import register, schema
from studio.render.audio import detect_drop, mix_version, mux_audio
from studio.render.engine import iter_ranges, render_picture

_PROPS = {
    "draft": {"type": "boolean"},
    "force": {"type": "boolean"},
    "version": {"type": "string"},
    "all_versions": {"type": "boolean"},
    "max_seconds": {"type": "number"},
    "target": {"type": "string"},
    "phase": {"type": "string"},
    "rendered": {"type": "string"},
    "simulated": {"type": "boolean"},
}


def _versions(project: dict, args: dict, *, draft: bool) -> list[str]:
    music = project.get("music") or {}
    names = list(music.get("versions") or ["music_from_start", "drop_aligned"])
    if args.get("version"):
        return [str(args["version"])]
    if draft and not args.get("all_versions"):
        return names[:1]
    return names


def _ensure_drop(project: dict) -> float:
    music = project["music"]
    if music.get("drop_override_s") is not None:
        music["drop_s"] = float(music["drop_override_s"])
        return float(music["drop_s"])
    if music.get("drop_s") is not None:
        return float(music["drop_s"])
    path = music.get("file") or ""
    if not path or not Path(path).is_file():
        raise ToolError("music.file is missing; add a track before mixing")
    found = detect_drop(path)
    music["drop_s"] = found
    log(f"detected music drop at {found:.3f}s")
    return found


def _span(project: dict, max_seconds: float | None) -> tuple[int, float]:
    ranges = iter_ranges(project, max_seconds)
    frames = ranges[-1][2] - ranges[0][1]
    return frames, frames / float(project["fps"])


def write_credits(project: dict, directory: Path) -> tuple[Path, Path]:
    """credits.json and credits.md for every source in use."""
    used = {segment.get("src") for segment in project["segments"] if segment.get("src")}
    rows: list[dict[str, Any]] = []
    for source in project["sources"]:
        in_use = source.get("id") in used or source.get("role") == "music"
        if not in_use:
            continue
        rows.append(
            {
                "id": source.get("id"),
                "owner": source.get("owner"),
                "handle": source.get("handle"),
                "credit": source.get("credit"),
                "url": source.get("url"),
                "post_id": source.get("post_id"),
                "role": source.get("role"),
                "watermark": bool(source.get("watermark")),
                "path": source.get("local_path"),
            }
        )
    for segment in project["segments"]:
        if segment.get("credit"):
            rows.append(
                {
                    "id": segment["id"],
                    "owner": "",
                    "credit": segment["credit"],
                    "role": "caption",
                    "watermark": False,
                    "reason": segment.get("no_original_reason") or "",
                }
            )
    directory.mkdir(parents=True, exist_ok=True)
    json_path = directory / "credits.json"
    md_path = directory / "credits.md"
    json_path.write_text(json.dumps(rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    lines = ["# Credits", ""]
    # One line per credit text; the source links for that credit go on the same line.
    grouped: dict[str, list[str]] = {}
    for row in rows:
        label = str(row.get("credit") or row.get("owner") or row.get("id"))
        extra = str(row.get("url") or row.get("post_id") or "")
        links = grouped.setdefault(label, [])
        if extra and extra not in links:
            links.append(extra)
    for label, links in grouped.items():
        lines.append(f"- {label}" + (f" ({', '.join(links)})" if links else ""))
    note = (project.get("music") or {}).get("note") or "Ducking only, no stem separation."
    lines += ["", note, ""]
    md_path.write_text("\n".join(lines), encoding="utf-8")
    return json_path, md_path


def _archive(project: dict, project_dir: Path, files: list[Path]) -> dict[str, Any] | None:
    archive = project.get("archive") or {}
    if not archive.get("local") and not archive.get("drive"):
        return None
    folder = paths.ARCHIVE_ROOT / str(project["id"])
    folder.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for path in files:
        if not path.is_file():
            continue
        target = folder / path.name
        shutil.copy2(path, target)
        copied.append(str(target))
    project_json = project_dir / "project.json"
    if project_json.is_file():
        shutil.copy2(project_json, folder / "project.json")
        copied.append(str(folder / "project.json"))
    if not archive.get("drive"):
        return None
    return {
        "files": copied,
        "folder_hint": f"Video Studio/{project['id']}",
    }


@register(
    "mix_audio",
    "Music bed plus segment audio, ducked. Writes music_from_start and drop_aligned. "
    "Ducking only, no stem separation.",
    schema(_PROPS),
)
def mix_audio(args: dict[str, Any]) -> dict[str, Any]:
    """Build both loudness-normalized mixes and record the detected drop."""
    ctx = open_context(args)
    max_seconds = args.get("max_seconds")
    limit = None if max_seconds is None else float(max_seconds)
    _frames, duration = _span(ctx.project, limit)
    drop = _ensure_drop(ctx.project)
    stale = ctx.work_dir / "stem_original.wav"
    stale.unlink(missing_ok=True)
    built = []
    for name in _versions(ctx.project, args, draft=False):
        path, measured = mix_version(ctx.project, name, ctx.work_dir, duration)
        built.append(
            {
                "version": name,
                "path": str(path),
                "lufs": measured["i"],
                "true_peak": measured["tp"],
            }
        )
        ctx.project["music"]["lufs"] = measured["i"]
        ctx.project["music"]["true_peak"] = measured["tp"]
    ctx.save()
    return {"drop_s": drop, "mixes": built, "note": "Ducking only, no stem separation."}


@register(
    "qc_report",
    "Run QC and write qc_report.json and qc_report.md. Does not render.",
    schema(_PROPS),
)
def qc_report(args: dict[str, Any]) -> dict[str, Any]:
    """Run pre or post checks. Post needs a rendered path."""
    ctx = open_context(args)
    target = str(args.get("target") or "draft")
    phase = str(args.get("phase") or "pre")
    rendered = Path(str(args["rendered"])) if args.get("rendered") else None
    picture = Path(str(args["picture"])) if args.get("picture") else rendered
    limit = None if args.get("max_seconds") is None else float(args["max_seconds"])
    expected = None
    if phase != "pre":
        expected, _duration = _span(ctx.project, limit)
    report = run_qc(
        ctx.project,
        ctx.work_dir,
        target=target,
        phase=phase,
        rendered=rendered,
        picture=picture if phase != "pre" else None,
        expected_frames=expected,
        version_paths=[rendered] if rendered and phase != "pre" else None,
        max_seconds=limit,
    )
    ctx.save()
    return {
        "passed": report["passed"],
        "blocked": report["blocked"],
        "reasons": report["reasons"],
        "checks": report["checks"],
        "target": target,
        "phase": phase,
    }


@register(
    "export",
    "Render, run QC, and on a clean pass write the file, credits, and an archive copy. "
    "Returns drive_upload_requested for the bot. Never uploads. force is draft-only.",
    schema(_PROPS),
)
def export(args: dict[str, Any]) -> dict[str, Any]:
    """QC-gated render. A failed check blocks; draft may be forced."""
    draft = bool(args.get("draft"))
    force = bool(args.get("force"))
    if force and not draft:
        raise ToolError("force is only allowed for a draft")
    ctx = open_context(args)
    target = "draft" if draft else "export"
    limit = None if args.get("max_seconds") is None else float(args["max_seconds"])
    pre = run_qc(
        ctx.project, ctx.work_dir, target=target, phase="pre", max_seconds=limit
    )
    if pre["blocked"] and not (draft and force):
        ctx.save()
        return {
            "ok": False,
            "blocked": True,
            "forced": False,
            "reasons": pre["reasons"],
            "checks": pre["checks"],
            "target": target,
        }
    expected, duration = _span(ctx.project, limit)
    log(f"render {target} {expected} frames")
    picture = render_picture(ctx.project, ctx.work_dir, draft=draft, max_seconds=limit)
    _ensure_drop(ctx.project)
    (ctx.work_dir / "stem_original.wav").unlink(missing_ok=True)
    names = _versions(ctx.project, args, draft=draft)
    muxed: list[Path] = []
    measurements: list[dict[str, Any]] = []
    for name in names:
        wav, measured = mix_version(ctx.project, name, ctx.work_dir, duration)
        dest = ctx.work_dir / f"{'draft_' if draft else ''}{name}.mp4"
        mux_audio(picture, wav, dest)
        muxed.append(dest)
        measurements.append({"version": name, "lufs": measured["i"], "true_peak": measured["tp"]})
        ctx.project["music"]["lufs"] = measured["i"]
        ctx.project["music"]["true_peak"] = measured["tp"]
    post = run_qc(
        ctx.project,
        ctx.work_dir,
        target=target,
        phase="post",
        rendered=muxed[0],
        picture=picture,
        expected_frames=expected,
        version_paths=muxed,
        max_seconds=limit,
    )
    failed = post["blocked"] or pre["blocked"]
    if failed and not (draft and force):
        ctx.save()
        return {
            "ok": False,
            "blocked": True,
            "forced": False,
            "reasons": post["reasons"] or pre["reasons"],
            "checks": post["checks"],
            "work_files": [str(path) for path in muxed],
            "target": target,
        }
    credits = write_credits(ctx.project, ctx.project_dir)
    export_dir = ctx.project_dir / "exports"
    export_dir.mkdir(parents=True, exist_ok=True)
    final_paths: list[Path] = []
    for path in muxed:
        target_path = export_dir / path.name
        shutil.copy2(path, target_path)
        final_paths.append(target_path)
        ctx.project["exports"].append(
            {
                "path": str(target_path),
                "draft": draft,
                "qc_failed": failed,
                "forced": bool(force and failed),
                "at": ctx.project["qc"]["runs"][-1]["timestamp"],
            }
        )
    simulated = bool(args.get("simulated"))
    if draft:
        log_event(
            ctx.project,
            "draft_sent",
            simulated=simulated,
            machine_after=True,
            note="simulated" if simulated else "",
        )
    drive = None
    if not failed and not draft:
        archive_files = [
            *final_paths,
            ctx.project_dir / "qc_report.json",
            ctx.project_dir / "qc_report.md",
            credits[0],
            credits[1],
        ]
        drive = _archive(ctx.project, ctx.project_dir, archive_files)
    ctx.save()
    return {
        "ok": True,
        "blocked": False,
        "forced": bool(force and failed),
        "qc_failed": failed,
        "reasons": post["reasons"] if failed else [],
        "checks": post["checks"],
        "exports": [str(path) for path in final_paths],
        "picture": str(picture),
        "measurements": measurements,
        "credits": [str(credits[0]), str(credits[1])],
        "drive_upload_requested": drive,
        "target": target,
    }
