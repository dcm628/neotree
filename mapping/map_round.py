"""
A first full processing round on the 2026-12-06 whole-tree sweeps (21-23),
before the proper per-focus intrinsics sessions exist (docs/CALIBRATION.md).

  calib  - provisional calibrations from the per-station board placements
           (calib_images/<setup>_<pylon>*): each camera's intrinsics from
           all its board views pooled across setups (only ~6-7 views, so a
           constrained model), then each setup's stereo per pylon with those
           intrinsics fixed. Written to a separate folder (default
           calibration_round1/) so they never pass for the real calibration.
  solve  - the joint fit (bundle.py) over the sweeps, with the intrinsic
           priors loosened to match these weaker calibrations; then the tree
           frame (up from the pylons, trunk from the circle of stations),
           outlier filtering and short-gap filling along the wiring.
           Writes positions_round1.csv and the firmware header.

The tree frame: z up, mm, z = 0 at the floor (from the bottom cameras'
nominal 650 mm height), x towards the first sweep's pylon A station.

Usage (on the Pi, venv active, from mapping/):
    python3 map_round.py calib
    python3 map_round.py solve --sweeps 21 22 23
"""
import argparse
import csv
import glob
import json
import math
import os
import time
from collections import defaultdict

import cv2
import numpy as np

import bundle
import calibration_board as calib
import map_phases
import pylon_geometry as geom
import sweep_db

HERE = os.path.dirname(os.path.abspath(__file__))
FOCAL_GUESS_PX = 940.0          # docs: portrait C920s, 68.5 x 41.9 deg
BOTTOM_CAMERA_HEIGHT_MM = 650.0  # phase 2 layout (top ~1250)
LINES = ((0, 200), (200, 500), (500, 800), (800, 1000))


# ---------------------------------------------------------------- calib
def board_dirs(patterns):
    """Board placement folders matching one pattern or a list of them."""
    patterns = [patterns] if isinstance(patterns, str) else patterns
    return sorted({d for pat in patterns for d in glob.glob(os.path.join(HERE, "calib_images", pat))
                   if os.path.exists(os.path.join(d, "manifest.json"))})


