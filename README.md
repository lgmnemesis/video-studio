# Video Studio (M1)

Highlight editor for one template: a reference cut, the original clips it
came from, Hebrew titles, a ducked music bed, and a QC gate. Molly (the
driving bot) calls the stdio MCP server. The CLI is the same tools when
MCP is not available.

M1 does not call x.com and does not upload anywhere. Molly fetches posts
with her own X connector and passes them in. Export writes a local archive
copy and returns `drive_upload_requested` for her Drive connector.

## Install

From this repo:

```
python3 -m venv --system-site-packages .venv
.venv/bin/pip install -e .[dev]
```

Runtime dependencies are numpy and Pillow. ffmpeg is required on `PATH`.
Hebrew text uses Heebo through Pillow's RAQM layout. Do not install
python-bidi. Tests: `.venv/bin/pytest`. Lint: `.venv/bin/ruff check src tests evals`.

## MCP

Start the newline-delimited JSON-RPC server (protocol `2025-06-18`):

```
.venv/bin/python -m studio.mcp_server
```

The console script `studio-mcp` is the same process. Stdout is protocol
only. Logs go to stderr. Example client config (no credentials):

```json
{
  "mcpServers": {
    "video-studio": {
      "command": "/path/to/video-studio/.venv/bin/python",
      "args": ["-m", "studio.mcp_server"],
      "cwd": "/path/to/video-studio"
    }
  }
}
```

`initialize`, `ping`, `tools/list`, and `tools/call` are implemented.
`tools/call` arguments are the tool's JSON object. The result is both
`structuredContent` and a text JSON blob. `isError` is set when `ok` is
false or QC `blocked` is true.

## CLI

```
studio <tool> --project <dir> --args '<json>'
studio render-draft --project <dir> [--max-seconds N] [--force]
studio eval starship [--max-seconds N] [--project <dir>]
```

`python -m studio.cli` is the same entry point. Exit status is non-zero
when a tool fails or QC blocks. `render-draft` is `export` with
`draft: true`.

Projects default to `/workspace/video-studio/projects/<id>/`.
Override with `STUDIO_PROJECTS`, `STUDIO_ARCHIVE`, `STUDIO_MUSIC`,
or `STUDIO_DATA_ROOT`.

## Tools

Every tool accepts `project` (a directory or a `project.json` path).
Listed tools are what `tools/list` returns. `approve`, `apply_edits`,
and `approve_export` are unlisted; call them, or use the matching
`plan_card` action.

### fetch_source

Inputs: `path` or `url` or `x_post`, `role` (`reference`, `original`,
`music`), optional `owner`, `credit`, `simulated`.
Outputs: `source_id` and the stored source. An `x_post` may carry
`local_files` (used as is) or only variant URLs; then the highest-bitrate
mp4 variant is downloaded. `url` is a direct public https media URL.
Downloads are one anonymous GET: https only, no cookies, no auth headers,
no login, no scraping, credentials in the URL are refused. The tool never
calls x.com pages. `simulated` logs `first_link` on the his_time clock.

### probe_quality

Inputs: optional `source_id`, `normalize` (default true).
Outputs: `sources[]` with kbps, size, fps, `fps_kind` (`29.97` or `30`),
bits per pixel, `low_bitrate`, overlay scan, watermark, duration.
A 29.97 file is rewritten to 30 fps in the project cache when normalize
is on, so frame indexes match the timeline.

### trace_original

Inputs: `candidates` (x_post objects), or `candidate_file` plus
`local_dir`, optional `step` (default 8).
Outputs: `shots[]` (`clip_id`, `ref_frame`, `ref_frame_end`,
`offset_frames`, `score`, `region`) and `candidates` (how many were
usable). Thumbnail NCC, score floor 0.90. Graphics and stills stay off
the shot list. Chosen clips are registered as originals. Grayscale
thumbs are cached under the project's `cache/` as `.npy`.

### match_frames

Inputs: `window` (default 45), `step` (default 1), optional `row0`,
`row1` (HUD rows to drop; the eval uses 3 and 26).
Outputs: `shots[]` with the locked integer offset, `drift`, and scores.
When segments already exist, each segment is refined and the plan card
is returned too (`card`, `markdown`, `buttons`) alongside `shots`.
Does not reset plan status.

The integer is the median of the windowed argmax. A caller guess does
not override a tight median. If the argmax scatters (a layout change
inside one clip) and the clip's constant still scores within 0.02 NCC
of the window best, that constant is kept and drift stays false.
A real mid-shot jump still sets `drift` and `drift_frames`.

Part 2 of a highlight can carry original audio. The picture offset is
then shifted by a measured A/V pull (cached per source and visual
offset) so source audio meets the reference soundtrack. The stored
`match_offset_frames` is visual offset plus that pull. Part 1 keeps
the visual offset.

### plan_card

