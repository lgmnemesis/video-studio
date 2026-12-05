"""QC checks. Each one returns pass, value, threshold, reason, and details.

his_time never blocks. Every other failed check blocks a draft and an export.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw

from studio.ffmpeg_util import count_frames, decode_gray_frames, probe_media
from studio.geometry import cover_fit, crop_at, crop_includes_hud, schedule_pieces
from studio.log import log
from studio.project import utc_now
from studio.render.audio import _measure
from studio.text import font, glyph_order_report
from studio.thumbs import load_thumbs, normalize

BLOCKING = {
    "source_quality",
    "sharpness",
    "frame_match",
    "hebrew",
    "overlays",
    "av_sync",
    "loudness",
    "frames",
    "credits",
}
PRE_CHECKS = ("source_quality", "hebrew", "overlays", "credits", "frame_match", "his_time")
POST_CHECKS = ("sharpness", "av_sync", "loudness", "frames")
# Same-shot thumbs of a matched crop. Below this, the offset is the wrong shot.
MATCH_NCC = 0.35
SHARP_RATIO = 0.55


def _item(
    passed: bool,
    value: Any,
    threshold: Any,
    reason: str,
    details: dict | None = None,
) -> dict[str, Any]:
    return {
        "pass": bool(passed),
        "value": value,
        "threshold": threshold,
        "reason": reason,
        "details": details or {},
    }


def check_source_quality(project: dict[str, Any]) -> dict[str, Any]:
    """Fail only when a segment upscales. Low bitrate is a flag, not a fail."""
    upscales: list[str] = []
    low: list[str] = []
    originals = [
        source["id"]
        for source in project["sources"]
        if source.get("role") == "original" and source.get("local_path")
    ]
    for segment in project["segments"]:
        crop = segment.get("crop")
        out = segment.get("out_size")
        if crop and out and (out[0] > crop[2] or out[1] > crop[3]):
            upscales.append(segment["id"])
        box = (int(project["size"][0]), int(project["video_h"]))
        for entry in segment.get("crop_schedule") or []:
            fitted = cover_fit(entry["crop"], box[0], box[1])
            if box[0] > fitted[2] or box[1] > fitted[3]:
                upscales.append(segment["id"])
                break
        for panel in segment.get("panels") or []:
            panel_crop = panel.get("crop")
            panel_out = panel.get("out_size")
            if panel_crop and panel_out:
                if panel_out[0] > panel_crop[2] or panel_out[1] > panel_crop[3]:
                    upscales.append(segment["id"])
        source = _source(project, segment.get("src"))
        if source and source.get("low_bitrate"):
            low.append(segment["id"])
    reason = "no upscale"
    if upscales:
        reason = "upscale on " + ", ".join(upscales)
    elif low:
        found = "a higher-bitrate original is registered" if originals else "no better original"
        reason = f"low bitrate on {', '.join(low)}; {found}"
    return _item(
        not upscales,
        {"upscales": upscales, "low_bitrate": low, "originals": len(originals)},
        "output px <= crop px",
        reason,
    )


def check_hebrew(project: dict[str, Any]) -> dict[str, Any]:
    """RAQM glyph order for every caption, stage name, and intro line."""
    failures: list[dict[str, Any]] = []
    strings: list[tuple[str, str]] = []
    for caption in project.get("captions") or []:
        strings.append((str(caption.get("he") or ""), str(caption.get("kind") or "line")))
    progress = (project.get("overlays") or {}).get("progress") or {}
    for stage in progress.get("stages") or []:
        strings.append((str(stage), "title"))
    intro = (project.get("template_data") or {}).get("intro") or {}
    for item in intro.get("items") or []:
        if item.get("he"):
            strings.append((str(item["he"]), "title"))
    for text, kind in strings:
        if not text.strip():
            continue
        face = font(42, 800) if kind == "title" else font(26, 400)
        report = glyph_order_report(text, face=face, footer_box=(0, 0, 1760, 200))
        if not report.passed:
            failures.append({"text": text, "reason": report.reason, "score": report.score})
    if failures:
        return _item(
            False,
            failures,
            "RAQM logical order",
            failures[0]["reason"],
            {"failures": failures},
        )
    return _item(True, len(strings), "RAQM logical order", f"{len(strings)} lines")


def check_overlays(project: dict[str, Any]) -> dict[str, Any]:
    """Fail when a crop's bottom edge crosses the SpaceX HUD band."""
    hits: list[str] = []
    for segment in project["segments"]:
        source = _source(project, segment.get("src"))
        height = int(source["height"]) if source and source.get("height") else 0
        if height <= 0:
            continue
        boxes: list[list] = []
        if segment.get("crop"):
            boxes.append(segment["crop"])
        for entry in segment.get("crop_schedule") or []:
            boxes.append(entry["crop"])
        for panel in segment.get("panels") or []:
            if panel.get("crop"):
                boxes.append(panel["crop"])
        for box in boxes:
            if crop_includes_hud(box, height):
                hits.append(segment["id"])
                break
    reason = "crops stay above the HUD band" if not hits else "HUD inside crop: " + ", ".join(hits)
    return _item(not hits, hits, "crop bottom <= HUD y", reason)