def averaged_detection(d, pose, serial, ext, detector):
    """Board corners averaged over the pose's kept still frames: {id: (u, v)}."""
    names = [f"pose{pose:03d}_{serial}{ext}"] + [f"pose{pose:03d}_{serial}_f{k}{ext}" for k in range(1, 10)]
    acc = defaultdict(list)
    for n in names:
        p = os.path.join(d, n)
        if not os.path.exists(p):
            continue
        img = cv2.imread(p, cv2.IMREAD_GRAYSCALE)
        if img is None:
            continue
        corners, ids, _mc, _mi = detector.detectBoard(img)
        if ids is None:
            continue
        for i, c in zip(ids.flatten(), corners):
            acc[int(i)].append(c.reshape(2))
    if not acc:
        return {}
    need = max(1, (max(len(v) for v in acc.values()) + 1) // 2)
    return {i: np.mean(v, axis=0) for i, v in acc.items() if len(v) >= need}


def collect(dirs):
    board, detector = calib.make_board(), calib.make_detector()
    views = defaultdict(list)        # serial -> [(dir, pose, {id: uv})]
    pairs = defaultdict(list)        # (setup, pylon, bottom, top) -> [(bottom dets, top dets)]
    for d in dirs:
        m = json.load(open(os.path.join(d, "manifest.json")))
        ext = m.get("image_ext", ".jpg")
        for p in m["poses"]:
            dets = {s: averaged_detection(d, p["pose"], s, ext, detector) for s in p["saved"]}
            for s, det in dets.items():
                if len(det) >= calib.MIN_CORNERS_FOR_CAPTURE:
                    views[s].append((os.path.basename(d), p["pose"], det))
            for py in m.get("pylons", []):
                if py["bottom"] in dets and py["top"] in dets:
                    pairs[(m.get("setup"), py["name"], py["bottom"], py["top"])].append(
                        (dets[py["bottom"]], dets[py["top"]], os.path.basename(d)))
    return board, views, pairs, m["resolution"], m["focus"]


def fit_intrinsics(board, views, size, fix_centre):
    obj, img = [], []
    for _d, _p, det in views:
        ids = np.array(sorted(det), dtype=np.int32)
        corners = np.array([det[i] for i in ids], dtype=np.float32).reshape(-1, 1, 2)
        o, i = board.matchImagePoints(corners, ids.reshape(-1, 1))
        obj.append(o)
        img.append(i)
    K0 = np.array([[FOCAL_GUESS_PX, 0, size[0] / 2], [0, FOCAL_GUESS_PX, size[1] / 2], [0, 0, 1]])
    flags = cv2.CALIB_USE_INTRINSIC_GUESS | cv2.CALIB_FIX_K3 | cv2.CALIB_ZERO_TANGENT_DIST
    if fix_centre:
        flags |= cv2.CALIB_FIX_PRINCIPAL_POINT
    rms, K, D, _r, _t, std, _se, per_view = cv2.calibrateCameraExtended(
        obj, img, tuple(size), K0.copy(), np.zeros(5), flags=flags)
    return rms, K, D.ravel(), std.ravel(), per_view.ravel()


def cmd_calib(args):
    dirs = board_dirs(args.boards)
    print(f"{len(dirs)} board placement folders: {', '.join(os.path.basename(d) for d in dirs)}")
    board, views, pairs, size, focus = collect(dirs)
    os.makedirs(args.calib_dir, exist_ok=True)
    intr = {}
    for serial, v in sorted(views.items()):
        rms, K, D, std, per_view = fit_intrinsics(board, v, size, fix_centre=False)
        centre_free = std[2] < 15 and std[3] < 15 and abs(K[0, 2] - size[0] / 2) < 60 and abs(K[1, 2] - size[1] / 2) < 60
        how = "centre fitted"
        if not centre_free:
            rms, K, D, std, per_view = fit_intrinsics(board, v, size, fix_centre=True)
            how = "centre held at the image centre (too few views to fit it)"
        print(f"\n{serial}: {len(v)} views, RMS {rms:.2f}px, f={K[0, 0]:.1f}/{K[1, 1]:.1f} (+-{std[0]:.1f}), "
              f"c=({K[0, 2]:.1f}, {K[1, 2]:.1f}) (+-{std[2]:.1f}, {std[3]:.1f}), k1={D[0]:+.3f} k2={D[1]:+.3f}; {how}")
        intr[serial] = (K, D)
        with open(os.path.join(args.calib_dir, f"intrinsics_{serial}_f{focus}.json"), "w") as f:
            json.dump({"serial": serial, "image_width": size[0], "image_height": size[1], "focus": focus,
                       "camera_matrix": K.tolist(), "dist_coeffs": D.tolist(), "rms_reprojection_error_px": rms,
                       "num_views": len(v), "std": std[:6].tolist(), "provisional": True,
                       "note": f"map_round.py from {len(v)} station board views; {how}"}, f, indent=2)

    board_3d = board.getChessboardCorners() * 1000.0
    for (setup, pylon, bottom, top), pp in sorted(pairs.items()):
        obj, i1, i2 = [], [], []
        for db, dt, _d in pp:
            common = sorted(set(db) & set(dt))
            if len(common) < 15:
                continue
            obj.append(np.array([board_3d[i] / 1000.0 for i in common], dtype=np.float32))
            i1.append(np.array([db[i] for i in common], dtype=np.float32))
            i2.append(np.array([dt[i] for i in common], dtype=np.float32))
        if not obj:
            print(f"\n{setup} {pylon}: no pose both cameras saw - no stereo")
            continue
        (K1, D1), (K2, D2) = intr[bottom], intr[top]
        rms, *_k, R, T, _E, _F = cv2.stereoCalibrate(obj, i1, i2, K1, D1, K2, D2, tuple(size),
                                                     flags=cv2.CALIB_FIX_INTRINSIC)
        top_c = (-R.T @ T).ravel() * 1000.0
        ang = np.degrees(np.linalg.norm(cv2.Rodrigues(R)[0]))
        print(f"\n{setup} pylon {pylon} (bottom {bottom}, top {top}): {len(obj)} poses, RMS {rms:.2f}px, "
              f"top camera at {np.round(top_c).tolist()} mm in the bottom camera's frame "
              f"(baseline {np.linalg.norm(top_c):.0f} mm; +x = up), turned {ang:.1f} deg")
        out = os.path.join(args.calib_dir, setup)
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, f"stereo_{pylon}.json"), "w") as f:
            json.dump({"pylon": pylon, "top_serial": top, "bottom_serial": bottom, "focus": focus, "setup": setup,
                       "image_width": size[0], "image_height": size[1], "rotation_matrix": R.tolist(),
                       "translation_mm": (T.ravel() * 1000.0).tolist(), "top_center_in_bottom_frame_mm": top_c.tolist(),
                       "baseline_mm": float(np.linalg.norm(top_c)), "rms_reprojection_error_px": rms,
                       "num_poses": len(obj), "provisional": True}, f, indent=2)


# ---------------------------------------------------------------- board views in the fit
def rig_serials(name):
    """(setup, bottom serial, top serial, focus) from a map_phases rig name 'setup:pylon:bottom/top@focus'."""
    setup, _pylon, rest = name.split(":", 2)
    cams, focus = rest.split("@")
    bottom, top = cams.split("/")
    return setup, bottom, top, focus


def board_views(rigs, pattern):
    """Every board pose's corners, per camera, for the rigs of these sweeps (same setup, by serial)."""
    board, detector = calib.make_board(), calib.make_detector()
    board_3d = board.getChessboardCorners() * 1000.0
    by_setup = defaultdict(list)
    for name in rigs:
        setup, bottom, top, _f = rig_serials(name)
        by_setup[setup].append((name, bottom, top))
    out, poses = [], 0
    for d in board_dirs(pattern):
        m = json.load(open(os.path.join(d, "manifest.json")))
        mine = by_setup.get(m.get("setup"), [])
        if not mine:
            continue
        ext = m.get("image_ext", ".jpg")
        for p in m["poses"]:
            dets = {s: averaged_detection(d, p["pose"], s, ext, detector) for s in p["saved"]}
            for name, bottom, top in mine:
                views = [(0 if s == bottom else 1, det) for s, det in dets.items()
                         if s in (bottom, top) and len(det) >= calib.MIN_CORNERS_FOR_CAPTURE]
                for cam, det in views:
                    ids = sorted(det)
                    out.append(bundle.BoardView(name, f"{os.path.basename(d)}/{p['pose']}", cam,
                                                np.array([board_3d[i] for i in ids], dtype=np.float64),
                                                np.array([det[i] for i in ids], dtype=np.float64)))
                poses += bool(views)
    return out, poses


