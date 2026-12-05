"""Stderr logging. Stdout is reserved for CLI JSON and MCP messages."""

from __future__ import annotations

import sys


def log(message: str) -> None:
    """Write one progress line to stderr."""
    print(message, file=sys.stderr, flush=True)
