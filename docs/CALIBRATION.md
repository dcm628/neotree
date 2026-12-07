# Mapping camera calibration — plan and notes

**Status (2026-10-03): the replacement board has arrived. The plan is now
phased mapping** (next section). The earlier single-distance plan below is
kept for its background: the board's limits, why the board alone isn't
enough, and the tooling built so far (commit 8332c4b).

## Phased mapping (agreed approach, 2026-10-03)

The board can't be detected beyond about 1.2 m, but the top section of the
tree is small enough to map from closer than that.
- **Phase 1:** map the top section from all angles at close range, at high
  accuracy.
- **Phase 2:** map the whole tree from further back, using the best phase-1
  LEDs as anchors.

Layout numbers come from a coverage simulation:
- tree surface radius = the current map's 85th percentile by height, about
  300–340 mm above 1.2 m;
- the tree's top at about 2.0 m;
- portrait cameras: 68.5° vertical by 41.9° horizontal field of view, focal
  length about 940 px.

```
        Phase 1 (top, 1.1 m)                Phase 2 (whole tree, 2.3 m)
                 S1                                     S1
           S6          S2                     S6                   S2
                (tree)                                 (tree)
           S5          S3                     S5                   S3
                 S4                                     S4
   6 stations, 60 degrees apart. Each sweep runs both pylons at
   opposite stations: S1+S4, then S2+S5, then S3+S6.
```

### Phase 1 — the top section (z ≈ 1.2–2.0 m), close range

- **Stand-off:** 1.1 m, trunk to cameras, measured horizontally.
  - Both cameras see 100% of the near half of the section.
  - Every LED is 0.69–1.24 m away, inside the board's detection range, so
    the stereo calibration is fitted across the volume it's used in.
  - At 1.0 m, 93% of the near half is seen; at 0.9 m, 79%.
- **Each pylon:**
  - bottom camera at about 1.30 m, top at about 1.90 m (592 mm apart);
  - both tilted about 15° toward the section's centre (1.6 m high at the
    trunk): the bottom one up, the top one down.
- **Stations:** 6, 60° apart; 3 sweeps with the two pylons at opposite
  stations. Each LED is then seen by 2–3 stations.
- **Expected accuracy:**
  - about 0.7 mm from pixel noise at 1.1 m, plus about 1.0 mm per 0.5 mrad
    of stereo angle error;
  - about 1 mm once the stations are joined in a bundle adjustment.
- **Focus:** set it for about 1 m. Focus 30 was chosen for 2.5 m, and the
  intrinsics depend on focus. Pick the value by board sharpness at 1.1 m,
  and calibrate each camera's intrinsics at that focus.
- **Calibration:**
  - intrinsics any time, at the phase-1 focus;
  - stereo per pylon after aiming;
  - moving a whole pylon between stations keeps the stereo calibration
    valid, but check it at each station with a 2-minute board capture
    compared against the calibration, to catch a bumped camera.
- **Anchor selection.** An LED becomes an anchor when it is:
  - seen by 2 or more stations;
  - low in bundle-adjustment residual;
  - within the wiring limits of its mapped neighbours (100 mm, or 300 mm at
    a strand joint);
  - estimated to about 2 mm or better.
- **Optional:** the board laid flat on the floor in one station's view, to
  give the true horizontal.

### Phase 2 — the whole tree, 2.3 m, anchored

- **Stand-off:** 2.3 m.
  - Cameras at about 0.65 m and 1.25 m, tilted about 7° toward the middle
    of the tree's height (0.94 m).
  - Both cameras see 100% of the near half, 1.7–2.45 m away (at 2.0 m: 98%).
- **Stations:** 6, 60° apart, 3 sweeps.
- **Focus:** the far focus, with intrinsics calibrated at it. Re-fit the
  stereo at near range as a starting value.
- **Anchors fix each station.** Solve each camera's pose from the anchors
  it sees (perspective-n-point), directly in the anchor frame.
  - This replaces the stereo angle the board can't measure at 2.3 m with
    known geometry at the working distance.
  - At 2.4 m a 0.5 mrad angle error would cost about 5 mm of depth; this
    removes it.
- **Then a bundle adjustment** over all phase-2 stations:
  - anchors held to their phase-1 uncertainty;
  - wiring limits as soft constraints;
  - a robust loss for bad blobs.
- **Expected accuracy:**
  - LEDs seen from 2+ stations are triangulated across stations: 60°
    apart, 2.3 m baselines, about 0.9 mm from pixel noise;
  - LEDs seen from one station fall back to that pylon's anchor-corrected
    stereo: about 3–5 mm.
