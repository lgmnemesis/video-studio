"""Errors raised by studio tools."""

from __future__ import annotations


class ToolError(Exception):
    """A tool failed. ``details`` is merged into the JSON result."""

    def __init__(self, message: str, **details: object) -> None:
        super().__init__(message)
        self.details = details
