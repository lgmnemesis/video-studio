"""Plan card text, edits, and the downscale refusals."""

import json

import studio.tools  # noqa: F401
from studio.project import new_project, save_project
from studio.registry import call_tool


def _project(tmp_path, template: dict) -> str:
    path = tmp_path / "plan"
    save_project(path, new_project("plan"))
    template_path = tmp_path / "template.json"
    template_path.write_text(json.dumps(template), encoding="utf-8")
    result = call_tool(
        "plan_card",
        {"project": str(path), "template": str(template_path)},
    )
    assert result["ok"], result
    return str(path)


def _template() -> dict:
    return {
        "name": "highlight",
        "fps": 30,
        "aspect": "16:9",
        "size": [320, 180],
        "video_h": 140,
        "through_line": "6-stage progress bar",
        "stages": ["המראה"],
        "music": {
            "file": "song.mp3",
            "duck_db": -16,
            "duck_at": 98,
            "versions": ["music_from_start", "drop_aligned"],
        },
        "segments": [
            {
                "id": "g2",
                "frame_in": 0,
                "frame_out": 30,
                "layout": "still",
                "fill": "starfield",
                "title": "שלום",
                "lines": ["עולם"],
                "no_original": True,
                "no_original_reason": "intro graphic",
            },
            {
                "id": "g3",
                "frame_in": 30,
                "frame_out": 60,
                "layout": "land",
                "title": "המראה",
                "no_original": True,
                "no_original_reason": "kept as-is",
            },
        ],
    }


def test_card_has_the_required_parts(tmp_path) -> None:
    path = _project(tmp_path, _template())
    result = call_tool("plan_card", {"project": path})
    text = result["markdown"]
    assert "Ducking only, no stem separation." in text
    assert "swappable" in text
    assert "progress" in text
    assert "music_from_start" in text
    assert "drop_aligned" in text
    assert "No original" in text
    assert "Low bitrate" in text
    assert "שלום" in text or "המראה" in text
    assert result["buttons"] == [{"id": "approve"}, {"id": "edit"}]


def test_apply_edits_text_and_json(tmp_path) -> None:
    path = _project(tmp_path, _template())
    ducked = call_tool("apply_edits", {"project": path, "text": "duck -12 at 1:38"})
    assert ducked["ok"], ducked
    assert ducked["card"]["duck_db"] == -12
    assert ducked["card"]["duck_at"] == 98
    titled = call_tool("apply_edits", {"project": path, "text": "caption g2: בדיקה"})
    assert "בדיקה" in titled["markdown"]
    patched = call_tool(
        "apply_edits",
        {"project": path, "edits": {"segments": {"g3": {"out": 2.5}}}},
    )
    assert patched["ok"], patched
    row = next(item for item in patched["card"]["segments"] if item["id"] == "g3")
    assert row["ref"][1].startswith("0:02")
    dropped = call_tool("apply_edits", {"project": path, "text": "drop segment g3"})
    ids = [item["id"] for item in dropped["card"]["segments"]]
    assert "g3" not in ids


def test_reframe_refuses_upscale(tmp_path) -> None:
    path = tmp_path / "crop"
    project = new_project("crop")
    project["segments"] = [
        {
            "id": "g1",
            "src": "",
            "ref_in": 0,
            "ref_out": 1,
            "layout": "land",
            "audio": "music",
            "crop": [0, 0, 80, 40],
            "out_size": [40, 20],
        }
    ]
    save_project(path, project)
    result = call_tool(
        "reframe",
        {"project": str(path), "segment": "g1", "crop": [0, 0, 80, 40], "out_size": [160, 80]},
    )
    assert result["ok"] is False
    assert "upscale" in result["error"]


def test_zoom_refuses_upscale(tmp_path) -> None:
    path = tmp_path / "zoom"
    project = new_project("zoom")
    project["segments"] = [
        {
            "id": "g1",
            "src": "",
            "ref_in": 0,
            "ref_out": 1,
            "layout": "land",
            "audio": "music",
            "crop": [0, 0, 100, 80],
            "out_size": [100, 80],
            "zoom": {"start": 1, "end": 1, "ease": "linear"},
        }
    ]
    save_project(path, project)
    result = call_tool(
        "zoom",
        {"project": str(path), "segment": "g1", "start": 1, "end": 2},
    )
    assert result["ok"] is False
    assert "upscale" in result["error"]


def test_fetch_picks_highest_bitrate(tmp_path) -> None:
    low = tmp_path / "low.mp4"
    high = tmp_path / "high.mp4"
    low.write_bytes(b"low")
    high.write_bytes(b"high")
    project = tmp_path / "fetch"
    x_post = {
        "id": "99",
        "handle": "future_is_space",
        "owner": "future_is_space",
        "url": "https://x.com/future_is_space/status/99",
        "text": "recap",
        "credit": "על בסיס עריכה של @future_is_space",
        "variants": [
            {"bit_rate": 1000, "content_type": "video/mp4", "url": "http://example.test/low.mp4"},
            {"bit_rate": 9000, "content_type": "video/mp4", "url": "http://example.test/high.mp4"},
        ],
        "local_files": {
            "http://example.test/low.mp4": str(low),
            "http://example.test/high.mp4": str(high),
        },
    }
    result = call_tool(
        "fetch_source",
        {"project": str(project), "id": "fetch", "role": "reference", "x_post": x_post},
    )
    assert result["ok"], result
    assert result["local_path"] == str(high)
    assert "future_is_space" in result["credit"]
    assert result["owner"] == "future_is_space"
