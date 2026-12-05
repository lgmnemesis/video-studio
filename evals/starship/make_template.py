"""Build evals/starship/starship.json from the seed segment table.

Imports the seed module read-only. Does not write under /workspace/starship-edit.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path


def _load_seed():
    spec = importlib.util.spec_from_file_location(
        "seed_render",
        "/workspace/starship-edit/render.py",
    )
    if spec is None or spec.loader is None:
        raise RuntimeError("seed render.py is missing")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _stat(raw):
    if not raw:
        return None
    kind = raw[0]
    if kind == "engines":
        return {
            "kind": "count",
            "target": raw[1],
            "label": raw[2],
            "delay": raw[3],
            "dur": raw[4],
        }
    if kind == "text":
        return {
            "kind": "text",
            "value": raw[1],
            "label": raw[2],
            "delay": raw[3],
            "dur": raw[4],
        }
    if kind == "speed":
        return {
            "kind": "speed",
            "target": raw[1],
            "label": raw[2],
            "delay": raw[3],
            "dur": raw[4],
        }
    if kind == "dual":
        items = []
        for target, label, delay, dur in raw[1]:
            items.append({"target": target, "label": label, "delay": delay, "dur": dur})
        return {"kind": "dual", "items": items}
    return None


def _segment(seed_row, frame_in, frame_out, layout, audio, no_original, reason, **extra):
    body = {
        "id": extra.get("id") or seed_row["id"],
        "frame_in": frame_in,
        "frame_out": frame_out,
        "layout": layout,
        "audio": audio,
        "title": seed_row.get("title") or "",
        "lines": list(seed_row.get("lines") or []),
        "credit": seed_row.get("credit") or "",
        "stat": _stat(seed_row.get("stat")),
        "stage": seed_row.get("stage"),
        "no_original": no_original,
        "no_original_reason": reason,
    }
    body.update({key: value for key, value in extra.items() if key != "id"})
    return body


def build() -> dict:
    seed = _load_seed()
    by_id = {row["id"]: row for row in seed.SEGMENTS}
    intro = by_id["intro"]
    ret = by_id["return"]
    subs = ret["sub"]
    part2 = [
        (
            "approach",
            2940,
            3830,
            "split",
            "הגישה האחרונה למגדל בסטארבייס",
            ["כ־22.5 שעות אחרי ההמראה"],
        ),
        (
            "flip",
            3830,
            4196,
            "full",
            "היפוך לאנכי ובערת הנחיתה",
            ["המנועים מאטים את החללית לריחוף"],
        ),
        ("catch", 4196, 4406, "full", "תפיסה!", ["זרועות המגדל (Mechazilla) תפסו את החללית"]),
        (
            "first",
            4406,
            4906,
            "full",
            "התפיסה הראשונה",
            [
                "התפיסה הראשונה אי פעם של שלב עליון של סטארשיפ",
                "כ־23:20 שעון ישראל",
            ],
        ),
    ]
    segments = [
        _segment(
            intro,
            0,
            106,
            "still",
            "music",
            True,
            "intro graphic, no footage",
            fill="starfield",
        ),
        _segment(by_id["liftoff"], 106, 466, "land", "music", False, ""),
        _segment(by_id["sep"], 466, 726, "land", "music", False, ""),
        _segment(by_id["no_catch"], 726, 1079, "land", "music", False, ""),
        _segment(
            by_id["fts"],
            1079,
            1440,
            "portrait",
            "music",
            True,
            "shore view, credited to Pedro Ascenbell",
        ),
        _segment(
            by_id["fix"],
            1440,
            1588,
            "land",
            "music",
            True,
            "booster-over-sea still, no SpaceX original",
        ),
        _segment(by_id["orbit"], 1588, 1932, "land", "music", False, ""),
        _segment(
            by_id["israel"],
            1932,
            2248,
            "land",
            "music",
            True,
            "Israel still from the recap, no separate original",
        ),
        _segment(
            ret,
            2248,
            2479,
            "land",
            "music",
            False,
            "",
            id="return_go",
            lines=list(subs[0][2]),
            stat=None,
        ),
        _segment(
            ret,
            2479,
            2716,
            "land",
            "music",
            False,
            "",
            id="return_burn",
            lines=list(subs[1][2]),
            stat=None,
        ),
        _segment(
            ret,
            2716,
            2940,
            "land",
            "music",
            False,
            "",
            id="return_entry",
            lines=list(subs[2][2]),
            stat=_stat(subs[2][3]),
        ),
    ]
    # v3's part-2 framing (render_p2.full_crop_for, bottom capped above the HUD at
    # y=868), in 1080p coordinates. Plan scales it to the 4K source; every crop
    # stays a downscale after the cover fit.
    full_schedule = [
        {"from": 127.533, "to": 141.0, "crop": [0, 90, 1920, 778]},
        {"from": 141.0, "to": 141.8, "crop": [0, 272, 1920, 596]},
        {"from": 141.8, "to": 146.733, "crop": [0, 280, 1920, 588]},
        {"from": 146.733, "to": 148.6, "crop": [0, 272, 1920, 596]},
        {"from": 148.6, "to": 158.9, "crop": [0, 188, 1920, 680]},
        {"from": 158.9, "to": 163.6, "crop": [0, 90, 1920, 778]},
    ]
    for seg_id, start, end, layout, title, lines in part2:
        segments.append(
            {
                "id": seg_id,
                "frame_in": start,
                "frame_out": end,
                "layout": layout,
                "audio": "original",
                "title": title,
                "lines": lines,
                "credit": "",
                "stat": None,
                "stage": 5,
                "no_original": False,
                "no_original_reason": "",
                **({"crop_schedule": full_schedule} if layout == "full" else {}),
            }
        )
    return {
        "name": "starship-f15",
        "fps": 30,
        "aspect": "16:9",
        "size": [1920, 1080],
        "video_h": 850,
        "through_line": "6-stage progress bar",
        "show_progress_from": 3.4,
        "stages": list(seed.STAGES),
        "stage_rules": [
            {"stage": 0, "active_at": 3.5, "done_at": 15.4},
            {"stage": 1, "active_at": 15.7, "done_at": 23.9},
            {"stage": 2, "active_at": 53.2, "done_at": 53.8},
            {"stage": 3, "active_at": 54.6, "done_at": 55.4},
            {"stage": 4, "failed_at": 24.6},
            {"stage": 5, "active_at": 75.1, "done_at": 140.0},
        ],
        "progress_gaps": [[97.55, 98.0]],
        "fade_stars": {"at": 97.45, "dur": 0.55},
        "fade_black": {"at": 162.9, "dur": 0.6},
        "endcard": {"seconds": 0},
        "intro": {
            "at": 0.0,
            "to": 3.15,
            "rule": {"y": 560, "w": 220, "delay": 0.35},
            "items": [
                {
                    "he": "ניסוי סטארשיפ",
                    "y": 300,
                    "size": 52,
                    "weight": 500,
                    "delay": 0.15,
                    "color": "cream",
                },
                {
                    "text": "15",
                    "y": 360,
                    "size": 200,
                    "weight": 800,
                    "delay": 0.40,
                    "color": "gold",
                },
                {
                    "he": "מההמראה ועד התפיסה",
                    "y": 590,
                    "size": 40,
                    "weight": 500,
                    "delay": 0.65,
                    "color": "cream",
                },
                {
                    "text": "14.11",
                    "y": 655,
                    "size": 32,
                    "weight": 400,
                    "delay": 0.85,
                    "color": "dim",
                },
            ],
        },
        "closing": {
            "at": 162.9,
            "to": 163.53,
            "lines": [
                {
                    "he": "על בסיס עריכה של " + seed.ltr_isolate("@future_is_space"),
                    "size": 40,
                    "weight": 500,
                    "color": "cream",
                    "step": 70,
                },
                {"he": "וידאו: SpaceX", "size": 32, "weight": 400, "color": "dim", "step": 56},
            ],
        },
        "music": {
            "file": "song.mp3",
            "start_s": 2.9,
            "duck_db": -16,
            "duck_at": 98.0,
            "fade_in_s": 1.5,
            "fade_out_s": 3.0,
            "lufs": -14.0,
            "true_peak": -1.0,
            # The catch is the key moment: the song's drop lands there in drop_aligned.
            "key_moment_s": 139.867,
            "key_moment_segment": "catch",
            "versions": ["music_from_start", "drop_aligned"],
        },
        "segments": segments,
    }


def main() -> None:
    payload = build()
    dest = Path(__file__).with_name("starship.json")
    dest.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(dest)


if __name__ == "__main__":
    main()
