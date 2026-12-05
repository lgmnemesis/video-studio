"""fetch_source, probe_quality, import_clip, list_clips."""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

import numpy as np

from studio.context import open_context
from studio.errors import ToolError
from studio.ffmpeg_util import classify_fps, probe_media
from studio.log import log
from studio.project import log_event, source_by_id
from studio.registry import register, schema

_MP4 = "video/mp4"


def _credit_for(owner: str, handle: str, role: str, given: str) -> str:
    if given:
        return given
    name = handle or owner
    if role == "reference" and name:
        return f"על בסיס עריכה של @{name.lstrip('@')}"
    if owner:
        return f"וידאו: {owner}"
    if name:
        return f"וידאו: @{name.lstrip('@')}"
    return ""


def _empty_source(source_id: str, kind: str, role: str) -> dict[str, Any]:
    return {
        "id": source_id,
        "kind": kind,
        "url": "",
        "post_id": "",
        "owner": "",
        "handle": "",
        "text": "",
        "variant": None,
        "variants": [],
        "local_path": "",
        "kbps": None,
        "width": None,
        "height": None,
        "fps": None,
        "fps_kind": "",
        "fps_normalized_from": None,
        "duration": None,
        "role": role,
        "low_bitrate": False,
        "bits_per_pixel": None,
        "overlays": [],
        "watermark": False,
        "credit": "",
    }


def _resolve_local(variant: dict, index: int, local_files: dict) -> str:
    url = str(variant.get("url") or "")
    keys = [url, str(index), str(variant.get("bit_rate") or "")]
    if "3840" in url or "2160" in url:
        keys.append("2160")
    if "1920x1080" in url or "1080" in url:
        keys.append("1080")
    for key in keys:
        if key and key in local_files:
            path = Path(str(local_files[key]))
            if path.is_file():
                return str(path)
    return ""


def _variant_path(variant: dict, index: int, local_files: dict) -> str:
    """Local file for one variant, if the bot downloaded it."""
    direct = _resolve_local(variant, index, local_files)
    if direct:
        return direct
    url = str(variant.get("url") or "")
    files = [Path(str(value)) for value in local_files.values() if Path(str(value)).is_file()]
    want_4k = "3840" in url or "2160" in url
    for candidate in files:
        name = candidate.name
        if want_4k and "2160" in name:
            return str(candidate)
        if not want_4k and "1080" in name and "2160" not in name:
            return str(candidate)
    return ""


def _best_variant(xpost: dict) -> tuple[dict, str]:
    """Highest-bitrate mp4 we can read. Falls through when that file is absent."""
    raw = list(xpost.get("variants") or [])
    indexed = list(enumerate(raw))
    mp4s = [
        (index, item)
        for index, item in indexed
        if _MP4 in str(item.get("content_type") or "")
        or str(item.get("url") or "").endswith(".mp4")
    ]
    mp4s.sort(key=lambda pair: int(pair[1].get("bit_rate") or 0), reverse=True)
    local_files = xpost.get("local_files") or {}
    for index, variant in mp4s:
        path = _variant_path(variant, index, local_files)
        if path:
            return variant, path
    for _index, variant in mp4s:
        if variant.get("url"):
            return variant, ""
    files = [Path(str(value)) for value in local_files.values() if Path(str(value)).is_file()]
    if files:
        ranked = sorted(files, key=lambda item: ("2160" not in item.name, item.name))
        return {"content_type": _MP4, "url": "", "bit_rate": None}, str(ranked[0])
    raise ToolError("x_post has no mp4 variant and no local file")


MAX_DOWNLOAD_BYTES = 4 * 1024**3
_CHUNK = 1 << 20


def check_public_url(url: str) -> None:
    """Allow only plain public https media URLs: no userinfo, no other schemes."""
    parts = urllib.parse.urlsplit(url)
    if parts.scheme != "https":
        raise ToolError(f"only https media URLs are fetched, got {parts.scheme or 'none'}")
    if parts.username or parts.password or "@" in parts.netloc:
        raise ToolError("media URL must not carry credentials")
    if not parts.hostname:
        raise ToolError("media URL has no host")


