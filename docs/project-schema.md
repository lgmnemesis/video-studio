# Project schema (version 1)

A project is a directory with `project.json`. The writer is atomic
(temp file in the same directory, then rename). `validate_project`
refuses a save that does not match this shape. M1 allows one template:
`highlight`. `mode` is always `composer`.

Paths below are the defaults. `STUDIO_PROJECTS`, `STUDIO_ARCHIVE`,
and `STUDIO_MUSIC` override them.

| What | Where |
| --- | --- |
| Project | `/workspace/video-studio/projects/<id>/project.json` |
| Work renders | `<project>/work/` |
| Exports | `<project>/exports/` |
| Thumb cache | `<project>/cache/*.npy` |
| Archive copy | `/workspace/video-studio/archive/<id>/` |
| Music library | `/workspace/video-studio/music/` |

## Top level

| Field | Type | Notes |
| --- | --- | --- |
| schema_version | int | Must be `1`. |
| id | string | Project id. Also the archive folder name. |
| mode | string | `composer`. |
| template | string | `highlight`. |
| aspect | string | `16:9`, `9:16`, or `1:1`. |
| fps | number | Timeline rate. The Starship cut is 30. |
| size | [int, int] | Output width and height. Default 1920x1080. |
| video_h | int | Picture height above the caption band. Default 850. |
| sources | list | See below. |
| segments | list | Timeline, in order. |
| captions | list | Hebrew strings in logical order. |
| overlays | object | Progress stages and counters. |
| template_data | object | Intro lines and other template extras. |
| trace | object | `shots` from `trace_original`, plus `step`. |
| music | object | Bed, duck, fades, versions. |
| plan | object | Card, status, edits. |
| qc | object | `runs` list. |
| his_time | object | Events and minutes. |
| archive | object | `local` and `drive`, both bool. Default true. |
| exports | list | Paths written by a clean export. |

## Source

`kind` is `x_post`, `url`, or `file`. `role` is `reference`, `original`,
or `music`. `id` is required. Typical fields the tools fill in:

- `local_path` — picture file used for the render (prefer 4K).
- `match_path` — file used for thumbnail matching (1080 is enough).
- `post_id`, `url`, `owner`, `handle`, `credit`.
- `width`, `height`, `fps`, `fps_kind` (`30` or `29.97`), `duration`,
  `kbps`, `bits_per_pixel`, `low_bitrate`.
- `fps_normalized_from` — set when a 29.97 file was pulled to 30 fps.
- `overlays`, `watermark` — from the probe scan.
- `files` — variant name to local path, as Molly passed them.

## Segment

