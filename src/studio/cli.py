"""CLI over the same tool registry the MCP server uses.

``studio <tool> --project <path> --args '<json>'`` prints the JSON result.
Exit status is non-zero when the tool fails or QC blocks.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import studio.tools  # noqa: F401
from studio.registry import call_tool

USAGE = """\
usage:
  studio <tool> --project <path> --args '<json>'
  studio render-draft --project <path> [--max-seconds N] [--force]
  studio eval starship [--max-seconds N] [--project <path>]
"""


def _parse(argv: list[str]) -> dict[str, Any]:
    parsed: dict[str, Any] = {"tool": argv[0], "args": {}, "project": ""}
    index = 1
    while index < len(argv):
        token = argv[index]
        if token in {"--project", "--args", "--max-seconds"}:
            if index + 1 >= len(argv):
                raise SystemExit(f"missing value for {token}")
            value = argv[index + 1]
            index += 2
            if token == "--project":
                parsed["project"] = value
            elif token == "--max-seconds":
                parsed["max_seconds"] = float(value)
            else:
                parsed["args"] = json.loads(value)
            continue
        if token == "--force":
            parsed["force"] = True
            index += 1
            continue
        raise SystemExit(f"unknown argument {token}")
    return parsed


def _emit(result: dict[str, Any]) -> int:
    sys.stdout.write(json.dumps(result, ensure_ascii=False) + "\n")
    if not result.get("ok", False) or result.get("blocked"):
        return 1
    return 0


def main(argv: list[str] | None = None) -> int:
    """Dispatch a tool call, a draft render, or the Starship eval."""
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in {"-h", "--help"}:
        sys.stderr.write(USAGE)
        return 2
    if argv[0] == "eval":
        if len(argv) < 2 or argv[1] != "starship":
            sys.stderr.write(USAGE)
            return 2
        from studio.paths import repo_root

        sys.path.insert(0, str(repo_root()))
        from evals.starship.run_eval import run

        parsed = _parse(["eval", *argv[2:]])
        project = parsed["project"] or ""
        return run(
            max_seconds=parsed.get("max_seconds"),
            project=project or None,
        )
    if argv[0] == "render-draft":
        parsed = _parse(argv)
        if not parsed["project"]:
            sys.stderr.write("render-draft needs --project\n")
            return 2
        payload = dict(parsed["args"])
        payload["project"] = parsed["project"]
        payload["draft"] = True
        payload["force"] = bool(parsed.get("force"))
        if parsed.get("max_seconds") is not None:
            payload["max_seconds"] = parsed["max_seconds"]
        return _emit(call_tool("export", payload))
    parsed = _parse(argv)
    payload = dict(parsed["args"])
    if parsed["project"]:
        payload["project"] = parsed["project"]
    if not payload.get("project"):
        sys.stderr.write("a tool call needs --project\n")
        return 2
    return _emit(call_tool(parsed["tool"], payload))


if __name__ == "__main__":
    sys.exit(main())