def _download(url: str, dest: Path) -> None:
    """Fetch a public https media URL the driving bot supplied.

    No cookies, no auth headers, no login, no scraping: one anonymous GET with
    a plain User-Agent, streamed to a temp file and renamed when complete.
    """
    check_public_url(url)
    log(f"download {url}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "bubble-video-studio"})
    partial = dest.with_suffix(dest.suffix + ".part")
    total = 0
    try:
        with urllib.request.urlopen(request, timeout=60) as response:  # noqa: S310
            with partial.open("wb") as handle:
                while True:
                    chunk = response.read(_CHUNK)
                    if not chunk:
                        break
                    total += len(chunk)
                    if total > MAX_DOWNLOAD_BYTES:
                        raise ToolError(f"download over {MAX_DOWNLOAD_BYTES} bytes: {url}")
                    handle.write(chunk)
        partial.replace(dest)
    except ToolError:
        partial.unlink(missing_ok=True)
        raise
    except Exception as exc:  # noqa: BLE001
        partial.unlink(missing_ok=True)
        raise ToolError(f"download failed for {url}: {exc}") from exc


def _upsert(project: dict, source: dict) -> None:
    for index, existing in enumerate(project["sources"]):
        if existing.get("id") == source["id"]:
            project["sources"][index] = source
            return
    project["sources"].append(source)


def _simulated(args: dict) -> bool:
    return bool(args.get("simulated"))


@register(
    "fetch_source",
    "Register a source from a local file, a direct media URL, or an x_post "
    "object supplied by the driving bot. Picks the highest-bitrate mp4. "
    "Never calls x.com.",
    schema(
        {
            "path": {"type": "string"},
            "url": {"type": "string"},
            "x_post": {"type": "object"},
            "role": {"type": "string", "enum": ["reference", "original", "music"]},
            "owner": {"type": "string"},
            "credit": {"type": "string"},
            "simulated": {"type": "boolean"},
        }
    ),
)
def fetch_source(args: dict[str, Any]) -> dict[str, Any]:
    """Register one source and persist it on the project."""
    ctx = open_context(args, create=True)
    role = str(args.get("role") or "reference")
    if role not in {"reference", "original", "music"}:
        raise ToolError(f"unknown role {role}")
    if args.get("x_post"):
        source = _from_xpost(ctx, args["x_post"], role, args)
    elif args.get("url"):
        source = _from_url(ctx, str(args["url"]), role, args)
    elif args.get("path") or args.get("file"):
        source = _from_file(ctx, str(args.get("path") or args.get("file")), role, args)
    else:
        raise ToolError("fetch_source needs path, url, or x_post")
    _upsert(ctx.project, source)
    if role == "reference" and not any(
        event["event"] == "first_link" for event in ctx.project["his_time"]["events"]
    ):
        log_event(
            ctx.project,
            "first_link",
            simulated=_simulated(args),
            machine_after=_simulated(args),
            note="simulated" if _simulated(args) else "",
        )
    ctx.save()
    return {
        "source_id": source["id"],
        "local_path": source["local_path"],
        "variant": source.get("variant"),
        "role": role,
        "credit": source.get("credit"),
        "owner": source.get("owner"),
    }


def _from_xpost(ctx, xpost: dict, role: str, args: dict) -> dict[str, Any]:
    variant, path = _best_variant(xpost)
    post_id = str(xpost.get("id") or xpost.get("post_id") or "post")
    source = _empty_source(f"{role[:3]}_{post_id}", "x_post", role)
    source["post_id"] = post_id
    source["url"] = str(xpost.get("url") or "")
    handle = str(xpost.get("handle") or xpost.get("author") or "")
    source["handle"] = handle.lstrip("@")
    source["owner"] = str(args.get("owner") or xpost.get("owner") or source["handle"])
    source["text"] = str(xpost.get("text") or "")
    source["variants"] = list(xpost.get("variants") or [])
    source["variant"] = variant
    given = str(args.get("credit") or xpost.get("credit") or "")
    source["credit"] = _credit_for(source["owner"], source["handle"], role, given)
    note = xpost.get("note")
    if note:
        source["note"] = note
    if not path and variant.get("url"):
        dest = ctx.cache_dir / f"{post_id}.mp4"
        _download(str(variant["url"]), dest)
        path = str(dest)
    if not path or not Path(path).is_file():
        raise ToolError(f"no local media for post {post_id}")
    source["local_path"] = str(path)
    return source


def _from_url(ctx, url: str, role: str, args: dict) -> dict[str, Any]:
    name = Path(url.split("?", 1)[0]).name or "download.mp4"
    dest = ctx.cache_dir / name
    if not dest.is_file():
        _download(url, dest)
    source = _empty_source(f"{role[:3]}_{dest.stem}", "url", role)
    source["url"] = url
    source["local_path"] = str(dest)
    source["owner"] = str(args.get("owner") or "")
    source["credit"] = _credit_for(source["owner"], "", role, str(args.get("credit") or ""))
    source["variant"] = {"url": url, "content_type": _MP4}
    source["variants"] = [source["variant"]]
    return source


def _from_file(ctx, path: str, role: str, args: dict) -> dict[str, Any]:
    del ctx
    media = Path(path)
    if not media.is_file():
        raise ToolError(f"file not found: {media}")
    source = _empty_source(f"{role[:3]}_{media.stem}", "file", role)
    source["local_path"] = str(media)
    source["owner"] = str(args.get("owner") or "")
    source["handle"] = str(args.get("handle") or "")
    source["credit"] = _credit_for(
        source["owner"], source["handle"], role, str(args.get("credit") or "")
    )
    source["url"] = str(args.get("url") or "")
    return source


def _apply_probe(source: dict, info: dict) -> None:
    source["width"] = info["width"]
    source["height"] = info["height"]
    source["fps"] = info["fps"]
    source["fps_kind"] = info["fps_kind"]
    source["duration"] = info["duration"]
    source["kbps"] = info["kbps"]
    source["low_bitrate"] = info["low_bitrate"]
    source["bits_per_pixel"] = info["bits_per_pixel"]
    source["has_audio"] = info["has_audio"]


def maybe_normalize(source: dict, project: dict, cache: Path) -> None:
    """Record an fps-filter conversion onto the project fps.

    The filter runs when frames are read (thumbs and the picture), not as a
    second encoded master. 29.97 SpaceX media stays on disk and is pulled onto
    the 30 fps grid the same way the reference edit does.
    """
    del cache
    fps = source.get("fps")
    target = float(project["fps"])
    if not fps or source.get("role") == "music":
        return
    if abs(float(fps) - target) < 0.02:
        return
    if source.get("fps_normalized_from"):
        return
    source["fps_normalized_from"] = float(fps)
    log(
        f"fps filter on read: {source['id']} "
        f"{fps} ({classify_fps(float(fps))}) -> {target:g}"
    )


def scan_overlays(path: str, width: int, height: int, duration: float | None) -> list[dict]:
    """Static high-contrast boxes near the borders. Coordinates are source pixels."""
    import subprocess

    span = duration or 10.0
    times = [span * part for part in (0.12, 0.28, 0.44, 0.6, 0.76, 0.9)]
    thumb_w = 320
    thumb_h = max(2, int(round(height * thumb_w / max(1, width))))
    if thumb_h % 2:
        thumb_h -= 1
    frames = []
    for stamp in times:
        proc = subprocess.run(
            [
                "nice", "-n", "10", "ffmpeg", "-v", "error",
                "-ss", f"{stamp:.3f}", "-i", path,
                "-frames:v", "1",
                "-vf", f"scale={thumb_w}:{thumb_h}:flags=area,format=gray",
                "-f", "rawvideo", "-pix_fmt", "gray", "pipe:1",
            ],
            check=False,
            capture_output=True,
        )
        raw = proc.stdout
        if len(raw) < thumb_w * thumb_h:
            continue
        frame = np.frombuffer(raw[: thumb_w * thumb_h], dtype=np.uint8)
        frames.append(frame.reshape(thumb_h, thumb_w))
    if len(frames) < 3:
        return []
    stack = np.stack(frames).astype(np.float32)
    std = stack.std(axis=0)
    mean = stack.mean(axis=0)
    grad = np.zeros_like(mean)
    grad[:, 1:] += np.abs(np.diff(mean, axis=1))
    grad[1:, :] += np.abs(np.diff(mean, axis=0))
    boxes = []
    regions = {
        "top": (0, 0, thumb_w, max(2, int(thumb_h * 0.08))),
        "bottom": (0, int(thumb_h * 0.88), thumb_w, thumb_h - int(thumb_h * 0.88)),
        "left": (0, 0, max(2, int(thumb_w * 0.06)), thumb_h),
        "right": (int(thumb_w * 0.94), 0, thumb_w - int(thumb_w * 0.94), thumb_h),
    }
    sx = width / thumb_w
    sy = height / thumb_h
    for name, (x0, y0, rw, rh) in regions.items():
        if rw < 2 or rh < 2:
            continue
        region_std = float(std[y0 : y0 + rh, x0 : x0 + rw].mean())
        region_grad = float(grad[y0 : y0 + rh, x0 : x0 + rw].mean())
        if region_std < 6.0 and region_grad > 10.0:
            boxes.append(
                {
                    "name": name,
                    "x": int(round(x0 * sx)),
                    "y": int(round(y0 * sy)),
                    "w": int(round(rw * sx)),
                    "h": int(round(rh * sy)),
                    "temporal_std": round(region_std, 2),
                    "gradient": round(region_grad, 2),
                }
            )
    return boxes


@register(
    "probe_quality",
    "ffprobe bitrate, resolution, fps (29.97 vs 30), bits per pixel, a low-bitrate "
    "flag, and a static overlay/watermark scan.",
    schema({"source_id": {"type": "string"}, "normalize": {"type": "boolean"}}),
)
def probe_quality(args: dict[str, Any]) -> dict[str, Any]:
    """Probe one source, or every source when source_id is omitted."""
    ctx = open_context(args)
    wanted = args.get("source_id")
    targets = [
        source
        for source in ctx.project["sources"]
        if source.get("local_path") and (not wanted or source["id"] == wanted)
    ]
    if wanted and not targets:
        raise ToolError(f"unknown source {wanted}")
    reports = []
    for source in targets:
        info = probe_media(source["local_path"])
        _apply_probe(source, info)
        if args.get("normalize", True):
            maybe_normalize(source, ctx.project, ctx.cache_dir)
            info = probe_media(source["local_path"])
            _apply_probe(source, info)
        if source.get("width") and source.get("height") and source.get("role") != "music":
            source["overlays"] = scan_overlays(
                source["local_path"],
                int(source["width"]),
                int(source["height"]),
                source.get("duration"),
            )
            source["watermark"] = bool(source["overlays"])
        reports.append(
            {
                "id": source["id"],
                "kbps": source.get("kbps"),
                "width": source.get("width"),
                "height": source.get("height"),
                "fps": source.get("fps"),
                "fps_kind": source.get("fps_kind"),
                "fps_normalized_from": source.get("fps_normalized_from"),
                "bits_per_pixel": source.get("bits_per_pixel"),
                "low_bitrate": source.get("low_bitrate"),
                "overlays": source.get("overlays"),
                "watermark": source.get("watermark"),
                "duration": source.get("duration"),
            }
        )
    ctx.save()
    return {"sources": reports}


@register(
    "import_clip",
    "Add an MP4 to the project. A sidecar JSON next to the file is stored as metadata.",
    schema(
        {
            "path": {"type": "string"},
            "inbox": {"type": "string"},
            "role": {"type": "string"},
        },
        ["path"],
    ),
)
def import_clip(args: dict[str, Any]) -> dict[str, Any]:
    """Copy a clip's path and optional sidecar onto the project."""
    ctx = open_context(args, create=True)
    raw = args.get("path")
    if not raw and args.get("inbox"):
        raise ToolError("import_clip needs path (a file inside the inbox or elsewhere)")
    media = Path(str(raw))
    if not media.is_file():
        inbox = args.get("inbox")
        if inbox:
            media = Path(str(inbox)) / str(raw)
    if not media.is_file():
        raise ToolError(f"clip not found: {raw}")
    sidecar_path = Path(str(media) + ".json")
    if not sidecar_path.is_file():
        sidecar_path = media.with_suffix(".json")
    meta: dict[str, Any] = {}
    if sidecar_path.is_file():
        meta = json.loads(sidecar_path.read_text(encoding="utf-8"))
    role = str(args.get("role") or meta.get("role") or "original")
    source = _from_file(
        ctx,
        str(media),
        role,
        {
            "owner": meta.get("owner") or args.get("owner") or "",
            "credit": meta.get("credit") or "",
            "handle": meta.get("handle") or "",
        },
    )
    source["sidecar"] = meta
    source["text"] = str(meta.get("text") or "")
    _upsert(ctx.project, source)
    ctx.save()
    return {"source_id": source["id"], "sidecar": bool(meta), "path": str(media)}


@register(
    "list_clips",
    "List clips in the project, or mp4 files in an inbox directory, with duration and metadata.",
    schema({"inbox": {"type": "string"}}),
)
def list_clips(args: dict[str, Any]) -> dict[str, Any]:
    """List project sources, plus inbox files when an inbox path is given."""
    clips: list[dict[str, Any]] = []
    if args.get("project") and Path(str(args["project"])).exists():
        ctx = open_context(args)
        for source in ctx.project["sources"]:
            clips.append(
                {
                    "id": source.get("id"),
                    "role": source.get("role"),
                    "path": source.get("local_path"),
                    "duration": source.get("duration"),
                    "owner": source.get("owner"),
                    "kbps": source.get("kbps"),
                    "text": source.get("text") or "",
                }
            )
    inbox = args.get("inbox")
    inbox_items: list[dict[str, Any]] = []
    if inbox:
        folder = Path(str(inbox))
        if not folder.is_dir():
            raise ToolError(f"inbox not found: {folder}")
        for media in sorted(folder.glob("*.mp4")):
            info = probe_media(media)
            side = media.with_suffix(".json")
            meta = json.loads(side.read_text(encoding="utf-8")) if side.is_file() else {}
            inbox_items.append(
                {
                    "path": str(media),
                    "duration": info["duration"],
                    "width": info["width"],
                    "height": info["height"],
                    "metadata": meta,
                }
            )
    return {"clips": clips, "inbox": inbox_items}


def require_source(project: dict, source_id: str) -> dict:
    """Public wrapper so other tools share one lookup error."""
    return source_by_id(project, source_id)
