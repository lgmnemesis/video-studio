"""Minimal stdio MCP server (newline-delimited JSON-RPC 2.0).

Stdout is protocol only. Logs go to stderr.
"""

from __future__ import annotations

import json
import sys
from typing import Any

import studio.tools  # noqa: F401  — registers the tool table
from studio.log import log
from studio.registry import call_tool, listed_tools

PROTOCOL = "2025-06-18"


def _reply(message_id: Any, result: dict | None = None, error: dict | None = None) -> None:
    body: dict[str, Any] = {"jsonrpc": "2.0", "id": message_id}
    if error is not None:
        body["error"] = error
    else:
        body["result"] = result if result is not None else {}
    sys.stdout.write(json.dumps(body, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _handle(message: dict) -> None:
    method = message.get("method")
    message_id = message.get("id")
    if method == "initialize":
        _reply(
            message_id,
            result={
                "protocolVersion": PROTOCOL,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {"name": "bubble-video-studio", "version": "0.1.0"},
            },
        )
        return
    if method == "ping":
        _reply(message_id, result={})
        return
    if method == "tools/list":
        _reply(message_id, result={"tools": listed_tools()})
        return
    if method == "tools/call":
        params = message.get("params") or {}
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        result = call_tool(name, arguments if isinstance(arguments, dict) else {})
        text = json.dumps(result, ensure_ascii=False)
        is_error = (not result.get("ok", False)) or bool(result.get("blocked"))
        _reply(
            message_id,
            result={
                "content": [{"type": "text", "text": text}],
                "structuredContent": result,
                "isError": is_error,
            },
        )
        return
    _reply(message_id, error={"code": -32601, "message": f"unknown method {method}"})


def main() -> None:
    """Read one JSON-RPC message per line until stdin closes."""
    log("mcp ready")
    for line in sys.stdin:
        text = line.strip()
        if not text:
            continue
        try:
            message = json.loads(text)
        except json.JSONDecodeError:
            _reply(None, error={"code": -32700, "message": "parse error"})
            continue
        if not isinstance(message, dict):
            _reply(None, error={"code": -32600, "message": "invalid request"})
            continue
        # Notifications have no id and get no response.
        if "id" not in message:
            continue
        try:
            _handle(message)
        except Exception as exc:  # noqa: BLE001 — the server must stay up
            log(f"mcp error: {exc}")
            _reply(message.get("id"), error={"code": -32603, "message": str(exc)})


if __name__ == "__main__":
    main()
