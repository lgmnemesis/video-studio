# QC

`qc_report` and `export` run the same checks. Each check stores `pass`,
`value`, `threshold`, and `reason` on `qc.runs[]`. A failed check whose
name is in the blocking set stops a draft and an export. `his_time` is
the exception: it is reported and it does not block.

`export` runs phase `pre` before the render and phase `post` after the
mux. `force` is allowed only on a draft, and only then is a blocked
pre-check ignored. A blocked post-check still refuses the clean export
unless that same draft force is set.

`max_seconds`, when set, limits the picture and the checks to segments
that start before that time. A later segment's drift does not fail a
short draft.

Reports are written to `<project>/qc_report.json` and
`<project>/qc_report.md`.

## Blocking set

`source_quality`, `hebrew`, `overlays`, `credits`, `frame_match`,
`sharpness`, `av_sync`, `loudness`, `frames`.

Not blocking: `his_time`.

## Pre checks

### source_quality

Method: compare each segment's `out_size` (and each split panel) to its
crop. Also note sources flagged `low_bitrate` by the probe.
Threshold: output pixels on each axis are less than or equal to the
crop. An upscale fails. Low bitrate is recorded in the reason and does
not fail, including when a higher-bitrate original is already registered.
Pass reason: `no upscale`.

### hebrew

Method: Pillow RAQM (`direction=rtl`, `language=he`) on every caption,
progress stage name, and intro line. `glyph_order_report` checks that
the shaped glyph order is the logical order, and it rejects a string
that was already reversed the way `get_display` would reverse it.
python-bidi is not imported. Titles use Heebo weight 800; body lines
use weight 400.
Threshold: every non-empty line passes the glyph-order report.
Fail reason: the first line's report reason.

### overlays

Method: map the SpaceX HUD band into the source height. A crop (or a
split panel crop) fails when its bottom edge crosses that band. On a
1080-tall frame the band starts at y=880. The check scales that line
with the source height.
Threshold: crop bottom stays at or above the HUD line.
Pass reason: `crops stay above the HUD band`.

### credits

Method: every source that a segment uses, plus the music bed when
`music.file` is set, must have `owner` and `credit`. A source flagged
`watermark` still needs a credit.
Threshold: no in-use source is missing either field.
Pass reason: `credits complete`.

### frame_match

Method, before a picture exists: each segment that claims an original
must have `match_offset_frames`, and if `drift` is true then
`drift_frames` must be 1 or less. Segments with `no_original` or layout
`still` are skipped. Segments that start at or after `max_seconds` are
skipped.

The offset itself comes from `match_frames`. The integer is the median
of a windowed thumbnail search (normalized cross-correlation, HUD rows
dropped). Neighbour frames on a flat score surface move the argmax by
a frame or two without moving the median; that is not drift. A layout
change that scatters the argmax keeps the clip's dominant constant when
the constant still scores within 0.02 of the window best. A real jump,
where the two halves disagree by more than a frame and the constant
loses by more than that margin, sets `drift`.

Method, after a picture exists: sample the rendered frame and the
source crop and require NCC at least 0.35. This runs only when the
drift list is already empty.
Threshold: `drift_frames <= 1` and post-render NCC `>= 0.35`.
Pass reason: `offsets hold`.
The threshold is not lowered to hide a bad map.

### his_time

Method: require events `first_link`, `plan_approved`, and
`export_approved`. Minutes are `his_minutes` (wall clock minus gaps
marked `machine_after`), or `minutes` if his_minutes is missing.
Threshold: all three events present, none simulated, minutes under 15.
Missing events: pass false, reason `needs owner: missing <names>`.
Any simulated event among the three: pass false, reason
`needs owner: simulated clock <minutes> min`.
Real events and minutes under 15: pass.
This check never blocks. `export_approved` is written only by
`approve_export` (or `plan_card` action `approve_export`), after the
draft is accepted. `export` does not write it.

## Post checks

These run only in phase `post` (or `all`), and they need the rendered
picture.

### sharpness

Method: Laplacian variance of a rendered frame divided by the variance
of the source crop, same timestamp. Split, still, and no-original
segments are skipped. The ratio is a downscale check, not an aesthetic
score.
Threshold: worst ratio `>= 0.55`.
Fail reason: `soft frame, ratio <value>`.
Pass with no photographic segments: `no photographic segments to compare`.

### av_sync

Method: for each original-audio range longer than 0.8 s, correlate the
rendered audio envelope with the source audio at the stored in-point.
The lag is in milliseconds. Ranges that start at or after `max_seconds`
are skipped. The comparison is output versus the source file, not
versus the reference soundtrack (the A/V pull already moved the picture
onto the reference).
Threshold: worst absolute lag within one frame (1000/fps ms, plus 1 ms).
At 30 fps that is about 34 ms.
Pass with no original-audio ranges: `no original-audio segments`.
Pass when a slice has no energy: `no energy to correlate`.

### loudness

Method: ffmpeg loudnorm measurement (integrated LUFS and true peak) on
each muxed version (`music_from_start` and `drop_aligned` on a full
export). The mix itself is two-pass loudnorm.
Threshold: integrated loudness within 1 LU of -14 LUFS, and true peak
at or under -1.0 dBTP, on every version.
Fail reason: `loudness outside -14 ±1 LUFS or true peak hot`.

### frames

Method: count frames in the picture and compare to the plan span
(`frame_out` of the last included segment, clipped by `max_seconds`).
Also scan for runs of 3 or more identical output frames. A run of 12
or more frames fails when the source crop changes across it (mean abs
diff above 2.0 on a 32x18 gray). Shorter runs fail when together they
cover more than half a shot whose middle still changes. A held still,
a starfield card, and the designed `fade_stars` / `fade_black`
dissolves do not fail.
Threshold: count equals the plan, and no duplicated run sits on motion.
Pass reason: `frame count holds`.

## What a blocked export means

`blocked: true` and `ok: false` mean at least one blocking check failed.
`reasons` names the checks. The work files may exist under `<project>/work/`
but they are not copied to `exports/` or the archive. Fix the cause and
export again. Do not flip a check to pass by editing the report.