- **Checks:**
  - anchors re-observed in phase 2 vs phase 1;
  - the board-corner check at near range;
  - wiring consistency;
  - the tree's measured height.

### Built and rehearsed (2026-10-03)

Everything up to the tree frame is built. It's tested on synthetic data
through the real file and database plumbing; nothing has been run with the
board yet.

**The pieces:**
- `bundle.py` — the joint fit: stations, LEDs, each pylon's stereo angle and
  each camera's intrinsics (held near the board calibration). It also takes
  anchors and wiring limits, uses a robust loss, and leaves out LEDs only one
  camera saw.
- `bundle.choose_anchors` — an LED becomes an anchor when it is:
  - seen from two stations whose rays cross at 25° or more;
  - fitting every sighting within 1.5 px;
  - estimated under 3 mm;
  - within the wiring limit of every neighbour.
- `map_phases.py` — `phase1`, `phase2 --anchors-from`, `show`. It reads the
  sweeps' raw observations and camera records, and stores the results in
  `bundle_runs` / `bundle_points`.
- **Calibrations:**
  - intrinsics per camera and focus: `calibration/intrinsics_<serial>_f<focus>.json`;
  - stereo per setup: `calibration/<setup>/stereo_<pylon>.json`.
- `board_check.py focus` / `range` — the focus finder and the detection
  range check.
- `check_station.py` — the stereo-drift check after a short capture
  (`capture_calibration_images.py ... --target 8 --quick`).
- `capture_sweep.py --focus --setup --station-a --station-b`:
  - records serials, focus, setup and station (table `sweep_cameras`);
  - uses the calibrated cameras when they exist;
  - `process_sweep.py` skips the tilt fit for them.

**Rehearsals** (`test_bundle_synthetic.py`, `test_map_phases_synthetic.py`).
The made-up tree has the real profile and the real wiring: lines of 300,
300, 200 and 200 LEDs in 100-LED strands. The setup is 6 stations, branches
hiding LEDs, 0.3 px noise, 2% bad blobs and realistic board-calibration
errors. Results:
- **Phase 1, top section:** 0.4–0.6 mm median, 95% within about 1 mm.
- **Anchors:** 500–600 chosen, true error about 0.6–0.9 mm median, worst
  3–4 mm. About 200–285 of them are below the top section: phase 1's
  cameras see further down too.
- **Phase 2, anchored, whole tree:** 1.0–1.5 mm median, 95% within about
  2.5–3.3 mm. One station's own stereo at 2.3 m gets 4–9 mm.
- **Without anchors,** phase 2 is worse than a single station (5–7 mm).

**Lessons from the rehearsals:**
- **Refine intrinsics in the anchored fit.** At 2.3 m the board's
  0.2% focal and 1.5 px centre errors cost 2.5 mm median; refining them
  brings it to 0.9 mm.
- **Choose anchors strictly.** Loose anchors (any LED seen twice) let
  badly placed low LEDs into phase 2.
- **Leave out LEDs seen by only one camera.** They drift and drag their
  wiring neighbours.

