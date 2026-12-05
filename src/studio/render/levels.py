"""Audio levels for the highlight mix: clip sound, music ducking, and the drop.

The owner's standing audio prefs (locked 19 Nov):

- Each clip keeps its own sound, boosted. Every segment whose source is an
  original with an audio track plays that track, at ``clip_gain_db``.
- Music stays clearly audible under the clips. Under clip sound the music
  dips to ``under_clip_db``. From ``duck_at`` (the broadcast section around
  the catch) it dips to ``duck_db``, as on Nov 15.
- Two versions, both with fades. In ``drop_aligned`` the song's drop lands on
  the key moment, and the duck is lifted there (``drop_lift_db`` for
  ``drop_lift_s`` seconds) so the drop is heard instead of buried.
- The clip sound fades out over the last ``end_fade_s`` seconds, so the
  program ends quiet.

Segments from the reference recap do not get clip sound. The recap's track
is the recap editor's own soundtrack, not that clip's sound. Those segments
carry an ``audio_note`` that the plan card shows.
"""

from __future__ import annotations

from typing import Any

DEFAULTS: dict[str, float] = {
    "clip_gain_db": 8.0,
    "under_clip_db": -8.0,
    "duck_db": -16.0,
    "drop_lift_db": 0.0,
    "drop_lift_pre_s": 0.5,
    "drop_lift_s": 4.0,
    "ramp_s": 0.3,
    "end_fade_s": 3.0,
}

NO_CLIP_SOUND = "no clip sound: the recap's track is its editor's soundtrack, not this clip's"


def setting(music: dict[str, Any], name: str) -> float:
    value = music.get(name)
    return float(DEFAULTS[name] if value is None else value)


def db_to_gain(db: float) -> float:
    return 10 ** (db / 20.0)


def source_for(project: dict[str, Any], segment: dict[str, Any]) -> dict[str, Any] | None:
    for source in project.get("sources") or []:
        if source.get("id") == segment.get("src"):
            return source
    return None


def clip_sound(project: dict[str, Any], segment: dict[str, Any]) -> bool:
    """True when this segment plays its own source audio."""
    if segment.get("audio") == "mute":
        return False
    source = source_for(project, segment)
    if not source or not source.get("local_path"):
        return False
    if source.get("has_audio") is False:
        return False
    if segment.get("audio") == "original":
        return True
    return source.get("role") == "original" and not segment.get("no_original")


def audio_note(project: dict[str, Any], segment: dict[str, Any]) -> str:
    """Why a segment has no clip sound, or an empty string."""
    if clip_sound(project, segment):
        return ""
    if segment.get("audio") == "mute":
        return "muted by edit"
    source = source_for(project, segment)
    if source and source.get("role") == "reference":
        return NO_CLIP_SOUND
    if source and source.get("has_audio") is False:
        return "no clip sound: source has no audio track"
    return "no clip sound: no source"


def key_moment(project: dict[str, Any]) -> float:
    """Key moment on the timeline, in seconds.

    ``music.key_moment_segment`` (a segment id) wins, so the moment follows
    trims. Otherwise ``music.key_moment_s``.
    """
    music = project.get("music") or {}
    fps = float(project.get("fps") or 30.0)
    seg_id = music.get("key_moment_segment")
    for segment in project.get("segments") or []:
        if seg_id and segment.get("id") == seg_id:
            if segment.get("frame_in") is not None:
                return int(segment["frame_in"]) / fps
            return float(segment.get("ref_in") or 0.0)
    return float(music.get("key_moment_s") or music.get("duck_at") or 0.0)


def song_drop(music: dict[str, Any]) -> float | None:
    drop = music.get("drop_override_s")
    if drop is None:
        drop = music.get("drop_s")
    return None if drop is None else float(drop)


def music_offset(project: dict[str, Any], version: str) -> float:
    """Timeline time minus song time (positive: song starts after 0)."""
    music = project.get("music") or {}
    if version == "drop_aligned":
        drop = song_drop(music)
        return key_moment(project) - (drop or 0.0)
    return float(music.get("start_s") or 0.0)


def drop_on_timeline(project: dict[str, Any], version: str) -> float | None:
    """Where the song's drop lands on the video timeline, or None if unknown."""
    drop = song_drop(project.get("music") or {})
    if drop is None:
        return None
    return drop + music_offset(project, version)


def clip_ranges(project: dict[str, Any]) -> list[tuple[float, float]]:
    fps = float(project.get("fps") or 30.0)
    spans = []
    for segment in project.get("segments") or []:
        if not clip_sound(project, segment) or segment.get("frame_in") is None:
            continue
        spans.append((int(segment["frame_in"]) / fps, int(segment["frame_out"]) / fps))
    return sorted(spans)


def music_gain_points(
    project: dict[str, Any], version: str, duration: float
) -> list[tuple[float, float]]:
    """Piecewise-linear music gain (time, linear gain), sampled on the timeline."""
    music = project.get("music") or {}
    duck_at = float(music.get("duck_at") or key_moment(project))
    under = setting(music, "under_clip_db")
    duck = setting(music, "duck_db")
    ramp = setting(music, "ramp_s")
    lift_at = None
    if version == "drop_aligned" and song_drop(music) is not None:
        lift_at = drop_on_timeline(project, version)
    lift_from = lift_to = -1.0
    if lift_at is not None:
        lift_from = lift_at - setting(music, "drop_lift_pre_s")
        lift_to = lift_at + setting(music, "drop_lift_s")
    spans = clip_ranges(project)

    def level_db(t: float) -> float:
        if lift_from <= t < lift_to:
            return setting(music, "drop_lift_db")
        in_clip = any(start <= t < end for start, end in spans)
        if t >= duck_at and in_clip:
            return duck
        if in_clip:
            return under
        return 0.0

    edges = {0.0, duration, duck_at, lift_from, lift_to}
    for start, end in spans:
        edges.update((start, end))
    points: list[tuple[float, float]] = []
    for edge in sorted(e for e in edges if 0.0 <= e <= duration):
        before = level_db(max(0.0, edge - 1e-3))
        after = level_db(edge)
        if not points:
            points.append((0.0, db_to_gain(after)))
            continue
        if before != after:
            points.append((edge, db_to_gain(before)))
            points.append((min(duration, edge + ramp), db_to_gain(after)))
    points.append((duration, db_to_gain(level_db(max(0.0, duration - 1e-3)))))
    return _monotonic(points)


def _monotonic(points: list[tuple[float, float]]) -> list[tuple[float, float]]:
    out: list[tuple[float, float]] = []
    for time, gain in sorted(points, key=lambda item: item[0]):
        if out and time <= out[-1][0]:
            time = out[-1][0] + 1e-3
        out.append((time, gain))
    return out


def gain_at(points: list[tuple[float, float]], t: float) -> float:
    if t <= points[0][0]:
        return points[0][1]
    for (t0, g0), (t1, g1) in zip(points, points[1:]):
        if t0 <= t <= t1:
            return g0 + (g1 - g0) * (t - t0) / (t1 - t0)
    return points[-1][1]


def volume_expr(points: list[tuple[float, float]]) -> str:
    """ffmpeg ``volume`` expression (to be single-quoted) for a piecewise-linear curve."""
    expr = f"{points[-1][1]:.5f}"
    for (t0, g0), (t1, g1) in reversed(list(zip(points, points[1:]))):
        slope = (g1 - g0) / (t1 - t0)
        piece = f"({g0:.5f}+({slope:.6f})*(t-{t0:.3f}))"
        expr = f"if(lt(t,{t1:.3f}),{piece},{expr})"
    return expr
