"""Starship highlight look: navy footer, Hebrew captions, progress bar.

Caption strings, stage names, and timing all come from the project. This
module only knows the geometry and the palette.
"""

from __future__ import annotations

import math
from functools import lru_cache
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFilter

from studio.text import draw_text, font, text_bbox

NAVY = (7, 10, 18)
CREAM = (244, 241, 234)
CREAM_DIM = (184, 179, 168)
GOLD = (232, 160, 74)
RED = (220, 88, 74)
LINE = (42, 46, 56)

_COLORS = {
    "cream": CREAM,
    "dim": CREAM_DIM,
    "gold": GOLD,
    "red": RED,
    "navy": NAVY,
}


def ease_out_cubic(value: float) -> float:
    value = max(0.0, min(1.0, value))
    return 1.0 - (1.0 - value) ** 3


def ease_in_out(value: float) -> float:
    value = max(0.0, min(1.0, value))
    if value < 0.5:
        return 4 * value * value * value
    return 1 - ((-2 * value + 2) ** 3) / 2


def fade_alpha(
    t: float,
    start: float,
    end: float,
    fade_in: float = 0.30,
    fade_out: float = 0.30,
) -> float:
    """Opacity of an item visible on ``[start, end]``."""
    if t < start or t > end:
        return 0.0
    alpha = 1.0
    if fade_in > 0 and t < start + fade_in:
        alpha = ease_out_cubic((t - start) / fade_in)
    if fade_out > 0 and t > end - fade_out:
        alpha = min(alpha, ease_out_cubic((end - t) / fade_out))
    return max(0.0, min(1.0, alpha))


def with_alpha(color: tuple[int, ...], alpha: float) -> tuple[int, int, int, int]:
    base = color[3] if len(color) == 4 else 255
    return (color[0], color[1], color[2], int(max(0.0, min(1.0, alpha)) * base))


def make_starfield(width: int, height: int, seed: int = 42) -> Image.Image:
    """Deterministic navy starfield used behind portrait, split, and the intro."""
    rng = np.random.default_rng(seed)
    arr = np.zeros((height, width, 3), dtype=np.float32)
    gradient = np.linspace(0, 1, height)[:, None]
    arr[:, :, 0] = 6 + 8 * gradient
    arr[:, :, 1] = 8 + 8 * gradient
    arr[:, :, 2] = 16 + 10 * (1 - gradient * 0.3)
    for _ in range(6):
        center_x = int(rng.integers(0, width))
        center_y = int(rng.integers(0, height))
        sigma = float(rng.uniform(180, 420)) * (width / 1920)
        grid_x = np.arange(width)[None, :]
        grid_y = np.arange(height)[:, None]
        blob = np.exp(
            -((grid_x - center_x) ** 2 + (grid_y - center_y) ** 2) / (2 * sigma * sigma)
        )
        color = rng.choice(
            [
                np.array([18, 22, 40]),
                np.array([30, 18, 12]),
                np.array([12, 20, 32]),
            ]
        )
        arr += blob[:, :, None] * color
    count = 550
    xs = rng.integers(0, width, count)
    ys = rng.integers(0, height, count)
    brightness = rng.uniform(70, 255, count)
    radius = rng.choice([1, 1, 1, 2, 2, 3], count)
    for x_pos, y_pos, bright, rad in zip(xs, ys, brightness, radius):
        radius_i = int(rad)
        y0 = max(0, int(y_pos) - radius_i)
        y1 = min(height, int(y_pos) + radius_i + 1)
        x0 = max(0, int(x_pos) - radius_i)
        x1 = min(width, int(x_pos) + radius_i + 1)
        for yy in range(y0, y1):
            for xx in range(x0, x1):
                dist = math.hypot(xx - int(x_pos), yy - int(y_pos))
                if dist <= radius_i + 0.3:
                    gain = math.exp(-dist * dist / max(0.35, radius_i * 0.6))
                    arr[yy, xx] = np.maximum(arr[yy, xx], gain * bright)
    return Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB")