**Still to build:** the tree frame (trunk axis and up direction, e.g. from
the board laid flat on the floor in one station's view), then the firmware
header from a run.

### Sweep data kept (2026-12-06)

`capture_sweep.py` now keeps everything needed to re-process a sweep later,
because the tree gets decorated (and its LEDs move) after a session:
- **Every frame it reads**, as lossless PNG, in
  `mapping/sweep_images/sweep_<id>/<pylon>_<camera>/`: the all-off background
  per LED, every detection-level frame (attempts and averaging samples), and
  the extra-level frames, plus `tree_off` / `tree_dim` whole-tree frames at
  the start. `manifest.json` records the serials, settings and levels.
- **A dim pass** (`--levels 255,32`, the default): after the full-white
  detection, the same LED is re-lit at 32 and 1 frame per camera is saved
  (`--level-samples`; an unsaturated spot centroids well from one frame).
  Full white saturates into a big blob (median ~140 px, 90th percentile
  ~960 px in sweep 18) pulled by glow and branch reflections; the dim spot is
  for a sharper centroid later. The progress lines report the dim level's
  median peak and % saturated / % faint - adjust the level if it's mostly
  one or the other. Only the first level's centroids go to the DB.
- **No separate R/G/B passes:** the saved frames are colour, so per-channel
  centroids can be computed from them; the dies are ~1 mm apart, and three
  more passes would roughly double the session.
- **Waiting for fresh frames by timestamp** (`--wait timestamp`, default):
  each camera's first frame stamped 130 ms or more after the LED command.
  Measured on the rig (10 fps, 62 ms exposure): frames are fully the new
  state from ~55 ms (C920s) and ~98 ms (the C920e) after the command. Falls
  back to the read-latency drain if the stamps aren't on the Pi's clock.
- **The dim pass only for LEDs some camera saw** at full level.
- **10 fps stays:** at 15 fps three of the cameras halve their exposure
  (624 -> 312), which would cost signal.
- **White balance locked** at 4000 K (it was still automatic and drifted for
  most of a second after a big lighting change).
- Measured 0.6 s per LED that no camera sees; about 0.9-1.1 s per seen LED
  (estimated - the full-level averaging frames and the dim pass). About
  14-17 min for all 1000, 7-9 min for 500-999. Images: a few GB per sweep in
  the dark (progress lines show the projection; saving stops with a warning
  below 3 GB free). Copy them off the Pi after.
- A pre-flight check over WiFi: lights on, scene = Colors only, no timers or
  events enabled.

### Before the tree is decorated

The cameras are re-aimed at every station pair, so each pair gets its own
setup name and its own board capture (lights on, ~3-4 min), then its sweep
(lights off). The board frames are kept as PNG from all four cameras at every
pose. Only the sweeps need the undecorated tree; intrinsics (a full board
session per focus) can be done any time after, since they don't depend on
where the cameras point.

**Run it with `python3 mapping_session.py`** at the Pi's desktop (venv
active, from `mapping/`). Station pairs are neighbours, 60 degrees apart:
S1+S2, S3+S4, S5+S6 (setups `p2_S1S2` ... then `p1_S1S2` ...). For each pair
it walks:
1. **Aim:** a live, upright view of all four cameras with crosshairs; space
   when aimed.
2. **Board,** lights on: two placements per pylon (A, then B), square-on then
   tilted ~25 deg (more offered),
   each `capture_calibration_images.py --shared-target 1 --still-frames 5`
   with a live view (corners coloured by state), in its own folder
   `calib_images/<setup>_<pylon>[_n]`; it retries if both cameras didn't see it.
3. **Sweep,** lights off: `capture_sweep.py` with the pair's setup,
   stations, focus and LED range (`--no-repeat`).
- **Phase 2** (2.3 m, cameras ~0.65/1.25 m, focus 30) first, all 1000 LEDs.
- **Phase 1** (1.1 m, cameras ~1.30/1.90 m) starts with the focus finder,
  then LEDs 500-999.
- Resume: `--start-at p1_S3S4 --phase1-focus F`.
- Hold the board where both cameras of a pylon see it, for each pylon.
- Afterwards: intrinsics at focus 30 and F, then `calibrate_stereo.py
  --session calib_images/<setup>` for each setup, then `map_phases.py`.
- Ornaments weigh branches down, so LEDs near the tips may move. A short
  re-sweep afterwards from a couple of stations would show by how much.
- Map cameras by serial, never by `/dev/video` number: the numbers change
  after a reboot or a USB drop. `--pylon-a TOP:BOTTOM` takes the ids.

### First map from the phase-2 sweeps (2026-12-06)

Sweeps 21 (S1+S2), 22 (S3+S4) and 23 (S5+S6), before any intrinsics session:
1. `python3 map_round.py calib` - provisional intrinsics from each camera's
   6-8 station board views (pooled across setups; the still frames of a pose
   averaged), and each setup's stereo, into `calibration_round1/`.
2. `python3 redetect.py run --sweeps 21 22 23` - re-detects, in the saved
   frames, every sighting the live detector missed. The live one needs a
   saturated (>= 250) blob of 20+ px, so it drops LEDs glowing through the
   branches; the relaxed one takes a blurred peak >= 20 above the background,
   rejects light spread over a surface (ring 12-20 px out > 40% of the peak,
   below peak 150) and a second patch > 30 px away, and centroids the region
   above 85% of the peak. On the live detector's own hits it agrees within
   0.76 px median. Results in the `redetections` table.
3. `python3 map_round.py solve --sweeps 21 22 23 --redetect relaxed_p20` -
   fits the live detections first, then keeps, per LED, only the sightings
   that agree on one 3D point with those cameras (3 px), then the joint fit
   on those. Up comes from the pylons (bottom-to-top camera), the trunk from
   the circle of stations, the floor from the lower cameras' 650 mm.

