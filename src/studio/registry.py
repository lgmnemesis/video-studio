"""One tool registry, shared by the MCP server and the CLI."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from studio.errors import ToolError

ToolFn = Callable[..., dict[str, Any]]


@dataclass
class Tool:
    """A registered tool."""

    name: str
    description: str
    schema: dict[str, Any]
    fn: ToolFn
    listed: bool = True


TOOLS: dict[str, Tool] = {}

_PROJECT = {
    "type": "string",
    "description": "Project directory (or project.json path)",
}


def schema(properties: dict[str, Any], required: list[str] | None = None) -> dict[str, Any]:
    """JSON Schema for a tool. ``project`` is always accepted."""
    props = {"project": _PROJECT, **properties}
    body: dict[str, Any] = {
        "type": "object",
        "properties": props,
        "additionalProperties": True,
    }
    if required:
        body["required"] = required
    return body


def register(
    name: str,
    description: str,
    input_schema: dict[str, Any],
    *,
    listed: bool = True,
) -> Callable[[ToolFn], ToolFn]:
    """Decorator: add ``fn`` to the registry under ``name``."""

    def wrap(fn: ToolFn) -> ToolFn:
        TOOLS[name] = Tool(name, description, input_schema, fn, listed)
        return fn

    return wrap


def call_tool(name: str, args: dict[str, Any] | None) -> dict[str, Any]:
    """Run a tool. Failures come back as ``ok: false`` rather than raising."""
    tool = TOOLS.get(name)
    if tool is None:
        return {"ok": False, "error": f"unknown tool {name}"}
    payload = dict(args or {})
    try:
        result = tool.fn(payload)
    except ToolError as exc:
        body = {"ok": False, "tool": name, "error": str(exc)}
        body.update(exc.details)
        return body
    except Exception as exc:  # noqa: BLE001 — tools must not crash the server
        return {"ok": False, "tool": name, "error": f"{type(exc).__name__}: {exc}"}
    if "ok" not in result:
        result["ok"] = True
    result.setdefault("tool", name)
    return result


def listed_tools() -> list[dict[str, Any]]:
    """Payload for MCP ``tools/list``."""
    return [
        {
            "name": tool.name,
            "description": tool.description,
            "inputSchema": tool.schema,
        }
        for tool in TOOLS.values()
        if tool.listed
    ]