def check_credits(project: dict[str, Any]) -> dict[str, Any]:
    """Every source in use has an owner and a credit. Watermarks stay credited."""
    used = {segment.get("src") for segment in project["segments"] if segment.get("src")}
    music = project.get("music") or {}
    missing: list[str] = []
    for source in project["sources"]:
        in_use = source.get("id") in used
        if source.get("role") == "music" and music.get("file"):
            in_use = True
        if not in_use:
            continue
        if not source.get("owner") or not source.get("credit"):
            missing.append(source.get("id") or "?")
        if source.get("watermark") and not source.get("credit"):
            missing.append((source.get("id") or "?") + " watermark")
    reason = "credits complete" if not missing else "missing credit: " + ", ".join(missing)
    return _item(not missing, missing, "owner and credit on every source in use", reason)


def check_his_time(project: dict[str, Any]) -> dict[str, Any]:
    """Report minutes. Simulated or missing events need the owner.

    The check never blocks a draft or an export. A simulated clock is recorded
    so the eval can show the arithmetic, and the reason still says the real
    measure is the owner's.
    """
    needed = ("first_link", "plan_approved", "export_approved")
    latest: dict[str, dict] = {}
    for event in project["his_time"]["events"]:
        latest[event["event"]] = event
    missing = [name for name in needed if name not in latest]
    minutes = project["his_time"].get("his_minutes")
    if minutes is None:
        minutes = project["his_time"].get("minutes")
    if missing:
        return _item(
            False,
            {"minutes": minutes, "missing": missing},
            "< 15 min",
            "needs owner: missing " + ", ".join(missing),
            {"missing": missing},
        )
    simulated = [name for name in needed if latest[name].get("simulated")]
    if simulated:
        shown = "n/a" if minutes is None else minutes
        return _item(
            False,
            {"minutes": minutes, "simulated": simulated},
            "< 15 min",
            f"needs owner: simulated clock {shown} min",
            {"simulated": simulated},
        )
    if minutes is None:
        return _item(False, None, "< 15 min", "needs owner: minutes not computed")
    passed = float(minutes) < 15.0
    reason = f"{minutes} min" if passed else f"{minutes} min exceeds 15"
    return _item(passed, minutes, "< 15 min", reason)


def _limit_frame(project: dict[str, Any], max_seconds: float | None) -> int | None:
    if max_seconds is None:
        return None
    return int(round(float(max_seconds) * float(project["fps"])))


def _starts_inside(segment: dict[str, Any], fps: float, limit: int | None) -> bool:
    if limit is None:
        return True
    if segment.get("frame_in") is not None:
        start = int(segment["frame_in"])
    else:
        start = int(round(float(segment.get("ref_in") or 0) * fps))
    return start < limit