Inputs: `action` (`draft` default, `apply_edits`, `approve`,
`approve_export`), optional `template` (JSON path), `edits`, `text`,
`simulated`.
Outputs: `card`, `markdown`, `buttons`, and on approve the timestamp.
`draft` with a template rebuilds segments from the trace and sets
status back to `draft`. Call it before approve, not after.

Buttons before approval: `approve`, `edit`.
After approval: `approve_export`, `edit`.

One-line edits (also via `apply_edits`): `swap track to <file>`,
`drop segment <id>`, `duck <db> at <time>`, `caption <id>: <text>`,
`trim <id> in|out <time>`. A JSON `edits` object may patch `segments`,
`music`, and `captions`.

### reframe

Inputs: `segment` (id), `crop` `[x, y, w, h]`, optional `out_size`.
Outputs: `segment`, `crop`, `out_size`. Refuses an upscale.

### caption_track

Inputs: optional `captions` (replace), `preview` (write PNGs).
Outputs: `captions`, `previews`. Default rebuilds captions from
segment titles and lines. Hebrew is logical order, drawn with RAQM.

### mix_audio

Inputs: optional `max_seconds`, optional `version`.
Outputs: `drop_s`, `mixes[]` (`version`, `path`, `lufs`, `true_peak`),
and `note`. Always ducking only. No stem separation.

Versions, both with fade in and fade out:

- `music_from_start` — bed starts at `music.start_s`.
- `drop_aligned` — the song's drop (`music.drop_s`, detected, or
  `drop_override_s`) lands on the key moment. The key moment is the start of
  `music.key_moment_segment` (the catch in the Starship eval, 2:19.9), else
  `music.key_moment_s`. The plan card reports it on the video timeline:
  "song drop 2:56.8, lands at 2:19.9".

Levels (`src/studio/render/levels.py`, all overridable in `music`), from
The owner's locked prefs:

- Each clip keeps its own sound, boosted: every segment whose source is an
  original with an audio track plays it at `clip_gain_db` (+8 dB). Recap
  segments get no clip sound, because the recap's track is its editor's
  soundtrack and not that clip's. The plan card lists them with that note.
- Music stays audible under the clips: it dips `under_clip_db` (-8 dB) under
  clip sound, and `duck_db` (-16 dB) from `duck_at` (1:38, the broadcast
  section). Music plays at full level where no clip sound plays.
- In `drop_aligned` the duck is lifted around the drop: `drop_lift_db`
  (0 dB) from `drop_lift_pre_s` (0.5 s) before it to `drop_lift_s` (4 s)
  after it. The drop is heard over the boosted broadcast sound instead of
  being buried 16 dB down. `music_from_start` keeps the plain duck.
- 0.3 s ramps between levels. The clip sound fades out over the last
  `end_fade_s` (3 s), so the program ends quiet.

Loudness is two-pass loudnorm to about -14 LUFS, true peak at or under
-1 dBTP. Ducking only, no stem separation.

### qc_report

Inputs: `target` (`draft` or `export`), `phase` (`pre` or `post`),
optional `rendered`, `picture`, `max_seconds`.
Outputs: `passed`, `blocked`, `reasons`, `checks`, `target`, `phase`.
Writes `qc_report.json` and `qc_report.md` in the project. Does not
render. `max_seconds` drops segments that start at or after that time.
See `docs/qc.md`.

### import_clip

Inputs: `path` (required), optional `inbox`, `role`.
Outputs: `source_id`, `sidecar` (bool), `path`. A `.json` beside the
file is stored as metadata.

### list_clips

Inputs: optional `inbox` directory.
Outputs: `clips` (project sources) and `inbox` (mp4 files plus sidecar).

### trim

Inputs: `segment`, `in` / `out` or `ref_in` / `ref_out` in seconds.
Outputs: `segment`, `ref_in`, `ref_out`, source `in`, source `out`.

### arrange

Inputs: `order` or `ids`, optional `pack` (lay segments back to back).
Outputs: `order` (segment ids).

### concat

Inputs: `files` (two or more paths), `dest`.
Outputs: `path`, `parts`. Stream copy. Files must share a codec.

### zoom

Inputs: `segment`, `start`, `end`, optional `ease`.
Outputs: `segment`, `zoom`, `limit`. Still downscale-only.

### add_text

Inputs: `he` or `text`, `at`, `to`, optional `kind`, `segment`.
Outputs: `caption`, `count`.

### add_audio

Inputs: `file` or `path`, or `list: true`.
Outputs: `file`, `suggested`, `tracks`. The library is
`/workspace/video-studio/music/` (seeded with `song.mp3`). One track
is enough. `music` is an alias of this tool.

### export