def make_scrim(width: int, height: int, video_h: int) -> Image.Image:
    """Soft fade at the bottom of the picture into the footer."""
    alpha = np.zeros((height, width), dtype=np.float32)
    top = max(0, video_h - 70)
    span = max(1, video_h - top)
    for y_pos in range(top, video_h):
        alpha[y_pos, :] = ((y_pos - top) / span) ** 1.15 * 140
    for y_pos in range(0, min(90, height)):
        alpha[y_pos, :] = np.maximum(alpha[y_pos, :], (1 - y_pos / 90) * 50)
    out = np.zeros((height, width, 4), dtype=np.uint8)
    out[:, :, 3] = np.clip(alpha, 0, 255).astype(np.uint8)
    return Image.fromarray(out, "RGBA")


@lru_cache(maxsize=4)
def starfield_cached(width: int, height: int) -> Image.Image:
    return make_starfield(width, height)


@lru_cache(maxsize=4)
def scrim_cached(width: int, height: int, video_h: int) -> Image.Image:
    return make_scrim(width, height, video_h)


def stage_states(t: float, project: dict[str, Any]) -> list[str]:
    """Per-stage state: future, active, done, or failed. Rules live in the project."""
    progress = (project.get("overlays") or {}).get("progress") or {}
    stages = progress.get("stages") or []
    rules = progress.get("rules") or []
    show_from = float(progress.get("show_from") or 0.0)
    states = ["future"] * len(stages)
    if t < show_from:
        return states
    for rule in rules:
        index = int(rule["stage"])
        if index < 0 or index >= len(states):
            continue
        failed_at = rule.get("failed_at")
        done_at = rule.get("done_at")
        active_at = rule.get("active_at")
        if failed_at is not None and t >= float(failed_at):
            states[index] = "failed"
        elif done_at is not None and t >= float(done_at):
            states[index] = "done"
        elif active_at is not None and t >= float(active_at):
            states[index] = "active"
    return states


def _gap_hit(t: float, project: dict[str, Any]) -> bool:
    gaps = (project.get("template_data") or {}).get("progress_gaps") or []
    return any(float(a) <= t < float(b) for a, b in gaps)


def draw_progress(overlay: Image.Image, t: float, alpha: float, project: dict[str, Any]) -> None:
    """Six-stage RTL progress bar in the navy footer."""
    if alpha <= 0.01 or _gap_hit(t, project):
        return
    progress = (project.get("overlays") or {}).get("progress") or {}
    stages = progress.get("stages") or []
    if len(stages) < 2:
        return
    width, height = overlay.size
    video_h = int(project["video_h"])
    draw = ImageDraw.Draw(overlay)
    draw.rectangle((0, video_h, width, height), fill=(8, 10, 18, int(250 * alpha)))
    draw.rectangle((0, video_h, width, video_h + 2), fill=with_alpha(GOLD, alpha * 0.55))
    margin = int(80 * width / 1920)
    y_line = height - int(50 * height / 1080)
    usable = width - 2 * margin
    xs = [width - margin - int(i * usable / (len(stages) - 1)) for i in range(len(stages))]
    states = stage_states(t, project)
    draw.line([(xs[-1], y_line), (xs[0], y_line)], fill=with_alpha(LINE, alpha * 0.95), width=2)
    last = -1
    for index, state in enumerate(states):
        if state in {"done", "active", "failed"}:
            last = index
    if last >= 0:
        draw.line([(xs[0], y_line), (xs[last], y_line)], fill=with_alpha(GOLD, alpha), width=3)
    scale = width / 1920
    label_font = font(max(12, int(20 * scale)), 500)
    label_bold = font(max(12, int(20 * scale)), 700)
    for index, name in enumerate(stages):
        x_pos = xs[index]
        state = states[index]
        radius = 8 if state == "active" else 5
        if state in {"done", "active"}:
            color = GOLD
        elif state == "failed":
            color = RED
        else:
            color = (80, 84, 96)
        draw.ellipse(
            (x_pos - radius, y_line - radius, x_pos + radius, y_line + radius),
            fill=with_alpha(color, alpha),
        )
        if state == "failed":
            arm = 4
            ink = with_alpha(CREAM, alpha)
            draw.line(
                [(x_pos - arm, y_line - arm), (x_pos + arm, y_line + arm)],
                fill=ink,
                width=2,
            )
            draw.line(
                [(x_pos + arm, y_line - arm), (x_pos - arm, y_line + arm)],
                fill=ink,
                width=2,
            )
        elif state == "done":
            draw.line(
                [(x_pos - 3, y_line), (x_pos - 1, y_line + 3), (x_pos + 4, y_line - 3)],
                fill=with_alpha(NAVY, alpha),
                width=2,
            )
        face = label_bold if state in {"active", "done", "failed"} else label_font
        if state in {"active", "done"}:
            lab_color = CREAM
        elif state == "failed":
            lab_color = RED
        else:
            lab_color = CREAM_DIM
        draw_text(
            draw,
            (x_pos, y_line + int(14 * scale)),
            str(name),
            face,
            with_alpha(lab_color, alpha),
            anchor="mt",
        )