def check_frame_match(
    project: dict[str, Any],
    work: Path,
    picture: Path | None,
    max_seconds: float | None = None,
) -> dict[str, Any]:
    """Drift over 1 frame fails. After a picture exists, thumbs must still match."""
    fps = float(project["fps"])
    limit = _limit_frame(project, max_seconds)
    drifted: list[str] = []
    for segment in project["segments"]:
        if not _starts_inside(segment, fps, limit):
            continue
        if segment.get("no_original") or segment.get("layout") == "still":
            continue
        if segment.get("match_offset_frames") is None:
            drifted.append(f"{segment['id']}: no offset")
            continue
        if segment.get("drift") and float(segment.get("drift_frames") or 0) > 1.0:
            drifted.append(f"{segment['id']}: drift {segment.get('drift_frames')}")
    scores: list[float] = []
    if picture and picture.is_file() and not drifted:
        scores = _picture_scores(project, work, picture, limit)
        weak = [round(score, 3) for score in scores if score < MATCH_NCC]
        if weak:
            drifted.append(f"thumbnail ncc below {MATCH_NCC}: {weak}")
    passed = not drifted
    reason = "offsets hold" if passed else "; ".join(drifted)
    value = {"problems": drifted, "ncc": [round(score, 3) for score in scores]}
    return _item(passed, value, f"drift <= 1 frame and ncc >= {MATCH_NCC}", reason)


def check_sharpness(
    project: dict[str, Any],
    work: Path,
    picture: Path | None,
    max_seconds: float | None = None,
) -> dict[str, Any]:
    """Laplacian variance of the output must not fall far below the source crop."""
    if picture is None or not picture.is_file():
        return _item(False, None, f"ratio >= {SHARP_RATIO}", "no picture")
    fps = float(project["fps"])
    limit = _limit_frame(project, max_seconds)
    ratios: list[float] = []
    for segment in project["segments"]:
        if not _starts_inside(segment, fps, limit):
            continue
        if segment.get("layout") in {"still", "split"} or segment.get("no_original"):
            continue
        if not segment.get("crop"):
            continue
        ratio = _sharp_ratio(project, work, picture, segment, limit)
        if ratio is not None:
            ratios.append(ratio)
    if not ratios:
        return _item(True, [], f"ratio >= {SHARP_RATIO}", "no photographic segments to compare")
    worst = min(ratios)
    passed = worst >= SHARP_RATIO
    reason = f"worst ratio {worst:.2f}" if passed else f"soft frame, ratio {worst:.2f}"
    return _item(passed, [round(r, 3) for r in ratios], f"ratio >= {SHARP_RATIO}", reason)


def check_av_sync(
    project: dict[str, Any],
    rendered: Path | None,
    max_seconds: float | None = None,
) -> dict[str, Any]:
    """Original-audio segments stay within one frame of the source."""
    ranges = _audio_ranges(project)
    if max_seconds is not None:
        ranges = [row for row in ranges if row[0] < float(max_seconds)]
    if not ranges:
        return _item(True, [], "±1 frame", "no original-audio segments")
    if rendered is None or not rendered.is_file():
        return _item(False, None, "±1 frame", "no rendered audio")
    fps = float(project["fps"])
    limit_ms = 1000.0 / fps
    offsets: list[float] = []
    for start, _end, path, src_in in ranges:
        if _end - start < 0.8:
            continue
        lag = _sync_lag_ms(rendered, path, start + 0.35, src_in + 0.35, 1.0)
        if lag is None:
            continue
        offsets.append(lag)
    if not offsets:
        return _item(True, [], "±1 frame", "no energy to correlate")
    worst = max(abs(value) for value in offsets)
    passed = worst <= limit_ms + 1.0
    reason = f"worst {worst:.1f} ms" if passed else f"A/V off by {worst:.1f} ms"
    return _item(passed, [round(v, 2) for v in offsets], f"±{limit_ms:.1f} ms", reason)


def check_loudness(paths: list[Path]) -> dict[str, Any]:
    """Integrated -14 ±1 LUFS and true peak at or under -1 dBTP."""
    if not paths:
        return _item(False, None, "-14 ±1 LUFS, TP <= -1 dBTP", "no mix")
    rows = []
    ok = True
    for path in paths:
        measured = _measure(path)
        row = {"path": path.name, "i": measured["i"], "tp": measured["tp"]}
        rows.append(row)
        if abs(measured["i"] - (-14.0)) > 1.0 or measured["tp"] > -1.0:
            ok = False
    reason = "loudness in range" if ok else "loudness outside -14 ±1 LUFS or true peak hot"
    return _item(ok, rows, "-14 ±1 LUFS, TP <= -1.0 dBTP", reason)


