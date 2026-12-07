"""
Runs one mapping sweep: walks LEDs one at a time, captures a centroid from
each active pylon's top/bottom cameras, triangulates a 3D position (in that
pylon's own local frame) per LED per pylon, and logs everything to
sweep_data.sqlite3 (see sweep_db.py for the schema/raw-vs-derived split).

Camera-to-pylon wiring isn't assumed fixed across sessions (USB
enumeration order can shift) - confirm ids with identify_cameras.py first,
then pass them explicitly. At least one pylon (both --pylon-*-top and
--pylon-*-bottom) is required; a second is optional.

No cross-sweep/cross-pylon alignment happens here - each pylon's solves
stay in its own local frame. That registration step is a separate,
later phase; this script's job ends at "here's what one pylon's stereo
pair could see this sweep."

Performance notes (why a sweep takes as long as it does, and what's tuned
here to cut that down without touching capture quality):
  - Freshness is measured, not predicted: neocam.drain_until_live
    watches each camera's own read latency and stops draining it once
    it directly observes the live-frame signature, instead of trusting
    a precomputed dwell formula. A formula-based dwell (compute_min_dwell_s,
    still used by the standalone diagnostic scripts) was confirmed by
    testing to sometimes make results dramatically worse in confusing,
    not-fully-understood ways even when the formula change itself was
    logically sound - e.g. scaling dwell up for a 4-camera round-robin
    tanked solve rates from ~100/1000 to ~1-10/1000. --max-dwell is a
    safety cap on drain_until_live, not a target wait time.
  - Retries are no longer unconditional - see capture_centroid_with_retry.
  - --gap-fill skips LEDs already well-covered in global_estimates, so
    repeat sweeps over a partially-mapped tree get proportionally faster
    as coverage grows.
  - --threaded processes pylons concurrently (one worker per pylon)
    instead of sequentially. A first attempt at this destabilized a
    pylon's USB hub chain badly enough to need a physical cable/port
    swap to recover - later USB topology inspection (lsusb -t) found
    the two pylons sit behind genuinely separate xHCI host controllers
    (no shared bandwidth contention), and root-caused the failure to
    that specific hub chain being marginal hardware at the time, not
    concurrent V4L2 access being inherently unsafe. Off by default;
    watch dmesg during the first run on any hardware that's had
    connection trouble before trusting it unattended.

Usage (venv active):
    python3 capture_sweep.py --pylon-a-top 0 --pylon-a-bottom 2 \\
        --pylon-b-top 4 --pylon-b-bottom 6 --notes "first full sweep, tree front"
"""
import argparse
import datetime
import statistics
import time
from concurrent.futures import ThreadPoolExecutor

import cv2

import neotree_net
import sweep_images

import neotree_camera as neocam
import neotree_serial as neoser
import pylon_geometry as geom
import sweep_db

# Empirically measured LED refresh loop rate (led_loop_counter heartbeat,
# established earlier this project): ~34.6Hz, i.e. ~29ms worst-case
# latency between a serial command landing and the next periodic
# write_string() refresh actually pushing it to the physical LEDs.
LED_REFRESH_MARGIN_S = 0.029

# Set from --wait / --parallel-drain in main().
DRAIN = neocam.drain_until_live
WAIT_MODE = "timestamp"
FRESH_AGE_MS = 130.0


def settle(caps, t_cmd_ms, max_s):
    """After an LED command sent at t_cmd_ms: wait until every camera's next
    frame shows the new state. 'timestamp' (default): the first frame stamped
    FRESH_AGE_MS after the command (neocam.wait_fresh). 'latency': the older
    LED-refresh sleep plus read-latency drain."""
    if WAIT_MODE == "timestamp":
        neocam.wait_fresh(caps, t_cmd_ms, FRESH_AGE_MS, max_duration_s=max_s)
    else:
        time.sleep(LED_REFRESH_MARGIN_S)
        DRAIN(caps, max_duration_s=max_s)


def compute_min_dwell_s(exposure_v4l2_units, fps, num_cameras=1,
                         led_refresh_margin_s=LED_REFRESH_MARGIN_S, frame_margin_s=0.025):
    """
    Minimum reliable settle time before capturing a frame that's
    guaranteed to fully reflect a just-issued LED state change (lighting
    an LED, or turning everything off for a background frame):
      - led_refresh_margin_s: worst-case time for the change to actually
        reach the physical LEDs (see module docstring).
      - max(exposure, 1/fps) * num_cameras: the frame we capture needs a
        full exposure window entirely *after* the change, or it
        partially blends the old and new state - but a UVC camera can
        never deliver a frame faster than its own negotiated frame
        period regardless of exposure (confirmed by testing: it
        silently clamps exposure down to fit 1/fps if you request more,
        so the frame *period* is the real floor, not the exposure value
        alone). neocam.drain_for round-robins ALL active cameras from a
        single thread, so the dwell has to cover every camera getting
        at least one live frame, not just one - confirmed by testing
        that using a single camera's frame period as the dwell with 4
        cameras round-robining at fps=10 (100ms/frame) meant most
        cameras never reached a live frame within the budget at all
        (catastrophic near-zero detection). At fps=30 this was masked
        because 4x a ~31ms live-read cost still comfortably fit, but the
        formula was still wrong in principle.
      - frame_margin_s: safety margin for USB/driver frame delivery
        latency and buffer-drain uncertainty beyond that.
    Paired with neocam.drain_for (continuously drains the buffer for the
    whole dwell, not a single flush read after a blind sleep) - see its
    docstring for why a single flush wasn't reliably enough.
    """
    exposure_s = exposure_v4l2_units * 100e-6
    frame_period_s = num_cameras * (1.0 / fps)
    return led_refresh_margin_s + max(exposure_s, frame_period_s) + frame_margin_s


