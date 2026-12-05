"""Export gate, archive contract, and the MCP handshake."""

import json
import subprocess
import sys

import studio.tools  # noqa: F401
from studio import paths
from studio.project import blank_segment, new_project, save_project
from studio.registry import call_tool


def _tone(path) -> None:
    proc = subprocess.run(
        [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", "sine=frequency=330:sample_rate=48000:duration=4",
            "-c:a", "pcm_s16le", str(path),
        ],
        check=False,
        capture_output=True,
    )
    assert proc.returncode == 0, proc.stderr.decode()[-400:]


def test_export_blocks_when_qc_fails(tmp_path) -> None:
    project_dir = tmp_path / "blocked"
    project = new_project("blocked")
    project["size"] = [320, 180]
    project["video_h"] = 140
    segment = blank_segment("bad", 0, 1)
    segment["layout"] = "land"
    segment["src"] = "cam"
    segment["frame_in"] = 0
    segment["frame_out"] = 30
    # Bottom edge crosses the HUD line for a 180-tall frame.
    segment["crop"] = [0, 0, 160, 150]
    segment["out_size"] = [80, 40]
    project["segments"] = [segment]
    project["sources"] = [
        {
            "id": "cam",
            "kind": "file",
            "role": "original",
            "local_path": str(tmp_path / "missing.mp4"),
            "owner": "SpaceX",
            "credit": "וידאו: SpaceX",
            "width": 320,
            "height": 180,
            "fps": 30,
        }
    ]
    save_project(project_dir, project)
    result = call_tool("export", {"project": str(project_dir), "draft": False})
    assert result["blocked"] is True
    assert result["ok"] is False
    assert not (project_dir / "exports").exists()
    assert any("HUD" in reason or "overlays" in reason for reason in result["reasons"])


def test_export_archives_without_network(tmp_path, monkeypatch) -> None:
    archive = tmp_path / "archive"
    monkeypatch.setattr(paths, "ARCHIVE_ROOT", archive)
    tone = tmp_path / "bed.wav"
    _tone(tone)
    project_dir = tmp_path / "tiny"
    project = new_project("tiny")
    project["size"] = [320, 180]
    project["video_h"] = 140
    segment = blank_segment("intro", 0, 3)
    segment["layout"] = "still"
    segment["fill"] = "starfield"
    segment["no_original"] = True
    segment["frame_in"] = 0
    segment["frame_out"] = 90
    segment["ref_in"] = 0
    segment["ref_out"] = 3
    project["segments"] = [segment]
    project["captions"] = [{"at": 0.2, "to": 2.5, "he": "שלום", "kind": "title"}]
    project["music"].update(
        {
            "file": str(tone),
            "drop_s": 0.5,
            "start_s": 0,
            "duck_db": -16,
            "duck_at": 99,
            "fade_in_s": 0.05,
            "fade_out_s": 0.05,
            "versions": ["music_from_start"],
        }
    )
    project["sources"] = [
        {
            "id": "music_bed",
            "kind": "file",
            "role": "music",
            "local_path": str(tone),
            "owner": "library",
            "credit": "bed.wav",
            "watermark": False,
        }
    ]
    save_project(project_dir, project)
    result = call_tool(
        "export",
        {"project": str(project_dir), "draft": False, "simulated": True},
    )
    assert result["ok"], result
    assert result["blocked"] is False
    assert result["drive_upload_requested"]["folder_hint"] == "Video Studio/tiny"
    exported = project_dir / "exports" / "music_from_start.mp4"
    assert exported.is_file()
    archived = archive / "tiny" / "music_from_start.mp4"
    assert archived.is_file()
    assert (archive / "tiny" / "credits.md").is_file()
    assert (archive / "tiny" / "project.json").is_file()


def test_mcp_handshake_and_tool_call(tmp_path) -> None:
    proc = subprocess.Popen(
        [sys.executable, "-m", "studio.mcp_server"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert proc.stdin and proc.stdout

    def send(message: dict) -> dict:
        assert proc.stdin and proc.stdout
        proc.stdin.write(json.dumps(message) + "\n")
        proc.stdin.flush()
        line = proc.stdout.readline()
        return json.loads(line)

    try:
        init = send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18", "capabilities": {}},
            }
        )
        assert init["result"]["protocolVersion"] == "2025-06-18"
        assert "tools" in init["result"]["capabilities"]
        note = {"jsonrpc": "2.0", "method": "notifications/initialized"}
        proc.stdin.write(json.dumps(note) + "\n")
        proc.stdin.flush()
        listed = send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        names = {tool["name"] for tool in listed["result"]["tools"]}
        for required in (
            "fetch_source",
            "probe_quality",
            "trace_original",
            "match_frames",
            "plan_card",
            "reframe",
            "caption_track",
            "mix_audio",
            "qc_report",
            "import_clip",
            "list_clips",
            "trim",
            "arrange",
            "concat",
            "zoom",
            "add_text",
            "add_audio",
            "music",
            "export",
        ):
            assert required in names
        inbox = tmp_path / "inbox"
        inbox.mkdir()
        called = send(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "list_clips", "arguments": {"inbox": str(inbox)}},
            }
        )
        body = called["result"]
        assert body["isError"] is False
        assert body["content"][0]["type"] == "text"
        parsed = json.loads(body["content"][0]["text"])
        assert parsed["ok"] is True
        assert "structuredContent" in body
        ping = send({"jsonrpc": "2.0", "id": 4, "method": "ping"})
        assert ping["result"] == {}
    finally:
        proc.kill()
        proc.wait(timeout=5)