def _active_captions(project: dict[str, Any], t: float) -> list[dict[str, Any]]:
    found = []
    for caption in project.get("captions") or []:
        if float(caption["at"]) - 0.02 <= t <= float(caption["to"]) + 0.02:
            found.append(caption)
    return found


def _draw_footer_captions(
    overlay: Image.Image,
    t: float,
    project: dict[str, Any],
    alpha: float,
) -> None:
    width, _height = overlay.size
    video_h = int(project["video_h"])
    scale = width / 1920
    draw = ImageDraw.Draw(overlay)
    titles = [c for c in _active_captions(project, t) if c.get("kind") == "title"]
    lines = [c for c in _active_captions(project, t) if c.get("kind") == "line"]
    credits = [c for c in _active_captions(project, t) if c.get("kind") == "credit"]
    if titles:
        cap = titles[0]
        local = t - float(cap["at"])
        slide = (1 - ease_out_cubic(min(1.0, local / 0.35))) * 28 * scale
        draw_text(
            draw,
            (width - 80 * scale + slide, video_h + 14 * scale),
            cap["he"],
            font(max(16, int(42 * scale)), 800),
            with_alpha(CREAM, alpha),
            anchor="rt",
        )
        y_rule = video_h + int(60 * scale)
        draw.rectangle(
            (width - 80 * scale - 56 * scale, y_rule, width - 80 * scale, y_rule + 3),
            fill=with_alpha(GOLD, alpha),
        )
    y_pos = video_h + 70 * scale
    body = font(max(12, int(26 * scale)), 400)
    for index, cap in enumerate(lines):
        line_alpha = alpha * fade_alpha(
            t,
            float(cap["at"]) + 0.12 + index * 0.06,
            float(cap["to"]),
            fade_in=0.22,
            fade_out=0.28,
        )
        draw_text(
            draw,
            (width - 80 * scale, y_pos),
            cap["he"],
            body,
            with_alpha(CREAM, line_alpha * 0.96),
            anchor="rt",
        )
        y_pos += 32 * scale
    credit_font = font(max(11, int(18 * scale)), 400)
    for cap in credits:
        credit_alpha = alpha * fade_alpha(
            t, float(cap["at"]) + 0.3, float(cap["to"]), fade_in=0.25, fade_out=0.28
        )
        draw_text(
            draw,
            (width - 80 * scale, video_h + 128 * scale),
            cap["he"],
            credit_font,
            with_alpha(CREAM_DIM, credit_alpha),
            anchor="rt",
        )


def _count_value(target: int, local_t: float, delay: float, dur: float) -> int:
    if local_t <= delay:
        return 0
    return int(round(ease_out_cubic((local_t - delay) / max(0.05, dur)) * target))


def _format_count(kind: str, value: int) -> str:
    if kind == "speed":
        return f"{value:,}"
    return str(value)


