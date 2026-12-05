"""trace_original and match_frames."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import numpy as np

from studio.context import open_context
from studio.errors import ToolError
from studio.ffmpeg_util import probe_media
from studio.log import log
from studio.matching import consolidate_shots, match_offset
from studio.registry import register, schema
from studio.thumbs import load_thumbs, normalize
from studio.tools.sources import _apply_probe, _from_xpost, _upsert, maybe_normalize

_STEP = 8
# Rows kept from a 36-tall thumb. Drops the broadcast HUD along the bottom.
_ROW0 = 3
_ROW1 = 26


def _reference(project: dict) -> dict:
    for source in project["sources"]:
        if source.get("role") == "reference":
            return source
    raise ToolError("trace_original needs a reference source (fetch_source first)")


def _regions(width: int, height: int) -> dict[str, tuple[int, int, int, int] | None]:
    """Matcher crops, copied from the Nov 15 thumbnail search (x, y, w, h)."""
    if width < 1600 or height < 900:
        return {"full": None}
    return {
        "full": None,
        "land": (88, 196, 880, 495),
        "splitL": (61, 258, 876, 482),
        "splitR": (981, 258, 878, 482),
        "port": (86, 136, 381, 690),
    }


def _smooth(clips: list[str], refs: np.ndarray, srcs: np.ndarray) -> None:
    """Drop one-sample glitches so a shot stays one constant-offset run."""
    count = len(clips)
    for _ in range(2):
        for index in range(1, count - 1):
            if clips[index - 1] != clips[index + 1] or clips[index] == clips[index - 1]:
                continue
            off_prev = float(srcs[index - 1] - refs[index - 1])
            off_next = float(srcs[index + 1] - refs[index + 1])
            if abs(off_prev - off_next) <= 3:
                clips[index] = clips[index - 1]
                srcs[index] = int(round(refs[index] + off_prev))


def _rows(args: dict) -> tuple[int, int]:
    row0 = int(args["row0"]) if args.get("row0") is not None else _ROW0
    row1 = int(args["row1"]) if args.get("row1") is not None else _ROW1
    return row0, row1


def _pull_fps(source: dict, project_fps: float) -> float | None:
    """Project fps when the file needs an fps filter, else None."""
    native = source.get("fps")
    if native and abs(float(native) - float(project_fps)) >= 0.02:
        return float(project_fps)
    return None


def _match_media(source: dict) -> str:
    return str(source.get("match_path") or source["local_path"])


def _prepare_candidate(ctx, post: dict) -> dict:
    """Register-ready original: 4K for the picture, 1080 for thumbnail matching."""
    source = _from_xpost(ctx, post, "original", {})
    if not source.get("owner"):
        source["owner"] = "SpaceX"
        source["handle"] = "SpaceX"
        source["credit"] = "וידאו: SpaceX"
    post_id = source.get("post_id") or ""
    if not source.get("url") and post_id:
        source["url"] = f"https://x.com/SpaceX/status/{post_id}"
    files = {str(key): str(value) for key, value in (post.get("local_files") or {}).items()}
    source["files"] = files
    match = source["local_path"]
    alt = files.get("1080")
    if alt and Path(alt).is_file():
        match = alt
    source["match_path"] = match
    _apply_probe(source, probe_media(source["local_path"]))
    maybe_normalize(source, ctx.project, ctx.cache_dir)
    return source


def _candidate_posts(args: dict) -> list[dict]:
    posts: list[dict] = []
    if args.get("candidate_file"):
        payload = json.loads(Path(str(args["candidate_file"])).read_text(encoding="utf-8"))
        if isinstance(payload, dict):
            payload = payload.get("posts") or payload.get("candidates") or []
        posts.extend(payload)
    posts.extend(args.get("candidates") or [])
    local_dir = args.get("local_dir")
    if local_dir:
        folder = Path(str(local_dir))
        for post in posts:
            files = dict(post.get("local_files") or {})
            post_id = str(post.get("id") or "")
            for suffix in ("2160", "1080"):
                path = folder / f"{post_id}_{suffix}.mp4"
                if path.is_file():
                    files[suffix] = str(path)
            post["local_files"] = files
    prepared = []
    for post in posts:
        if isinstance(post, str) and post.startswith("https://"):
            stem = Path(post.split("?", 1)[0]).stem or "clip"
            variant = {"url": post, "content_type": "video/mp4"}
            prepared.append({"id": stem, "variants": [variant], "download": True})
        elif isinstance(post, str):
            prepared.append({"id": Path(post).stem, "local_files": {"0": post}, "variants": []})
        else:
            prepared.append(post)
    return prepared


def _has_local_file(post: dict) -> bool:
    files = post.get("local_files") or {}
    return any(Path(str(path)).is_file() for path in files.values())


def _may_fetch(post: dict, args: dict) -> bool:
    """Candidates are downloaded only when asked: bare https URLs, or download=true.

    Without that, a candidate with no file on disk is skipped. This keeps a
    25-post candidate list from pulling every 4K variant over the network.
    """
    return _has_local_file(post) or bool(post.get("download") or args.get("download"))


@register(
    "trace_original",
    "Match reference shots against candidate clips: x_post objects, local files, "
    "or public https media URLs the bot supplied (downloaded anonymously when "
    "download=true or given as bare URLs). Registers the chosen originals. "
    "Never calls x.com pages, never uses credentials.",
    schema(
        {
            "candidates": {"type": "array"},
            "candidate_file": {"type": "string"},
            "local_dir": {"type": "string"},
            "step": {"type": "integer"},
            "download": {"type": "boolean"},
        }
    ),
)
def trace_original(args: dict[str, Any]) -> dict[str, Any]:
    """Thumbnail search: which candidate contains each reference range."""
    ctx = open_context(args)
    reference = _reference(ctx.project)
    if not reference.get("width") or not reference.get("height"):
        from studio.ffmpeg_util import probe_media
        from studio.tools.sources import _apply_probe

        _apply_probe(reference, probe_media(reference["local_path"]))
    width = int(reference["width"])
    height = int(reference["height"])
    regions = _regions(width, height)
    row0, row1 = _rows(args)
    ref_norm: dict[str, np.ndarray] = {}
    for name, crop in regions.items():
        key = f"ref_{reference['id']}_{name}"
        frames = load_thumbs(reference["local_path"], ctx.cache_dir, key, crop=crop)
        ref_norm[name] = normalize(frames, row0, row1)
        log(f"reference thumbs {name}: {len(frames)} frames")
    length = min(len(item) for item in ref_norm.values())
    step = int(args.get("step") or _STEP)
    sample_idx = np.arange(0, length, step)
    best_score = np.full(len(sample_idx), -1.0, dtype=np.float32)
    best_src = np.zeros(len(sample_idx), dtype=np.int32)
    best_clip = [""] * len(sample_idx)
    best_region = [""] * len(sample_idx)
    ranked: dict[str, dict] = {}
    usable: list[dict] = []
    project_fps = float(ctx.project["fps"])
    for post in _candidate_posts(args):
        if not _may_fetch(post, args):
            log(f"skip candidate {post.get('id')}: no local file and download not requested")
            continue
        try:
            source = _prepare_candidate(ctx, post)
        except ToolError as exc:
            log(f"skip candidate: {exc}")
            continue
        usable.append(source)
        pull = _pull_fps(source, project_fps)
        thumb_key = f"match_{source['id']}_full"
        if pull:
            thumb_key += "_fps"
        frames = load_thumbs(
            _match_media(source),
            ctx.cache_dir,
            thumb_key,
            fps=pull,
        )
        matrix = normalize(frames, row0, row1)
        if len(matrix) == 0:
            continue
        log(f"match {source['post_id'] or source['id']} ({len(frames)} frames)")
        for name, vectors in ref_norm.items():
            sampled = vectors[sample_idx]
            scores = sampled @ matrix.T
            locs = scores.argmax(axis=1)
            peaks = scores.max(axis=1)
            better = peaks > best_score
            best_score[better] = peaks[better]
            best_src[better] = locs[better]
            for index in np.nonzero(better)[0].tolist():
                best_clip[index] = source["post_id"] or source["id"]
                best_region[index] = name
        clip_key = source["post_id"] or source["id"]
        owned = np.array([clip == clip_key for clip in best_clip])
        top = float(best_score[owned].max()) if owned.any() else 0.0
        ranked[source["post_id"] or source["id"]] = {
            "source_id": source["id"],
            "path": source["local_path"],
            "best_score": top,
            "post": post,
            "source": source,
        }
    _smooth(best_clip, sample_idx, best_src)
    shots = consolidate_shots(
        sample_idx,
        best_src,
        best_score,
        best_clip,
        best_region,
        step=step,
    )
    for shot in shots:
        info = ranked.get(shot["clip_id"])
        if not info:
            continue
        _upsert(ctx.project, info["source"])
        shot["source_id"] = info["source_id"]
        shot["path"] = info["path"]
    ctx.project["trace"] = {
        "shots": shots,
        "step": step,
        "reference_id": reference["id"],
    }
    ctx.save()
    summary = [
        {
            "clip_id": shot["clip_id"],
            "ref_frame": shot["ref_frame"],
            "ref_frame_end": shot["ref_frame_end"],
            "offset_frames": shot["offset_frames"],
            "score": round(shot["score"], 3),
            "region": shot.get("region"),
        }
        for shot in shots
    ]
    log(f"trace found {len(shots)} shots")
    return {"shots": summary, "candidates": len(usable)}


def _ref_thumbs(ctx, reference: dict, region: str):
    crop = _regions(int(reference["width"]), int(reference["height"])).get(region)
    key = f"ref_{reference['id']}_{region or 'full'}"
    return load_thumbs(reference["local_path"], ctx.cache_dir, key, crop=crop)


@register(
    "match_frames",
    "Per reference frame, best thumbnail match in a window. Writes the median "
    "constant offset, scores, and a drift flag onto each shot or segment.",
    schema({"window": {"type": "integer"}, "step": {"type": "integer"}}),
)
def match_frames(args: dict[str, Any]) -> dict[str, Any]:
    """Refine trace shots (and any segments that already point at a source)."""
    ctx = open_context(args)
    reference = _reference(ctx.project)
    if not reference.get("width"):
        raise ToolError("probe the reference before match_frames")
    window = int(args.get("window") or 45)
    step = int(args.get("step") or 1)
    row0, row1 = _rows(args)
    updated = []
    shots = (ctx.project.get("trace") or {}).get("shots") or []
    for shot in shots:
        region = shot.get("region") or "full"
        ref_frames = _ref_thumbs(ctx, reference, region)
        src_source = next(
            (
                item
                for item in ctx.project["sources"]
                if item.get("post_id") == shot["clip_id"] or item.get("id") == shot.get("source_id")
            ),
            None,
        )
        if src_source is None:
            src_frames = load_thumbs(shot["path"], ctx.cache_dir, f"cand_{shot['clip_id']}")
        else:
            pull = _pull_fps(src_source, float(ctx.project["fps"]))
            key = f"match_{src_source['id']}_full" + ("_fps" if pull else "")
            src_frames = load_thumbs(
                _match_media(src_source), ctx.cache_dir, key, fps=pull
            )
        refined = match_offset(
            ref_frames,
            src_frames,
            int(shot["ref_frame"]),
            int(shot["ref_frame_end"]),
            guess=float(shot["offset_frames"]),
            window=window,
            step=step,
            row0=row0,
            row1=row1,
        )
        offset = (
            int(round(refined.offset_frames))
            if refined.drift_frames <= 1.25
            else refined.offset_frames
        )
        shot["offset_frames"] = offset
        shot["match_score"] = {
            "median": round(refined.median_score, 4),
            "min": round(refined.min_score, 4),
        }
        shot["drift"] = refined.drift
        shot["drift_frames"] = round(refined.drift_frames, 3)
        updated.append(
            {
                "clip_id": shot["clip_id"],
                "offset_frames": offset,
                "drift": refined.drift,
                "drift_frames": shot["drift_frames"],
                "median": shot["match_score"]["median"],
                "min": shot["match_score"]["min"],
            }
        )
        log(
            f"offset {shot['clip_id']} {shot['ref_frame']}-{shot['ref_frame_end']} "
            f"-> {offset} drift {shot['drift_frames']}"
        )
    pull_cache: dict[str, int] = {}
    for segment in ctx.project.get("segments") or []:
        if segment.get("no_original") or not segment.get("src"):
            continue
        _refine_segment(ctx, reference, segment, window, step, row0, row1, pull_cache)
    if ctx.project.get("segments"):
        from studio.tools.plan import _store_card

        return _store_card(ctx) | {"shots": updated}
    ctx.save()
    return {"shots": updated}


def _refine_segment(ctx, reference, segment, window, step, row0, row1, pull_cache) -> None:
    source = next(s for s in ctx.project["sources"] if s["id"] == segment["src"])
    fps = float(ctx.project["fps"])
    if segment.get("frame_in") is not None:
        start, end = int(segment["frame_in"]), int(segment["frame_out"])
    else:
        start = int(round(float(segment["ref_in"]) * fps))
        end = int(round(float(segment["ref_out"]) * fps))
    # visual_offset is the picture match. match_offset_frames may already
    # include an audio pull from an earlier pass; don't search around that.
    visual_guess = segment.get("visual_offset_frames")
    if visual_guess is None:
        visual_guess = segment.get("match_offset_frames")
    region = "full" if segment.get("layout") in {"full", "split"} else "land"
    if segment.get("layout") == "portrait":
        region = "port"
    ref_frames = _ref_thumbs(ctx, reference, region)
    fps_pull = _pull_fps(source, fps)
    key = f"match_{source['id']}_full" + ("_fps" if fps_pull else "")
    src_frames = load_thumbs(_match_media(source), ctx.cache_dir, key, fps=fps_pull)
    refined = match_offset(
        ref_frames,
        src_frames,
        start,
        end,
        guess=None if visual_guess is None else float(visual_guess),
        window=window if visual_guess is not None else max(window, 90),
        step=step,
        row0=row0,
        row1=row1,
    )
    visual = (
        int(round(refined.offset_frames))
        if refined.drift_frames <= 1.25
        else refined.offset_frames
    )
    # One clip, one constant. A segment whose own median is a frame away
    # (split vs full thumbs) keeps the shot offset. A real drift does not.
    if not refined.drift:
        constant = _shot_constant(ctx, segment, start, end)
        if constant is not None and abs(int(visual) - constant) <= 1:
            visual = constant
    pull = segment.get("av_pull_frames")
    if pull is None and segment.get("audio") == "original" and not refined.drift:
        pull = _audio_pull(reference, source, start, end, int(visual), fps, pull_cache)
    pull = 0 if pull is None else int(pull)
    segment["visual_offset_frames"] = visual
    segment["av_pull_frames"] = pull
    segment["match_offset_frames"] = visual if refined.drift else int(visual) + pull
    segment["match_score"] = {
        "median": round(refined.median_score, 4),
        "min": round(refined.min_score, 4),
    }
    segment["drift"] = refined.drift
    segment["drift_frames"] = round(refined.drift_frames, 3)
    offset = float(segment["match_offset_frames"])
    segment["in"] = (start + offset) / fps
    segment["out"] = (end + offset) / fps
    log(
        f"segment {segment['id']} visual {visual} pull {pull} "
        f"stored {segment['match_offset_frames']} drift {segment['drift_frames']}"
    )


def _shot_constant(ctx, segment, start: int, end: int) -> int | None:
    """Offset of the trace shot that covers this segment, if it has one."""
    src = segment.get("src")
    best_off = None
    best_overlap = 0
    shots = (ctx.project.get("trace") or {}).get("shots") or []
    for shot in shots:
        if shot.get("source_id") != src or shot.get("offset_frames") is None:
            continue
        overlap = min(end, int(shot["ref_frame_end"])) - max(start, int(shot["ref_frame"]))
        if overlap > best_overlap:
            best_overlap = overlap
            best_off = int(round(float(shot["offset_frames"])))
    if best_overlap <= 0:
        return None
    return best_off


def _audio_pull(reference, source, start, end, visual, fps, pull_cache) -> int:
    """Shift the picture so source audio lands on the reference soundtrack."""
    cache_key = f"{source.get('id')}:{visual}"
    if cache_key in pull_cache:
        return pull_cache[cache_key]
    mid = (start + end) // 2
    ref_s = mid / fps
    src_s = (mid + visual) / fps
    from studio.render.audio import reference_av_pull

    pull = reference_av_pull(
        str(reference.get("local_path") or ""),
        str(source.get("local_path") or ""),
        ref_s,
        src_s,
        fps,
    )
    pull_cache[cache_key] = pull
    log(f"av pull {source.get('post_id') or source.get('id')} {pull} frames")
    return pull
