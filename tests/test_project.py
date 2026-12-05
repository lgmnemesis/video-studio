"""Project JSON round trip and validation."""

from studio.project import load_project, new_project, save_project, validate_project


def test_round_trip(tmp_path) -> None:
    project = new_project("round")
    save_project(tmp_path, project)
    loaded = load_project(tmp_path)
    assert loaded["id"] == "round"
    assert loaded["schema_version"] == 1
    assert loaded["template"] == "highlight"
    assert validate_project(loaded) == []


def test_upscale_is_invalid() -> None:
    project = new_project("bad")
    project["segments"].append(
        {
            "id": "g1",
            "ref_in": 0,
            "ref_out": 1,
            "layout": "land",
            "audio": "music",
            "src": "",
            "crop": [0, 0, 100, 50],
            "out_size": [200, 80],
        }
    )
    errors = validate_project(project)
    assert any("upscale" in item for item in errors)
