# Eval: Starship Flight 15 rebuild (Nov 15 edit)

Run on the box, 19 Nov 2026, 15:47–15:55 Asia/Jerusalem, with
`nice -n 10 .venv/bin/python -m evals.starship.run_eval`. Wall time was
about 8 minutes, because thumbnail caches from earlier runs were warm.
A cold run adds about 4 minutes of thumbnail decoding in
`trace_original`.

## Call path

The eval uses the same registry as the MCP server:
fetch_source (recap x_post) → probe_quality → trace_original (25 SpaceX posts; 19 on disk)
→ match_frames → plan_card → match_frames (refine) → approve → qc_report (pre) → export draft
→ approve_export → export (both audio versions, QC gate, archive).

## Offsets vs the hand-built map (`work/v3/match/p1_hq.json`)

| segment | found | Nov 15 | delta |
| --- | --- | --- | --- |
| liftoff | 300 | 300 | 0 |
| sep | -345 | -345 | 0 |
| no_catch | 600 | 600 | 0 |
| orbit | -1584 | -1584 | 0 |
| return_go | 1577 | 1577 | 0 |
| return_burn | -2384 | -2385 | 1 |
| return_entry | -2716 | -2716 | 0 |
| part 2 (approach, flip, catch, first) | -2281 | -2281 (visual -2277 + 4-frame A/V pull) | 0 |

No original exists for intro, fts (shore view, Pedro Ascenbell), fix (booster-over-sea
still), or israel (still). These segments are kept from the recap and credited.

## QC (export, post-render)

| check | pass | reason |
| --- | --- | --- |
| source_quality | pass | no upscale; low bitrate flagged on fts, fix, israel |
| sharpness | pass | worst ratio 2.51 vs the best source |
| frame_match | pass | offsets hold; NCC 0.92–0.99 on matched segments |
| hebrew | pass | 46 lines, RAQM logical order, none clipped |
| overlays | pass | every crop stays above the SpaceX HUD band |
| av_sync | pass | worst lag 7.5 ms (limit ±33 ms) |
| loudness | pass | music_from_start -14.18 LUFS / -1.51 dBTP; drop_aligned -14.23 / -1.69 |
| frames | pass | 4906 frames in the picture and in each export |
| credits | pass | every source has an owner and a credit |
| his_time | needs owner | eval clock is simulated, so it is reported and does not block |

## Compare vs `final_v3.mp4`

- Frames and duration: 4906 vs 4906, 163.53 s vs 163.54 s.
- Loudness: music_from_start -14.18 LUFS / -1.51 dBTP, drop_aligned -14.23 / -1.69;
  reference -14.21 / -1.39.
- PSNR (dB), before → after the PR #1 review fixes: 0:10 31.5 → 31.5, 0:20 30.5 → 30.5,
  0:40 14.3 → 18.7, 1:00 43.1 → 43.1, 1:20 29.8 → 29.8, 1:45 31.6 → 31.6, 2:00 32.6 → 32.6,
  2:20 19.1 → 25.5, 2:30 16.6 → 30.1, 2:35 16.6 → 29.2. Side-by-side stills
  (ours | final_v3) are in `projects/starship-f15/compare/`.
- What moved the numbers:
  - 2:20–2:35: `flip`, `catch` and `first` follow v3's time-varying crops through a
    `crop_schedule` (six steps, 1080p template coordinates, scaled to the 4K source).
    Each step is cover-fitted, downscale-only, and checked by the overlay QC.
  - 0:40: the portrait sits on the dark blurred cover blended with the starfield, like the
    seed. The rest of the gap is the reference's larger portrait box.
  - Around 2:20 the "catch" title starts at 2:19.9 here and about 2:21 in the reference.

## Audio choices (PR #1 review)

- The key moment is the catch (segment `catch`, 2:19.9). In `drop_aligned` the song's
  drop (2:56.8 song time) lands there; the song is trimmed 36.9 s at the start.
- The duck from 1:38 (-16 dB) is lifted to 0 dB from 0.5 s before the drop to 4 s after
  it, so the drop is heard; the clip sound keeps its +8 dB boost under it.
- Every clip with an original audio track keeps its own sound at +8 dB; music sits
  -8 dB under it. Recap segments (intro, fts, fix, israel) carry no clip sound, because the
  recap's track is its editor's soundtrack; the plan card says so.
- The clip sound fades out over the last 3 s.
- With +8 dB clip sound the 16-bit mix hard-clipped and the AAC encode overshot to
  +1.3 dBTP, which QC blocked. The mix is now float, gain plus a 4x-oversampled limiter at
  -2 dBTP, and AAC at 256k.

## Bugs found and fixed through this eval

- Nested concat timescale: a crop-scheduled segment concatenated its pieces at 1/15360,
  and the program concat stream-copied it beside 1/30 parts, so the picture read as
  23 hours with the right frame count. Both concats pin the timescale and the picture's
  duration is now checked against its frame count.

- Star dissolve stayed on: every frame after the part-1 handoff was replaced by the
  starfield, so frame_match NCC was near 0. The fade is now limited to its window.
- Split-screen canvas: the looped PNG ran at 25 fps, so the panel overlay froze for the
  last ~130 frames of `approach`. The frames check caught this as a real 3691–3823
  duplicate run. The canvas now runs at the project fps.
- Mux: `-shortest` dropped the last 2 frames (4906 → 4904). Audio is now padded and cut at
  the picture duration. The frames check counts every muxed version.
- frames check: a dup run counts as a failure only when the source itself moves across it
  (mean abs diff on a 32x18 gray thumbnail). Held stills and the designed dissolves are
  real freezes in the source, so they don't fail. Thresholds were not loosened.

## Outputs

- `/workspace/video-studio/projects/starship-f15/exports/music_from_start.mp4`
- `/workspace/video-studio/projects/starship-f15/exports/drop_aligned.mp4`
- `qc_report.md`/`.json`, `credits.md`/`.json`, `project.json`, and `compare/`
- Archive copy in `/workspace/video-studio/archive/starship-f15/`. `drive_upload_requested`
  lists those files for the driving bot to upload.
