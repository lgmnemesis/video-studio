"""Crop boxes and downscale-only fitting.

4K SpaceX crops are the v3 boxes (downscale to the picture area). The recap
uses its own inner boxes, because the post already framed the footage.
"""

from __future__ import annotations

from typing import Any

from studio.errors import ToolError

# x, y, w, h on a 3840x2160 SpaceX frame.
SPACEX_4K: dict[str, list[int]] = {
    "land": [35, 26, 3756, 1663],
    "full": [0, 36, 3840, 1700],
    "split_l": [102, 498, 1792, 1002],
    "split_r": [1942, 498, 1795, 1002],
}

# Inner boxes of the 1920x1080 recap (the border and HUD sit outside these).
RECAP_1080: dict[str, list[int]] = {
    "land": [88, 196, 880, 390],
    "full": [0, 90, 1920, 778],
    "portrait": [86, 136, 381, 690],
    "split_l": [61, 258, 876, 482],
    "split_r": [981, 258, 878, 482],
}

# HUD band starts here on a 1080-tall frame. 4K is the same fraction.
HUD_Y_1080 = 880


def even(value: int) -> int:
    """Even pixel count, at least 2. yuv420 needs even sizes."""
    value = max(2, int(value))
    if value % 2:
        value -= 1
    return value


def fit_down(crop_w: float, crop_h: float, box_w: int, box_h: int) -> tuple[int, int]:
    """Largest even size that fits in the box and does not exceed the crop."""
    if crop_w <= 1 or crop_h <= 1:
        raise ToolError("crop is empty")
    scale = min(box_w / crop_w, box_h / crop_h, 1.0)
    out_w = even(int(round(crop_w * scale)))
    out_h = even(int(round(crop_h * scale)))
    if out_w > crop_w:
        out_w = even(int(crop_w))
    if out_h > crop_h:
        out_h = even(int(crop_h))
    return out_w, out_h


def assert_downscale(crop: list[float], out_size: list[int]) -> None:
    """Raise if the output is larger than the crop on either axis."""
    if out_size[0] > crop[2] or out_size[1] > crop[3]:
        raise ToolError(
            f"refusing upscale: output {out_size[0]}x{out_size[1]} "
            f"is larger than crop {int(crop[2])}x{int(crop[3])}",
            crop=list(crop),
            out_size=list(out_size),
        )


def scale_box(box: list[int], src_w: int, src_h: int, base_w: int, base_h: int) -> list[int]:
    """Scale an ``x,y,w,h`` box from a design canvas onto the real frame."""
    sx = src_w / base_w
    sy = src_h / base_h
    x_pos = int(round(box[0] * sx))
    y_pos = int(round(box[1] * sy))
    width = int(round(box[2] * sx))
    height = int(round(box[3] * sy))
    width = min(width, src_w - x_pos)
    height = min(height, src_h - y_pos)
    return [x_pos, y_pos, max(2, width), max(2, height)]


def crop_for_source(
    layout: str,
    src_w: int,
    src_h: int,
    *,
    reference: bool,
) -> list[int] | None:
    """Default crop for a layout. ``None`` means the layout uses panels."""
    if layout == "still":
        return None
    if layout == "split":
        return None
    if reference and src_h <= 1200:
        table = RECAP_1080
        base = (1920, 1080)
        key = "portrait" if layout == "portrait" else layout if layout in table else "land"
    elif layout == "portrait":
        table = RECAP_1080
        base = (1920, 1080)
        key = "portrait"
    else:
        # SpaceX originals, 4K or 1080, share one design canvas.
        table = SPACEX_4K
        base = (3840, 2160)
        key = "full" if layout == "full" else "land"
    box = table[key]
    return scale_box(box, src_w, src_h, base[0], base[1])