Result (flashed): 976 LEDs measured, sigma median 2.4 mm (90% 4.0), 24
filled, 0 unmapped. 3,008 of 6,812 re-detections agreed and fit like the
live ones (0.96 vs 0.78 px). Without them: 533 measured. The live-only
LEDs moved 5 mm median between the two.

Notes:
- Pylon A's labels were swapped in sweeps 21-22 (the stereo fit puts the
  "top" camera 572 mm below the "bottom" one); the fit doesn't care.
- Not yet settled: the stations come out 1.8 m from the trunk (set at
  2.3 m), the tree 1.74 m tall, and a third of neighbouring LEDs over the
  100 mm wiring limit. The scale is the board's (pylon baselines 575-579 mm).
  Check with a tape measure.

### Scale from the board views in the fit (2026-12-07)

Round 1-2's size came from a board-only calibration done separately (focal
lengths from 6-8 views per camera, then each setup's stereo with those held
fixed), followed by an LED fit allowed to move focal lengths 3% and stereo
angles 10 mrad. That LED fit pulled every focal length down 1-6% from the
board's values, and gave the same camera three different focal lengths in
the three setups. `map_round.py solve --boards 'p2_*' --share-intrinsics` puts
the board corners into the joint fit instead (`bundle.BoardView`): every
board pose becomes six unknowns, and each setup's focal lengths, stereo angle
and baseline (now refined) must fit the board's printed millimetres and the
LEDs together. Each physical camera keeps one set of intrinsics across
setups (focus 30 throughout).

Synthetic check (`test_board_scale_synthetic.py`, the real layout, the
starting calibration given -3% focal and +2% baseline): without the boards
the map came out +1.8% too large, 4.9 mm median shape error; with them,
+0.03% and 0.8 mm.

On sweeps 21-23 (all with `--redetect relaxed_p20`):

| Fit | Board corners | LED RMS | Stand-off | Top LED | Radius median | Neighbours median / 90% | Over 100 mm |
|---|---|---|---|---|---|---|---|
| Round 2 (no board) | 9.3 px | 1.21 px | 1828 mm | 1737 mm | 223 mm | 87 / 117 mm | 33% |
| Board, 0.5 px weight | 0.18 px | 1.18 px | 2004 mm | 1793 mm | 253 mm | 97 mm | 47% |
| Board, intrinsics held near board-only | 0.18 px | 1.18 px | 2002 mm | 1797 mm | 254 mm | 97 mm | 47% |
| Board, 0.15 px weight | 0.16 px | 1.18 px | 2013 mm | 1808 mm | 256 mm | 98 / 131 mm | 48% |

- Round 2 puts the board corners 9 px off, so it contradicts the board. Every
  fit that includes the board agrees within 0.5%, however the board is weighted.
- The board-anchored map is ~10% larger horizontally and ~6% vertically
  (above the bottom cameras). Baselines come out 580-585 mm (board-only:
  575-579), focal lengths 0.4-2.8% above board-only.
- The 100 mm wiring limit was wrong as a distance limit. It's the wire
  between LEDs, but the map measures the emitters, and each emitter sits some
  way from where the wire enters and leaves its LED. Turned in line with the
  wire, that adds up to twice the offset. As a soft constraint in the fit (5 mm
  one-sided), it is what shrank round 1-2. Without it (`--wire-limit-mm 0`):

| Fit | Board corners | LED RMS | Stand-off | Top LED | Neighbours median / 90% / 95% |
|---|---|---|---|---|---|
| No board, no wiring constraint | - | 1.15 px | 2004 mm | 1807 mm | 99 / 133 / 140 mm |
| Board 0.15 px, no wiring constraint | 0.16 px | 1.16 px | 2020 mm | 1813 mm | 99 / 134 / 142 mm |

  The LEDs alone now agree with the board within 1% and fit better than with
  the constraint. Emitter to emitter, neighbours run up to ~140 mm (95%).
  The fit with the board barely moves with or without the constraint, so the
  board is holding the scale.
- Only the most certain LEDs (`--core`): each LED's live detections
  within 1 px, from 2+ (or 3+) stations, placed to within 2 mm. The cameras are
  refitted on those alone, then compared with the full fit on the same LEDs:

