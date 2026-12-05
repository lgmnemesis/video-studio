"""Thumbnail NCC matching: which clip, and the constant frame offset.

This is the algorithm from the Nov 15 matcher: grayscale thumbs, mean-removed
normalized cross-correlation, then a per-segment median offset. A segment
whose offset is not constant is marked as drift.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from studio.thumbs import normalize

# A shot is an original only when its trusted samples reach this NCC.
# Graphics, stills, and the shore view sit below it (the Nov 15 misses).
TRUST_SCORE = 0.90
# Samples under this are noise, not evidence for any clip.
WEAK_SCORE = 0.50
# Same constant offset. Wider than 1 frame so 29.97 jitter stays one shot.
OFFSET_SLACK = 8.0
# Window-best within this of the locked offset is a near-tie, not drift.
HOLD_MARGIN = 0.02
# A shot is one constant when this fraction of argmax offsets agree.
TIGHT_FRACTION = 0.75
MIN_TRUSTED = 4


@dataclass
class OffsetResult:
    """Median offset and score stats for one reference range."""

    offset_frames: float
    median_score: float
    min_score: float
    drift: bool
    drift_frames: float
    samples: int


def best_in_window(
    ref_vec: np.ndarray,
    source: np.ndarray,
    center: int | None,
    window: int,
) -> tuple[int, float]:
    """Index and score of the best source frame for one reference vector."""
    if len(source) == 0:
        return 0, 0.0
    if center is None:
        lo, hi = 0, len(source)
    else:
        lo = max(0, center - window)
        hi = min(len(source), center + window + 1)
    if hi <= lo:
        return max(0, min(len(source) - 1, center or 0)), 0.0
    scores = source[lo:hi] @ ref_vec
    local = int(np.argmax(scores))
    return lo + local, float(scores[local])


def match_offset(
    ref_frames: np.ndarray,
    src_frames: np.ndarray,
    ref_start: int,
    ref_end: int,
    *,
    guess: float | None = None,
    window: int = 45,
    step: int = 1,
    row0: int = 0,
    row1: int | None = None,
) -> OffsetResult:
    """Median ``src_index - ref_index`` over ``[ref_start, ref_end)``.

    ``guess`` is an approximate offset. The search stays inside ±``window``
    frames of that guess. Without a guess the full source is searched, which
    is only cheap for short clips. ``row0:row1`` is the thumbnail band used
    for the correlation (the broadcast matcher trims the HUD rows).

    The integer is the median of the windowed argmax, the same estimator the
    Nov 15 matcher used. A caller guess does not override that median: on a
    flat score surface the unconstrained argmax wanders by a frame or two
    while the windowed median stays put. When the argmax is *not* one
    constant (a layout change scatters it) and the guess still scores within
    ``HOLD_MARGIN`` of every window-best, the guess is the clip's constant
    and the scatter is rejected.
    """
    ref_norm = normalize(ref_frames, row0, row1)
    src_norm = normalize(src_frames, row0, row1)
    end = min(ref_end, len(ref_norm))
    start = max(0, ref_start)
    samples: list[tuple[int, float, float]] = []
    for ref_index in range(start, end, step):
        center = None if guess is None else int(round(ref_index + guess))
        src_index, score = best_in_window(ref_norm[ref_index], src_norm, center, window)
        samples.append((ref_index, float(src_index - ref_index), score))
    if not samples:
        return OffsetResult(0.0, 0.0, 0.0, True, 0.0, 0)
    arr = np.array([item[1] for item in samples], dtype=np.float64)
    score_arr = np.array([item[2] for item in samples], dtype=np.float64)
    search_median = float(np.median(arr))

    def _hold_fraction(locked_at: int) -> float:
        held = 0
        for ref_index, raw_off, best in samples:
            locked = _best_near(ref_norm, src_norm, ref_index, locked_at)
            near = best - locked <= HOLD_MARGIN or abs(raw_off - locked_at) <= 1.0
            held += int(near)
        return held / len(samples)

    def _constant(offset: int) -> OffsetResult:
        return OffsetResult(
            offset_frames=float(offset),
            median_score=float(np.median(score_arr)),
            min_score=float(score_arr.min()),
            drift=False,
            drift_frames=0.0,
            samples=len(samples),
        )

    anchor = int(np.round(search_median))
    tight = float(np.mean(np.abs(arr - search_median) <= OFFSET_SLACK))
    if tight >= TIGHT_FRACTION and _hold_fraction(anchor) >= TIGHT_FRACTION:
        return _constant(anchor)
    # Scattered argmax. A layout change does this. Keep the clip constant
    # when that offset still ties the window-best.
    if guess is not None:
        guessed = int(np.round(float(guess)))
        if _hold_fraction(guessed) >= TIGHT_FRACTION:
            return _constant(guessed)
    # The locked offset really loses. Half-medians catch a mid-shot change.
    mid = len(arr) // 2
    if mid >= 2 and len(arr) - mid >= 2:
        drift_frames = abs(float(np.median(arr[:mid])) - float(np.median(arr[mid:])))
    else:
        drift_frames = float(np.max(np.abs(arr - search_median)))
    return OffsetResult(
        offset_frames=search_median,
        median_score=float(np.median(score_arr)),
        min_score=float(score_arr.min()),
        drift=drift_frames > 1.0,
        drift_frames=drift_frames,
        samples=len(samples),
    )


def cluster_hits(
    ref_indexes: np.ndarray,
    src_indexes: np.ndarray,
    scores: np.ndarray,
    clip_ids: list[str],
    *,
    min_samples: int = 4,
    min_score: float = 0.42,
    offset_slack: float = 8.0,
) -> list[dict]:
    """Group per-sample winners into constant-offset shots.

    ``clip_ids[i]`` is the winning clip for sample ``i``. Samples are in
    increasing reference-frame order.
    """
    shots: list[dict] = []
    if len(ref_indexes) == 0:
        return shots
    begin = 0
    for index in range(1, len(ref_indexes) + 1):
        split = index == len(ref_indexes)
        if not split:
            same_clip = clip_ids[index] == clip_ids[begin]
            off_now = float(src_indexes[index] - ref_indexes[index])
            off_prev = float(src_indexes[index - 1] - ref_indexes[index - 1])
            split = (not same_clip) or abs(off_now - off_prev) > offset_slack
        if not split:
            continue
        chunk_ref = ref_indexes[begin:index]
        chunk_src = src_indexes[begin:index]
        chunk_score = scores[begin:index]
        if len(chunk_ref) >= min_samples and float(np.median(chunk_score)) >= min_score:
            offs = chunk_src.astype(np.float64) - chunk_ref.astype(np.float64)
            shots.append(
                {
                    "clip_id": clip_ids[begin],
                    "ref_frame": int(chunk_ref[0]),
                    "ref_frame_end": int(chunk_ref[-1]),
                    "offset_frames": float(np.median(offs)),
                    "score": float(np.median(chunk_score)),
                    "min_score": float(chunk_score.min()),
                    "samples": int(len(chunk_ref)),
                    "drift_frames": float(np.max(np.abs(offs - np.median(offs)))),
                }
            )
        begin = index
    return shots


def _score_at(ref_norm: np.ndarray, src_norm: np.ndarray, ref_index: int, src_index: int) -> float:
    if src_index < 0 or src_index >= len(src_norm):
        return -1.0
    return float(src_norm[src_index] @ ref_norm[ref_index])


def _best_near(ref_norm: np.ndarray, src_norm: np.ndarray, ref_index: int, anchor: int) -> float:
    """Best NCC at offset ``anchor`` and one frame either side.

    ``anchor`` is ``src_index - ref_index``, not a source index.
    """
    best = -1.0
    for delta in (-1, 0, 1):
        src_index = ref_index + anchor + delta
        best = max(best, _score_at(ref_norm, src_norm, ref_index, src_index))
    return best


def _offset_groups(
    pairs: list[tuple[float, float]],
    slack: float,
) -> list[list[tuple[float, float]]]:
    """Group ``(offset, score)`` pairs whose offsets sit within ``slack``."""
    if not pairs:
        return []
    ordered = sorted(pairs, key=lambda item: item[0])
    groups: list[list[tuple[float, float]]] = [[ordered[0]]]
    for pair in ordered[1:]:
        if pair[0] - groups[-1][-1][0] <= slack:
            groups[-1].append(pair)
        else:
            groups.append([pair])
    return groups


def _dominant_offsets(
    clip_ids: list[str],
    offsets: np.ndarray,
    scores: np.ndarray,
    trust_score: float,
    slack: float,
    min_trusted: int,
) -> dict[str, list[float]]:
    """Per clip, the constant offset of the longest high-score cluster.

    A second cluster is kept only when it is itself clearly above the floor.
    A short near-tie (the offset-500 glitch inside a 600 shot) is not one.
    """
    by_clip: dict[str, list[tuple[float, float]]] = {}
    for clip, offset, score in zip(clip_ids, offsets, scores, strict=False):
        if clip and float(score) >= trust_score:
            by_clip.setdefault(str(clip), []).append((float(offset), float(score)))
    found: dict[str, list[float]] = {}
    for clip, pairs in by_clip.items():
        groups = [
            group
            for group in _offset_groups(pairs, slack)
            if len(group) >= min_trusted
        ]
        if not groups:
            continue
        groups.sort(key=len, reverse=True)
        chosen = [groups[0]]
        for extra in groups[1:]:
            extra_score = float(np.median([item[1] for item in extra]))
            if extra_score >= 0.97:
                chosen.append(extra)
        found[clip] = [float(np.median([item[0] for item in group])) for group in chosen]
    return found


def _mode(values: list[str]) -> str:
    if not values:
        return ""
    counts: dict[str, int] = {}
    for value in values:
        counts[value] = counts.get(value, 0) + 1
    return max(counts, key=lambda key: counts[key])


def _merge_close(shots: list[dict], slack: float, max_gap: int) -> list[dict]:
    """Join same-clip fragments whose offsets agree and whose gap is empty."""
    if not shots:
        return []
    ordered = sorted(shots, key=lambda shot: int(shot["ref_frame"]))
    merged: list[dict] = [dict(ordered[0])]
    for shot in ordered[1:]:
        prev = merged[-1]
        gap = int(shot["ref_frame"]) - int(prev["ref_frame_end"])
        same = shot["clip_id"] == prev["clip_id"]
        close = abs(float(shot["offset_frames"]) - float(prev["offset_frames"])) <= slack
        if same and close and gap <= max_gap:
            if float(shot["score"]) > float(prev["score"]) or (
                float(shot["score"]) == float(prev["score"])
                and int(shot["samples"]) > int(prev["samples"])
            ):
                prev["offset_frames"] = shot["offset_frames"]
                prev["region"] = shot.get("region") or prev.get("region") or ""
            prev["ref_frame_end"] = int(shot["ref_frame_end"])
            prev["samples"] = int(prev["samples"]) + int(shot["samples"])
            prev["min_score"] = min(float(prev["min_score"]), float(shot["min_score"]))
            prev["score"] = max(float(prev["score"]), float(shot["score"]))
            continue
        merged.append(dict(shot))
    return merged


def consolidate_shots(
    ref_indexes: np.ndarray,
    src_indexes: np.ndarray,
    scores: np.ndarray,
    clip_ids: list[str],
    regions: list[str] | None = None,
    *,
    trust_score: float = TRUST_SCORE,
    weak_score: float = WEAK_SCORE,
    offset_slack: float = OFFSET_SLACK,
    min_trusted: int = MIN_TRUSTED,
    step: int = 1,
    max_gap: int = 450,
) -> list[dict]:
    """Shots that clear the score floor, each at one constant offset.

    Samples below ``trust_score`` are kept only when they agree with that
    clip's dominant offset. A sub-shot whose offset disagrees, and whose NCC
    is not clearly better, is dropped. The result is what the plan may call
    an original. Everything else stays on the reference.
    """
    count = len(ref_indexes)
    if count == 0 or len(clip_ids) != count:
        return []
    offsets = src_indexes.astype(np.float64) - ref_indexes.astype(np.float64)
    dominants = _dominant_offsets(
        clip_ids, offsets, scores, trust_score, offset_slack, min_trusted
    )
    keep_ref: list[int] = []
    keep_src: list[int] = []
    keep_score: list[float] = []
    keep_clip: list[str] = []
    keep_region: list[str] = []
    for index in range(count):
        clip = clip_ids[index]
        score = float(scores[index])
        if not clip or score < weak_score:
            continue
        dom = dominants.get(clip)
        if not dom:
            continue
        offset = float(offsets[index])
        agrees = any(abs(offset - item) <= offset_slack for item in dom)
        if not agrees:
            continue
        keep_ref.append(int(ref_indexes[index]))
        keep_src.append(int(src_indexes[index]))
        keep_score.append(score)
        keep_clip.append(clip)
        region = regions[index] if regions and index < len(regions) else ""
        keep_region.append(region)
    if len(keep_ref) < min_trusted:
        return []
    rough = cluster_hits(
        np.asarray(keep_ref, dtype=np.int32),
        np.asarray(keep_src, dtype=np.int32),
        np.asarray(keep_score, dtype=np.float64),
        keep_clip,
        min_samples=min_trusted,
        min_score=weak_score,
        offset_slack=offset_slack,
    )
    rough = _merge_close(rough, offset_slack, max_gap)
    locked: list[dict] = []
    for shot in rough:
        trusted_off: list[float] = []
        trusted_score: list[float] = []
        regs: list[str] = []
        start = int(shot["ref_frame"])
        stop = int(shot["ref_frame_end"])
        for ref, src, score, clip, region in zip(
            keep_ref, keep_src, keep_score, keep_clip, keep_region, strict=True
        ):
            if clip != shot["clip_id"] or ref < start or ref > stop:
                continue
            if region:
                regs.append(region)
            if score >= trust_score:
                trusted_off.append(float(src - ref))
                trusted_score.append(score)
        if len(trusted_off) < min_trusted:
            continue
        median = float(np.median(np.array(trusted_off, dtype=np.float64)))
        rounded = np.round(np.array(trusted_off, dtype=np.float64)).astype(int)
        values, counts = np.unique(rounded, return_counts=True)
        # Mode of the integer offsets. A tie goes to whichever is nearer the median.
        best_count = int(counts.max())
        candidates = [
            int(value)
            for value, count in zip(values, counts)
            if int(count) == best_count
        ]
        shot["offset_frames"] = min(candidates, key=lambda value: abs(value - median))
        shot["score"] = float(np.median(np.array(trusted_score, dtype=np.float64)))
        shot["min_score"] = float(min(trusted_score))
        shot["region"] = _mode(regs)
        shot["drift_frames"] = 0.0
        shot["ref_frame_end"] = int(shot["ref_frame_end"]) + int(step)
        if shot["score"] >= trust_score:
            locked.append(shot)
    return locked
