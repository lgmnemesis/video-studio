"""Hebrew text shaping. One path only: Pillow with RAQM.

Logical-order strings are drawn with ``direction="rtl"`` and ``language="he"``.
This module never reverses a string before drawing. If RAQM is missing, import
fails immediately so a caption cannot ship with the wrong glyph order.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
from PIL import Image, ImageDraw, ImageFont, features

from studio.errors import ToolError
from studio.paths import HEEBO_PATH

if not features.check("raqm"):
    raise ToolError(
        "Pillow was built without RAQM. Hebrew captions cannot be shaped. "
        "Rebuild Pillow with libraqm."
    )

FINAL_FORMS = set("ךםןףץ")
_FONT_CACHE: dict[tuple[int, int], ImageFont.FreeTypeFont] = {}


def font(size: int, weight: int = 400) -> ImageFont.FreeTypeFont:
    """Heebo at ``size`` px and a variable-font weight axis."""
    key = (size, weight)
    cached = _FONT_CACHE.get(key)
    if cached is not None:
        return cached
    if not HEEBO_PATH.is_file():
        raise ToolError(f"Heebo font is missing at {HEEBO_PATH}")
    loaded = ImageFont.truetype(str(HEEBO_PATH), size)
    try:
        loaded.set_variation_by_axes([weight])
    except OSError as exc:
        raise ToolError(f"Heebo variation axis failed: {exc}") from exc
    _FONT_CACHE[key] = loaded
    return loaded


def layout_kwargs(text: str) -> dict[str, str]:
    """RAQM kwargs. Hebrew and mixed lines are shaped as RTL paragraphs."""
    if not text:
        return {}
    if any("\u0590" <= ch <= "\u05ff" for ch in text):
        return {"direction": "rtl", "language": "he"}
    return {}


def draw_text(
    draw: ImageDraw.ImageDraw,
    xy: tuple[float, float],
    text: str,
    face: ImageFont.FreeTypeFont,
    fill: tuple[int, ...],
    *,
    anchor: str = "lt",
) -> None:
    """Draw ``text`` in logical order through the single RAQM path."""
    if not text:
        return
    if isinstance(fill, tuple) and len(fill) == 4 and fill[3] <= 0:
        return
    kwargs = layout_kwargs(text)
    draw.text(xy, text, font=face, fill=fill, anchor=anchor, **kwargs)


def text_bbox(
    text: str,
    face: ImageFont.FreeTypeFont,
) -> tuple[int, int, int, int]:
    """Ink bounding box of ``text`` under the RAQM path."""
    kwargs = layout_kwargs(text)
    return face.getbbox(text, **kwargs)


def render_line(
    text: str,
    face: ImageFont.FreeTypeFont,
    *,
    width: int = 900,
    height: int = 80,
    size_pad: int = 8,
) -> Image.Image:
    """Gray image of one line, right-aligned, logical order, RAQM RTL."""
    image = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(image)
    draw_text(
        draw,
        (width - size_pad, size_pad),
        text,
        face,
        255,
        anchor="ra",
    )
    return image


def render_words_rtl(
    text: str,
    face: ImageFont.FreeTypeFont,
    *,
    width: int = 900,
    height: int = 80,
    size_pad: int = 8,
    gap: int = 14,
) -> Image.Image:
    """Reference image: each whitespace-separated word drawn on its own, RTL.

    The first logical word sits on the right. This is the glyph-order oracle
    the Hebrew check compares against.
    """
    image = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(image)
    cursor = width - size_pad
    for word in text.split():
        box = text_bbox(word, face)
        word_w = max(1, box[2] - box[0])
        draw_text(draw, (cursor, size_pad), word, face, 255, anchor="ra")
        cursor -= word_w + gap
        if cursor < size_pad:
            break
    return image


def _ink_bounds(image: Image.Image) -> tuple[int, int, int, int] | None:
    arr = np.asarray(image)
    ys, xs = np.where(arr > 16)
    if len(xs) == 0:
        return None
    return int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1


def _ncc(left: np.ndarray, right: np.ndarray) -> float:
    a = left.astype(np.float32).ravel()
    b = right.astype(np.float32).ravel()
    if a.size == 0 or b.size == 0 or a.size != b.size:
        return 0.0
    a = a - a.mean()
    b = b - b.mean()
    denom = float(np.linalg.norm(a) * np.linalg.norm(b))
    if denom < 1e-6:
        return 1.0 if float(np.linalg.norm(a - b)) < 1e-3 else 0.0
    return float(np.dot(a, b) / denom)


def _best_shift_score(haystack: np.ndarray, needle: np.ndarray) -> tuple[float, int]:
    """Best normalized correlation of ``needle`` inside ``haystack`` along x."""
    if needle.size == 0 or haystack.shape[1] < needle.shape[1]:
        return 0.0, 0
    needle_f = needle.astype(np.float32)
    needle_f = needle_f - needle_f.mean()
    denom_n = float(np.linalg.norm(needle_f))
    if denom_n < 1e-6:
        return 0.0, 0
    best = -1.0
    best_x = 0
    span = haystack.shape[1] - needle.shape[1] + 1
    step = 1 if span < 240 else 2
    for x_pos in range(0, span, step):
        window = haystack[:, x_pos : x_pos + needle.shape[1]].astype(np.float32)
        window = window - window.mean()
        denom = float(np.linalg.norm(window)) * denom_n
        if denom < 1e-6:
            continue
        score = float(np.dot(window.ravel(), needle_f.ravel()) / denom)
        if score > best:
            best = score
            best_x = x_pos
    return best, best_x


def _find_masked(
    line: np.ndarray,
    glyph: np.ndarray,
    blocked: np.ndarray,
) -> tuple[float, int]:
    """Best correlation whose window overlaps ``blocked`` by less than half."""
    if glyph.size == 0 or line.shape[1] < glyph.shape[1]:
        return 0.0, 0
    glyph_f = glyph.astype(np.float32)
    glyph_f = glyph_f - glyph_f.mean()
    denom_n = float(np.linalg.norm(glyph_f))
    if denom_n < 1e-6:
        return 0.0, 0
    best = -1.0
    best_x = 0
    span = line.shape[1] - glyph.shape[1] + 1
    glyph_w = glyph.shape[1]
    step = 1 if span < 400 else 2
    for x_pos in range(0, span, step):
        if blocked[x_pos : x_pos + glyph_w].mean() > 0.45:
            continue
        window = line[:, x_pos : x_pos + glyph_w].astype(np.float32)
        window = window - window.mean()
        denom = float(np.linalg.norm(window)) * denom_n
        if denom < 1e-6:
            continue
        score = float(np.dot(window.ravel(), glyph_f.ravel()) / denom)
        if score > best:
            best = score
            best_x = x_pos
    return best, best_x


def word_crops_match(text: str, face: ImageFont.FreeTypeFont) -> tuple[bool, str, float]:
    """Each word drawn alone must match a non-overlapping crop of the line.

    Longer words claim their ink first so a short word cannot pass by matching
    the inside of a longer one. Returns ``(ok, reason, worst_score)``.
    """
    words = [word for word in text.split() if word]
    if not words:
        return True, "", 1.0
    width = 1800
    height = 120
    line_im = render_line(text, face, width=width, height=height)
    if _ink_bounds(line_im) is None:
        return False, "line render is blank", 0.0
    if len(words) == 1:
        return True, "", 1.0
    line = np.asarray(line_im)
    blocked = np.zeros(line.shape[1], dtype=bool)
    worst = 1.0
    order = sorted(range(len(words)), key=lambda i: len(words[i]), reverse=True)
    threshold = 0.62
    for index in order:
        word = words[index]
        glyph_im = render_line(word, face, width=max(240, width // 2), height=height)
        box = _ink_bounds(glyph_im)
        if box is None:
            return False, f"word {word!r} rendered blank", 0.0
        glyph = np.asarray(glyph_im)[:, box[0] : box[2]]
        score, found_x = _find_masked(line, glyph, blocked)
        worst = min(worst, score)
        if score < threshold:
            return (
                False,
                f"word {word!r} does not match its crop in the line ({score:.2f})",
                score,
            )
        blocked[found_x : found_x + glyph.shape[1]] = True
    return True, "", worst


def _align_pair(
    full: np.ndarray,
    other: np.ndarray,
    full_box: tuple[int, int, int, int],
    other_box: tuple[int, int, int, int],
    align: str,
) -> tuple[float, float, int] | None:
    """Diff two ink images aligned left or right. Returns center fraction, mass, runs."""
    full_w = full_box[2] - full_box[0]
    other_w = other_box[2] - other_box[0]
    canvas = max(full_w, other_w) + 4
    height = max(full.shape[0], other.shape[0])
    left_img = np.zeros((height, canvas), dtype=np.float32)
    right_img = np.zeros((height, canvas), dtype=np.float32)
    if align == "right":
        left_img[:, canvas - full_w :] = full[:, full_box[0] : full_box[2]]
        right_img[:, canvas - other_w :] = other[:, other_box[0] : other_box[2]]
    else:
        left_img[:, :full_w] = full[:, full_box[0] : full_box[2]]
        right_img[:, :other_w] = other[:, other_box[0] : other_box[2]]
    columns = np.abs(left_img - right_img).sum(axis=0)
    if float(columns.max()) < 1:
        return None
    hot = columns > float(columns.max()) * 0.35
    runs: list[tuple[int, int, float]] = []
    start: int | None = None
    for x_pos, flag in enumerate(hot.tolist()):
        if flag and start is None:
            start = x_pos
        if not flag and start is not None:
            runs.append((start, x_pos, float(columns[start:x_pos].sum())))
            start = None
    if start is not None:
        runs.append((start, len(hot), float(columns[start:].sum())))
    if not runs:
        return None
    best = max(runs, key=lambda item: item[2])
    center = ((best[0] + best[1]) / 2.0) / canvas
    mass = best[2] / (float(columns.sum()) + 1.0)
    return center, mass, len(runs)


_HEBREW_LETTERS = set("אבגדהוזחטיכלמנסעפצקרשתךםןףץ")


def _hebrew_letters(word: str) -> str:
    """Drop punctuation so a trailing comma does not hide a final letter."""
    return "".join(ch for ch in word if ch in _HEBREW_LETTERS)


def final_forms_on_the_left(text: str, face: ImageFont.FreeTypeFont) -> tuple[bool, str]:
    """Final Hebrew letters (ךםןףץ) must sit on the left side of their word.

    A string reversed before RAQM places those finals on the right. Words with
    no final form are skipped. Punctuation is stripped first.
    """
    for raw in text.split():
        word = _hebrew_letters(raw)
        indexes = [i for i, ch in enumerate(word) if ch in FINAL_FORMS]
        if not indexes:
            continue
        full = np.asarray(render_line(word, face, width=720, height=120), dtype=np.float32)
        full_box = _ink_bounds(Image.fromarray(full.astype(np.uint8)))
        if full_box is None:
            return False, f"word {word!r} rendered blank"
        for index in indexes:
            trimmed = word[:index] + word[index + 1 :]
            if not trimmed.strip():
                continue
            other = np.asarray(
                render_line(trimmed, face, width=720, height=120), dtype=np.float32
            )
            other_box = _ink_bounds(Image.fromarray(other.astype(np.uint8)))
            if other_box is None:
                continue
            right = _align_pair(full, other, full_box, other_box, "right")
            left = _align_pair(full, other, full_box, other_box, "left")
            if left is not None:
                center, mass, runs = left
                if center > 0.70 and runs <= 3 and mass >= 0.35:
                    return (
                        False,
                        f"final letter in {word!r} sits on the right "
                        "(string looks pre-reversed)",
                    )
            if right is None or right[0] > 0.35:
                return (
                    False,
                    f"final letter in {word!r} is not on the left",
                )
    return True, ""


def clipped(text: str, face: ImageFont.FreeTypeFont, box: tuple[int, int, int, int]) -> bool:
    """True when the ink bounding box does not fit inside ``box`` (x0, y0, x1, y1)."""
    left, top, right, bottom = text_bbox(text, face)
    ink_w = right - left
    ink_h = bottom - top
    box_w = box[2] - box[0]
    box_h = box[3] - box[1]
    return ink_w > box_w or ink_h > box_h


@dataclass
class GlyphReport:
    """Result of the Hebrew glyph-order check for one string."""

    passed: bool
    reason: str
    score: float


def glyph_order_report(
    text: str,
    *,
    expected: str | None = None,
    face: ImageFont.FreeTypeFont | None = None,
    footer_box: tuple[int, int, int, int] = (80, 0, 1840, 160),
) -> GlyphReport:
    """Check one caption.

    ``expected`` is the logical string the line must match. It defaults to
    ``text``. Passing a reversed ``text`` with the original ``expected`` fails.
    A reversed ``text`` that contains a Hebrew final letter also fails on its
    own, which is how a stored pre-reversed caption is caught.
    """
    face = face or font(32, 500)
    if not text.strip():
        return GlyphReport(True, "", 1.0)
    logical = text if expected is None else expected
    score = 1.0
    if logical != text:
        rendered = np.asarray(render_line(text, face, width=1800, height=120))
        reference = np.asarray(render_words_rtl(logical, face, width=1800, height=120))
        line_ref = np.asarray(render_line(logical, face, width=1800, height=120))
        score = max(_ncc(rendered, reference), _ncc(rendered, line_ref))
        if score < 0.72:
            return GlyphReport(
                False,
                "glyph order does not match the right-to-left word reference",
                score,
            )
    ok, reason, word_score = word_crops_match(text, face)
    if not ok:
        return GlyphReport(False, reason, word_score)
    finals_ok, final_reason = final_forms_on_the_left(text, face)
    if not finals_ok:
        return GlyphReport(False, final_reason, min(score, word_score))
    if clipped(text, face, footer_box):
        return GlyphReport(
            False, "caption ink does not fit in the footer box", min(score, word_score)
        )
    return GlyphReport(True, "", min(score, word_score))