| Core | LEDs | LED RMS | Size vs full fit | Stand-off | Focal lengths | Baselines |
|---|---|---|---|---|---|---|
| 3+ stations, board | 75 | 0.50 px | +0.35% | 2023 mm | 931-950 | 577-579 |
| 3+ stations, no board | 79 | 0.43 px | +0.96% | 2011 mm | 925-948 | 575-579 (fixed) |
| 2+ stations, board | 118 | 0.49 px | +0.35% | 2023 mm | 932-950 | 577-579 |
| 2+ stations, no board | 134 | 0.42 px | +0.89% | 2006 mm | 924-949 | 575-579 (fixed) |

  Without the board, the best LEDs settle on the board-only calibration's own
  focal lengths (930-951). So the scale agrees three ways (board, best LEDs,
  all LEDs) within ~1%, and the full fit isn't being dragged by weak
  sightings. Random halves of the core mostly can't be solved: too few of the
  best LEDs are shared between stations to place all six. Only 2,200 of the
  5,100 sightings are live detections.
- The 2.3 m stand-off still disagrees with both (2.0 m). A tape measure at
  the S5/S6 pylons would confirm the absolute scale.
- For the board to decide this on its own, without the LEDs: an intrinsics
  session per camera at focus 30 (30+ views).

### Tape check and map round 3 (2026-12-07, flashed)

With the pylons still at S5/S6 after sweep 23, the user measured pylon A at
about 200 cm from the tree's centre trunk post. That's eyeballed to the front
of the camera, and nothing in the data shows the trunk itself: the map's trunk
axis is the centre of the stations' circle. So it's a rough reference
(~+-5%), not ground truth. What makes round 3's scale trustworthy is that the
board, the best LEDs alone (no board) and all the LEDs (no wiring constraint)
agree within ~1%. The tape agrees with them and not with round 2. `map_round.py solve` now prints each
pylon's horizontal distance from the map's trunk axis (the stations' circle
centre) and from the LEDs' centre:

| Pylon A at S5 | Trunk axis | LEDs' centre |
|---|---|---|
| Tape (eyeballed, rough) | ~2000 mm | |
| Board-anchored, no wiring constraint | 1982 mm (-0.9%) | 2039 mm (+2.0%) |
| Round 2 | 1811 mm (-9.5%) | 1851 mm (-7.5%) |

Flashed as round 3:
- The command:
  `map_round.py solve --sweeps 21 22 23 --redetect relaxed_p20 --boards 'p2_*'
  --share-intrinsics --board-sigma-px 0.15 --wire-limit-mm 0`.
- 976 measured, 23 filled, 1 unmapped. Board corners 0.16 px, LEDs 1.16 px,
  sigma median 2.6 mm.
- Stations 2.02 m out, LEDs up to 1.81 m.
- The positions fingerprint is a6fc26c0.

Two limits found along the way:
- Some LEDs come out below the floor (to -46 mm). The floor is still the
  assumed 650 mm bottom-camera height, so a tape on a bottom lens would fix it.
- The header stores angles in whole degrees: up to ~4 mm at a 460 mm radius,
  ~8 mm at 900. Served positions differ from the solve by median 2.1 mm, max
  9.2 mm.

### Targeted re-sweep (2026-12-07, before decorating)

`map_round.py solve ... --report led_report_round3.csv` lists every LED's
status, sigma, cameras/stations and neighbour distances (plus
`<name>_cameras.csv`). What it showed for round 3:
- The six stations came out ~48° apart, not 60°, so they cover only 240°:
  S1 0°, S2 317°, S3 265°, S4 214°, S5 173°, S6 119°. The 120° arc from S6
  round to S1 faces a wall and has no station; LEDs there are seen by ~4.5
  cameras against ~5.5 elsewhere.
- 24 LEDs aren't measured (23 filled, 1 dropped); 18 of them are below
  300 mm:
  - 4 never seen: 292, 294, 390, 438;
  - 2 seen by one camera: 200, 281;
  - 16 had a 2-3 camera solve 180-800 mm off the wiring (glare or
    reflections that happened to agree), rightly thrown out;
  - 760/761 (6 cameras, 1.2 px) are ~160 mm off; probably real, and the
    wiring filter is too strict there.
- 11 LEDs are measured from one station only (sigma 9-13 mm); everything else
  is under 5 mm (95%).

The wall side can't take a pylon with a full view, and the tree mustn't be
turned (branches would move), so the plan is targeted placements:
- `targets.py led_report_round3.csv` ranks candidates. Not measured
  (needs a stereo pair) beats one station / sigma > 6 mm (needs one more
  camera). A run of 2+ weak LEDs in a row, a strand end (300 mm joint) or an
  output's end adds to the score, because the neighbours can't vouch for it.
  It also picks ~200 anchors: well-measured LEDs near the targets plus a
  spread over the tree, to tie each new placement into the joint fit. The
  sweep lights targets + anchors only: 244 LEDs, ~4 min instead of ~17.