def _draw_stat(
    overlay: Image.Image,
    x_pos: int,
    y_pos: int,
    value: str,
    label: str,
    alpha: float,
    scale: float,
) -> int:
    value_font = font(max(28, int(92 * scale)), 800)
    label_font = font(max(12, int(22 * scale)), 500)
    value_box = value_font.getbbox(value)
    value_w = value_box[2] - value_box[0]
    label_box = text_bbox(label, label_font)
    label_w = label_box[2] - label_box[0]
    box_w = max(value_w, label_w) + int(40 * scale)
    box_h = int(132 * scale)
    pill = Image.new("RGBA", overlay.size, (0, 0, 0, 0))
    ImageDraw.Draw(pill).rounded_rectangle(
        (x_pos - 18, y_pos - 12, x_pos - 18 + box_w, y_pos - 12 + box_h),
        radius=int(16 * scale),
        fill=(0, 0, 0, int(155 * alpha)),
    )
    overlay.alpha_composite(pill)
    draw = ImageDraw.Draw(overlay)
    draw.text(
        (x_pos, y_pos),
        value,
        font=value_font,
        fill=with_alpha(GOLD, alpha),
        anchor="lt",
    )
    draw_text(
        draw,
        (x_pos, y_pos + int(88 * scale)),
        label,
        label_font,
        with_alpha(CREAM, alpha * 0.95),
        anchor="lt",
    )
    return box_w


def _draw_counters(overlay: Image.Image, t: float, project: dict[str, Any], alpha: float) -> None:
    width = overlay.size[0]
    scale = width / 1920
    counters = (project.get("overlays") or {}).get("counters") or []
    x_pos = int(70 * scale)
    y_pos = int(52 * scale)
    for counter in counters:
        start = float(counter["at"])
        end = float(counter["to"])
        if t < start or t > end:
            continue
        local = t - start
        delay = float(counter.get("delay") or 0.0)
        dur = float(counter.get("dur") or 0.8)
        stat_alpha = alpha * fade_alpha(t, start + delay, end, fade_in=0.2, fade_out=0.25)
        kind = counter.get("kind") or "count"
        if kind == "text":
            _draw_stat(
                overlay,
                x_pos,
                y_pos,
                str(counter.get("value") or ""),
                counter["label"],
                stat_alpha,
                scale,
            )
        elif kind == "dual":
            cursor = x_pos
            for item in counter.get("items") or []:
                value = _count_value(
                    int(item["target"]),
                    local,
                    float(item.get("delay") or delay),
                    float(item.get("dur") or dur),
                )
                used = _draw_stat(
                    overlay,
                    cursor,
                    y_pos,
                    _format_count(item.get("format") or "count", value),
                    item["label"],
                    stat_alpha,
                    scale,
                )
                cursor += used + int(16 * scale)
        else:
            value = _count_value(int(counter.get("target") or 0), local, delay, dur)
            _draw_stat(
                overlay,
                x_pos,
                y_pos,
                _format_count(kind, value),
                counter.get("label") or "",
                stat_alpha,
                scale,
            )


def _draw_intro(overlay: Image.Image, t: float, project: dict[str, Any]) -> None:
    intro = (project.get("template_data") or {}).get("intro") or {}
    start = float(intro.get("at") or 0.0)
    end = float(intro.get("to") or 0.0)
    if end <= start or t > end:
        return
    alpha = fade_alpha(t, start, end, fade_in=0.45, fade_out=0.40)
    if alpha <= 0.01:
        return
    width, _height = overlay.size
    scale = width / 1920
    draw = ImageDraw.Draw(overlay)
    center = width // 2
    rule = intro.get("rule") or {}
    if rule:
        growth = ease_out_cubic(max(0.0, min(1.0, (t - float(rule.get("delay") or 0.35)) / 0.6)))
        rule_w = int(float(rule.get("w") or 220) * scale * growth)
        y_rule = int(float(rule.get("y") or 560) * scale)
        if rule_w > 0:
            draw.rectangle(
                (center - rule_w, y_rule, center + rule_w, y_rule + 2),
                fill=with_alpha(GOLD, alpha),
            )
    for item in intro.get("items") or []:
        item_alpha = alpha * fade_alpha(
            t,
            start + float(item.get("delay") or 0.0),
            end,
            fade_in=0.35,
            fade_out=0.40,
        )
        color = _COLORS.get(item.get("color") or "cream", CREAM)
        face = font(
            max(12, int(float(item.get("size") or 40) * scale)),
            int(item.get("weight") or 500),
        )
        y_pos = int(float(item.get("y") or 400) * (overlay.size[1] / 1080))
        text = item.get("he") or item.get("text") or ""
        if item.get("he"):
            draw_text(draw, (center, y_pos), text, face, with_alpha(color, item_alpha), anchor="mt")
        else:
            draw.text(
                (center, y_pos),
                text,
                font=face,
                fill=with_alpha(color, item_alpha),
                anchor="mt",
            )