| Field | Notes |
| --- | --- |
| id | Stable name (`liftoff`, `catch`, ...). |
| src | Source id. Empty when the segment stays on the reference. |
| ref_in, ref_out | Timeline seconds. |
| frame_in, frame_out | Timeline frames. `frame_out` is exclusive. |
| in, out | Source seconds. Derived from the offset. |
| visual_offset_frames | Picture match, `src_frame - ref_frame`. |
| av_pull_frames | Frames added so source audio meets the reference. |
| match_offset_frames | Offset the renderer uses. See the note below. |
| match_score | `median` and `min` NCC. |
| drift, drift_frames | True when the offset is not one constant. |
| crop | `[x, y, w, h]` in source pixels. Null for stills. |
| out_size | `[w, h]` after fit. Must not exceed the crop. |
| panels | Split layout only. Each panel has its own crop. |
| zoom | `start`, `end`, `ease`. Downscale-only. |
| crop_schedule | Optional. `[{from, to, crop}]`, timeline seconds and source pixels (scaled at plan time from the template's 1080p `crop_schedule_1080`). Between entries the base `crop` holds. Each crop is cover-fitted to the picture area and must stay a downscale; cuts between entries are hard. QC checks each piece. |
| clip_sound, audio_note | On plan card rows: whether the clip's own sound plays, and why not. |
| audio | `original`, `music`, or `mute`. |
| layout | `land`, `full`, `split`, `portrait`, or `still`. |
| no_original | True when no candidate cleared the score floor. |
| no_original_reason | Why this shot has no original. See below. |
| title, lines, credit, stat, stage | Card copy. Titles are Hebrew, logical order. |

`match_offset_frames` is the visual offset, plus `av_pull_frames` when
the segment audio is `original` and the shot does not drift. Part 1
(music only) keeps the visual offset. The pull is 0 when there is no
original audio.

`no_original_reason` records why a range stayed on the reference. On
the November 15 Starship cut those ranges are the intro graphic, the
shore view (credit Pedro Ascenbell), the booster-over-sea still, and
the Israel still.

## Caption

`at` and `to` are seconds. `he` is the logical string. `kind` is
`title`, `line`, `credit`, or `stat`. Optional `segment` ties a line
to a segment id.

## Music

| Field | Default | Notes |
| --- | --- | --- |
| file | empty | Library path or an absolute file. |
| start_s | 0 | Used by `music_from_start`. |
| duck_db | -16 | Volume cut once `duck_at` is reached. |
| duck_at | 0 | Seconds on the timeline. |
| fade_in_s | 1.5 | Both versions. |
| fade_out_s | 3 | Both versions. |
| lufs, true_peak | -14, -1 | Last measurement. |
| drop_s | null | Detected transient. |
| drop_override_s | null | Manual drop, wins over `drop_s`. |
| key_moment_s | 0 | Where `drop_aligned` puts the drop. |
| key_moment_segment | null | Segment id; its start wins over `key_moment_s` (Starship: `catch`, 2:19.9). |
| clip_gain_db | 8 | Boost on every clip's own sound. |
| under_clip_db | -8 | Music level while clip sound plays. |
| drop_lift_db | 0 | Music level around the drop in `drop_aligned` (duck lifted). |
| drop_lift_pre_s, drop_lift_s | 0.5, 4 | Lift window before and after the drop. |
| ramp_s | 0.3 | Ramp between music levels. |
| end_fade_s | 3 | Clip sound fades out over the last seconds. |
| versions | both names | `music_from_start`, `drop_aligned`. |
| note | ducking only | No stem separation. |

## Plan, QC, his_time

`plan.status` is `draft` or `approved`. `plan.card` and `plan.markdown`
are what Molly shows the owner. `plan.edits` is the log of patches.

`qc.runs[]` has `timestamp`, `target` (`draft` or `export`), `phase`
(`pre` or `post`), `passed`, `blocked`, `reasons`, and `checks`. Each
check is `pass`, `value`, `threshold`, `reason`.

`his_time.events[]` has `event`, `at` (ISO-8601, Z), `simulated`,
`machine_after`, `note`. Event names: `first_link`, `plan_approved`,
`draft_sent`, `notes_received`, `export_approved`. `minutes` is first
event to last, in minutes. `his_minutes` subtracts every gap that
follows an event with `machine_after`.

## Trace shot

`clip_id`, `source_id`, `path`, `ref_frame`, `ref_frame_end`,
`offset_frames` (integer once `match_frames` has run), `score`,
`region` (`land`, `full`, `splitL`, `splitR`, or `port`), `drift`,
`drift_frames`, `match_score`.

## Example

A one-segment project after a trace and a plan. Numbers are
illustrative.

```json
{
  "schema_version": 1,
  "id": "example",
  "mode": "composer",
  "template": "highlight",
  "aspect": "16:9",
  "fps": 30,
  "size": [1920, 1080],
  "video_h": 850,
  "sources": [
    {
      "id": "ref_post",
      "kind": "x_post",
      "role": "reference",
      "local_path": "/tmp/ref.mp4",
      "owner": "Future",
      "credit": "וידאו: Future",
      "width": 1920,
      "height": 1080,
      "fps": 30,
      "fps_kind": "30"
    },
    {
      "id": "ori_clip",
      "kind": "x_post",
      "role": "original",
      "post_id": "123",
      "local_path": "/tmp/clip.mp4",
      "match_path": "/tmp/clip_1080.mp4",
      "owner": "SpaceX",
      "credit": "וידאו: SpaceX",
      "width": 3840,
      "height": 2160,
      "fps": 29.97,
      "fps_kind": "29.97"
    }
  ],
  "segments": [
    {
      "id": "liftoff",
      "src": "ori_clip",
      "ref_in": 3.533,
      "ref_out": 15.533,
      "frame_in": 106,
      "frame_out": 466,
      "in": 13.533,
      "out": 25.533,
      "visual_offset_frames": 300,
      "av_pull_frames": 0,
      "match_offset_frames": 300,
      "match_score": {"median": 0.99, "min": 0.95},
      "drift": false,
      "drift_frames": 0,
      "crop": [35, 26, 3721, 1637],
      "out_size": [1920, 850],
      "zoom": {"start": 1, "end": 1, "ease": "linear"},
      "audio": "music",
      "layout": "land",
      "no_original": false,
      "no_original_reason": "",
      "title": "המראה",
      "lines": [],
      "credit": "",
      "stat": null,
      "stage": 1
    }
  ],
  "captions": [
    {"at": 3.533, "to": 15.533, "he": "המראה", "kind": "title", "segment": "liftoff"}
  ],
  "overlays": {"progress": {"stages": [], "rules": [], "show_from": 3.4}, "counters": []},
  "template_data": {},
  "trace": {
    "step": 8,
    "shots": [
      {
        "clip_id": "123",
        "source_id": "ori_clip",
        "ref_frame": 106,
        "ref_frame_end": 466,
        "offset_frames": 300,
        "score": 0.99,
        "region": "land"
      }
    ]
  },
  "music": {
    "file": "/workspace/video-studio/music/song.mp3",
    "start_s": 0,
    "duck_db": -16,
    "duck_at": 98,
    "fade_in_s": 1.5,
    "fade_out_s": 3,
    "lufs": -14,
    "true_peak": -1.5,
    "drop_s": 40,
    "drop_override_s": null,
    "key_moment_s": 98,
    "versions": ["music_from_start", "drop_aligned"],
    "note": "Ducking only, no stem separation."
  },
  "plan": {"status": "draft", "card": {}, "markdown": "", "edits": [], "approved_at": null},
  "qc": {"runs": []},
  "his_time": {"events": [], "minutes": null, "his_minutes": null},
  "archive": {"local": true, "drive": true},
  "exports": []
}
```
