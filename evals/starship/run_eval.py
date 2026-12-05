"""Rebuild the Starship highlight through the tool registry.

Usage: studio eval starship [--max-seconds N] [--project PATH]
"""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

import studio.tools  # noqa: F401
from studio.paths import PROJECTS_ROOT
from studio.registry import call_tool
from studio.render.audio import _measure

HERE = Path(__file__).resolve().parent
REFERENCE = Path("/workspace/starship-edit/final_v3.mp4")
EXPECTED = {
    "liftoff": 300,
    "sep": -345,
    "no_catch": 600,
    "orbit": -1584,
    "return_go": 1577,
    "return_burn": -2385,
    "return_entry": -2716,
    "approach": -2281,
    "flip": -2281,
    "catch": -2281,
    "first": -2281,
}
COMPARE_AT = [10, 20, 40, 60, 80, 105, 120, 140, 150, 155]


def _call(name: str, args: dict) -> dict:
    started = time.perf_counter()
    result = call_tool(name, args)
    result["_seconds"] = round(time.perf_counter() - started, 2)
    return result


def _require(result: dict, step: str) -> dict:
    if not result.get("ok", False):
        raise RuntimeError(f"{step} failed: {result.get('error') or result.get('reasons')}")
    return result


def _reset_project(project_dir: Path) -> None:
    """Clear the project but keep the thumbnail cache so a rerun stays fast."""
    cache = project_dir / "cache"
    hold = project_dir.parent / f".{project_dir.name}-cache"
    if hold.exists():
        shutil.rmtree(hold)
    moved = False
    if cache.is_dir():
        shutil.move(str(cache), str(hold))
        moved = True
    if project_dir.exists():
        shutil.rmtree(project_dir)
    project_dir.mkdir(parents=True, exist_ok=True)
    if moved:
        shutil.move(str(hold), str(project_dir / "cache"))


def run(max_seconds: float | None = None, project: str | None = None) -> int:
    """Run the highlight pipeline. Returns 0 when a final export is written."""
    project_dir = Path(project) if project else PROJECTS_ROOT / "starship-f15"
    _reset_project(project_dir)
    log_path = project_dir / "eval.log"
    steps: list[dict[str, Any]] = []
    base = {"project": str(project_dir), "simulated": True}
    try:
        steps.append(
            _step(
                "fetch_source",
                {**base, "role": "reference", "x_post": _xpost(), "id": project_dir.name},
            )
        )
        steps.append(_step("probe_quality", base))
        candidates = json.loads((HERE / "candidates.json").read_text(encoding="utf-8"))
        steps.append(
            _step(
                "trace_original",
                {
                    **base,
                    "candidate_file": candidates["candidate_file"],
                    "local_dir": candidates["local_dir"],
                    "step": 8,
                },
            )
        )
        # Step 1. A step of 2 moves return_entry's median from -2716 to -2717.
        match_args = {**base, "window": 45, "step": 1, "row0": 3, "row1": 26}
        steps.append(_step("match_frames", match_args))
        steps.append(_step("plan_card", {**base, "template": str(HERE / "starship.json")}))
        # Plan copies shot offsets. Refine each segment once the timeline exists.
        steps.append(_step("match_frames", match_args))
        steps.append(_step("approve", {**base}))
        pre = _step(
            "qc_report",
            {**base, "target": "draft", "phase": "pre", "max_seconds": max_seconds},
        )
        steps.append(pre)
        draft_args = {**base, "draft": True, "max_seconds": max_seconds}
        draft = _call("export", draft_args)
        steps.append({"tool": "export_draft", **_brief(draft)})
        if draft.get("blocked") and not draft.get("ok"):
            draft = _call("export", {**draft_args, "force": True})
            steps.append({"tool": "export_draft_forced", **_brief(draft)})
        # The owner's second touchpoint. Simulated here; a real run logs it only
        # after he accepts the draft, via plan_card action approve_export.
        steps.append(_step("approve_export", {**base}))
        final = None
        if max_seconds is None:
            final = _call("export", {**base, "draft": False, "all_versions": True})
            steps.append({"tool": "export", **_brief(final)})
        summary = _summarize(project_dir, steps, draft, final, max_seconds)
    except Exception as exc:  # noqa: BLE001 — the eval log must record the crash
        summary = {"ok": False, "error": f"{type(exc).__name__}: {exc}", "steps": steps}
        log_path.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        return 1
    log_path.write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    blocked = bool(summary.get("export_blocked"))
    return 1 if blocked and max_seconds is None else 0


def _xpost() -> dict:
    return json.loads((HERE / "x_post.json").read_text(encoding="utf-8"))


def _step(name: str, args: dict) -> dict:
    result = _require(_call(name, args), name)
    return {"tool": name, **_brief(result)}


def _brief(result: dict) -> dict:
    keep = {
        key: result.get(key)
        for key in (
            "ok",
            "blocked",
            "forced",
            "qc_failed",
            "reasons",
            "source_id",
            "exports",
            "drive_upload_requested",
            "_seconds",
            "shots",
        )
        if key in result
    }
    if "checks" in result and isinstance(result["checks"], dict):
        keep["checks"] = {
            name: {"pass": item.get("pass"), "reason": item.get("reason")}
            for name, item in result["checks"].items()
        }
    return keep