def shared_intrinsics(rigs):
    """The same physical camera at the same focus: one set of intrinsics across setups."""
    share = {}
    for name in rigs:
        _setup, bottom, top, focus = rig_serials(name)
        share[(name, 0)], share[(name, 1)] = f"{bottom}@{focus}", f"{top}@{focus}"
    return share


def scale_report(b, res, rigs, pts, standoff):
    """What sets the size: each rig's baseline and the cameras' focal lengths, fitted vs board-only."""
    print("scale:")
    for n in sorted(rigs):
        T0 = np.linalg.norm(rigs[n].T_rel)
        T1 = np.linalg.norm(rigs[n].T_rel + (res.rig_T_delta or {}).get(n, 0))
        setup, bottom, top, _f = rig_serials(n)
        print(f"  {setup} {n.split(':')[1]}: baseline {T1:.1f} mm (board-only {T0:.1f}, {T1 / T0 - 1:+.2%})")
    seen = set()
    for k, v in res.intrinsics.items():
        sid = rig_serials(k[0])[1 + k[1]]
        if b.int_ids != b.cam_keys and sid in seen:
            continue
        seen.add(sid)
        base = b.base_intr[b.cam_keys.index(k)]
        print(f"  camera {sid}: f {v[0]:.1f} (board-only {base[0]:.1f}, {v[0] / base[0] - 1:+.2%})")
    z = np.array([p[2] for p in pts.values()])
    steps = [np.linalg.norm(pts[l] - pts[l + 1]) for l in pts if l + 1 in pts and (l + 1) % 100]
    steps = np.array(steps)
    print(f"  stations {standoff:.0f} mm from the trunk; LEDs {z.min():.0f}-{z.max():.0f} mm high; "
          f"neighbours along a strand median {np.median(steps):.0f} mm (75% {np.percentile(steps, 75):.0f}, "
          f"90% {np.percentile(steps, 90):.0f}, 95% {np.percentile(steps, 95):.0f}); {np.mean(steps > 100):.0%} over "
          f"100 mm, {np.mean(steps > 110):.0%} over 110, {np.mean(steps > 120):.0%} over 120")


def station_distances(b, res, labels, Rt, origin, pts):
    """Each pylon's horizontal distance to the trunk, for checking with a tape: from the
    stations' circle centre (the map's trunk) and from the LEDs' own centre."""
    Rc, tc = b._camera_transforms(res.station_R, res.station_t, res.rig_delta)
    cams = np.array([Rt @ (-Rc[c].T @ tc[c] - origin) for c in range(len(Rc))])
    xy = np.array([p[:2] for p in pts.values()])
    led_centre = np.median(xy, axis=0)
    print(f"pylon distances (horizontal, mm; the LEDs' centre is {np.hypot(*led_centre):.0f} mm from the map's trunk):")
    for s_, label in enumerate(labels):
        bc, tc_ = cams[2 * s_], cams[2 * s_ + 1]
        mid = (bc[:2] + tc_[:2]) / 2
        print(f"  {label}: {np.hypot(*mid):.0f} from the trunk axis, {np.hypot(*(mid - led_centre)):.0f} from the "
              f"LEDs' centre (cameras {np.hypot(*bc[:2]):.0f} / {np.hypot(*tc_[:2]):.0f})")


def similarity_scale(P, Q):
    """Scale that best maps point set P onto Q (after centring and rotation)."""
    Pc, Qc = P - P.mean(0), Q - Q.mean(0)
    return float(np.sqrt((Qc ** 2).sum() / (Pc ** 2).sum()))


def core_check(args, rigs, station_rigs, labels, obs, n_live, b, res, sig, opts):
    """Scale from only the most certain LEDs: refit on them alone, then on two random halves."""
    live_keys = set(zip(obs.station[:n_live].tolist(), obs.cam[:n_live].tolist(), obs.led[:n_live].tolist()))
    r = b._residuals(b.x, np.ones(len(b.mask), bool))[:2 * len(b.mask)].reshape(-1, 2)
    err = np.linalg.norm(r, axis=1)
    o = b.obs
    # Per LED, only its live detections that fit within core_px; the LED counts if
    # those still come from core_stations stations and the full fit placed it well.
    good = np.array([(st, c, l) in live_keys for st, c, l in zip(o.station.tolist(), o.cam.tolist(), o.led.tolist())])
    good &= err <= args.core_px
    funnel = defaultdict(int)
    core = []
    for l in res.points:
        m = good & (o.led == l)
        n_st = len(set(o.station[m].tolist()))
        funnel["placed"] += 1
        if n_st >= 2:
            funnel["2+ stations, live, in tolerance"] += 1
        if n_st >= args.core_stations:
            funnel[f"{args.core_stations}+ stations, live, in tolerance"] += 1
            if sig[l] <= args.core_sigma_mm:
                core.append(l)
    print("\ncore funnel: " + ", ".join(f"{k} {v}" for k, v in funnel.items()) + f", sigma <= {args.core_sigma_mm} mm {len(core)}")
    print(f"core: {len(core)} LEDs, each from only its live sightings within {args.core_px} px")
    full = np.array([res.points[l] for l in core])

    def fit(leds, label):
        keep = np.isin(o.led, leds) & good
        sub = bundle.Observations(o.station[keep], o.cam[keep], o.led[keep], o.uv[keep])
        bc = bundle.Bundle(rigs, station_rigs, sub, **opts)
        rc = bc.solve()
        P = np.array([rc.points[l] for l in leds if l in rc.points])
        Q = np.array([res.points[l] for l in leds if l in rc.points])
        k = similarity_scale(Q, P)    # this fit's size relative to the full fit's, same LEDs
        bl = [np.linalg.norm(rigs[n].T_rel + rc.rig_T_delta[n]) for n in sorted(rigs)]
        f = sorted({rig_serials(kk[0])[1 + kk[1]]: v[0] for kk, v in rc.intrinsics.items()}.items())
        extra = f", board {rc.board_rms_px:.2f} px" if rc.board_rms_px is not None else ""
        print(f"  {label}: {len(P)} LEDs, RMS {rc.rms_px:.2f} px{extra}; size vs full fit {k - 1:+.2%}; baselines "
              f"{min(bl):.1f}-{max(bl):.1f} mm; f " + ", ".join(f"{sid[:4]} {v:.0f}" for sid, v in f))
        return bc, rc, k

    bc, rc, k = fit(core, "core alone")
    Rt, origin, standoff = tree_frame(bc, rc, labels,
                                      [k for k, name in enumerate(station_rigs) if name.startswith("p2_")] or None)
    rng = np.random.default_rng(1)
    for h in range(args.core_splits):
        perm = rng.permutation(core)
        half = len(perm) // 2
        for part, leds in (("a", perm[:half]), ("b", perm[half:])):
            try:
                fit(sorted(leds.tolist()), f"random half {h + 1}{part}")
            except ValueError as e:
                print(f"  random half {h + 1}{part}: can't be solved ({e})")


