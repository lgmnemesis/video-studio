"""Open a project for a tool call."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from studio.errors import ToolError
from studio.project import load_project, new_project, save_project


@dataclass
class Context:
    """Arguments plus the loaded project. ``save`` writes atomically."""

    args: dict[str, Any]
    project_dir: Path
    project: dict[str, Any]

    def save(self) -> None:
        save_project(self.project_dir, self.project)

    @property
    def work_dir(self) -> Path:
        path = self.project_dir / "work"
        path.mkdir(parents=True, exist_ok=True)
        return path

    @property
    def cache_dir(self) -> Path:
        path = self.project_dir / "cache"
        path.mkdir(parents=True, exist_ok=True)
        return path


def resolve_dir(args: dict[str, Any]) -> Path:
    """Project directory from ``project`` (a directory or a project.json path)."""
    raw = args.get("project")
    if not raw:
        raise ToolError("project path is required")
    path = Path(str(raw)).expanduser()
    if path.suffix == ".json":
        return path.parent
    return path


def open_context(args: dict[str, Any], *, create: bool = False) -> Context:
    """Load the project. With ``create``, an empty project is written if needed."""
    directory = resolve_dir(args)
    path = directory / "project.json"
    if path.is_file():
        return Context(args=args, project_dir=directory, project=load_project(directory))
    if not create:
        raise ToolError(f"no project at {directory}")
    directory.mkdir(parents=True, exist_ok=True)
    project_id = str(args.get("id") or directory.name)
    data = new_project(project_id, fps=float(args.get("fps") or 30))
    if args.get("aspect"):
        data["aspect"] = args["aspect"]
    save_project(directory, data)
    return Context(args=args, project_dir=directory, project=data)
