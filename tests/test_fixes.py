"""Fixes from the Starship follow-up: floor, clipping, export approval."""

import json
import subprocess
from pathlib import Path

import numpy as np

import studio.tools  # noqa: F401
from studio.matching import TRUST_SCORE, consolidate_shots, match_offset
from studio.project import blank_segment, load_project, log_event, new_project, save_project
from studio.qc_run import check_his_time
from studio.registry import call_tool
from studio.render.audio import reference_av_pull
from studio.render.engine import iter_ranges


def _ffmpeg(args: list[str]) -> None:
    proc = subprocess.run(
        ["ffmpeg", "-y", "-v", "error", *args],
        check=False,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")[-400:]


def test_score_floor_rejects_weak_and_disagreeing_hits() -> None:
    refs = np.arange(0, 400, 10)
    clips: list[str] = []
    srcs: list[int] = []
    scores: list[float] = []
    for ref in refs.tolist():
        if ref < 40:
            clips.append("introclip")
            srcs.append(ref + 10)
            scores.append(0.43)
        elif 120 <= ref < 160:
            # Same clip, wrong offset, score under the "clearly better" bar.
            clips.append("good")
            srcs.append(ref + 500)
            scores.append(0.91)
        elif ref < 280:
            clips.append("good")
            srcs.append(ref + 300)
            scores.append(0.96)
        else:
            clips.append("stillclip")
            srcs.append(ref + 5)
            scores.append(0.80)
    shots = consolidate_shots(
        refs,
        np.asarray(srcs),
        np.asarray(scores, dtype=np.float64),
        clips,
        step=10,
    )
    assert len(shots) == 1
    shot = shots[0]
    assert shot["clip_id"] == "good"
    assert shot["offset_frames"] == 300
    assert shot["score"] >= TRUST_SCORE
    assert shot["ref_frame"] == 40


def test_max_seconds_clips_the_timeline_and_frame_match(tmp_path: Path) -> None:
    project = new_project("clip")
    early = blank_segment("early", 0, 3)
    early.update(
        {
            "frame_in": 0,
            "frame_out": 90,
            "layout": "land",
            "no_original": False,
            "match_offset_frames": 0,
            "drift": False,
            "drift_frames": 0,
        }
    )
    late = blank_segment("late", 3, 6)
    late.update(
        {
            "frame_in": 90,
            "frame_out": 180,
            "layout": "land",
            "no_original": False,
            "match_offset_frames": 4,
            "drift": True,
            "drift_frames": 6,
        }
    )
    project["segments"] = [early, late]
    ranges = iter_ranges(project, 1.0)
    assert len(ranges) == 1
    assert ranges[0][1] == 0
    assert ranges[0][2] == 30
    assert ranges[0][0]["id"] == "early"

    project_dir = tmp_path / "clip"
    save_project(project_dir, project)
    clipped = call_tool(
        "qc_report",
        {
            "project": str(project_dir),
            "target": "draft",
            "phase": "pre",
            "max_seconds": 1,
        },
    )
    assert clipped["ok"], clipped
    assert clipped["checks"]["frame_match"]["pass"] is True
    full = call_tool(
        "qc_report",
        {"project": str(project_dir), "target": "draft", "phase": "pre"},
    )
    assert full["checks"]["frame_match"]["pass"] is False
    assert "late" in full["checks"]["frame_match"]["reason"]


def test_approve_export_logs_simulated_time_without_blocking(tmp_path: Path) -> None:
    project_dir = tmp_path / "plan"
    save_project(project_dir, new_project("plan"))
    template = {
        "name": "highlight",
        "fps": 30,
        "size": [320, 180],
        "video_h": 140,
        "stages": ["המראה"],
        "segments": [
            {
                "id": "g2",
                "frame_in": 0,
                "frame_out": 30,
                "layout": "still",
                "fill": "starfield",
                "title": "שלום",
                "no_original": True,
                "no_original_reason": "intro graphic",
            }
        ],
    }
    template_path = tmp_path / "template.json"
    template_path.write_text(json.dumps(template), encoding="utf-8")
    drafted = call_tool(
        "plan_card",
        {"project": str(project_dir), "template": str(template_path)},
    )
    assert drafted["ok"], drafted
    approved = call_tool(
        "plan_card",
        {"project": str(project_dir), "action": "approve", "simulated": True},
    )
    assert approved["ok"], approved
    assert approved["buttons"][0]["id"] == "approve_export"
    accepted = call_tool(
        "approve_export",
        {"project": str(project_dir), "simulated": True},
    )
    assert accepted["ok"], accepted
    names = [event["event"] for event in accepted["his_time"]["events"]]
    assert names == ["plan_approved", "export_approved"]
    assert all(event["simulated"] for event in accepted["his_time"]["events"])
    assert accepted["his_time"]["minutes"] is not None

    project = load_project(project_dir)
    log_event(project, "first_link", simulated=True, machine_after=True, note="simulated")
    save_project(project_dir, project)
    report = check_his_time(load_project(project_dir))
    assert report["pass"] is False
    assert report["reason"].startswith("needs owner")
    assert "simulated" in report["reason"]
    qc = call_tool(
        "qc_report",
        {"project": str(project_dir), "target": "export", "phase": "pre"},
    )
    assert qc["ok"], qc
    assert qc["blocked"] is False
    assert qc["checks"]["his_time"]["pass"] is False


def test_av_pull_on_a_delayed_noise_bed(tmp_path: Path) -> None:
    ref = tmp_path / "ref.wav"
    src = tmp_path / "src.wav"
    _ffmpeg(
        [
            "-f", "lavfi",
            "-i", "anoisesrc=d=2:c=white:r=48000:a=0.4",
            "-t", "2",
            str(ref),
        ]
    )
    _ffmpeg(
        [
            "-i", str(ref),
            "-af", "adelay=133:all=1",
            str(src),
        ]
    )
    pull = reference_av_pull(str(ref), str(src), 0.6, 0.6, 30)
    assert abs(pull - 4) <= 1, pull


def _as_frames(vectors: np.ndarray) -> np.ndarray:
    return vectors.reshape(len(vectors), 8, 8).astype(np.float32)


def test_tight_median_beats_a_nearby_guess() -> None:
    """A guess two frames off must not win when the windowed median is stable."""
    rng = np.random.default_rng(0)
    ref = rng.normal(size=(24, 64)).astype(np.float32)
    src = rng.normal(size=(48, 64)).astype(np.float32) * 0.02
    for index in range(len(ref)):
        src[index + 10] = ref[index]
    found = match_offset(
        _as_frames(ref),
        _as_frames(src),
        0,
        len(ref),
        guess=12,
        window=20,
        step=1,
        row0=0,
        row1=8,
    )
    assert found.offset_frames == 10
    assert found.drift is False


def test_scattered_weak_peak_keeps_the_clip_constant() -> None:
    """Layout noise: argmax wanders, but the constant offset still ties it."""
    rng = np.random.default_rng(1)
    count = 20
    ref = rng.normal(size=(count, 64)).astype(np.float32)
    src = rng.normal(size=(count + 70, 64)).astype(np.float32) * 0.2
    for index in range(count):
        src[index + 10] = ref[index] + rng.normal(size=64).astype(np.float32) * 0.08
        wander = 28 + (index * 5) % 18
        src[index + wander] = ref[index] + rng.normal(size=64).astype(np.float32) * 0.03
    found = match_offset(
        _as_frames(ref),
        _as_frames(src),
        0,
        count,
        guess=10,
        window=40,
        step=1,
        row0=0,
        row1=8,
    )
    assert found.offset_frames == 10, found
    assert found.drift is False


def test_a_real_mid_clip_jump_is_still_drift() -> None:
    rng = np.random.default_rng(2)
    ref = rng.normal(size=(20, 64)).astype(np.float32)
    src = rng.normal(size=(50, 64)).astype(np.float32) * 0.02
    for index in range(10):
        src[index] = ref[index]
    for index in range(10, 20):
        src[index + 15] = ref[index]
    found = match_offset(
        _as_frames(ref),
        _as_frames(src),
        0,
        20,
        guess=0,
        window=30,
        step=1,
        row0=0,
        row1=8,
    )
    assert found.drift is True
    assert found.drift_frames > 1


def test_star_fade_ends_instead_of_replacing_later_frames() -> None:
    """The part-1 star dissolve is a short window, not a latch."""
    from PIL import Image

    from studio.render.engine import _apply_tail_fade

    frame = Image.new("RGB", (8, 8), (200, 10, 10))
    project = {
        "size": [8, 8],
        "template_data": {
            "fade_stars": {"at": 1.0, "dur": 0.5},
            "fade_black": {"at": 10.0, "dur": 0.5},
        },
    }
    early = _apply_tail_fade(frame, 0.5, project)
    assert early.tobytes() == frame.tobytes()
    mid = _apply_tail_fade(frame, 1.25, project)
    assert mid.tobytes() != frame.tobytes()
    after = _apply_tail_fade(frame, 2.0, project)
    assert after.tobytes() == frame.tobytes()
    black = _apply_tail_fade(frame, 10.4, project)
    assert black.tobytes() != frame.tobytes()


def _hold_project(path: Path, frames: int) -> dict:
    project = new_project("hold")
    project["sources"] = [
        {"id": "src", "local_path": str(path), "fps": 30.0, "width": 64, "height": 36}
    ]
    project["segments"] = [
        {
            "id": "shot",
            "src": "src",
            "frame_in": 0,
            "frame_out": frames,
            "layout": "land",
            "match_offset_frames": 0,
            "audio": "music",
        }
    ]
    return project


def test_held_still_is_not_a_duplicate_failure(tmp_path: Path) -> None:
    """A frozen source may repeat. A moving source that repeats must fail."""
    from studio.qc_run import check_frames

    still_src = tmp_path / "still_src.mp4"
    still_out = tmp_path / "still_out.mp4"
    moving = tmp_path / "moving.mp4"
    frozen = tmp_path / "frozen.mp4"
    for dest, spec in (
        (still_src, "color=c=red:size=64x36:rate=30:duration=1"),
        (still_out, "color=c=red:size=64x36:rate=30:duration=1"),
        (moving, "testsrc=size=64x36:rate=30:duration=1"),
        (frozen, "color=c=blue:size=64x36:rate=30:duration=1"),
    ):
        _ffmpeg(["-f", "lavfi", "-i", spec, "-frames:v", "30", "-pix_fmt", "yuv420p", str(dest)])
    held = check_frames(_hold_project(still_src, 30), still_out, expected=30)
    assert held["pass"], held
    slipped = check_frames(_hold_project(moving, 30), frozen, expected=30)
    assert slipped["pass"] is False
    assert "duplicated frames" in slipped["reason"]


def test_split_tail_keeps_advancing(tmp_path: Path) -> None:
    """A looped canvas must not freeze the last frames of a split shot."""
    from studio.qc_run import duplicate_runs
    from studio.render.engine import render_segment_video

    src = tmp_path / "src.mp4"
    _ffmpeg(
        [
            "-f", "lavfi", "-i", "testsrc=size=320x180:rate=30:duration=2",
            "-frames:v", "60", "-pix_fmt", "yuv420p", str(src),
        ]
    )
    project = new_project("split")
    project["size"] = [320, 180]
    project["video_h"] = 140
    project["sources"] = [{"id": "s", "local_path": str(src), "fps": 30.0}]
    segment = {
        "id": "approach",
        "src": "s",
        "layout": "split",
        "match_offset_frames": 0,
        "audio": "music",
        "panels": [
            {"crop": [0, 0, 160, 100], "out_size": [100, 60], "at": [10, 20]},
            {"crop": [160, 40, 160, 100], "out_size": [100, 60], "at": [170, 20]},
        ],
    }
    dest = render_segment_video(project, segment, 0, 45, tmp_path, draft=True)
    raw = subprocess.run(
        [
            "ffmpeg", "-v", "error", "-i", str(dest),
            "-vf", "scale=32:18,format=gray",
            "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
        ],
        check=True,
        capture_output=True,
    ).stdout
    count = len(raw) // (32 * 18)
    frames = np.frombuffer(raw[: count * 32 * 18], dtype=np.uint8).reshape(count, 18, 32)
    assert duplicate_runs(frames, min_run=3) == []


def test_fetch_source_downloads_public_https_without_credentials(
    tmp_path: Path, monkeypatch
) -> None:
    import io
    import shutil

    sample = next(Path("/workspace/video-studio/music").glob("*.mp3"), None)
    seen: list = []

    def fake_urlopen(request, timeout=0):
        seen.append(request)
        payload = sample.read_bytes() if sample else b"\0" * 16
        return io.BytesIO(payload)

    monkeypatch.setattr("urllib.request.urlopen", fake_urlopen)
    variant = {"content_type": "video/mp4", "url": "https://video.example/a.mp4", "bit_rate": 9}
    low = {"content_type": "video/mp4", "url": "https://video.example/low.mp4", "bit_rate": 1}
    call_tool(
        "fetch_source",
        {
            "project": str(tmp_path / "p"),
            "id": "p",
            "role": "original",
            "x_post": {"id": "1", "variants": [low, variant]},
        },
    )
    assert seen, "expected one download"
    request = seen[0]
    assert request.full_url == "https://video.example/a.mp4"
    headers = {key.lower() for key in request.headers}
    assert "cookie" not in headers and "authorization" not in headers
    shutil.rmtree(tmp_path / "p", ignore_errors=True)


def test_download_refuses_non_https_and_userinfo() -> None:
    import pytest

    from studio.errors import ToolError
    from studio.tools.sources import check_public_url

    check_public_url("https://video.twimg.com/a.mp4")
    for bad in ("http://x.test/a.mp4", "file:///etc/passwd", "https://u:p@x.test/a.mp4"):
        with pytest.raises(ToolError):
            check_public_url(bad)


def test_trace_skips_candidates_without_files_unless_download(tmp_path: Path) -> None:
    from studio.tools.trace import _may_fetch

    post = {"id": "1", "variants": [{"url": "https://v.test/a.mp4"}]}
    assert _may_fetch(post, {}) is False
    assert _may_fetch(post, {"download": True}) is True
    assert _may_fetch({**post, "download": True}, {}) is True


def test_mux_keeps_every_picture_frame_when_audio_is_short(tmp_path: Path) -> None:
    import subprocess

    from studio.ffmpeg_util import count_frames
    from studio.render.audio import mux_audio

    video = tmp_path / "v.mp4"
    audio = tmp_path / "a.wav"
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc=size=64x36:rate=30",
         "-frames:v", "30", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(video)],
        check=True,
    )
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "sine=frequency=440:duration=0.9",
         str(audio)],
        check=True,
    )
    out = tmp_path / "out.mp4"
    mux_audio(video, audio, out)
    assert count_frames(out) == 30