def split_panels(
    src_w: int,
    src_h: int,
    frame_w: int,
    video_h: int,
    *,
    reference: bool,
) -> list[dict[str, Any]]:
    """Two panels: crop, fitted size, and top-left on the canvas."""
    if reference and src_h <= 1200:
        left = scale_box(RECAP_1080["split_l"], src_w, src_h, 1920, 1080)
        right = scale_box(RECAP_1080["split_r"], src_w, src_h, 1920, 1080)
    else:
        left = scale_box(SPACEX_4K["split_l"], src_w, src_h, 3840, 2160)
        right = scale_box(SPACEX_4K["split_r"], src_w, src_h, 3840, 2160)
    gap = max(8, int(round(24 * frame_w / 1920)))
    side_margin = max(40, int(round(70 * frame_w / 1920)))
    max_w = (frame_w - 2 * side_margin - gap) // 2
    max_h = video_h - max(20, int(round(36 * video_h / 850)))
    left_size = fit_down(left[2], left[3], max_w * 2, max_h)
    # Share one panel width so the two boxes line up.
    panel_w = min(left_size[0], max_w)
    panel_h = even(int(round(panel_w * left[3] / left[2])))
    if panel_h > left[3] or panel_w > left[2]:
        panel_w, panel_h = fit_down(left[2], left[3], max_w, max_h)
    if panel_h > max_h:
        panel_w, panel_h = fit_down(left[2], left[3], max_w, max_h)
    total = panel_w * 2 + gap
    origin_x = max(0, (frame_w - total) // 2)
    origin_y = max(0, (video_h - panel_h) // 2)
    return [
        {"crop": left, "out_size": [panel_w, panel_h], "at": [origin_x, origin_y]},
        {
            "crop": right,
            "out_size": [panel_w, panel_h],
            "at": [origin_x + panel_w + gap, origin_y],
        },
    ]


def hud_limit(src_h: int) -> float:
    """Y, in source pixels, where the SpaceX HUD band begins."""
    return HUD_Y_1080 * (src_h / 1080.0)


def crop_includes_hud(crop: list[float], src_h: int) -> bool:
    """True when the crop's bottom edge crosses the HUD band."""
    y_end = float(crop[1]) + float(crop[3])
    return y_end > hud_limit(src_h) + 1.0


def max_zoom(crop: list[float], out_size: list[int]) -> float:
    """Largest zoom that still downscales the crop into ``out_size``."""
    return max(1.0, min(crop[2] / out_size[0], crop[3] / out_size[1]))


def cover_fit(crop: list[float], box_w: int, box_h: int) -> list[int]:
    """Centre-trim a crop to the box aspect (like the seed's ``scale_cover``).

    The result is still a crop of the source, so scaling it to the box is a
    downscale whenever the trimmed crop is at least the box size.
    """
    x_pos, y_pos, crop_w, crop_h = [float(v) for v in crop]
    aspect = box_w / box_h
    if crop_w / crop_h > aspect:
        new_w = crop_h * aspect
        x_pos += (crop_w - new_w) / 2.0
        crop_w = new_w
    else:
        new_h = crop_w / aspect
        y_pos += (crop_h - new_h) / 2.0
        crop_h = new_h
    return [int(round(x_pos)), int(round(y_pos)), even(int(crop_w)), even(int(crop_h))]


def schedule_pieces(
    segment: dict, frame_in: int, frame_out: int, fps: float, box: tuple[int, int]
) -> list[tuple[int, int, list[int], list[int]]]:
    """Split a segment by its ``crop_schedule`` into (frame_in, frame_out, crop, out_size).

    ``crop_schedule`` is a list of ``{"from": s, "to": s, "crop": [x, y, w, h]}`` on
    the timeline, in source pixels. Each crop is cover-fitted to ``box`` and the
    output is the box itself. Frames no entry covers use the segment's own crop.
    """
    schedule = segment.get("crop_schedule") or []
    default = (list(segment.get("crop") or []), list(segment.get("out_size") or []))
    pieces: list[tuple[int, int, list[int], list[int]]] = []
    frame = frame_in
    while frame < frame_out:
        t = frame / fps
        entry = next(
            (e for e in schedule if float(e["from"]) - 1e-6 <= t < float(e["to"])), None
        )
        if entry is None:
            starts = [int(round(float(e["from"]) * fps)) for e in schedule]
            nxt = min([s for s in starts if s > frame] + [frame_out])
            crop, out = default
        else:
            nxt = min(frame_out, int(round(float(entry["to"]) * fps)))
            crop = cover_fit(entry["crop"], box[0], box[1])
            out = [box[0], box[1]]
        nxt = max(nxt, frame + 1)
        if pieces and pieces[-1][2] == crop and pieces[-1][1] == frame:
            pieces[-1] = (pieces[-1][0], nxt, crop, out)
        else:
            pieces.append((frame, nxt, crop, out))
        frame = nxt
    return pieces


def crop_at(segment: dict, frame: int, fps: float, box: tuple[int, int]) -> list[int] | None:
    """The crop actually used at one timeline frame."""
    for start, end, crop, _out in schedule_pieces(segment, frame, frame + 1, fps, box):
        if start <= frame < end:
            return crop or None
    return segment.get("crop")