def build_pylon(pylon_id, top_id, bottom_id, width, height, spacing_mm, exposure, gain, fps,
                focus=30, setup=None, calib_dir=geom.DEFAULT_CALIBRATION_DIR, station=None):
    top_serial = neocam.camera_identity(top_id)["serial"]
    bottom_serial = neocam.camera_identity(bottom_id)["serial"]
    captures = neocam.initialize_video_capture([top_id, bottom_id])
    if captures is None:
        raise RuntimeError(f"pylon {pylon_id}: could not open camera ids {top_id}/{bottom_id}")
    neocam.set_camera_settings(captures, width=width, height=height, exposure=exposure, gain=gain, fps=fps,
                               focus=focus)
    top_cap, bottom_cap = captures
    # The driver doesn't always honor the requested resolution (seen in
    # practice: 1208x680 requested, 1280x720 negotiated) - the geometry
    # model's focal length must match what's actually coming back, or
    # every triangulation is silently off.
    actual_width = int(top_cap.get(cv2.CAP_PROP_FRAME_WIDTH))
    actual_height = int(top_cap.get(cv2.CAP_PROP_FRAME_HEIGHT))
    if actual_width != width or actual_height != height:
        print(f"pylon {pylon_id}: requested {width}x{height}, driver negotiated "
              f"{actual_width}x{actual_height} - using the actual size for triangulation")
    # Settle before trusting the exposure readback: confirmed by testing
    # that get(CAP_PROP_EXPOSURE) immediately after set() can echo back
    # the requested value even though the camera silently drifts it down
    # over the first few real frames to whatever 1/fps actually allows.
    neocam.drain_for([top_cap, bottom_cap], 0.3)
    actual_exposure = top_cap.get(cv2.CAP_PROP_EXPOSURE)
    actual_fps = top_cap.get(cv2.CAP_PROP_FPS)
    # The ChArUco calibration for these cameras, focus and setup, if there is one.
    if geom.has_calibration(bottom_serial, top_serial, calib_dir, focus, setup):
        bottom_model, top_model = geom.make_calibrated_pylon_cameras(
            bottom_serial, top_serial, actual_width, actual_height, calib_dir, focus, setup)
        source = f"charuco:{setup}" if setup else "charuco"
        print(f"pylon {pylon_id}: calibrated cameras (focus {focus}, setup {setup})")
    else:
        bottom_model, top_model = geom.make_pylon_cameras(actual_width, actual_height, spacing_mm=spacing_mm)
        source = "nominal"
        print(f"pylon {pylon_id}: WARNING no calibration for cameras {bottom_serial}/{top_serial} at focus "
              f"{focus}, setup {setup} - using the nominal model")
    return {
        "pylon_id": pylon_id,
        "top_serial": top_serial, "bottom_serial": bottom_serial,
        "focus": focus, "setup": setup, "station": station, "calibration_source": source,
        "top_id": top_id, "bottom_id": bottom_id,
        "top_cap": top_cap, "bottom_cap": bottom_cap,
        "top_model": top_model, "bottom_model": bottom_model,
        "width": actual_width, "height": actual_height,
        "exposure": actual_exposure, "fps": actual_fps,
    }


def capture_background_frames(pylon):
    """
    One all-LEDs-off frame per camera, captured fresh for THIS LED
    position (not once for the whole sweep) - ambient light (daylight
    through windows, in particular) can change meaningfully over a
    multi-minute sweep, and a stale background frame was confirmed by
    testing to cause near-total detection failure under daylight: a
    static glare/reflection spot won the single-blob detection every
    time regardless of which LED was actually lit, and broad daylight
    brightening tripped the multi-blob rejection almost everywhere.

    No flush read here - the caller drains every active camera's buffer
    for the full dwell period (see neocam.drain_for), which both
    satisfies the settling time and guarantees the buffer is empty, so
    this first real read is already fresh. A single flush read after a
    blind time.sleep() (the old approach) was confirmed via
    investigate_frame_timing.py to still often land on a stale,
    pre-transition frame - the camera's buffer can run several frames
    deep, and one flush doesn't reliably clear it.
    """
    return neocam.capture_frame(pylon["top_cap"]), neocam.capture_frame(pylon["bottom_cap"])