def _draw_closing(overlay: Image.Image, t: float, project: dict[str, Any]) -> None:
    closing = (project.get("template_data") or {}).get("closing") or {}
    start = float(closing.get("at") or 0.0)
    end = float(closing.get("to") or 0.0)
    if end <= start or not (start <= t <= end):
        return
    alpha = fade_alpha(t, start, end, fade_in=0.35, fade_out=0.35)
    width, height = overlay.size
    scale = width / 1920
    draw = ImageDraw.Draw(overlay)
    center = width // 2
    y_pos = int(height * 0.42)
    for item in closing.get("lines") or []:
        text = item.get("he") or ""
        face = font(
            max(14, int(float(item.get("size") or 36) * scale)),
            int(item.get("weight") or 500),
        )
        color = _COLORS.get(item.get("color") or "cream", CREAM)
        draw_text(draw, (center, y_pos), text, face, with_alpha(color, alpha), anchor="mt")
        y_pos += int(float(item.get("step") or 56) * scale)


def build_overlay(t: float, project: dict[str, Any]) -> Image.Image:
    """RGBA overlay for one timestamp: intro, footer, captions, counters."""
    width, height = project["size"]
    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    _draw_intro(overlay, t, project)
    captions = _active_captions(project, t)
    alpha = 1.0
    if captions:
        start = min(float(c["at"]) for c in captions)
        end = max(float(c["to"]) for c in captions)
        alpha = fade_alpha(t, start, end, fade_in=0.28, fade_out=0.28)
    progress = (project.get("overlays") or {}).get("progress") or {}
    progress_on = t >= float(progress.get("show_from") or 0)
    if progress_on or alpha > 0.01:
        scrim = scrim_cached(width, height, int(project["video_h"]))
        if 0.02 < alpha < 0.999:
            arr = np.array(scrim)
            arr[:, :, 3] = (arr[:, :, 3].astype(np.float32) * alpha).astype(np.uint8)
            overlay.alpha_composite(Image.fromarray(arr, "RGBA"))
        elif alpha >= 0.999:
            overlay.alpha_composite(scrim)
        draw_progress(overlay, t, max(alpha, 0.9 if progress_on else 0.0), project)
        if alpha > 0.01:
            _draw_footer_captions(overlay, t, project, alpha)
            _draw_counters(overlay, t, project, alpha)
    _draw_closing(overlay, t, project)
    return overlay


def composite(base: Image.Image, overlay: Image.Image) -> Image.Image:
    """Flatten an RGBA overlay onto an RGB picture."""
    merged = Image.alpha_composite(base.convert("RGBA"), overlay)
    return merged.convert("RGB")


def blur_cover(crop: Image.Image, width: int, height: int) -> Image.Image:
    """Dim blurred cover used behind a portrait crop."""
    scale = max(width / crop.size[0], height / crop.size[1]) * 1.15
    bw, bh = int(crop.size[0] * scale), int(crop.size[1] * scale)
    bg = crop.resize((max(2, bw), max(2, bh)), Image.Resampling.BILINEAR)
    x0 = max(0, (bg.size[0] - width) // 2)
    y0 = max(0, (bg.size[1] - height) // 2)
    bg = bg.crop((x0, y0, x0 + width, y0 + height))
    small = bg.resize((max(2, width // 8), max(2, height // 8)), Image.Resampling.BILINEAR)
    small = small.filter(ImageFilter.GaussianBlur(6))
    bg = small.resize((width, height), Image.Resampling.BILINEAR)
    bg = ImageEnhance.Brightness(bg).enhance(0.40)
    field = starfield_cached(width, height).crop((0, 0, width, height))
    return Image.blend(bg, field, 0.45)
