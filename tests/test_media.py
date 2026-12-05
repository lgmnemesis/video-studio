"""Matching, loudness, and frame-count checks on tiny synthetic media."""

import shutil
import subprocess
from pathlib import Path

import numpy as np

import studio.tools  # noqa: F401
from studio.project import new_project, save_project
from studio.qc_run import check_frames, check_loudness, duplicate_runs
from studio.registry import call_tool
from studio.render.audio import loudnorm_file


def _ffmpeg(args: list[str]) -> None:
    proc = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", *args],
        check=False,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")[-500:]


def _testsrc(path: Path, start: int, count: int) -> None:
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30:duration=5",
            "-vf", f"trim=start_frame={start}:end_frame={start + count},setpts=PTS-STARTPTS",
            "-frames:v", str(count),
            "-pix_fmt", "yuv420p",
            str(path),
        ]
    )


def test_match_recovers_offset_and_flags_drift(tmp_path) -> None:
    ref = tmp_path / "ref.mp4"
    src = tmp_path / "src.mp4"
    _testsrc(ref, 0, 60)
    _testsrc(src, 10, 50)
    project_dir = tmp_path / "match"
    project = new_project("match")
    project["sources"] = [
        {
            "id": "ref",
            "kind": "file",
            "role": "reference",
            "local_path": str(ref),
            "owner": "lab",
            "credit": "lab",
            "width": 320,
            "height": 180,
            "fps": 30,
            "fps_kind": "30",
        },
        {
            "id": "src",
            "kind": "file",
            "role": "original",
            "local_path": str(src),
            "owner": "lab",
            "credit": "lab",
            "width": 320,
            "height": 180,
            "fps": 30,
            "fps_kind": "30",
        },
    ]
    project["segments"] = [
        {
            "id": "shot",
            "src": "src",
            "ref_in": 10 / 30,
            "ref_out": 40 / 30,
            "frame_in": 10,
            "frame_out": 40,
            "layout": "land",
            "audio": "music",
            "no_original": False,
            "match_offset_frames": None,
        }
    ]
    save_project(project_dir, project)
    found = call_tool(
        "match_frames",
        {"project": str(project_dir), "window": 30, "step": 2, "row0": 0, "row1": 36},
    )
    assert found["ok"], found
    loaded = json_project(project_dir)
    segment = loaded["segments"][0]
    assert segment["match_offset_frames"] == -10
    assert segment["drift"] is False

    drift_src = tmp_path / "drift.mp4"
    part_a = tmp_path / "a.mp4"
    part_b = tmp_path / "b.mp4"
    # First half matches the reference. The second half is a different picture.
    # A 10-frame testsrc slide still correlates inside the hold margin, so the
    # jump is 40 frames: enough for the thumbnail NCC to call it drift.
    _testsrc(part_a, 0, 30)
    _testsrc(part_b, 70, 30)
    listing = tmp_path / "list.txt"
    listing.write_text(f"file '{part_a}'\nfile '{part_b}'\n", encoding="utf-8")
    _ffmpeg(["-f", "concat", "-safe", "0", "-i", str(listing), "-c", "copy", str(drift_src)])
    loaded["sources"][1]["local_path"] = str(drift_src)
    loaded["segments"][0]["frame_in"] = 0
    loaded["segments"][0]["frame_out"] = 60
    loaded["segments"][0]["ref_in"] = 0
    loaded["segments"][0]["ref_out"] = 2.0
    loaded["segments"][0]["match_offset_frames"] = None
    save_project(project_dir, loaded)
    shutil.rmtree(project_dir / "cache", ignore_errors=True)
    again = call_tool(
        "match_frames",
        {"project": str(project_dir), "window": 40, "step": 2, "row0": 0, "row1": 36},
    )
    assert again["ok"], again
    drifted = json_project(project_dir)["segments"][0]
    assert drifted["drift"] is True
    assert drifted["drift_frames"] > 1


def json_project(path: Path) -> dict:
    import json

    return json.loads((path / "project.json").read_text(encoding="utf-8"))


def test_loudness_of_a_tone(tmp_path) -> None:
    tone = tmp_path / "tone.wav"
    norm = tmp_path / "norm.wav"
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000:duration=4",
            "-c:a", "pcm_s16le",
            str(tone),
        ]
    )
    loudnorm_file(tone, norm)
    report = check_loudness([norm])
    assert report["pass"], report


def test_duplicate_and_dropped_frames(tmp_path) -> None:
    frames = np.zeros((8, 18, 32), dtype=np.uint8)
    for index in range(8):
        frames[index] = index * 20
    frames[5] = frames[4]
    runs = duplicate_runs(frames, min_run=2)
    assert runs == [[4, 6]]

    clip = tmp_path / "short.mp4"
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=size=64x36:rate=30:duration=1",
            "-frames:v", "8",
            "-pix_fmt", "yuv420p",
            str(clip),
        ]
    )
    project = new_project("frames")
    project["segments"] = [
        {
            "id": "m",
            "src": "",
            "ref_in": 0,
            "ref_out": 9 / 30,
            "frame_in": 0,
            "frame_out": 9,
            "layout": "land",
            "audio": "music",
        }
    ]
    report = check_frames(project, clip, expected=9)
    assert report["pass"] is False
    assert "count" in report["reason"]