def duplicate_runs(frames: np.ndarray, min_run: int = 2) -> list[list[int]]:
    """Half-open ranges where consecutive frames are exactly equal."""
    runs: list[list[int]] = []
    start = 0
    count = len(frames)
    for index in range(1, count + 1):
        changed = index == count or not np.array_equal(frames[index], frames[start])
        if not changed:
            continue
        if index - start >= min_run:
            runs.append([start, index])
        start = index
    return runs


def check_frames(
    project: dict[str, Any],
    picture: Path | None,
    expected: int | None,
) -> dict[str, Any]:
    """Frame count must match the plan. Dup runs fail where the source had motion."""
    if picture is None or not picture.is_file():
        return _item(False, None, "count matches plan", "no picture")
    actual = count_frames(picture)
    problems: list[str] = []
    if expected is not None and actual != int(expected):
        problems.append(f"count {actual} != plan {expected}")
    motion = _motion_spans(project)
    if motion and actual > 0:
        gray = _gray_movie(picture)
        runs = [
            (run_start, run_end)
            for run_start, run_end in duplicate_runs(gray, min_run=3)
            if _span_overlaps(run_start, run_end, motion)
            and not _run_is_fade(project, run_start, run_end)
        ]
        problems.extend(_motion_dup_problems(project, runs))
    passed = not problems
    reason = "frame count holds" if passed else "; ".join(problems)
    return _item(
        passed,
        {"frames": actual, "expected": expected},
        "no drops or motion dups",
        reason,
    )


def run_qc(
    project: dict[str, Any],
    work: Path,
    *,
    target: str,
    phase: str,
    rendered: Path | None = None,
    picture: Path | None = None,
    expected_frames: int | None = None,
    version_paths: list[Path] | None = None,
    max_seconds: float | None = None,
) -> dict[str, Any]:
    """Run the checks for this phase and store the run on the project."""
    names = list(PRE_CHECKS)
    if phase in {"post", "all"}:
        names.extend(POST_CHECKS)
    audio_path = rendered
    picture_path = picture or rendered
    checks: dict[str, dict] = {}
    for name in names:
        checks[name] = _dispatch(
            name,
            project,
            work,
            picture_path if phase != "pre" else None,
            audio_path if phase != "pre" else None,
            expected_frames,
            version_paths or [],
            max_seconds,
        )
    blocking = [
        f"{name}: {item['reason']}"
        for name, item in checks.items()
        if name in BLOCKING and not item["pass"]
    ]
    passed = not blocking
    record = {
        "timestamp": utc_now(),
        "target": target,
        "phase": phase,
        "checks": checks,
        "passed": passed,
        "blocked": not passed,
    }
    project.setdefault("qc", {"runs": []})
    project["qc"]["runs"].append(record)
    report_dir = work.parent if work.name == "work" else work
    write_reports(report_dir, record)
    write_reports(work, record)
    if phase != "pre" and picture_path and picture_path.is_file():
        try:
            review_sheet(project, picture_path, work / "review_sheet.jpg")
        except Exception as exc:  # noqa: BLE001 — a contact sheet must not block QC
            log(f"review sheet skipped: {exc}")
    return {
        "passed": passed,
        "blocked": not passed,
        "reasons": blocking,
        "checks": checks,
        "run": record,
    }