# ---------------------------------------------------------------- solve
def tree_frame(b, res, labels, use=None):
    """World (first station's bottom camera) -> tree frame: rotation, origin.
    use: the stations that define it (the phase-2 circle; targeted placements
    stand elsewhere and at other heights), default all."""
    R, t = res.station_R, res.station_t
    Rc, tc = b._camera_transforms(R, t, res.rig_delta)
    use = list(range(len(R))) if use is None else list(use)
    n = len(use)
    cb = np.array([-Rc[2 * s].T @ tc[2 * s] for s in use])
    ct = np.array([-Rc[2 * s + 1].T @ tc[2 * s + 1] for s in use])
    poles = ct - cb
    poles /= np.linalg.norm(poles, axis=1, keepdims=True)
    cam_up = np.array([Rc[2 * s + c][0] for s in use for c in (0, 1)])   # each camera's raw +x (world up, tilted)
    up_cam = cam_up.mean(0)
    up_cam /= np.linalg.norm(up_cam)
    flipped = [labels[use[i]] for i in range(n) if poles[i] @ up_cam < 0]
    up_pole = (poles * np.sign(poles @ up_cam)[:, None]).mean(0)
    up_pole /= np.linalg.norm(up_pole)
    print(f"  up: pylons (bottom->top camera) vs cameras' +x agree within "
          f"{np.degrees(np.arccos(np.clip(up_pole @ up_cam, -1, 1))):.1f} deg; "
          f"pylons' spread {np.degrees(np.arccos(np.clip(poles @ up_pole * np.sign(poles @ up_cam), -1, 1))).max():.1f} deg max")
    if flipped:
        print(f"  NOTE: top/bottom labels look swapped at: {', '.join(flipped)}")
    up = up_pole + up_cam
    up /= np.linalg.norm(up)
    # Trunk: the centre of the circle the stations stand on (horizontal plane).
    e1 = np.cross(up, [1.0, 0, 0])
    if np.linalg.norm(e1) < 0.1:
        e1 = np.cross(up, [0, 1.0, 0])
    e1 /= np.linalg.norm(e1)
    e2 = np.cross(up, e1)
    P = np.vstack([cb, ct])
    h = np.c_[P @ e1, P @ e2]
    A = np.c_[2 * h, np.ones(len(h))]
    sol, *_ = np.linalg.lstsq(A, (h ** 2).sum(1), rcond=None)
    cx, cy = sol[:2]
    radius = math.sqrt(sol[2] + cx * cx + cy * cy)
    dist = np.hypot(h[:, 0] - cx, h[:, 1] - cy)
    print(f"  stations stand {radius:.0f} mm from the trunk (spread {dist.min():.0f}-{dist.max():.0f}; set at 2300)")
    floor = np.mean(np.minimum(cb @ up, ct @ up)) - BOTTOM_CAMERA_HEIGHT_MM   # the lower camera, whatever its label
    origin = cx * e1 + cy * e2 + floor * up
    # x towards station 0's pylon.
    xdir = cb[0] - origin
    xdir -= (xdir @ up) * up
    xdir /= np.linalg.norm(xdir)
    ydir = np.cross(up, xdir)
    Rt = np.vstack([xdir, ydir, up])          # rows: tree axes in world
    heights = (np.vstack([cb, ct]) - origin) @ up
    print(f"  camera heights: bottom {np.round(heights[:n]).astype(int).tolist()}, "
          f"top {np.round(heights[n:]).astype(int).tolist()} mm")
    return Rt, origin, radius