- `hunt.py` (live view) lights the top 40 targets at once and labels every
  blob. The targets blink a 4-of-8 code: 10 frames a cycle, ~2-2.5 s. A
  merged pair or a camera that moved fails the code (`?`). The panel shows
  which cameras see each target and whether this placement fixes it. Green
  means the sweep's own detector would take the blob, yellow is a glow only.
  `m` toggles a steady view (all on, smooth) for moving a camera.
- `mapping_session.py --targeted targets.json` runs each placement: HUNT,
  BOARD per pylon, then a SWEEP with `capture_sweep.py --leds-file`.
  Setups are named `t_<name>`, stations `<name>A`/`<name>B`.

Ideas for placements: a low pylon (bottom camera ~0.25 m, tilted up under
the lowest branches) for the bottom; from the wall side, through gaps in the
branches. Keep focus 30, so the cameras share intrinsics with phase 2.

Afterwards (sweeps N...):
```
python3 map_round.py calib --boards 'p2_*' 't_*' --calib-dir calibration_round4
python3 redetect.py run --sweeps N...
python3 map_round.py solve --sweeps 21 22 23 N... --calib-dir calibration_round4 \
    --redetect relaxed_p20 --boards 'p2_*' 't_*' --share-intrinsics \
    --board-sigma-px 0.15 --wire-limit-mm 0 --report led_report_round4.csv \
    --csv positions_round4.csv --header generated_pos_config_round4.hpp
```
The tree frame (up, trunk circle, floor) still comes from the phase-2
stations only (`p2_*` setups), so the new placements don't move it.

### Session day — phase 1

1. **Aim the rig for phase 1.** Pylons with cameras at about 1.30 m and
   1.90 m, both tilted about 15° toward 1.6 m at the trunk. Room lights on.
2. **Focus:** hold the board still about 1.1 m from the cameras and run
   `python3 board_check.py focus --distance-mm 1100`. Use the suggested
   setting F for everything in phase 1.
3. **Range:** `python3 board_check.py range --focus F`. Walk back and
   confirm every camera reads the board to at least 1.25 m.
4. **Calibration capture** (intrinsics and stereo in one session, since the
   rig is already aimed):
   `python3 capture_calibration_images.py --out-dir calib_images/phase1 --focus F --setup phase1`
   - Cover each camera's whole view.
   - Often hold the board where both cameras of a pylon see it, at
     0.7–1.25 m.
5. **Fit:** `python3 calibrate_intrinsics.py --session calib_images/phase1`,
   then `python3 calibrate_stereo.py --session calib_images/phase1`.
   - Expect well under 1 px.
   - The board check in mm is the real accuracy here.
6. **For each sweep** (S1+S4, S2+S5, S3+S6, both pylons 1.1 m from the
   trunk):
   - Station check, lights on:
     `capture_calibration_images.py --out-dir calib_images/check_S1 --focus F --setup phase1 --target 8 --quick`,
     then `python3 check_station.py --session calib_images/check_S1`.
   - Then lights off:
     `capture_sweep.py --pylon-a-top 0 --pylon-a-bottom 2 --pylon-b-top 4 --pylon-b-bottom 6 --focus F --setup phase1 --station-a S1 --station-b S4`
7. **Solve:** `python3 map_phases.py phase1 --sweeps <the three sweep ids>`.
   Check the summary:
   - reprojection RMS under 1 px;
   - wiring breaks near zero;
   - a few hundred anchors.

## Why calibrate

The sweeps triangulated LEDs at 24–45 mm RMS, and multi-frame averaging
proved that's systematic bias, not noise. The geometry model
(`mapping/pylon_geometry.py`) assumed:
- each camera's focal length from its spec'd field of view (78°);
- no lens distortion;
- the two cameras of a pylon exactly parallel and 592 mm apart;
- plus a small top-camera rotation fitted per sweep from the LED data.

The user's priority is accuracy over speed: "The results are useless if
they aren't accurate."

## The rig (as of 2026-09-25)

| Pylon | Top camera | Bottom camera |
|---|---|---|
| A | /dev/video0 — C920, serial 846EA2EF | /dev/video2 — C920, serial 1D52796F |
| B | /dev/video4 — **C920e** (a different model), serial 39BF05FF | /dev/video6 — C920, serial BBD479AF |

- **Resolution:** sweeps request 1208×680, and the driver gives
  **1280×720**. Calibration must be done at 1280×720.
- **Focus:** manual **focus 30** (V4L2 units). The intrinsics are only
  valid at this focus.
