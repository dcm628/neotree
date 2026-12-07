"""
Synthetic check of the board views in the joint fit (bundle.BoardView): the
2026-12-06 phase-2 layout - six stations 60 degrees apart, each setup a
freshly aimed rig, the same four physical cameras throughout (pylon A's at
stations 0, 2, 4; B's at 1, 3, 5) - with each setup's board poses
(0.20 x 0.30 m board, 0.6-1.2 m away, both cameras, 0.15 px noise).

The rigs' starting calibrations are deliberately off in scale (focal -3%,
baseline +2%) plus the usual small errors. Measures the map's scale and
shape against the truth for:
  - the round-1 settings (loose priors, no boards);
  - boards in the fit, shared intrinsics, baseline refined.

Run on the Pi (venv active, from mapping/): python3 test_board_scale_synthetic.py [seed]
"""
import sys

import cv2
import numpy as np

import bundle
import calibration_board as calib
import test_bundle_synthetic as syn

rng = np.random.default_rng(int(sys.argv[1]) if len(sys.argv) > 1 else 5)
syn.rng = rng
W, H = syn.W, syn.H
FOCAL_BIAS, BASELINE_BIAS = -0.03, 0.02


def project(P_world, R, t, K, D):
    P = P_world @ R.T + t
    uv = cv2.projectPoints(P_world, cv2.Rodrigues(R)[0], t, K, D)[0].reshape(-1, 2)
    ok = (P[:, 2] > 0) & (uv[:, 0] > 5) & (uv[:, 0] < W - 5) & (uv[:, 1] > 5) & (uv[:, 1] < H - 5)
    return uv, ok


def build(leds, standoff=2300.0, cam_z=650.0, aim_z=950.0, spacing=577.0):
    cams = {p: (syn.true_camera(), syn.true_camera()) for p in "AB"}
    board_obj = calib.make_board().getChessboardCorners() * 1000.0     # (126, 3) mm
    rigs, station_rigs, rows, boards, share, truth_rel = {}, [], [], [], {}, {}
    for k in range(6):
        pylon = "AB"[k % 2]
        a = np.radians(60 * k)
        out = np.array([np.cos(a), np.sin(a), 0.0])
        cb = standoff * out + np.array([0, 0, cam_z])
        ct = cb + np.array([rng.normal(0, 3), rng.normal(0, 3), spacing])
        aim = np.array([0.0, 0.0, aim_z])
        Rb, tb = syn.camera_pose(cb, aim + rng.normal(0, 40, 3))
        Rt, tt = syn.camera_pose(ct, aim + rng.normal(0, 40, 3))
        R_rel, T_rel = Rt @ Rb.T, tt - Rt @ Rb.T @ tb
        (Kb, Db), (Kt, Dt) = cams[pylon]
        name = f"S{k}:{pylon}"
        # The board-only calibration this setup starts from: biased in scale.
        Kbc, Dbc = syn.calibrated(Kb, Db)
        Ktc, Dtc = syn.calibrated(Kt, Dt)
        for K in (Kbc, Ktc):
            K[0, 0] *= 1 + FOCAL_BIAS
            K[1, 1] *= 1 + FOCAL_BIAS
        R_c = cv2.Rodrigues(rng.normal(0, 3e-3, 3))[0] @ R_rel
        T_c = T_rel * (1 + BASELINE_BIAS) + rng.normal(0, 1.0, 3)
        rigs[name] = bundle.Rig(name, Kbc, Dbc, Ktc, Dtc, R_c, T_c)
        share[(name, 0)], share[(name, 1)] = f"{pylon}-bottom", f"{pylon}-top"
        truth_rel[name] = (R_rel, T_rel)
        station_rigs.append(name)
        # LEDs: the near side of the tree, 20% hidden, 0.3 px noise.
        hidden = rng.random(len(leds)) < 0.2
        facing = (leds[:, :2] @ out[:2]) / np.maximum(np.hypot(leds[:, 0], leds[:, 1]), 1e-6)
        for c, (R, t, K, D) in enumerate(((Rb, tb, Kb, Db), (Rt, tt, Kt, Dt))):
            uv, ok = project(leds, R, t, K, D)
            for i in np.nonzero(ok & ~hidden & (facing > -0.2))[0]:
                rows.append((k, c, int(i), uv[i, 0] + rng.normal(0, 0.3), uv[i, 1] + rng.normal(0, 0.3)))
        # Board poses: 0.6-1.2 m in front of the pylon, tilted up to ~30 degrees.
        mid = (cb + ct) / 2
        view = (Rb[2] + Rt[2]) / 2
        view /= np.linalg.norm(view)
        for p in range(7):
            centre = mid + view * rng.uniform(600, 1200) + rng.normal(0, [60, 60, 120])
            Rbd, _ = syn.camera_pose(centre, mid + rng.normal(0, 250, 3))    # board faces the pylon
            Rbd = Rbd.T                                                         # board -> world
            corners = (board_obj - board_obj.mean(0)) @ Rbd.T + centre
            obj_local = board_obj
            for c, (R, t, K, D) in enumerate(((Rb, tb, Kb, Db), (Rt, tt, Kt, Dt))):
                uv, ok = project(corners, R, t, K, D)
                if ok.sum() >= 30:
                    boards.append(bundle.BoardView(name, f"pose{p}", c, obj_local[ok],
                                                   uv[ok] + rng.normal(0, 0.15, (ok.sum(), 2))))
    return rigs, station_rigs, bundle.Observations.from_rows(rows), boards, share, truth_rel