def filter_points(pts, sig, max_sigma, max_radius):
    keep = {l for l, p in pts.items() if sig[l] <= max_sigma and math.hypot(p[0], p[1]) <= max_radius
            and -150 <= p[2] <= 2600}
    print(f"  {len(pts) - len(keep)} dropped for sigma > {max_sigma} mm or outside the tree's volume")
    # Wiring: drop LEDs too far from BOTH their solved neighbours (one bad blob).
    for _ in range(5):
        bad = set()
        for l in keep:
            lim = []
            for j in (l - 1, l + 1):
                if j in keep and any(a <= min(l, j) and max(l, j) < b for a, b in LINES):
                    L = 300.0 if max(l, j) % 100 == 0 else 100.0
                    lim.append(np.linalg.norm(pts[l] - pts[j]) > L + 60)
            if len(lim) == 2 and all(lim):
                bad.add(l)
        if not bad:
            break
        keep -= bad
        print(f"  {len(bad)} dropped as far from both wiring neighbours: {sorted(bad)[:20]}")
    return {l: pts[l] for l in keep}


def fill_gaps(pts, max_gap):
    out, filled = dict(pts), {}
    for a, b in LINES:
        known = sorted(l for l in pts if a <= l < b)
        for i, j in zip(known, known[1:]):
            if 1 < j - i <= max_gap + 1:
                for k in range(i + 1, j):
                    f = (k - i) / (j - i)
                    filled[k] = (1 - f) * pts[i] + f * pts[j]
    out.update(filled)
    return out, set(filled)