- **Mounting:** the cameras are mounted portrait. Raw image +x is world
  up, and raw +y is the camera's right.
- **Identity:** cameras are identified by USB serial, not /dev/video number.
  The numbers can change between boots; the serials can't.
- On 2026-09-25 the cameras were pointing at the walls, so the rig had been
  moved or re-aimed since sweep 20.

## The board, and its limit

The ordered board (FoamCorePrint, `mapping/calibration_board.py`):
- 15×10 squares of 20 mm, 15 mm markers, DICT_4X4_100;
- 300×200 mm overall, 3 mm aluminium composite.

**It can only be detected out to about 1.2 m.** A marker is a 4×4 pattern
plus a border (6 cells across), and reading it needs about 2–3 px per cell.
With the cameras' focal length of about 940 px:

| Distance | 15 mm marker | Pixels per cell |
|---|---|---|
| 1 m | 14 px | 2.3 |
| 2 m | 7 px | 1.2 |
| 3 m | 4.7 px | 0.8 |

The tree is 2–3 m from the cameras. This size was a recommendation made
without doing this arithmetic.

**If a different size is possible:**
- To be detected at 2.5–3 m, markers need to be about 3× larger: roughly
  60 mm squares with 45 mm markers, e.g. a 10×7 grid of about 600×420 mm.
- 40 mm squares (about 400×300 mm) would reach about 2 m.
- Check the pixel arithmetic above for any candidate before ordering.
- Update `calibration_board.py` to match, including the dictionary. Verify
  the dictionary by decoding the vendor's preview image, as was done for this
  board.

## Why the board alone isn't enough

**Depth error at the tree scales with Z²/b, the distance squared over the
baseline:**
- Here that's 2.5² / 0.592 ≈ 10 m per radian.
- So a 1 milliradian (0.06°) error in the angle between a pylon's two
  cameras becomes about 9–10 mm of depth error.
- Small errors in each camera's optical centre (±2 px) act the same way.

**Synthetic test** (`mapping/test_calibration_synthetic.py`, rendering this
exact board for known cameras):
- The scripts recover the truth: focal lengths within about 0.2%, and the
  top camera's position within 1–2 mm.
- But because every pose both cameras saw was under about 1.2 m, LEDs at
  1.5–3 m still came out **7–15 mm off**, even with perfect pixel data.

**What doesn't fix it:** refining one pylon's stereo pose from its own LED
correspondences with an essential matrix. It diverged in testing, and for a
fundamental reason. With points all at roughly one distance, a rotation that
shifts every disparity equally leaves no signature in the matches. Only
known distances, or a second viewpoint, pin it down.

## The plan

### 1. Each camera's intrinsics — the board is fine for this
- Poses at 0.5–1.2 m, board filling a good part of the frame.
- Cover the whole view: centre, edges and corners.
- Vary the tilt, plus a spread of near and far.
- Focus stays locked at 30. Very close poses may be slightly soft, and the
  detector copes.
- Output: `calibration/intrinsics_<serial>.json`.

### 2. Each pylon's stereo pose — the board gives the starting point
- Poses seen by both cameras of a pylon, as far out as the board is detected.
- This gives the top camera's position and orientation relative to the
  bottom one: roughly right, but 7–15 mm off at the tree.
- It fixes the **scale**: the true baseline, about 592 mm.
- **It's valid only while neither camera on that pylon is re-aimed or moved
  on its rail.** So calibrate after the final aiming, and don't touch the
  cameras until the sweeps are done. Moving a whole pylon is fine.
- Output: `calibration/stereo_<pylon>.json`.

### 3. The real accuracy: a joint fit of all four cameras on the LEDs
This is the standard large-volume approach (bundle adjustment), and it needs
no new hardware.
- **The sweep:** both pylons watch from well-separated angles (ideally
  around 90°), so most LEDs are seen by 3–4 cameras.
- **The fit:** solve every camera's pose and every LED's position together,
  minimising reprojection error.
  - Intrinsics are held fixed from step 1. That's what stops it overfitting,
    unlike the old per-sweep tilt fit on guessed intrinsics.
  - Each pylon's baseline length is held at the board's value (the scale).
  - The step 2 poses are the starting point.
- **Why it works:** one pylon's weak direction (depth) is the other pylon's
  strong direction (sideways), so the equal-disparity ambiguity from the
  failed test is resolved.
- **Before building it:** test it on synthetic data first, like the
  calibration scripts: known cameras, a cone of about 500 LEDs, pixel noise.
  Check it recovers the geometry to millimetres.
