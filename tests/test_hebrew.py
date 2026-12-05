"""Hebrew glyph order, and a guard that the package never reverses text."""

from pathlib import Path

from studio.paths import repo_root
from studio.text import font, glyph_order_report

LOGICAL = "שלום עולם"


def test_logical_hebrew_passes() -> None:
    report = glyph_order_report(LOGICAL, face=font(32, 500))
    assert report.passed, report.reason


def test_reversed_string_fails_against_logical() -> None:
    reversed_text = LOGICAL[::-1]
    report = glyph_order_report(reversed_text, expected=LOGICAL, face=font(32, 500))
    assert not report.passed


def test_reversed_string_fails_on_its_own() -> None:
    reversed_text = LOGICAL[::-1]
    report = glyph_order_report(reversed_text, face=font(32, 500))
    assert not report.passed
    assert report.reason


def test_package_does_not_call_display_reversal() -> None:
    root = repo_root() / "src" / "studio"
    for path in root.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        assert "get_display" not in text, path
        assert "bidi" not in text, path


def test_starship_captions_pass() -> None:
    path = Path(__file__).resolve().parents[1] / "evals" / "starship" / "starship.json"
    if not path.is_file():
        return
    import json

    data = json.loads(path.read_text(encoding="utf-8"))
    strings = list(data.get("stages") or [])
    for item in (data.get("intro") or {}).get("items") or []:
        if item.get("he"):
            strings.append(item["he"])
    for segment in data.get("segments") or []:
        if segment.get("title"):
            strings.append(segment["title"])
        strings.extend(segment.get("lines") or [])
        if segment.get("credit"):
            strings.append(segment["credit"])
    for text in strings:
        report = glyph_order_report(str(text), face=font(26, 400), footer_box=(0, 0, 1760, 220))
        assert report.passed, f"{text}: {report.reason}"
