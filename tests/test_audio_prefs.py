"""The owner's locked audio prefs: clip sound, drop on the key moment, credits."""

from __future__ import annotations

from studio.render.levels import (
    audio_note,
    clip_sound,
    db_to_gain,
    drop_on_timeline,
    gain_at,
    key_moment,
    music_gain_points,
)
from studio.tools.plan import build_card


def _project() -> dict:
    sources = [
        {"id": "ref", "role": "reference", "local_path": "/r.mp4", "has_audio": True,
         "credit": "על בסיס עריכה של @x"},
        {"id": "o1", "role": "original", "local_path": "/a.mp4", "has_audio": True,
         "owner": "SpaceX", "credit": "וידאו: SpaceX"},
        {"id": "o2", "role": "original", "local_path": "/b.mp4", "has_audio": True,
         "owner": "SpaceX", "credit": "וידאו: SpaceX"},
    ]
    segments = [
        {"id": "a", "src": "o1", "frame_in": 0, "frame_out": 300, "audio": "music",
         "title": "המראה"},
        {"id": "b", "src": "ref", "frame_in": 300, "frame_out": 600, "audio": "music",
         "no_original": True, "no_original_reason": "still", "title": "תמונה"},
        {"id": "catch", "src": "o2", "frame_in": 600, "frame_out": 1200,
         "audio": "original", "title": "תפיסה!"},
    ]
    return {
        "id": "t", "template": "highlight", "aspect": "16:9", "fps": 30,
        "sources": sources, "segments": segments, "captions": [],
        "template_data": {"name": "t", "through_line": "6-stage progress bar"},
        "plan": {"status": "draft"},
        "music": {
            "file": "", "start_s": 0.0, "duck_db": -16, "duck_at": 20.0,
            "drop_s": 50.0, "key_moment_segment": "catch",
            "versions": ["music_from_start", "drop_aligned"],
        },
    }


def test_every_original_keeps_its_sound_and_recap_segments_say_why() -> None:
    project = _project()
    by_id = {seg["id"]: seg for seg in project["segments"]}
    assert clip_sound(project, by_id["a"]) is True
    assert clip_sound(project, by_id["catch"]) is True
    assert clip_sound(project, by_id["b"]) is False
    assert "soundtrack" in audio_note(project, by_id["b"])


def test_drop_lands_on_the_key_moment_and_is_not_ducked() -> None:
    project = _project()
    assert key_moment(project) == 20.0
    landing = drop_on_timeline(project, "drop_aligned")
    assert abs(landing - 20.0) < 1e-6
    points = music_gain_points(project, "drop_aligned", 40.0)
    assert abs(gain_at(points, 21.0) - 1.0) < 1e-6
    assert gain_at(points, 30.0) < db_to_gain(-15.0)
    assert abs(gain_at(points, 5.0) - db_to_gain(-8.0)) < 1e-6
    assert abs(gain_at(points, 15.0) - 1.0) < 1e-6
    flat = music_gain_points(project, "music_from_start", 40.0)
    assert gain_at(flat, 21.0) < db_to_gain(-15.0)


def test_card_reports_drop_on_the_video_timeline() -> None:
    card, markdown = build_card(_project())
    landing = card["drop_landing"]["drop_aligned"]
    assert landing["inside_video"] is True
    assert 0.0 <= landing["lands_at_s"] <= card["duration_s"]
    assert "song drop 0:50.0, lands at 0:20.0" in markdown
    assert len(markdown.splitlines()) <= 13


def test_card_credits_are_deduplicated() -> None:
    card, markdown = build_card(_project())
    assert card["credits"].count("וידאו: SpaceX") == 1
    assert markdown.count("וידאו: SpaceX") == 1


def test_credits_md_has_one_line_per_credit(tmp_path) -> None:
    from studio.tools.deliver import write_credits

    project = _project()
    _, md_path = write_credits(project, tmp_path)
    text = md_path.read_text(encoding="utf-8")
    assert text.count("וידאו: SpaceX") == 1


def test_crop_schedule_pieces_are_downscale_and_cover_the_segment() -> None:
    from studio.geometry import schedule_pieces

    segment = {
        "crop": [0, 36, 3840, 1700],
        "out_size": [1920, 850],
        "crop_schedule": [
            {"from": 1.0, "to": 2.0, "crop": [0, 544, 3840, 1192]},
            {"from": 2.0, "to": 3.0, "crop": [0, 180, 3840, 1556]},
        ],
    }
    pieces = schedule_pieces(segment, 0, 120, 30.0, (1920, 850))
    assert [p[:2] for p in pieces] == [(0, 30), (30, 60), (60, 90), (90, 120)]
    for _start, _end, crop, out in pieces:
        assert out[0] <= crop[2] and out[1] <= crop[3]
        assert abs(crop[2] / crop[3] - 1920 / 850) < 0.01
    assert pieces[0][2] == pieces[3][2] == [0, 36, 3840, 1700]