- **Outliers:** use a robust loss (Huber, or reject by residual), since some
  LEDs will have bad blobs (reflections, neighbours bleeding in).

### 4. Check it against something independent, at the tree
- **Tape measure:** measure a few distances between recognisable LEDs, and
  the tree's height (about 2130 mm), and compare with the map.
- **Or a "wand":** two small lights on a rigid stick at a measured distance,
  moved around the tree during a capture. Every frame is a known-length check
  at the working distance; motion-capture systems calibrate large volumes
  this way. It needs two-blob detection in the capture.
- **Or known LED spacing:** if the strings have a fixed spacing, consecutive
  LEDs on straight runs give another check (not yet asked).

### 5. Optional, strong: put the pylons closer
- At about 1.5 m instead of 2.5 m, depth error drops about 2.8×, since it
  goes with Z².
- The board's range then reaches the near side of the tree.
- Each camera still covers about 2 m of height at 1.5 m (portrait, about 69°
  vertical field of view), and the two cameras together cover about 2.6 m.
- It needs more pylon positions around the tree, which the multi-sweep
  alignment already handles.

## Session day checklist

1. Pylons set up and **aimed at the tree for the mapping**. From here on,
   don't touch the cameras.
2. **Room lights on** (the board needs light; the sweeps need dark later).
3. Board clean and flat. Check the square size with a ruler or calipers
   against 20.0 mm (or the new board's size).
4. Run on the Pi (venv active, from `mapping/`):
   `python3 capture_calibration_images.py --out-dir calib_images/session1`
   - The tree shows the capture state:
     - dim blue: nothing seen;
     - amber: hold still;
     - purple: already captured there, move it;
     - green flash: captured;
     - white: done.
   - It prints what each camera still needs (e.g. "high to the camera's
     left").
   - About 15–20 minutes. Often hold the board where both cameras of a pylon
     see it, as far out as it's still detected.
5. `python3 calibrate_intrinsics.py --session calib_images/session1`.
   Expect well under 1 px RMS per camera. The field of view it reports
   replaces the assumed 78°.
6. `python3 calibrate_stereo.py --session calib_images/session1`.
   - Expect a baseline near 592 mm.
   - The board-corner check (mm error vs distance) is the accuracy up to
     about 1.2 m.
7. The sweep(s) for step 3, lights off, cameras untouched.

## Still to build (in order)

1. **Record camera serials per sweep.**
   - A new DB table, e.g. `pylon_cameras(sweep_id, pylon_id, top_serial,
     bottom_serial)`, written by `capture_sweep.py`.
   - A sweep's pixels can then always be re-solved with the right
     calibration.
2. **Use calibrated cameras when available.**
   - In `capture_sweep.py` and `retriangulate_sweep.py`, use
     `pylon_geometry.make_calibrated_pylon_cameras(bottom_serial, top_serial,
     w, h)` when calibration files exist.
   - Skip `fit_camera_tilt.py` in `process_sweep.py` for calibrated pylons.
   - Set `pylon_placements.calibration_source` to "charuco".
3. **The joint fit (step 3)**, synthetic test first, then on real sweeps.
4. **The independent check (step 4).**
5. **Remap.** Then regenerate the firmware position header from the new
   map. The DB's current `global_estimates` (sweeps 13 and 15) is provisional
   and must not be flashed.

## What's built (commit 8332c4b)

- **`capture_calibration_images.py`:**
  - captures all four cameras at once;
  - takes a pose only when the corners have moved under a pixel for several
    frames, somewhere new for that camera;
  - saves the frames of every camera seeing it still together, for stereo;
  - writes a manifest with serials, resolution and focus;
  - tracks coverage on a 3×3 grid plus near/far spread;
  - uses the tree as the status light (Solid mode in the top slot, removed
    at the end).
- **`calibrate_intrinsics.py`:** fits each camera from the manifest, drops
  outlier views and fits again, and reports the field of view.
- **`calibrate_stereo.py`:** fits each pylon with intrinsics fixed, then the
  board-corner accuracy check in mm by distance.
- **`pylon_geometry.py`:** `CameraModel` takes OpenCV intrinsics.
  `make_calibrated_pylon_cameras` converts the stereo fit into the
  portrait-mounted pylon frame (`CV_TO_LOCAL`). The self-test includes a
  calibrated round trip.
- **`test_calibration_synthetic.py`:** renders the board for known cameras
  and checks the whole chain. Run it on the Pi: the Pi's OpenCV is 5.0, and
  the desktop has none.