def led_report(path, b, res, labels, Rt, origin, pts, good, sig, max_gap):
    """Per-LED diagnostics, for choosing what a targeted sweep should go after:
    status, position (tree frame), sigma, sightings kept/rejected and how well
    they fit, which stations saw it, and the distance to each wiring neighbour."""
    r = b._residuals(b.x, np.ones(len(b.mask), bool))[:2 * len(b.mask)].reshape(-1, 2)
    err = np.linalg.norm(r, axis=1)
    o = b.obs
    st_name = [l.rsplit(" at ", 1)[-1] if " at " in l else l for l in labels]
    Rc, tc = b._camera_transforms(res.station_R, res.station_t, res.rig_delta)
    cam_xyz = np.array([Rt @ (-Rc[c].T @ tc[c] - origin) for c in range(len(Rc))])
    allp, filled = fill_gaps(good, max_gap)
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["led", "status", "x_mm", "y_mm", "z_mm", "radius_mm", "angle_deg", "sigma_mm", "n_stations",
                    "n_cams", "kept", "rejected", "rms_px", "max_px", "seen_from", "prev_mm", "next_mm",
                    "solved_vs_filled_mm"])
        for l in range(1000):
            m = o.led == l
            kept = m & b.mask
            e = err[kept]
            cams = sorted({(int(s), int(c)) for s, c in zip(o.station[kept], o.cam[kept])})
            seen = " ".join(f"{st_name[s]}{'bt'[c]}" for s, c in cams)
            if l in good:
                status = "measured"
            elif l in filled:
                status = "filled"
            elif l in pts:
                status = "dropped"
            elif l in b.single_sighting:
                status = "one-camera"
            else:
                status = "unseen" if not m.any() else "unplaced"
            p = allp.get(l, pts.get(l))
            nb = []
            for j in (l - 1, l + 1):
                same = any(a <= min(l, j) and max(l, j) < bb for a, bb in LINES)
                nb.append(f"{np.linalg.norm(allp[l] - allp[j]):.0f}" if same and l in allp and j in allp else "")
            row = [l, status]
            if p is not None:
                row += [f"{p[0]:.0f}", f"{p[1]:.0f}", f"{p[2]:.0f}", f"{math.hypot(p[0], p[1]):.0f}",
                        f"{math.degrees(math.atan2(p[1], p[0])) % 360:.0f}"]
            else:
                row += [""] * 5
            row += [f"{sig[l]:.1f}" if l in sig and sig[l] < 1e5 else "", res.n_stations.get(l, ""), len(cams),
                    int(kept.sum()), int((m & ~b.mask).sum()),
                    f"{np.sqrt(np.mean(e ** 2)):.2f}" if len(e) else "", f"{e.max():.2f}" if len(e) else "",
                    seen] + nb
            # A solve the filter threw out: how far it was from where the wiring fill put the LED.
            row.append(f"{np.linalg.norm(pts[l] - allp[l]):.0f}" if l in pts and l in filled else "")
            w.writerow(row)
    with open(os.path.splitext(path)[0] + "_cameras.csv", "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["station", "camera", "x_mm", "y_mm", "z_mm", "angle_deg", "distance_mm"])
        for s_, name in enumerate(st_name):
            for c in (0, 1):
                p = cam_xyz[2 * s_ + c]
                w.writerow([name, "bottom" if c == 0 else "top", f"{p[0]:.0f}", f"{p[1]:.0f}", f"{p[2]:.0f}",
                            f"{math.degrees(math.atan2(p[1], p[0])) % 360:.0f}", f"{math.hypot(p[0], p[1]):.0f}"])
    print(f"wrote {path} and its _cameras.csv")


def cyl(p):
    x, y, z = p
    r = int(math.sqrt(x * x + y * y))
    w = math.atan2(y, x)
    if w < 0:
        w += 2 * math.pi
    return int(z), r, int(math.degrees(w))


def write_header(path, pts, measured, filled, note):
    lines = []
    for led in range(1000):
        if led in pts:
            z, r, w = cyl(pts[led])
            tag = "" if led in measured else "  (filled)"
        else:
            z, r, w = geom.NULL_Z_MM, geom.NULL_RADIUS_MM, geom.NULL_OMEGA_DEG
            tag = ""
        lines.append(f"    {{{z}, {r}, {w}}},  // led {led}{tag}")
    with open(path, "w", newline="\n") as f:
        f.write("#pragma once\n"
                "// AUTO-GENERATED by mapping/map_round.py - do not hand-edit.\n"
                f"// {note}\n"
                f"// {len(measured)} LEDs measured, {len(filled)} filled along the wiring between measured\n"
                f"// neighbours, {1000 - len(pts)} unmapped (pylon_geometry's null sentinel).\n"
                f"// Tree frame: mm, z up from the floor, x towards the first sweep's pylon A.\n"
                f"// Generated {time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())}.\n"
                "#include \"dcm_physics_math.hpp\"\n#include <array>\n\n"
                "constexpr std::array<cylindrical_coordinates, 1000> generated_led_coordinates = {{\n"
                + "\n".join(lines) + "\n}};\n")


def add_redetections(conn, sweeps, obs, method):
    """Adds redetect.py's sightings (cameras/LEDs the live detector missed) to obs."""
    station = {}
    for sweep in sweeps:
        for (pylon,) in conn.execute("SELECT pylon_id FROM pylon_placements WHERE sweep_id = ? ORDER BY pylon_id",
                                     (sweep,)):
            station[(sweep, pylon)] = len(station)
    rows = conn.execute(
        f"SELECT sweep_id, pylon_id, camera_position, led_position, pixel_x, pixel_y FROM redetections "
        f"WHERE found = 1 AND method = ? AND sweep_id IN ({','.join('?' * len(sweeps))})", (method, *sweeps)).fetchall()
    have = set(zip(obs.station.tolist(), obs.cam.tolist(), obs.led.tolist()))
    add = [(station[(sw, py)], 0 if pos == "bottom" else 1, led, u, v) for sw, py, pos, led, u, v in rows
           if (station[(sw, py)], 0 if pos == "bottom" else 1, led) not in have]
    if not add:
        return obs
    a = np.array(add, dtype=np.float64)
    return bundle.Observations(np.concatenate([obs.station, a[:, 0].astype(int)]),
                               np.concatenate([obs.cam, a[:, 1].astype(int)]),
                               np.concatenate([obs.led, a[:, 2].astype(int)]),
                               np.vstack([obs.uv, a[:, 3:5]]))


def consensus(b, obs, gate_px=3.0):
    """Which sightings agree, per LED, given the cameras of a solved Bundle b (the
    live-detection fit): for every pair of sightings from different cameras,
    triangulate, count the sightings that reproject within gate_px, keep the
    largest agreeing set (2+). A glow off a branch or a reflection seen by one
    camera doesn't land on the same 3D point as the others."""
    R, t, deltas, _X = b._unpack(b.x)
    Rc, tc = b._camera_transforms(R, t, deltas)
    intr = b._intrinsics(b.x)
    ci = 2 * obs.station + obs.cam
    key = b.cam_of_station[obs.station, obs.cam]
    xn = np.zeros_like(obs.uv)
    for k in set(key.tolist()):
        m = key == k
        fx, fy, cx, cy, k1, k2, p1, p2, k3 = intr[k]
        K = np.array([[fx, 0, cx], [0, fy, cy], [0, 0, 1.0]])
        xn[m] = cv2.undistortPoints(obs.uv[m].reshape(-1, 1, 2), K, np.array([k1, k2, p1, p2, k3])).reshape(-1, 2)
    P = np.concatenate([Rc, tc[:, :, None]], axis=2)      # (cameras, 3, 4)
    keep = np.zeros(len(obs.led), bool)
    for led in np.unique(obs.led):
        idx = np.nonzero(obs.led == led)[0]
        if len(idx) < 2:
            continue
        best = None
        for a in range(len(idx)):
            for c in range(a + 1, len(idx)):
                i, j = idx[a], idx[c]
                if ci[i] == ci[j]:
                    continue
                A = np.array([xn[i, 0] * P[ci[i], 2] - P[ci[i], 0], xn[i, 1] * P[ci[i], 2] - P[ci[i], 1],
                              xn[j, 0] * P[ci[j], 2] - P[ci[j], 0], xn[j, 1] * P[ci[j], 2] - P[ci[j], 1]])
                X = np.linalg.svd(A)[2][-1]
                if abs(X[3]) < 1e-12:
                    continue
                X = X[:3] / X[3]
                Pc = np.einsum("nij,j->ni", Rc[ci[idx]], X) + tc[ci[idx]]
                if (Pc[:, 2][[a, c]] <= 0).any():
                    continue
                err = np.linalg.norm(bundle._project(Pc, *intr[key[idx]].T) - obs.uv[idx], axis=1)
                inl = (err < gate_px) & (Pc[:, 2] > 0)
                score = (len(set(ci[idx][inl].tolist())), -err[inl].sum())
                if best is None or score > best[0]:
                    best = (score, inl)
        if best is not None and best[0][0] >= 2:
            keep[idx[best[1]]] = True
    return keep


def cmd_solve(args):
    conn = sweep_db.connect(args.db)
    rigs, station_rigs, labels, obs = map_phases.load_sweeps(conn, args.sweeps, args.calib_dir)
    print(f"{len(obs.led)} sightings of {len(set(obs.led.tolist()))} LEDs from {len(station_rigs)} stations")
    n_live = len(obs.led)
    if args.redetect:
        obs = add_redetections(conn, args.sweeps, obs, args.redetect)
        print(f"  + {len(obs.led) - n_live} re-detected sightings ({args.redetect}): {len(obs.led)} sightings of "
              f"{len(set(obs.led.tolist()))} LEDs")
    for k, v in rigs.items():
        T = v.T_rel
        print(f"  rig {k}: baseline {np.linalg.norm(T):.0f} mm")
    def wires(leds):
        # Emitter to emitter: the wire plus each LED's offset from its wire junction, so not a strict 100.
        if args.wire_limit_mm <= 0:
            return None
        return bundle.wiring_limits(leds, pitch_mm=args.wire_limit_mm, joint_mm=args.wire_limit_mm + 200.0)

    opts = dict(refine_rigs=True, rig_prior_mrad=args.rig_prior_mrad, refine_intrinsics=True,
                focal_prior=args.focal_prior, centre_prior_px=args.centre_prior_px, k_prior=(0.1, 0.2))
    if args.boards:
        views, poses = board_views(rigs, args.boards)
        print(f"  + board: {poses} poses, {len(views)} camera views, {sum(len(v.uv) for v in views)} corners "
              f"(weighted as {args.board_sigma_px} px)")
        opts.update(boards=views, board_sigma_px=args.board_sigma_px, refine_baseline=True,
                    baseline_prior_mm=args.baseline_prior_mm)
    if args.share_intrinsics:
        opts.update(share_intrinsics=shared_intrinsics(rigs))
    if args.redetect:
        live = bundle.Observations(obs.station[:n_live], obs.cam[:n_live], obs.led[:n_live], obs.uv[:n_live])
        b0 = bundle.Bundle(rigs, station_rigs, live, wiring=wires(set(live.led.tolist())), **opts)
        b0.solve()
        ok = consensus(b0, obs)
        print(f"  consensus with the live fit's cameras: live {ok[:n_live].sum()}/{n_live}, "
              f"re-detected {ok[n_live:].sum()}/{len(ok) - n_live} sightings agree")
        n_live = int(ok[:n_live].sum())
        order = np.r_[np.nonzero(ok[:len(ok)])[0]]
        obs = bundle.Observations(obs.station[order], obs.cam[order], obs.led[order], obs.uv[order])
    wiring = wires(set(obs.led.tolist()))
    b = bundle.Bundle(rigs, station_rigs, obs, wiring=wiring, **opts)
    t0 = time.time()
    res = b.solve()
    sig = {l: float(np.sqrt(np.trace(res.cov[l]))) if np.all(np.isfinite(res.cov[l])) else 1e6 for l in res.points}
    nst = np.array([res.n_stations[l] for l in res.points])
    fin = np.array([s for s in sig.values() if s < 1e5])
    if res.board_rms_px is not None:
        print(f"  board corners fit within RMS {res.board_rms_px:.2f} px")
    print(f"solved in {time.time() - t0:.0f}s: {len(res.points)} LEDs, RMS {res.rms_px:.2f}px, "
          f"{res.dropped} sightings rejected; stations per LED 1:{(nst == 1).sum()} 2:{(nst == 2).sum()} "
          f"3+:{(nst >= 3).sum()}; sigma median {np.median(fin):.1f} mm, 90% {np.percentile(fin, 90):.1f} mm")
    print(f"  {len(b.single_sighting)} LEDs seen by only one camera - not placeable")
    if args.redetect:
        # Fit of each kind of sighting: residuals at the solution, and how many the solve rejected.
        r = b._residuals(b.x, np.ones(len(b.mask), bool))[:2 * len(b.mask)].reshape(-1, 2)
        err = np.linalg.norm(r, axis=1)
        live_keys = set(zip(obs.station[:n_live].tolist(), obs.cam[:n_live].tolist(), obs.led[:n_live].tolist()))
        is_new = np.array([k not in live_keys for k in zip(b.obs.station.tolist(), b.obs.cam.tolist(), b.obs.led.tolist())])
        for name, m in (("live", ~is_new), ("re-detected", is_new)):
            e = err[m & b.mask]
            print(f"  {name}: {m.sum()} sightings, {(m & ~b.mask).sum()} rejected (>3 px); kept ones fit within "
                  f"median {np.median(e):.2f} px, 90% {np.percentile(e, 90):.2f} px")
    for k, v in res.rig_delta.items():
        print(f"  rig {k}: stereo angle corrected by {np.linalg.norm(v) * 1000:.1f} mrad")
    for k, v in res.intrinsics.items():
        base = b.base_intr[b.cam_keys.index(k)]
        print(f"  {k[0].split(':')[0]}:{k[0].split(':')[1]} {'top' if k[1] else 'bottom'}: "
              f"f {v[0]:.0f} (board {base[0]:.0f}), c ({v[2]:.0f}, {v[3]:.0f}) (board {base[2]:.0f}, {base[3]:.0f})")

    if args.core:
        core_check(args, rigs, station_rigs, labels, obs, n_live, b, res, sig, opts)
        return
    frame_st = [k for k, name in enumerate(station_rigs) if name.startswith("p2_")] or None
    Rt, origin, standoff = tree_frame(b, res, labels, frame_st)
    pts = {l: Rt @ (p - origin) for l, p in res.points.items()}
    good = filter_points(pts, sig, args.max_sigma, args.max_radius)
    z = np.array([p[2] for p in good.values()])
    r = np.array([math.hypot(p[0], p[1]) for p in good.values()])
    print(f"kept {len(good)} LEDs: height {z.min():.0f}-{z.max():.0f} mm (top 1% {np.percentile(z, 99):.0f}), "
          f"radius median {np.median(r):.0f}, 95% {np.percentile(r, 95):.0f} mm")
    for a, bb in LINES:
        n = sum(1 for l in good if a <= l < bb)
        print(f"  output {a}-{bb - 1}: {n}/{bb - a} measured")
    scale_report(b, res, rigs, good, standoff)
    station_distances(b, res, labels, Rt, origin, good)
    if args.report:
        led_report(args.report, b, res, labels, Rt, origin, pts, good, sig, args.max_gap)
    if args.no_write:
        return
    allp, filled = fill_gaps(good, args.max_gap)
    print(f"filled {len(filled)} LEDs in gaps of up to {args.max_gap} along the wiring; "
          f"{1000 - len(allp)} left unmapped")

    with open(args.csv, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["led", "x_mm", "y_mm", "z_mm", "sigma_mm", "n_stations", "source"])
        for l in range(1000):
            if l in allp:
                p = allp[l]
                w.writerow([l, f"{p[0]:.1f}", f"{p[1]:.1f}", f"{p[2]:.1f}",
                            f"{sig[l]:.1f}" if l in good else "", res.n_stations.get(l, 0) if l in good else "",
                            "measured" if l in good else "filled"])
    note = (f"Sweeps {args.sweeps} (2026-12-06 phase 2, 6 stations at {standoff:.0f} mm), bundle-adjusted with "
            f"provisional board calibrations ({args.calib_dir})"
            + (f", the board views ({args.boards}) in the fit." if args.boards else "."))
    write_header(args.header, allp, set(good), filled, note)
    print(f"wrote {args.csv} and {args.header}")
    with conn:
        conn.execute(
            "INSERT INTO bundle_runs (created_at, phase, sweeps, anchors_from, rms_px, dropped, details_json, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (sweep_db.now_iso(), "round1", json.dumps(list(args.sweeps)), None, res.rms_px, res.dropped,
             json.dumps({"stations": labels, "tree_frame": {"R": Rt.tolist(), "origin": origin.tolist()}}),
             note))


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("calib")
    c.add_argument("--boards", nargs="+", default=["p2_*"],
                   help="board placement folders (patterns under calib_images/), e.g. 'p2_*' 't_*'")
    c.add_argument("--calib-dir", default=os.path.join(HERE, "calibration_round1"))
    s = sub.add_parser("solve")
    s.add_argument("--sweeps", type=int, nargs="+", required=True)
    s.add_argument("--db", default=sweep_db.DEFAULT_DB_PATH)
    s.add_argument("--calib-dir", default=os.path.join(HERE, "calibration_round1"))
    s.add_argument("--focal-prior", type=float, default=0.03, help="relative; the board views are few")
    s.add_argument("--centre-prior-px", type=float, default=25.0)
    s.add_argument("--rig-prior-mrad", type=float, default=10.0)
    s.add_argument("--max-sigma", type=float, default=25.0)
    s.add_argument("--max-radius", type=float, default=900.0)
    s.add_argument("--max-gap", type=int, default=6)
    s.add_argument("--redetect", default=None, help="also use redetect.py's sightings of this method, e.g. relaxed_p20")
    s.add_argument("--boards", nargs="+", default=None, metavar="PATTERN",
                   help="put these board placements' corners (calib_images/PATTERN, e.g. 'p2_*') in the fit: "
                        "they set focal lengths, stereo angles and baselines (refined) in the board's millimetres")
    s.add_argument("--board-sigma-px", type=float, default=0.5)
    s.add_argument("--baseline-prior-mm", type=float, default=40.0)
    s.add_argument("--share-intrinsics", action="store_true",
                   help="one set of intrinsics per physical camera (serial + focus) across setups")
    s.add_argument("--no-write", action="store_true", help="report only: no CSV, header or DB row")
    s.add_argument("--report", default=None, metavar="CSV",
                   help="write per-LED diagnostics (status, sigma, sightings and their fit, stations, neighbour "
                        "distances) here, and the cameras' positions to <name>_cameras.csv")
    s.add_argument("--core", action="store_true",
                   help="report only: refit the cameras on the most certain LEDs alone (and random halves of them) "
                        "and compare the map's size with the full fit")
    s.add_argument("--core-stations", type=int, default=3)
    s.add_argument("--core-px", type=float, default=1.0)
    s.add_argument("--core-sigma-mm", type=float, default=2.0)
    s.add_argument("--core-splits", type=int, default=2)
    s.add_argument("--wire-limit-mm", type=float, default=100.0,
                   help="soft limit on neighbouring LEDs' distance (emitter to emitter: the 100 mm of wire plus "
                        "each LED's offset from it); 0 = no wiring constraint")
    s.add_argument("--csv", default=os.path.join(HERE, "positions_round1.csv"))
    s.add_argument("--header", default=os.path.join(HERE, "generated_pos_config_round1.hpp"))
    args = p.parse_args()
    {"calib": cmd_calib, "solve": cmd_solve}[args.cmd](args)


if __name__ == "__main__":
    main()