def similarity(points, truth):
    """Best scale + rigid fit of points to truth: scale, and the shape error after it."""
    keys = sorted(points)
    P = np.array([points[k] for k in keys])
    Q = truth[keys]
    Pc, Qc = P - P.mean(0), Q - Q.mean(0)
    s = np.sqrt((Qc ** 2).sum() / (Pc ** 2).sum())
    R, t, _keep = bundle._robust_kabsch(P * s, Q, inlier_mm=50)
    e = np.linalg.norm(P * s @ R.T + t - Q, axis=1)
    return 1 / s, e


def main():
    leds = syn.make_tree()
    rigs, st, obs, boards, share, truth_rel = build(leds)
    print(f"{len(obs.led)} LED sightings from {len(st)} stations; {len(boards)} board views "
          f"({sum(len(v.uv) for v in boards)} corners); calibrations biased: focal {FOCAL_BIAS:+.0%}, "
          f"baseline {BASELINE_BIAS:+.0%}")
    cases = [
        ("round-1 settings, no boards", dict(refine_rigs=True, rig_prior_mrad=10.0, refine_intrinsics=True,
                                            focal_prior=0.03, centre_prior_px=25.0, k_prior=(0.1, 0.2))),
        ("boards + shared intrinsics + baseline", dict(refine_rigs=True, rig_prior_mrad=30.0, refine_intrinsics=True,
                                                      focal_prior=0.10, centre_prior_px=40.0, k_prior=(0.1, 0.2),
                                                      boards=boards, refine_baseline=True, baseline_prior_mm=40.0,
                                                      share_intrinsics=share)),
    ]
    ok = True
    for label, kw in cases:
        b = bundle.Bundle(rigs, st, obs, **kw)
        res = b.solve()
        scale, e = similarity(res.points, leds)
        bl = [np.linalg.norm(rigs[n].T_rel + res.rig_T_delta[n]) / np.linalg.norm(truth_rel[n][1]) - 1 for n in rigs]
        extra = f", board RMS {res.board_rms_px:.2f} px" if res.board_rms_px is not None else ""
        print(f"\n{label}: LED RMS {res.rms_px:.2f} px{extra}")
        print(f"  map scale {scale - 1:+.2%} vs truth; shape error after scaling median {np.median(e):.1f} mm, "
              f"95% {np.percentile(e, 95):.1f} mm; baselines {np.mean(bl):+.2%} (worst {max(bl, key=abs):+.2%})")
        if boards is kw.get("boards"):
            ok = abs(scale - 1) < 0.003 and np.median(e) < 3.0
    print("\nPASS" if ok else "\nFAIL: boards didn't restore the scale")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
