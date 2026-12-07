"""
Re-detects LEDs in a sweep's saved frames (sweep_images/, kept by
capture_sweep.py) with a more forgiving detector than the live one.

The live detector (neotree_camera.find_single_blob_centroid) keeps only
pixels >= 250 after background subtraction and wants exactly one such
blob of 20+ px: only LEDs that saturate the camera pass. In sweep 21, the
cameras' "0 blobs" misses mostly still show the LED: a blurred peak of
~40-100 above the background, glowing through the branches.

This detector, on the background-subtracted grey frame:
  - blurs lightly (MJPEG noise), takes the brightest point, and needs it
    at least --min-peak above the background, and well above its own
    surroundings 12-20 px out (light spread over a surface is rejected);
  - takes the region above --rel (85%) of that peak; a second region more than
    --near-px away makes it ambiguous (a reflection, or two glows);
  - returns the brightness-weighted centroid of the region,
    in raw image pixels like the live detector.

  validate - runs it on frames the live detector accepted and compares
             centroids (they must agree for the new ones to be trusted)
  samples  - writes crops of new detections at several peak levels, to look at
  run      - re-detects every camera/LED the live detector missed and stores
             them in the redetections table (raw_observations is untouched)

Usage (on the Pi, venv active, from mapping/):
    python3 redetect.py validate --sweeps 21 22 23
    python3 redetect.py run --sweeps 21 22 23
"""
import argparse
import math
import os
from multiprocessing import Pool

import cv2
import numpy as np

import sweep_db

HERE = os.path.dirname(os.path.abspath(__file__))
IMAGES = os.path.join(HERE, "sweep_images")

SCHEMA = """
CREATE TABLE IF NOT EXISTS redetections (
    sweep_id INTEGER, pylon_id TEXT, camera_position TEXT, led_position INTEGER,
    found INTEGER, pixel_x REAL, pixel_y REAL, peak REAL, area REAL, reason TEXT, method TEXT,
    PRIMARY KEY (sweep_id, pylon_id, camera_position, led_position, method))
"""


def detect(lit, bg, min_peak=20.0, blur_sigma=1.5, rel=0.85, near_px=30.0, min_area=3, max_ring=0.4,
           diffuse_below=150.0):
    """(cx, cy, peak, area, reason) - cx is None when rejected (reason says why)."""
    g = cv2.cvtColor(lit, cv2.COLOR_BGR2GRAY)
    gb = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY)
    d = cv2.subtract(g, gb)
    b = cv2.GaussianBlur(d, (0, 0), blur_sigma)
    _mn, peak, _l, loc = cv2.minMaxLoc(b)
    if peak < min_peak:
        return None, None, float(peak), 0.0, "faint"
    # A faint point source stands out from its surroundings; light spread
    # over a surface (a wall, haze) is nearly as bright 12-20 px away. (A
    # bright LED's own halo can be that bright too, so only below diffuse_below.)
    if peak < diffuse_below:
        x0, y0 = loc
        ya, yb = max(0, y0 - 20), min(b.shape[0], y0 + 21)
        xa, xb = max(0, x0 - 20), min(b.shape[1], x0 + 21)
        yy, xx = np.ogrid[ya:yb, xa:xb]
        r2 = (xx - x0) ** 2 + (yy - y0) ** 2
        ring = b[ya:yb, xa:xb][(r2 >= 144) & (r2 <= 400)]
        if len(ring) and float(ring.mean()) > max_ring * peak:
            return None, None, float(peak), 0.0, "diffuse"
    level = rel * peak
    mask = (b >= level).astype(np.uint8)
    n, lab, st, cen = cv2.connectedComponentsWithStats(mask, connectivity=8)
    k = lab[loc[1], loc[0]]
    keep = [k]
    for i in range(1, n):
        if i == k or st[i, cv2.CC_STAT_AREA] < min_area:
            continue
        if math.hypot(*(cen[i] - cen[k])) > near_px:
            return None, None, float(peak), float(st[k, cv2.CC_STAT_AREA]), "ambiguous"
        keep.append(i)
    sel = np.isin(lab, keep)
    ys, xs = np.nonzero(sel)
    w = b[ys, xs].astype(np.float64) - level
    w = np.clip(w, 0, None) + 1e-6
    return float((xs * w).sum() / w.sum()), float((ys * w).sum() / w.sum()), float(peak), float(sel.sum()), "ok"


def frame_paths(sweep, pylon, pos, led):
    d = os.path.join(IMAGES, f"sweep_{sweep:04d}", f"{pylon}_{pos}")
    lit = os.path.join(d, f"led{led:04d}_L255_a1s0.png")
    return os.path.join(d, f"led{led:04d}_bg.png"), lit


def _job(job):
    sweep, pylon, pos, led, kw = job
    bgp, litp = frame_paths(sweep, pylon, pos, led)
    bg, lit = cv2.imread(bgp), cv2.imread(litp)
    if bg is None or lit is None:
        return job[:4] + (None, None, 0.0, 0.0, "no frames")
    return job[:4] + detect(lit, bg, **kw)


def observations(conn, sweeps):
    return conn.execute(
        f"SELECT sweep_id, pylon_id, camera_position, led_position, found, pixel_x, pixel_y, blob_count "
        f"FROM raw_observations WHERE sweep_id IN ({','.join('?' * len(sweeps))})", sweeps).fetchall()


def detector_kwargs(args):
    return {"min_peak": args.min_peak, "near_px": args.near_px, "rel": args.rel}