Inputs: `draft` (bool), `force` (draft only), `max_seconds`,
`all_versions`, optional `version`.
Outputs on a clean pass: `exports` (paths), `credits`, `measurements`,
`drive_upload_requested` when `archive.drive` is true, `blocked: false`.
On a failed check: `ok: false`, `blocked: true`, `reasons`, `checks`.
Nothing is uploaded.

Pre-QC runs first. A blocking failure skips the render, unless this is
a draft and `force` is set. The picture is clipped to `max_seconds`
when that is set (frame count is `round(max_seconds * fps)`). Post-QC
runs on the mux. A clean export copies the files into the project
`exports/` directory and the archive folder, and writes credits.

`export` does not log `export_approved`. That is `approve_export`.

## Highlight call order

1. `fetch_source` — reference x_post (local files already fetched).
2. `probe_quality`.
3. `trace_original` — candidate clips (local files, or URLs with `download: true`).
4. `match_frames` — lock shot offsets.
5. `plan_card` with a template — build segments and the card.
6. `match_frames` again — refine segments and the A/V pull. Do not
   call `plan_card` with the template again; that wipes the pull and
   resets status to draft.
7. `plan_card` action `approve`, or `edit` / `apply_edits`.
8. `export` with `draft: true`. QC runs first. This logs `draft_sent`.
9. `qc_report` if Molly wants the sheet without another render.
10. Notes, if any: `plan_card` action `apply_edits`.
11. `plan_card` action `approve_export` after the owner accepts the draft.
12. `export` with `draft: false`. QC first. Archive copy plus
    `drive_upload_requested`.

## The owner's two touchpoints

1. Plan approval. He gets the card (`approve` / `edit`). `approve`
   logs `plan_approved`.
2. Draft approval. After the draft render he gets `approve_export` /
   `edit`. `approve_export` logs `export_approved` and does not render.

`his_time.minutes` is wall clock from the first event to the last.
`his_minutes` subtracts gaps marked `machine_after` (machine time after
`plan_approved` is one of those). The QC check wants `first_link`,
`plan_approved`, and `export_approved`, and `his_minutes` under 15.
If any of those three is missing or `simulated`, the reason is
`needs owner: ...`. The check does not block the render. A real run
must not mark those events simulated. The Starship eval does, and says
so, so the arithmetic can be checked without the owner in the loop.

`fetch_source` with `simulated: true` logs `first_link`. `export` of a
draft logs `draft_sent`. `apply_edits` logs `notes_received` once.

## X connector

There is no X client in this package. Molly resolves the post, its
video variants, and the candidate SpaceX clips, and passes `x_post`
objects with the post metadata and its variant URLs (plus `local_files`
when she already downloaded them). `fetch_source` downloads the best
public https variant when no local file is given. `trace_original` uses
local files, and downloads a candidate only for bare https URLs or with
`download: true`, so a long candidate list does not pull every 4K file.

## Archive and Drive

`archive.drive` defaults to true. `archive.local` defaults to true.
Export copies the muxed files, credits, and `project.json` to
`/workspace/video-studio/archive/<project-id>/`. The tool return
includes:

```json
{
  "drive_upload_requested": {
    "files": [".../archive/<id>/music_from_start.mp4"],
    "folder_hint": "Video Studio/<id>"
  }
}
```

Molly uploads that folder with her Drive connector. Setting
`archive.drive` to false still writes the local copy when
`archive.local` is true, and omits `drive_upload_requested`.

## Starship rebuild

Reference cut: `/workspace/starship-edit/orig.mp4` (post
`2121740513753682144`). Candidates and the template live in
`evals/starship/`. Music is the library `song.mp3`. Compare target is
`/workspace/starship-edit/final_v3.mp4`. Do not modify anything under
`/workspace/starship-edit`.

Full rebuild (about 4900 frames, tens of minutes). One render at a time.
ffmpeg is already started with `nice -n 10` inside the renderer; nice
the process too:

```
nice -n 10 .venv/bin/python -m evals.starship.run_eval
```

Same thing: `nice -n 10 studio eval starship`.

Clip the draft picture and its QC, and skip the final export:

```
nice -n 10 .venv/bin/python -m evals.starship.run_eval --max-seconds 12
```

Project directory: `/workspace/video-studio/projects/starship-f15/`.
The eval keeps `cache/` across resets so thumbnail decode is not
repeated. Results land in `eval.log`, `qc_report.md`, `exports/`,
and `compare/` (side-by-side stills versus `final_v3.mp4`).

## Gaps

- No X API and no Drive upload. Both belong to Molly's connectors.
- M1 is the highlight template only (`template` must be `highlight`).
- One music library track. No stem split, no dialogue isolation.
- `his_time` under 15 minutes is only meaningful once the owner's events
  are real. The eval's clock is simulated on purpose.
- QC blocks the export when a real check fails. It does not get loosened
  to match the November 15 file.
- Thumbnail cache keys must stay stable. Deleting `cache/` forces a
  full re-decode.