def capture_centroid_with_retry(cap, background, retries, threshold_value, retry_delay_s,
                                 retry_on_zero_blobs, retry_on_ambiguous, average_samples=1,
                                 on_frame=None):
    """
    Retries only when it's plausibly worth it, instead of always burning
    the full retry budget:
      - blob_count == 0 (nothing found): retried only if
        retry_on_zero_blobs is set. Nothing changes between attempts
        (exposure/gain/focus are all fixed - no settling to wait out),
        and 0 blobs almost always means real occlusion, a static
        geometric fact retrying won't fix. Off by default.
      - blob_count > 1 (ambiguous/multi-blob): retried if
        retry_on_ambiguous is set (default on) - more plausibly transient
        noise (a reflection, a compression artifact) worth re-sampling.
    Stops as soon as retrying stops being worth it, rather than sleeping
    out the rest of the budget regardless.

    The first attempt takes a single read with no flush (the caller
    already drained the buffer for the shared dwell period - see
    capture_background_frames). A retry drains for retry_delay_s instead
    of sleeping, for the same reason: guarantees the next attempt's read
    is fresh rather than landing back on stale backlog.

    average_samples > 1: once a clean single-blob detection is found,
    takes that many additional consecutive reads (the camera is already
    confirmed live at this point, so no further draining is needed
    between them - each is a genuinely fresh frame roughly one frame
    period apart) and averages every clean detection among them. This
    targets a DIFFERENT problem than the retry logic above: even a
    reliably-detected LED's single-frame centroid carries real per-frame
    noise (confirmed by testing - tilt-fit residuals stayed elevated
    even after fixing a separate reliability bug that was causing missed
    detections entirely), and averaging several genuinely-fresh
    independent samples directly reduces that, regardless of its root
    cause (compression noise, residual exposure jitter, etc.).

    on_frame(frame, tag): called with every frame read (tag 'a<attempt>s<sample>'),
    so the sweep can keep them all for re-processing later.
    """
    blob_count, blob_area = 0, 0.0
    attempt = 0
    for attempt in range(1, retries + 1):
        frame = neocam.capture_frame(cap)
        if on_frame:
            on_frame(frame, f"a{attempt}s0")
        if frame is not None:
            cx, cy, blob_count, blob_area = neocam.find_single_blob_centroid(
                frame, background=background, threshold_value=threshold_value)
            if cx is not None:
                cxs, cys, areas = [cx], [cy], [blob_area]
                for k in range(1, average_samples):
                    extra_frame = neocam.capture_frame(cap)
                    if on_frame:
                        on_frame(extra_frame, f"a{attempt}s{k}")
                    if extra_frame is None:
                        continue
                    ecx, ecy, ecount, earea = neocam.find_single_blob_centroid(
                        extra_frame, background=background, threshold_value=threshold_value)
                    if ecx is not None:
                        cxs.append(ecx)
                        cys.append(ecy)
                        areas.append(earea)
                n = len(cxs)
                return sum(cxs) / n, sum(cys) / n, blob_count, sum(areas) / n, attempt
        worth_retrying = (blob_count == 0 and retry_on_zero_blobs) or (blob_count > 1 and retry_on_ambiguous)
        if attempt >= retries or not worth_retrying:
            break
        neocam.drain_for([cap], retry_delay_s)
    return None, None, blob_count, blob_area, attempt


def capture_pylon_lit(pylon, top_bg, bottom_bg, retries, threshold_value, retry_delay_s,
                       retry_on_zero_blobs, retry_on_ambiguous, average_samples=1,
                       saver=None, led=0, level=255):
    """Runs in a worker thread - one pylon's top+bottom capture+retry for the currently-lit LED."""
    results = {}
    for pos, cap, bg in (("top", pylon["top_cap"], top_bg), ("bottom", pylon["bottom_cap"], bottom_bg)):
        on_frame = None
        if saver is not None:
            camera = f"{pylon['pylon_id']}_{pos}"
            on_frame = lambda frame, tag, camera=camera: saver.save(camera, f"led{led:04d}_L{level:03d}_{tag}", frame)
        results[pos] = capture_centroid_with_retry(
            cap, bg, retries, threshold_value, retry_delay_s, retry_on_zero_blobs, retry_on_ambiguous,
            average_samples, on_frame=on_frame)
    return results