def cmd_validate(args):
    conn = sweep_db.connect(args.db)
    rows = [r for r in observations(conn, args.sweeps) if r[4] == 1][::args.every]
    with Pool(args.workers) as pool:
        out = pool.map(_job, [(r[0], r[1], r[2], r[3], detector_kwargs(args)) for r in rows], chunksize=8)
    ref = {(r[0], r[1], r[2], r[3]): (r[5], r[6]) for r in rows}
    d = np.array([math.hypot(o[4] - ref[o[:4]][0], o[5] - ref[o[:4]][1]) for o in out if o[4] is not None])
    rej = [o[8] for o in out if o[4] is None]
    print(f"{len(rows)} accepted live detections re-run: {len(d)} accepted here, {len(rej)} rejected "
          f"({', '.join(f'{r} {rej.count(r)}' for r in sorted(set(rej)))})")
    print(f"  centroid difference: median {np.median(d):.2f} px, 90% {np.percentile(d, 90):.2f}, "
          f"99% {np.percentile(d, 99):.2f}, max {d.max():.1f}")


def cmd_samples(args):
    conn = sweep_db.connect(args.db)
    rows = [r for r in observations(conn, args.sweeps) if r[4] == 0][::args.every]
    with Pool(args.workers) as pool:
        out = pool.map(_job, [(r[0], r[1], r[2], r[3], dict(detector_kwargs(args), min_peak=5)) for r in rows],
                       chunksize=8)
    os.makedirs(args.out, exist_ok=True)
    bands = [(5, 15), (15, 30), (30, 50), (50, 100), (100, 256)]
    for lo, hi in bands:
        sel = [o for o in out if lo <= o[6] < hi][:6]
        tiles = []
        for o in sel:
            bgp, litp = frame_paths(*o[:4])
            lit, bg = cv2.imread(litp), cv2.imread(bgp)
            d = cv2.subtract(lit, bg)
            _mn, _p, _l, loc = cv2.minMaxLoc(cv2.GaussianBlur(cv2.cvtColor(d, cv2.COLOR_BGR2GRAY), (0, 0), 1.5))
            x, y = loc
            h = 60
            crop = np.zeros((2 * h, 2 * h, 3), np.uint8)
            x0, y0 = max(0, x - h), max(0, y - h)
            c = lit[y0:y + h, x0:x + h]
            crop[:c.shape[0], :c.shape[1]] = c
            crop = cv2.resize(crop, (240, 240), interpolation=cv2.INTER_NEAREST)
            full = cv2.resize(d * 4, (360, 202))
            cv2.circle(full, (int(x * 360 / 1280), int(y * 202 / 720)), 10, (0, 0, 255), 1)
            tile = np.zeros((240, 600, 3), np.uint8)
            tile[:, :240] = crop
            tile[:202, 240:] = full
            if o[4] is not None:
                cv2.circle(tile, (int((o[4] - x0) * 2), int((o[5] - y0) * 2)), 6, (0, 255, 0), 1)
            cv2.putText(tile, f"s{o[0]} {o[1]}_{o[2]} led{o[3]} peak {o[6]:.0f} {o[8]}", (4, 232),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 255, 255), 1)
            tiles.append(tile)
        if tiles:
            cv2.imwrite(os.path.join(args.out, f"peak_{lo:03d}-{hi:03d}.png"), np.vstack(tiles))
    pk = np.array([o[6] for o in out])
    print(f"{len(out)} missed sightings sampled: peak percentiles 10/25/50/75/90 = "
          f"{np.percentile(pk, [10, 25, 50, 75, 90]).astype(int).tolist()}; written to {args.out}")


def cmd_run(args):
    conn = sweep_db.connect(args.db)
    conn.execute(SCHEMA)
    rows = [r for r in observations(conn, args.sweeps) if r[4] == 0]
    print(f"{len(rows)} missed sightings to re-detect")
    with Pool(args.workers) as pool:
        out = pool.map(_job, [(r[0], r[1], r[2], r[3], detector_kwargs(args)) for r in rows], chunksize=8)
    method = f"relaxed_p{args.min_peak:g}"
    with conn:
        conn.executemany(
            "INSERT OR REPLACE INTO redetections VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(o[0], o[1], o[2], o[3], int(o[4] is not None), o[4], o[5], o[6], o[7], o[8], method) for o in out])
    reasons = [o[8] for o in out]
    for s in args.sweeps:
        n = sum(1 for o in out if o[0] == s and o[4] is not None)
        print(f"  sweep {s}: {n} new sightings")
    print(f"  overall: {', '.join(f'{r} {reasons.count(r)}' for r in sorted(set(reasons)))} (method {method})")


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    for name in ("validate", "samples", "run"):
        s = sub.add_parser(name)
        s.add_argument("--sweeps", type=int, nargs="+", required=True)
        s.add_argument("--db", default=sweep_db.DEFAULT_DB_PATH)
        s.add_argument("--min-peak", type=float, default=20.0)
        s.add_argument("--near-px", type=float, default=30.0)
        s.add_argument("--rel", type=float, default=0.85, help="the region: above this fraction of the peak")
        s.add_argument("--workers", type=int, default=4)
        s.add_argument("--every", type=int, default=1)
    sub.choices["samples"].add_argument("--out", default=os.path.join(HERE, "redetect_samples"))
    sub.choices["samples"].set_defaults(every=7)
    args = p.parse_args()
    {"validate": cmd_validate, "samples": cmd_samples, "run": cmd_run}[args.cmd](args)


if __name__ == "__main__":
    main()
