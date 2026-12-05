"""Default locations for projects, the music library, and archives."""

from __future__ import annotations

import os
from pathlib import Path

# Seed media and the music library live next to the brief, outside the git repo.
DATA_ROOT = Path(
    os.environ.get("STUDIO_DATA_ROOT", "/workspace/video-studio")
)
PROJECTS_ROOT = Path(
    os.environ.get("STUDIO_PROJECTS", str(DATA_ROOT / "projects"))
)
ARCHIVE_ROOT = Path(
    os.environ.get("STUDIO_ARCHIVE", str(DATA_ROOT / "archive"))
)
MUSIC_LIBRARY = Path(
    os.environ.get("STUDIO_MUSIC", str(DATA_ROOT / "music"))
)
HEEBO_PATH = Path(
    os.environ.get(
        "STUDIO_HEEBO",
        "/usr/share/fonts/truetype/sand-box/google/Heebo/"
        "Heebo-VariableFont_wght.ttf",
    )
)


def repo_root() -> Path:
    """Directory that contains pyproject.toml, walking up from this file."""
    here = Path(__file__).resolve()
    for candidate in [here, *here.parents]:
        if (candidate / "pyproject.toml").is_file():
            return candidate
    return Path.cwd()