def peak_near(frame, background, cx, cy, half=20):
    """Brightest pixel (grey, background subtracted) within +-half px of
    (cx, cy) - how bright an LED found at full level looks at another level."""
    if frame is None or background is None:
        return None
    h, w = frame.shape[:2]
    x0, x1 = max(0, int(cx) - half), min(w, int(cx) + half + 1)
    y0, y1 = max(0, int(cy) - half), min(h, int(cy) + half + 1)
    g = cv2.cvtColor(frame[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
    b = cv2.cvtColor(background[y0:y1, x0:x1], cv2.COLOR_BGR2GRAY)
    return int(cv2.subtract(g, b).max())


def capture_extra_levels(pylons, all_caps, i, levels, samples, backgrounds, found, saver,
                         max_dwell_s, level_peaks):
    """Re-lights LED i at each extra (dimmer) level and saves `samples`
    frames per camera. A full-white LED saturates into a big blob (median
    ~140 px, 90th percentile ~960 px in sweep 18), and its centroid is
    pulled by glow and reflections off the branches; a dim frame of the same
    LED gives a tight, unsaturated spot to centroid later. Records the peak
    brightness near each full-level detection, to show whether a level is
    still saturating or too faint."""
    for level in levels:
        t_cmd = neocam.now_ms()
        neoser.write_tree_single_led(neoser.ser, 1, i, level, level, level)
        settle(all_caps, t_cmd, max_dwell_s)
        for pylon in pylons:
            top_bg, bottom_bg = backgrounds[pylon["pylon_id"]]
            for pos, cap, bg in (("top", pylon["top_cap"], top_bg), ("bottom", pylon["bottom_cap"], bottom_bg)):
                camera = f"{pylon['pylon_id']}_{pos}"
                for k in range(samples):
                    frame = neocam.capture_frame(cap)
                    saver.save(camera, f"led{i:04d}_L{level:03d}_s{k}", frame)
                    if k == 0 and (camera in found):
                        peak = peak_near(frame, bg, *found[camera])
                        if peak is not None:
                            level_peaks.setdefault(level, []).append(peak)


def level_report(level_peaks):
    parts = []
    for level in sorted(level_peaks):
        peaks = level_peaks[level]
        if peaks:
            sat = sum(1 for p in peaks if p >= 250) / len(peaks)
            faint = sum(1 for p in peaks if p < 40) / len(peaks)
            parts.append(f"L{level}: median peak {statistics.median(peaks):.0f}, "
                         f"saturated {sat:.0%}, faint(<40) {faint:.0%} (n={len(peaks)})")
    return "; ".join(parts)


def compute_led_positions(conn, start_led, count, gap_fill, max_cov_trace, leds_file=None):
    if leds_file:
        return read_leds_file(leds_file)
    candidates = list(range(start_led, start_led + count))
    if not gap_fill:
        return candidates
    well_covered = set(r[0] for r in conn.execute(
        "SELECT led_position FROM global_estimates WHERE cov_xx + cov_yy + cov_zz <= ?", (max_cov_trace,)))
    remaining = [led for led in candidates if led not in well_covered]
    print(f"Gap-fill: {len(candidates) - len(remaining)}/{len(candidates)} LEDs already well-covered "
          f"(cov_trace <= {max_cov_trace}) - skipping them, walking the remaining {len(remaining)}")
    return remaining


def read_leds_file(path):
    """The LEDs to walk from a file: targets.py's JSON (its sweep_leds) or
    plain numbers separated by spaces, commas or newlines."""
    import json
    import re
    text = open(path).read()
    try:
        leds = json.loads(text)
        if isinstance(leds, dict):
            leds = leds["sweep_leds"]
    except ValueError:
        leds = [int(v) for v in re.split(r"[\s,]+", text) if v.strip()]
    leds = sorted({int(v) for v in leds})
    if not leds or leds[0] < 0 or leds[-1] > 999:
        raise SystemExit(f"{path}: no LEDs, or some outside 0-999")
    print(f"Walking {len(leds)} LEDs from {path}")
    return leds


def record_pylon_observations(conn, sweep_id, pylon, i, obs_raw, pixel_sigma_px):
    obs = {}
    for pos, (cx, cy, blob_count, blob_area, attempts) in obs_raw.items():
        found = cx is not None
        sweep_db.record_raw_observation(
            conn, sweep_id, pylon["pylon_id"], pos, i, found,
            pixel_x=cx, pixel_y=cy, blob_count=blob_count,
            blob_area=blob_area, attempts=attempts)
        if found:
            obs[pos] = (cx, cy)

    if "top" in obs and "bottom" in obs:
        result = geom.triangulate_pylon_observation(
            pylon["bottom_model"], pylon["top_model"],
            obs["bottom"], obs["top"], pixel_sigma_px=pixel_sigma_px)
        sweep_db.record_session_solve(conn, sweep_id, pylon["pylon_id"], i, result)


def run_sweep(conn, sweep_id, pylons, led_positions, max_dwell_s, max_background_dwell_s,
              retries, pixel_sigma_px, threshold_value, retry_delay_s,
              retry_on_zero_blobs, retry_on_ambiguous, threaded=False, average_samples=1,
              saver=None, levels=(255,), level_samples=2):
    # threaded=True parallelizes the per-pylon background/lit captures
    # (one worker per pylon) across the shared serial commands (all-off,
    # single-LED-on), which stay strictly sequential since there's only
    # one physical tree/LED state both pylons observe at once. A prior
    # threaded attempt destabilized pylon A's USB hub chain badly enough
    # to need a physical port/cable swap to fully recover - root-caused
    # afterward (see 2025-09-22 session notes / git log) to that specific
    # hub chain being marginal hardware at the time, not concurrent V4L2
    # access being inherently unsafe: pylon A and B sit behind genuinely
    # separate xHCI host controllers (confirmed via lsusb -t), and
    # OpenCV's native V4L2 backend doesn't share state across
    # VideoCapture objects on different devices. Re-verify with dmesg
    # during/after a run before trusting this on hardware that's had
    # connection trouble.
    #
    # Freshness is now measured, not predicted: a fixed precomputed
    # dwell time (drain_for) was confirmed by testing to be fragile in
    # confusing, not-fully-understood ways - e.g. scaling dwell up for a
    # 4-camera round-robin was logically justified but tanked solve
    # rates from ~100/1000 to ~1-10/1000. drain_until_live watches each
    # camera's own read latency and stops draining it once it directly
    # observes the live-frame signature, instead of trusting a formula.
    # max_dwell_s/max_background_dwell_s are now safety caps (give up
    # and move on if a camera never goes live), not target times - the
    # common case exits well before the cap.
    total = len(led_positions)
    all_caps = [cap for p in pylons for cap in (p["top_cap"], p["bottom_cap"])]
    executor = ThreadPoolExecutor(max_workers=len(pylons)) if threaded else None
    saver = saver or sweep_images.NullSaver()
    level = levels[0]
    extra_levels = list(levels[1:])
    level_peaks = {}
    try:
        for walked, i in enumerate(led_positions, start=1):
            t_cmd = neocam.now_ms()
            neoser.write_tree_all_led(neoser.ser, 3, 0, 0, 0)
            settle(all_caps, t_cmd, max_background_dwell_s)
            if threaded:
                bg_futures = {p["pylon_id"]: executor.submit(capture_background_frames, p) for p in pylons}
                backgrounds = {pid: f.result() for pid, f in bg_futures.items()}
            else:
                backgrounds = {p["pylon_id"]: capture_background_frames(p) for p in pylons}
            for pid, (top_bg, bottom_bg) in backgrounds.items():
                saver.save(f"{pid}_top", f"led{i:04d}_bg", top_bg)
                saver.save(f"{pid}_bottom", f"led{i:04d}_bg", bottom_bg)

            t_cmd = neocam.now_ms()
            neoser.write_tree_single_led(neoser.ser, 1, i, level, level, level)
            settle(all_caps, t_cmd, max_dwell_s)

            if threaded:
                lit_futures = {}
                for pylon in pylons:
                    top_bg, bottom_bg = backgrounds[pylon["pylon_id"]]
                    lit_futures[pylon["pylon_id"]] = executor.submit(
                        capture_pylon_lit, pylon, top_bg, bottom_bg, retries, threshold_value,
                        retry_delay_s, retry_on_zero_blobs, retry_on_ambiguous, average_samples,
                        saver, i, level)
                obs_by_pylon = {}
                for pylon in pylons:
                    obs_raw = lit_futures[pylon["pylon_id"]].result()
                    obs_by_pylon[pylon["pylon_id"]] = obs_raw
                    record_pylon_observations(conn, sweep_id, pylon, i, obs_raw, pixel_sigma_px)
            else:
                obs_by_pylon = {}
                for pylon in pylons:
                    top_bg, bottom_bg = backgrounds[pylon["pylon_id"]]
                    obs_raw = capture_pylon_lit(pylon, top_bg, bottom_bg, retries, threshold_value,
                                                 retry_delay_s, retry_on_zero_blobs, retry_on_ambiguous,
                                                 average_samples, saver, i, level)
                    obs_by_pylon[pylon["pylon_id"]] = obs_raw
                    record_pylon_observations(conn, sweep_id, pylon, i, obs_raw, pixel_sigma_px)

            # The dim pass only where some camera saw something at full level:
            # an LED hidden from this station gains nothing from a dim frame.
            seen_any = any(o[2] > 0 for obs_raw in obs_by_pylon.values() for o in obs_raw.values())
            if extra_levels and seen_any:
                found = {f"{pid}_{pos}": (o[0], o[1]) for pid, obs_raw in obs_by_pylon.items()
                         for pos, o in obs_raw.items() if o[0] is not None}
                capture_extra_levels(pylons, all_caps, i, extra_levels, level_samples, backgrounds,
                                     found, saver, max_dwell_s, level_peaks)

            if walked % 100 == 0 or walked == total or walked == 20:
                saved_gb = getattr(saver, "bytes", 0) / 1e9
                print(f"  {walked}/{total} LEDs walked (position {i})"
                      + (f", images {saved_gb:.1f} GB (~{saved_gb / walked * total:.0f} GB for the sweep)"
                         if saved_gb else "")
                      + (f"  [{level_report(level_peaks)}]" if level_peaks else ""))
    finally:
        if executor:
            executor.shutdown(wait=True)


def print_summary(conn, sweep_id, led_count):
    summary = sweep_db.sweep_summary(conn, sweep_id)
    print(f"\n--- sweep {sweep_id} summary ({led_count} LEDs walked) ---")
    for pylon_id, counts in summary.items():
        print(f"  pylon {pylon_id}: solved={counts['solved']} "
              f"partial(1 camera only)={counts['partial_one_camera']} "
              f"no_centroid={counts['no_centroid']}")


def preflight_tree(host):
    """Sweep writes go to the Canvas, so the tree must be showing just the
    Canvas with the lights on - otherwise a running scene or an off timer
    silently ruins the sweep. Best-effort: warns if the tree can't be reached."""
    try:
        tree = neotree_net.connect(host, timeout=3.0)
        status = tree.get_status()
    except Exception as e:
        print(f"WARNING: couldn't check the tree over WiFi at {host} ({e}) - make sure the lights are "
              f"on and the scene is just Colors")
        return
    scene = status.get("scene", {})
    modes = [slot.get("mode") for slot in scene.get("slots", []) if slot.get("mode")]
    problems = []
    if not status.get("lights_on", True):
        problems.append("the lights are OFF")
    if modes != ["canvas"]:
        problems.append(f"the scene is {modes}, not just the Canvas (Colors)")
    if scene.get("show"):
        problems.append(f"a show is playing ({scene['show']})")
    schedule = tree.schedule()
    if any(t.get("on") for t in schedule.get("timers", [])):
        problems.append("an on/off timer is enabled - it could switch the lights off mid-sweep")
    if any(e.get("on") for e in schedule.get("events", [])):
        problems.append("a scheduled event is enabled - it could start a scene mid-sweep")
    if problems:
        print("\n*** TREE NOT READY: " + "; ".join(problems) + " ***")
        try:
            answer = input("Continue anyway? [y/N]: ").strip().lower()
        except EOFError:   # no keyboard (mapping_session --control): don't sweep a tree that isn't ready
            answer = ""
        if answer != "y":
            raise SystemExit(1)
    else:
        print(f"Tree ready: lights on, scene = Colors only, no timers ({status['fw']['build']})")


def capture_tree_frames(pylons, saver, max_dwell_s, dim_level=16):
    """One frame per camera of the tree with all LEDs off, and one with every
    LED on dim - a cheap record of the whole (undecorated) tree from each
    station, for finding the trunk/silhouette later."""
    all_caps = [cap for p in pylons for cap in (p["top_cap"], p["bottom_cap"])]
    for name, value in (("tree_off", 0), ("tree_dim", dim_level)):
        t_cmd = neocam.now_ms()
        neoser.write_tree_all_led(neoser.ser, 3, value, value, value)
        settle(all_caps, t_cmd, max_dwell_s)
        for pylon in pylons:
            for pos in ("top", "bottom"):
                saver.save(f"{pylon['pylon_id']}_{pos}", name, neocam.capture_frame(pylon[f"{pos}_cap"]))
    neoser.write_tree_all_led(neoser.ser, 3, 0, 0, 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                      formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--pylon-a-top', type=int)
    parser.add_argument('--pylon-a-bottom', type=int)
    parser.add_argument('--pylon-b-top', type=int)
    parser.add_argument('--pylon-b-bottom', type=int)
    parser.add_argument('--db', default=sweep_db.DEFAULT_DB_PATH)
    parser.add_argument('--width', type=int, default=1208)
    parser.add_argument('--height', type=int, default=680)
    parser.add_argument('--spacing-mm', type=float, default=geom.PYLON_CAMERA_SPACING_MM,
                         help="vertical distance between each pylon's top/bottom camera")
    parser.add_argument('--fps', type=int, default=10,
                         help="camera frame rate - directly caps the max real exposure (a UVC "
                              "camera silently clamps exposure down to fit 1/fps regardless of "
                              "what's requested, confirmed by testing at the driver's ~30fps "
                              "default: a requested 666 was actually being delivered as ~312). "
                              "Lower fps unlocks a longer real exposure at the cost of a longer "
                              "minimum frame period (see compute_min_dwell_s).")
    parser.add_argument('--exposure', type=int, default=666, help="manual exposure, V4L2 100us units")
    parser.add_argument('--gain', type=int, default=255, help="manual gain, 0-255")
    parser.add_argument('--start-led', type=int, default=0, help="first LED position to walk")
    parser.add_argument('--count', type=int, default=1000, help="how many LEDs to walk, starting at --start-led")
    parser.add_argument('--leds-file', default=None,
                        help="walk only these LEDs (targets.py's JSON, or a list of numbers) instead of "
                             "--start-led/--count")
    parser.add_argument('--gap-fill', action='store_true',
                         help="skip LEDs already well-covered in global_estimates instead of "
                              "walking the full --start-led/--count range - see --max-cov-trace")
    parser.add_argument('--max-cov-trace', type=float, default=1000.0,
                         help="(--gap-fill only) a global_estimates LED with cov_xx+cov_yy+cov_zz "
                              "at or below this counts as already well-covered")
    parser.add_argument('--max-dwell', type=float, default=1.0,
                         help="safety cap (seconds) for drain_until_live - NOT a target wait time, "
                              "it exits as soon as each camera's reads directly show the live-frame "
                              "latency signature (see neocam.drain_until_live); this only bounds the "
                              "worst case if a camera never goes live at all")
    parser.add_argument('--dwell', type=float, default=None,
                         help="override --max-dwell for the post-LED-on capture specifically")
    parser.add_argument('--background-dwell', type=float, default=None,
                         help="override --max-dwell for the all-off background capture specifically")
    parser.add_argument('--retries', type=int, default=3, help="max capture attempts per camera per LED")
    parser.add_argument('--retry-delay', type=float, default=0.03,
                         help="seconds between retry attempts - short, since nothing changes "
                              "between attempts (exposure/gain/focus are fixed) beyond re-sampling "
                              "frame-to-frame noise")
    parser.add_argument('--retry-on-zero-blobs', action=argparse.BooleanOptionalAction, default=False,
                         help="retry when a camera finds nothing at all - off by default, since 0 "
                              "blobs almost always means real occlusion, not something a retry fixes")
    parser.add_argument('--retry-on-ambiguous', action=argparse.BooleanOptionalAction, default=True,
                         help="retry when a camera finds more than one blob (ambiguous) - on by "
                              "default, since this more plausibly indicates transient noise")
    parser.add_argument('--average-samples', type=int, default=3,
                         help="once a clean single-blob detection is found, average this many "
                              "consecutive live frames' centroids together instead of trusting one "
                              "frame - targets per-frame centroid noise directly (tilt-fit residuals "
                              "stayed elevated even after fixing a separate reliability bug), at the "
                              "cost of (average_samples-1) extra live-frame periods per detection")
    parser.add_argument('--threshold', type=int, default=250)
    parser.add_argument('--pixel-sigma', type=float, default=1.0,
                         help="assumed 1-sigma centroid pixel noise, for the covariance estimate")
    parser.add_argument('--threaded', action='store_true',
                         help="capture both pylons' background/lit frames concurrently (one worker "
                              "per pylon) instead of sequentially - meaningfully faster with 2 "
                              "pylons, but a prior attempt destabilized a USB hub chain on hardware "
                              "that had a marginal cable/port at the time (see run_sweep's "
                              "docstring). Watch dmesg on the Pi during the first run on any "
                              "hardware that's had connection trouble before trusting this.")
    parser.add_argument('--notes', default=None)
    parser.add_argument('--focus', type=int, default=30,
                        help="manual focus for every camera - must match their calibration (board_check.py focus)")
    parser.add_argument('--setup', default=None,
                        help="the calibrated rig setup (e.g. phase1): which stereo calibration applies")
    parser.add_argument('--station-a', default=None, help="where pylon A stands, e.g. S1 (for the record)")
    parser.add_argument('--station-b', default=None, help="where pylon B stands, e.g. S4")
    parser.add_argument('--calib-dir', default=geom.DEFAULT_CALIBRATION_DIR)
    parser.add_argument('--levels', default="255,6,1",
                        help="LED brightness levels (white, 0-255), comma separated. The FIRST is the "
                             "detection level whose centroids go to the DB, as before; each extra level "
                             "re-lights the same LED and only saves frames (a dim, unsaturated spot to "
                             "centroid later). e.g. 255 (no dim pass), 255,32, 255,64,16")
    parser.add_argument('--level-samples', type=int, default=1,
                        help="frames saved per camera at each extra level")
    parser.add_argument('--image-root', default=sweep_images.DEFAULT_IMAGE_ROOT,
                        help="where sweep_<id>/ image folders go")
    parser.add_argument('--no-save-images', action='store_true',
                        help="don't keep the camera frames (centroids only, as before)")
    parser.add_argument('--wait', choices=["timestamp", "latency"], default="timestamp",
                        help="how to know a camera frame shows the new LED state: 'timestamp' (default) - the "
                             "first frame stamped --fresh-age-ms after the command; 'latency' - the older "
                             "read-latency drain")
    parser.add_argument('--fresh-age-ms', type=float, default=130.0,
                        help="frames stamped at least this long after an LED command count as fresh "
                             "(measured boundary ~98 ms on the C920e, ~55 ms on the C920s)")
    parser.add_argument('--parallel-drain', action=argparse.BooleanOptionalAction, default=True,
                        help="wait for each camera's fresh frame on its own thread (default) instead of "
                             "round-robin - ~3x faster per LED state change with 4 cameras")
    parser.add_argument('--no-repeat', action='store_true',
                        help="one sweep, no 'relocate and run another?' prompt (mapping_session.py)")
    parser.add_argument('--tree-host', default="192.168.0.213",
                        help="the tree's address, for the pre-flight check over WiFi")
    args = parser.parse_args()
    global DRAIN, WAIT_MODE, FRESH_AGE_MS
    DRAIN = neocam.drain_until_live_parallel if args.parallel_drain else neocam.drain_until_live
    WAIT_MODE, FRESH_AGE_MS = args.wait, args.fresh_age_ms
    levels = [int(v) for v in args.levels.split(",") if v.strip()]
    if not levels or any(not 1 <= v <= 255 for v in levels):
        parser.error("--levels must be 1-255")

    pylon_args = {
        "A": (args.pylon_a_top, args.pylon_a_bottom),
        "B": (args.pylon_b_top, args.pylon_b_bottom),
    }
    requested = {pid: ids for pid, ids in pylon_args.items() if ids[0] is not None or ids[1] is not None}
    for pid, (top_id, bottom_id) in requested.items():
        if top_id is None or bottom_id is None:
            parser.error(f"pylon {pid}: both --pylon-{pid.lower()}-top and "
                         f"--pylon-{pid.lower()}-bottom are required if either is given")
    if not requested:
        parser.error("at least one pylon (--pylon-a-top/--pylon-a-bottom) is required")

    preflight_tree(args.tree_host)
    error = neoser.open_neotree_serial('/dev/ttyACM0', baudrate=115200)
    if error:
        print(error)
        return
    neoser.write_tree_all_led(neoser.ser, 3, 0, 0, 0)
    time.sleep(0.25)

    pylons = []
    try:
        for pid, (top_id, bottom_id) in requested.items():
            print(f"Opening pylon {pid}: top={top_id} bottom={bottom_id}")
            pylons.append(build_pylon(pid, top_id, bottom_id, args.width, args.height, args.spacing_mm,
                                       args.exposure, args.gain, args.fps, focus=args.focus, setup=args.setup,
                                       calib_dir=args.calib_dir,
                                       station=args.station_a if pid == "A" else args.station_b))

        # Safety caps for drain_until_live, not target dwell times - it
        # exits as soon as it directly observes each camera's live-frame
        # read-latency signature (see neocam.drain_until_live), so these
        # only bound the worst case (a camera that never goes live at
        # all) rather than setting how long a normal LED actually waits.
        # A precomputed formula-based dwell (even one that looked
        # logically sound) was confirmed by testing to sometimes make
        # results dramatically worse in confusing ways - measuring
        # freshness directly sidesteps needing that formula to be right.
        dwell_s = args.dwell if args.dwell is not None else args.max_dwell
        background_dwell_s = args.background_dwell if args.background_dwell is not None else args.max_dwell
        print(f"Using drain_until_live with a {dwell_s:.2f}s safety cap "
              f"(exits early once each camera's reads show the live-frame signature)")

        conn = sweep_db.connect(args.db)
        try:
            while True:
                sweep_id = sweep_db.start_sweep(conn, notes=args.notes)
                for pylon in pylons:
                    sweep_db.record_pylon_placement(
                        conn, sweep_id, pylon["pylon_id"], pylon["top_id"], pylon["bottom_id"],
                        pylon["width"], pylon["height"], args.spacing_mm,
                        calibration_source=pylon["calibration_source"])
                    sweep_db.record_sweep_cameras(
                        conn, sweep_id, pylon["pylon_id"], pylon["top_serial"], pylon["bottom_serial"],
                        pylon["focus"], pylon["setup"], pylon["station"])

                led_positions = compute_led_positions(
                    conn, args.start_led, args.count, args.gap_fill, args.max_cov_trace, args.leds_file)

                saver = (sweep_images.NullSaver() if args.no_save_images
                         else sweep_images.FrameSaver(args.image_root, sweep_id))
                manifest = {
                    "sweep_id": sweep_id, "started_at": datetime.datetime.now().isoformat(),
                    "notes": args.notes, "setup": args.setup,
                    "levels": levels, "detection_level": levels[0], "level_samples": args.level_samples,
                    "average_samples": args.average_samples, "retries": args.retries,
                    "wait": args.wait, "fresh_age_ms": args.fresh_age_ms,
                    "dim_pass": "only for LEDs some camera saw a blob of at the detection level",
                    "threshold": args.threshold, "leds": [led_positions[0], led_positions[-1], len(led_positions)]
                    if led_positions else [],
                    "led_list": led_positions if args.leds_file else None, "leds_file": args.leds_file,
                    "file_names": "led<NNNN>_bg = all off; led<NNNN>_L<level>_a<attempt>s<sample> = detection "
                                  "level; led<NNNN>_L<level>_s<sample> = extra level; tree_off/tree_dim = "
                                  "whole tree at the start",
                    "cameras": {
                        f"{p['pylon_id']}_{pos}": {
                            "video_id": p[f"{pos}_id"], "serial": p[f"{pos}_serial"], "station": p["station"],
                            "width": p["width"], "height": p["height"], "fps": p["fps"],
                            "exposure": p["exposure"], "gain": args.gain, "focus": p["focus"],
                            "calibration_source": p["calibration_source"],
                        } for p in pylons for pos in ("top", "bottom")
                    },
                }
                saver.write_manifest(manifest)
                if saver.dir:
                    print(f"Saving every frame to {saver.dir}/")
                    capture_tree_frames(pylons, saver, dwell_s)

                print(f"\nStarting sweep {sweep_id} ({len(led_positions)} LEDs, dwell={dwell_s:.3f}s, "
                      f"retries={args.retries} [zero_blobs={args.retry_on_zero_blobs} "
                      f"ambiguous={args.retry_on_ambiguous}])...")
                t0 = time.time()
                run_sweep(conn, sweep_id, pylons, led_positions, dwell_s, background_dwell_s,
                          args.retries, args.pixel_sigma, args.threshold, args.retry_delay,
                          args.retry_on_zero_blobs, args.retry_on_ambiguous, threaded=args.threaded,
                          average_samples=args.average_samples, saver=saver, levels=levels,
                          level_samples=args.level_samples)
                elapsed = time.time() - t0
                neoser.write_tree_all_led(neoser.ser, 3, 0, 0, 0)
                saver.close()
                manifest["elapsed_s"] = round(elapsed, 1)
                saver.write_manifest(manifest)
                per_led = elapsed / len(led_positions) if led_positions else 0.0
                print(f"Sweep {sweep_id} done in {elapsed:.1f}s ({per_led:.3f}s/LED)")
                print_summary(conn, sweep_id, len(led_positions))

                if args.no_repeat:
                    break
                answer = input("\nRelocate pylon(s) and run another sweep? [y/N]: ").strip().lower()
                if answer != 'y':
                    break
                input("Reposition camera(s) now, then press Enter to start the next sweep...")
        finally:
            conn.close()
    finally:
        neoser.write_tree_all_led(neoser.ser, 3, 0, 0, 0)
        for pylon in pylons:
            pylon["top_cap"].release()
            pylon["bottom_cap"].release()
        neoser.cleanup_serial()


if __name__ == "__main__":
    main()