def _summarize(project_dir, steps, draft, final, max_seconds) -> dict:
    project = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    offsets = {
        segment["id"]: segment.get("match_offset_frames")
        for segment in project["segments"]
    }
    offset_delta = {
        seg_id: None if offsets.get(seg_id) is None else int(offsets[seg_id]) - expected
        for seg_id, expected in EXPECTED.items()
    }
    compare = {}
    export_path = _first_export(final) or _first_export(draft)
    if export_path and max_seconds is None and REFERENCE.is_file():
        compare = _compare(Path(export_path), project_dir / "compare")
    qc = _latest_qc(project, "export") or _latest_qc(project, "draft")
    return {
        "ok": True,
        "project": str(project_dir),
        "export_blocked": bool(final and final.get("blocked")),
        "draft_blocked": bool(draft and draft.get("blocked") and not draft.get("ok")),
        "exports": (final or draft or {}).get("exports"),
        "drive_upload_requested": (final or {}).get("drive_upload_requested"),
        "offsets": offsets,
        "offset_delta_vs_p1_hq": offset_delta,
        "catch_note": "stored offset is the audio pull -2281; visual match was -2277",
        "his_time": project.get("his_time"),
        "qc": qc,
        "compare": compare,
        "steps": steps,
    }


def _first_export(result: dict | None) -> str | None:
    if not result:
        return None
    exports = result.get("exports") or []
    return exports[0] if exports else None


def _latest_qc(project: dict, target: str) -> dict | None:
    runs = [
        run
        for run in project["qc"]["runs"]
        if run.get("target") == target and run.get("phase") == "post"
    ]
    if not runs:
        runs = [run for run in project["qc"]["runs"] if run.get("target") == target]
    if not runs:
        return None
    run = runs[-1]
    return {
        "target": run["target"],
        "phase": run["phase"],
        "passed": run["passed"],
        "checks": {
            name: {"pass": item["pass"], "reason": item["reason"], "value": item["value"]}
            for name, item in run["checks"].items()
        },
    }


def _compare(ours: Path, dest: Path) -> dict:
    dest.mkdir(parents=True, exist_ok=True)
    ours_info = _ffprobe(ours)
    ref_info = _ffprobe(REFERENCE)
    rows = []
    for stamp in COMPARE_AT:
        left = dest / f"ours_{stamp:03d}.png"
        right = dest / f"ref_{stamp:03d}.png"
        if not _grab(ours, stamp, left) or not _grab(REFERENCE, stamp, right):
            rows.append({"t": stamp, "error": "grab failed"})
            continue
        a = np.asarray(Image.open(left).convert("RGB"))
        b = np.asarray(Image.open(right).convert("RGB"))
        if a.shape != b.shape:
            b_img = Image.open(right).convert("RGB").resize((a.shape[1], a.shape[0]))
            b = np.asarray(b_img)
        score = _psnr(a, b)
        side = Image.new("RGB", (a.shape[1] * 2 + 4, a.shape[0]), (0, 0, 0))
        side.paste(Image.fromarray(a), (0, 0))
        side.paste(Image.fromarray(b), (a.shape[1] + 4, 0))
        side_path = dest / f"side_{stamp:03d}.jpg"
        side.save(side_path, quality=80)
        rows.append({"t": stamp, "psnr": round(score, 2), "side": str(side_path)})
    try:
        ours_loud = _measure(ours)
        ref_loud = _measure(REFERENCE)
    except Exception as exc:  # noqa: BLE001
        ours_loud = {"error": str(exc)}
        ref_loud = {}
    return {
        "ours": ours_info,
        "reference": ref_info,
        "psnr": rows,
        "loudness_ours": ours_loud,
        "loudness_reference": ref_loud,
    }


def _psnr(left: np.ndarray, right: np.ndarray) -> float:
    mse = float(np.mean((left.astype(np.float64) - right.astype(np.float64)) ** 2))
    if mse < 1e-9:
        return 99.0
    return 10.0 * np.log10((255.0 ** 2) / mse)


def _grab(path: Path, seconds: float, dest: Path) -> bool:
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-ss", str(seconds),
            "-i", str(path),
            "-frames:v", "1",
            str(dest),
        ],
        check=False,
        capture_output=True,
    )
    return proc.returncode == 0 and dest.is_file()


def _ffprobe(path: Path) -> dict:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error",
            "-show_entries",
            "format=duration:stream=codec_type,nb_frames,width,height,avg_frame_rate",
            "-of", "json",
            str(path),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    if proc.returncode != 0:
        return {"error": proc.stderr[-400:]}
    return json.loads(proc.stdout or "{}")


def main(argv: list[str] | None = None) -> int:
    """CLI entry. ``--max-seconds`` clips the draft render and its QC."""
    import argparse

    parser = argparse.ArgumentParser(prog="python -m evals.starship.run_eval")
    parser.add_argument("--max-seconds", type=float, default=None)
    parser.add_argument("--project", default=None)
    args = parser.parse_args(argv)
    return run(max_seconds=args.max_seconds, project=args.project)


if __name__ == "__main__":
    raise SystemExit(main())