def write_reports(directory: Path, record: dict[str, Any]) -> None:
    """Write qc_report.json and qc_report.md."""
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"runs": [record]}
    existing = directory / "qc_report.json"
    if existing.is_file():
        try:
            payload = json.loads(existing.read_text(encoding="utf-8"))
            payload.setdefault("runs", []).append(record)
        except json.JSONDecodeError:
            payload = {"runs": [record]}
    (directory / "qc_report.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    lines = [
        f"# QC {record['target']} ({record['phase']})",
        "",
        f"Passed: {record['passed']}",
        "",
        "| check | pass | value | threshold | reason |",
        "| --- | --- | --- | --- | --- |",
    ]
    for name, item in record["checks"].items():
        value = json.dumps(item["value"], ensure_ascii=False)
        if len(value) > 80:
            value = value[:77] + "..."
        lines.append(
            f"| {name} | {item['pass']} | {value} | {item['threshold']} | {item['reason']} |"
        )
    (directory / "qc_report.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


def review_sheet(project: dict[str, Any], picture: Path, dest: Path) -> None:
    """Contact sheet, about eight frames per segment."""
    fps = float(project["fps"])
    thumbs: list[Image.Image] = []
    for segment in project["segments"]:
        if segment.get("frame_in") is None:
            continue
        start = int(segment["frame_in"])
        end = int(segment["frame_out"])
        if end <= start:
            continue
        count = min(8, end - start)
        for step in range(count):
            frame = start + int((end - start - 1) * step / max(1, count - 1))
            gray = _one_gray(picture, frame, None, 160, 90)
            image = Image.fromarray(gray, "L").convert("RGB")
            draw = ImageDraw.Draw(image)
            label = f"{segment['id']} {frame / fps:.1f}s"
            draw.text((4, 4), label, fill=(255, 220, 120))
            thumbs.append(image)
    if not thumbs:
        return
    cols = 8
    rows = (len(thumbs) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * 160, rows * 90), (7, 10, 18))
    for index, thumb in enumerate(thumbs):
        sheet.paste(thumb, ((index % cols) * 160, (index // cols) * 90))
    dest.parent.mkdir(parents=True, exist_ok=True)
    sheet.save(dest, quality=70)


def check_frames_with_versions(
    project: dict[str, Any],
    picture: Path | None,
    expected: int | None,
    versions: list[Path],
) -> dict[str, Any]:
    """Frames check on the picture, plus the frame count of every muxed version.

    The silent picture can be right while the final mux is short, so each
    exported file is counted against the plan too.
    """
    item = check_frames(project, picture, expected)
    if expected is None or not versions:
        return item
    short = []
    for path in versions:
        if Path(path).is_file():
            actual = count_frames(Path(path))
            if actual != int(expected):
                short.append(f"{Path(path).name}: {actual} != plan {expected}")
    if not short:
        return item
    reasons = [] if item["pass"] else [item["reason"]]
    reason = "; ".join(reasons + short)
    value = dict(item.get("value") or {})
    value["versions"] = short
    return _item(False, value, item.get("threshold", "count matches plan"), reason)


def _dispatch(name, project, work, picture, audio, expected, versions, max_seconds) -> dict:
    if name == "source_quality":
        return check_source_quality(project)
    if name == "hebrew":
        return check_hebrew(project)
    if name == "overlays":
        return check_overlays(project)
    if name == "credits":
        return check_credits(project)
    if name == "his_time":
        return check_his_time(project)
    if name == "frame_match":
        return check_frame_match(project, work, picture, max_seconds)
    if name == "sharpness":
        return check_sharpness(project, work, picture, max_seconds)
    if name == "av_sync":
        return check_av_sync(project, audio, max_seconds)
    if name == "loudness":
        return check_loudness(list(versions) or ([audio] if audio else []))
    if name == "frames":
        return check_frames_with_versions(project, picture, expected, list(versions))
    return _item(False, None, "", f"unknown check {name}")


def _source(project: dict, source_id: str | None) -> dict | None:
    if not source_id:
        return None
    for source in project["sources"]:
        if source.get("id") == source_id:
            return source
    return None


def _picture_scores(
    project: dict, work: Path, picture: Path, limit: int | None = None
) -> list[float]:
    info = probe_media(picture)
    width = int(info["width"] or project["size"][0])
    video_h = int(project["video_h"])
    stat = picture.stat()
    # The key includes size and mtime so a new render is not scored from an
    # older picture's cached thumbs (the project cache is kept across reruns).
    pic_key = f"picture_{stat.st_size}_{stat.st_mtime_ns}"
    out_frames = load_thumbs(
        picture,
        work / "cache",
        pic_key,
        crop=(0, 0, width, min(video_h, int(info["height"] or video_h))),
    )
    scores: list[float] = []
    fps = float(project["fps"])
    for segment in project["segments"]:
        if segment.get("no_original") or not segment.get("crop"):
            continue
        if segment.get("layout") in {"still", "split"}:
            continue
        source = _source(project, segment.get("src"))
        if not source or segment.get("match_offset_frames") is None:
            continue
        native = source.get("fps")
        pull = float(fps) if native and abs(float(native) - fps) >= 0.02 else None
        media = source.get("match_path") or source["local_path"]
        start = int(segment.get("frame_in") or 0)
        end = int(segment.get("frame_out") or start)
        if limit is not None:
            end = min(end, limit)
        if end <= start:
            continue
        offset = int(round(float(segment["match_offset_frames"])))
        box = (width, video_h)
        # A time-varying crop is checked piece by piece, each against its own crop.
        for p_start, p_end, p_crop, _out in schedule_pieces(segment, start, end, fps, box):
            crop = _crop_for_media(p_crop, source, media)
            key = "qc_" + source["id"] + "_" + "_".join(str(int(v)) for v in crop)
            src_frames = load_thumbs(media, work / "cache", key, crop=tuple(crop), fps=pull)
            for frame in _sample_frames(p_start, p_end, 3):
                src_index = frame + offset
                if frame >= len(out_frames) or src_index < 0 or src_index >= len(src_frames):
                    continue
                out_norm = normalize(out_frames[frame : frame + 1])
                src_norm = normalize(src_frames[src_index : src_index + 1])
                scores.append(float(np.dot(out_norm[0], src_norm[0])))
    return scores


def _crop_for_media(crop: list, source: dict, media: str) -> list[int]:
    """Scale a render-file crop onto the file we actually thumbnail."""
    info = probe_media(media)
    src_w = int(source.get("width") or info["width"] or 1)
    src_h = int(source.get("height") or info["height"] or 1)
    media_w = int(info["width"] or src_w)
    media_h = int(info["height"] or src_h)
    if media_w == src_w and media_h == src_h:
        return [int(round(v)) for v in crop]
    sx = media_w / src_w
    sy = media_h / src_h
    return [
        int(round(crop[0] * sx)),
        int(round(crop[1] * sy)),
        max(2, int(round(crop[2] * sx))),
        max(2, int(round(crop[3] * sy))),
    ]


def _sample_frames(start: int, end: int, count: int) -> list[int]:
    if end - start < 3:
        return [start]
    span = end - start - 1
    return [start + int(span * (index + 1) / (count + 1)) for index in range(count)]


def _sharp_ratio(project, work, picture, segment, limit: int | None = None) -> float | None:
    source = _source(project, segment.get("src"))
    if not source:
        return None
    end = int(segment.get("frame_out") or 1)
    if limit is not None:
        end = min(end, limit)
    frame = _sample_frames(int(segment.get("frame_in") or 0), end, 1)
    if not frame:
        return None
    index = frame[0]
    offset = int(round(float(segment.get("match_offset_frames") or 0)))
    out = segment.get("out_size") or [64, 36]
    out_gray = _one_gray(picture, index, None, int(out[0]), int(out[1]))
    media = source.get("match_path") or source["local_path"]
    box = (int(project["size"][0]), int(project["video_h"]))
    used = crop_at(segment, index, float(project["fps"]), box) or segment["crop"]
    if segment.get("crop_schedule"):
        out = [box[0], box[1]]
        out_gray = _one_gray(picture, index, None, int(out[0]), int(out[1]))
    crop = _crop_for_media(used, source, media)
    src_gray = _one_gray(media, index + offset, crop, int(out[0]), int(out[1]))
    src_var = _lap_var(src_gray)
    if src_var < 1.0:
        return None
    return _lap_var(out_gray) / src_var


def _lap_var(gray: np.ndarray) -> float:
    image = gray.astype(np.float32)
    if image.shape[0] < 3 or image.shape[1] < 3:
        return 0.0
    center = image[1:-1, 1:-1]
    lap = image[:-2, 1:-1] + image[2:, 1:-1] + image[1:-1, :-2] + image[1:-1, 2:]
    lap = lap - 4.0 * center
    return float(lap.var())


def _one_gray(
    path: Path | str,
    frame: int,
    crop: list | None,
    width: int,
    height: int,
    fps: float = 30.0,
) -> np.ndarray:
    """One gray frame via a fast seek. Used for sharpness and the review sheet."""
    import subprocess

    filters: list[str] = []
    if crop is not None:
        x_pos, y_pos, crop_w, crop_h = [int(v) for v in crop]
        filters.append(f"crop={crop_w}:{crop_h}:{x_pos}:{y_pos}")
    filters.append(f"scale={max(2, width)}:{max(2, height)}:flags=area")
    filters.append("format=gray")
    proc = subprocess.run(
        [
            "nice", "-n", "10", "ffmpeg", "-v", "error",
            "-ss", f"{max(0.0, frame / fps):.3f}",
            "-i", str(path),
            "-frames:v", "1",
            "-vf", ",".join(filters),
            "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
        ],
        check=False,
        capture_output=True,
    )
    need = max(2, width) * max(2, height)
    if proc.returncode != 0 or len(proc.stdout) < need:
        raise RuntimeError(f"frame {frame} missing in {path}")
    return np.frombuffer(proc.stdout[:need], dtype=np.uint8).reshape(max(2, height), max(2, width))


def _gray_movie(path: Path) -> np.ndarray:
    raw = decode_gray_frames(path, width=32, height=18)
    frame_bytes = 32 * 18
    count = len(raw) // frame_bytes
    return np.frombuffer(raw[: count * frame_bytes], dtype=np.uint8).reshape(count, 18, 32)


def _motion_spans(project: dict) -> list[tuple[int, int]]:
    spans = []
    for segment in project["segments"]:
        if segment.get("layout") == "still" or segment.get("fill") == "starfield":
            continue
        if segment.get("frame_in") is None:
            continue
        spans.append((int(segment["frame_in"]), int(segment["frame_out"])))
    return spans


def _span_overlaps(start: int, end: int, spans: list[tuple[int, int]]) -> bool:
    return any(start < stop and end > begin for begin, stop in spans)


def _fade_window(project: dict, key: str) -> tuple[float, float] | None:
    fade = (project.get("template_data") or {}).get(key) or {}
    start = fade.get("at")
    dur = float(fade.get("dur") or 0.0)
    if start is None or dur <= 0:
        return None
    return float(start), float(start) + dur


def _run_is_fade(project: dict, start: int, end: int) -> bool:
    """True when this duplicate run is the designed star or black dissolve."""
    fps = float(project["fps"])
    t0 = start / fps
    t1 = max(t0, (end - 1) / fps)
    stars = _fade_window(project, "fade_stars")
    if stars and stars[0] <= t0 and t1 < stars[1] + 1.0 / fps:
        return True
    black = _fade_window(project, "fade_black")
    # Black holds after its duration, through the last frame.
    return bool(black and t0 >= black[0])


# A run this long is a hold, not a 32x18 tie. Half a shot of holds is one too.
_LONG_DUP = 12
_DUP_COVERAGE = 0.5
_MOTION_MAD = 2.0


def _motion_dup_problems(
    project: dict, runs: list[tuple[int, int]]
) -> list[str]:
    """Dup ranges whose source crop actually changed.

    Held cards (the fix still, the Israel still) repeat in the output and
    in the source, so they are not failures. A shot that repeats while its
    source keeps changing is a failure, including when the repeats are short
    but they cover most of the shot.
    """
    problems: list[str] = []
    for start, end in runs:
        if end - start < _LONG_DUP:
            continue
        if _range_moves(project, start, end - 1):
            problems.append(f"duplicated frames {start}-{end}")
    for segment in project["segments"]:
        if segment.get("frame_in") is None:
            continue
        begin = int(segment["frame_in"])
        stop = int(segment["frame_out"])
        length = stop - begin
        if length < _LONG_DUP:
            continue
        covered = _covered_frames(runs, begin, stop)
        if covered / length < _DUP_COVERAGE:
            continue
        left = begin + length // 5
        right = begin + 4 * length // 5
        if right > left and _range_moves(project, left, right):
            problems.append(f"duplicated frames {begin}-{stop}")
    return problems


def _covered_frames(runs: list[tuple[int, int]], begin: int, stop: int) -> int:
    total = 0
    for start, end in runs:
        total += max(0, min(end, stop) - max(start, begin))
    return total


def _range_moves(project: dict, start: int, end: int) -> bool:
    """True when the source crop changes between two output frames."""
    if end <= start:
        return False
    segment = _segment_covering(project, start, end)
    if segment is None:
        return True
    if segment.get("layout") == "still" or segment.get("fill") == "starfield":
        return False
    source = _source(project, segment.get("src"))
    path = "" if not source else str(source.get("local_path") or "")
    if not path or not Path(path).is_file():
        return True
    return _source_mad(project, segment, path, start, end) > _MOTION_MAD


def _segment_covering(project: dict, start: int, end: int) -> dict | None:
    for segment in project["segments"]:
        if segment.get("frame_in") is None:
            continue
        if int(segment["frame_out"]) <= start or int(segment["frame_in"]) >= end:
            continue
        return segment
    return None


def _source_mad(
    project: dict, segment: dict, path: str, start: int, end: int
) -> float:
    fps = float(project["fps"])
    offset = int(round(float(segment.get("match_offset_frames") or 0)))
    crop = segment.get("crop")
    if not crop and segment.get("panels"):
        crop = (segment["panels"][0] or {}).get("crop")
    try:
        left = _gray_or_earlier(path, max(0, start + offset), crop, fps)
        right = _gray_or_earlier(path, max(0, end + offset), crop, fps)
    except RuntimeError:
        return _MOTION_MAD + 1.0
    delta = np.abs(left.astype(np.int16) - right.astype(np.int16))
    return float(delta.mean())


def _gray_or_earlier(path: str, frame: int, crop, fps: float) -> np.ndarray:
    """One small gray frame. A seek past the last packet steps back."""
    for delta in (0, 1, 2, 4):
        index = frame - delta
        if index < 0:
            break
        try:
            return _one_gray(path, index, crop, 32, 18, fps)
        except RuntimeError:
            continue
    raise RuntimeError(f"frame {frame} missing in {path}")


def _audio_ranges(project: dict) -> list[tuple[float, float, str, float]]:
    from studio.render.audio import _original_ranges

    return _original_ranges(project)


def _sync_lag_ms(
    output: Path,
    source: Path,
    out_t: float,
    src_t: float,
    dur: float,
) -> float | None:
    out_env = _envelope(output, out_t, dur)
    src_env = _envelope(source, src_t, dur)
    if out_env is None or src_env is None:
        return None
    count = min(len(out_env), len(src_env))
    if count < 400:
        return None
    left = out_env[:count]
    right = src_env[:count]
    if float(np.std(left)) < 1e-4 or float(np.std(right)) < 1e-4:
        return None
    max_lag = int(0.08 * 8000)
    best_lag = 0
    best = -1.0
    left = left - left.mean()
    right = right - right.mean()
    for lag in range(-max_lag, max_lag + 1, 4):
        if lag < 0:
            score = float(np.dot(left[-lag:], right[: count + lag]))
        elif lag > 0:
            score = float(np.dot(left[: count - lag], right[lag:]))
        else:
            score = float(np.dot(left, right))
        if score > best:
            best = score
            best_lag = lag
    denom = float(np.linalg.norm(left) * np.linalg.norm(right) + 1e-6)
    if best / denom < 0.08:
        return None
    return best_lag / 8000.0 * 1000.0


def _envelope(path: Path, start: float, dur: float) -> np.ndarray | None:
    import subprocess

    if start < 0:
        return None
    proc = subprocess.run(
        [
            "nice", "-n", "10", "ffmpeg", "-v", "error",
            "-ss", f"{start:.3f}",
            "-t", f"{dur:.3f}",
            "-i", str(path),
            "-ac", "1",
            "-ar", "48000",
            "-af", "highpass=f=8000,lowpass=f=16000,aresample=8000,aformat=sample_fmts=flt",
            "-f", "f32le",
            "pipe:1",
        ],
        check=False,
        capture_output=True,
    )
    if proc.returncode != 0 or len(proc.stdout) < 16:
        return None
    usable = len(proc.stdout) - (len(proc.stdout) % 4)
    samples = np.frombuffer(proc.stdout[:usable], dtype=np.float32).astype(np.float64)
    return np.abs(samples)


