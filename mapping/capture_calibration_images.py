"""
Captures ChArUco board images from every camera at once, for both
per-camera intrinsics (calibrate_intrinsics.py: focal length, principal
point, distortion) and each pylon's stereo pair (calibrate_stereo.py: the
top camera's true pose relative to the bottom one) - one session covers
all of it.

Walk the board around the space the cameras see (between the pylons and
the tree, and at the tree itself). A pose is saved whenever at least one
camera sees the board held STILL (the same corners, moving under a pixel,
for several frames running) somewhere it hasn't already captured it; the
frames of every camera that sees it still at that moment are saved
together, so poses seen by both cameras of a pylon feed the stereo fit.

The tree is the status light, so you can watch it instead of a screen:
    dim blue    - no camera sees the board
    amber       - seen; hold still
    purple      - seen and still, but already captured there: move it
    green flash - captured
    white       - every camera has enough poses, all over its view: done
(It uses the Solid mode in the top slot, removed at the end - the scene
underneath is untouched.)

Settings that change a camera's geometry are fixed to what the sweeps use:
the resolution (1280x720 - the sweeps ask for 1208x680 and the driver
gives 1280x720) and manual focus (30). Exposure and gain don't change the
geometry, so they're set for a lit room (auto exposure by default).

Cameras are recorded by their USB serial number, so the calibration
follows the physical camera whatever /dev/video number it gets.

Usage (on the Pi, venv active, from mapping/):
    python3 capture_calibration_images.py --out-dir calib_images/session1
Defaults: cameras 0 2 4 6, pylons A = 0 top / 2 bottom and B = 4 top /
6 bottom (as in the sweeps), 30 poses per camera covering a 3x3 grid of
its view. Ctrl-C stops early; what's captured is kept.
"""
import argparse
import json
import os
import sys
import time

import cv2
import numpy as np

import calibration_board as calib
import neotree_camera as neocam

GRID = 3                  # coverage cells per image axis
STILL_PX = 0.8            # mean corner movement between polls that still counts as still
NEW_POSE_PX = 60.0        # mean corner shift from every earlier capture that makes a pose new


camera_identity = neocam.camera_identity


def detect(detector, frame):
    """{corner id: (x, y)} for a usable detection, else {}."""
    if frame is None:
        return {}
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    corners, ids, _mc, _mi = detector.detectBoard(gray)
    if ids is None or len(ids) < calib.MIN_CORNERS_FOR_CAPTURE:
        return {}
    return {int(i): tuple(c.ravel()) for i, c in zip(ids.flatten(), corners)}


def mean_shift(a, b):
    """Mean movement of the corners two detections share (inf if they share few)."""
    common = set(a) & set(b)
    if not common or len(common) < min(len(a), len(b)) * 0.5:
        return float("inf")
    return float(np.mean([np.hypot(a[i][0] - b[i][0], a[i][1] - b[i][1]) for i in common]))


class CameraState:
    def __init__(self, info, width, height):
        self.info = info
        self.width = width
        self.height = height
        self.last = {}
        self.still_polls = 0
        self.captured = []            # detections saved as new poses
        self.cells = set()
        self.sizes = []

    def update(self, det):
        if not det:
            self.last, self.still_polls = {}, 0
            return
        self.still_polls = self.still_polls + 1 if self.last and mean_shift(det, self.last) < STILL_PX else 0
        self.last = det

    def classify(self, stable_needed):
        """'none', 'moving', 'still-old' (already captured there) or 'still-new'."""
        if not self.last:
            return "none"
        if self.still_polls < stable_needed:
            return "moving"
        if all(mean_shift(self.last, c) > NEW_POSE_PX for c in self.captured):
            return "still-new"
        return "still-old"

    def record(self, det):
        self.captured.append(det)
        pts = np.array(list(det.values()), dtype=np.float32)
        for x, y in pts:
            self.cells.add((min(int(x / self.width * GRID), GRID - 1), min(int(y / self.height * GRID), GRID - 1)))
        self.sizes.append(float(np.sqrt(cv2.contourArea(cv2.convexHull(pts)))))

    def missing_cells(self):
        """Uncovered cells, named as the camera sees the world: the cameras are
        mounted portrait - raw image +x is up, +y the camera's right
        (pylon_geometry.CameraModel.ray_direction)."""
        names = []
        for cx in range(GRID):
            for cy in range(GRID):
                if (cx, cy) not in self.cells:
                    vert = ["low", "middle-height", "high"][cx]
                    horiz = ["to the camera's left", "in the centre", "to the camera's right"][cy]
                    names.append(f"{vert} {horiz}")
        return names

    def done(self, target, quick=False):
        if quick:   # a station check: just enough poses
            return len(self.captured) >= target
        spread = max(self.sizes) / min(self.sizes) if self.sizes else 0
        return len(self.captured) >= target and len(self.cells) == GRID * GRID and spread >= 1.5


class TreeLight:
    """The tree as a status light: Solid mode in the top slot."""
    COLORS = {"none": (0, 0, 60), "moving": (255, 120, 0), "still-old": (140, 0, 200),
              "capture": (0, 255, 0), "done": (255, 255, 255)}

    def __init__(self, host):
        self.t = None
        self.current = None
        self.slot = 3
        if not host:
            return
        try:
            sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
            import neotree_net as nn
            self.t = nn.connect(host, timeout=5)
            modes = [m["id"] for m in self.t.describe()["modes"]]
            self.t.set_lights(True)
            self.t.set_slot(self.slot, modes.index("solid"), fade=False)
            time.sleep(0.2)
        except Exception as e:   # the light is a nicety: capture works without it
            print(f"(tree status light unavailable: {e})")
            self.t = None

    def show(self, state):
        if self.t is None or state == self.current:
            return
        self.current = state
        try:
            self.t.set_param(self.slot, 0, rgb=self.COLORS[state])
        except Exception as e:
            print(f"(tree status light lost: {e})")
            self.t = None

    def close(self):
        if self.t is not None:
            try:
                self.t.set_slot(self.slot, None, fade=True)
                self.t.close()
            except Exception:
                pass


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--out-dir', required=True)
    parser.add_argument('--cameras', type=int, nargs='+', default=[0, 2, 4, 6])
    parser.add_argument('--pylon', action='append', default=None, metavar="NAME:TOP:BOTTOM",
                        help="a stereo pair by camera id; default A:0:2 and B:4:6 (as in the sweeps)")
    parser.add_argument('--width', type=int, default=1280)
    parser.add_argument('--height', type=int, default=720)
    parser.add_argument('--focus', type=int, default=30, help="manual focus - must match the sweeps "
                        "this calibrates (find it with board_check.py focus)")
    parser.add_argument('--setup', default=None,
                        help="the rig setup this session calibrates (e.g. phase1): each pylon's stereo is "
                             "stored per setup, since re-aiming the cameras changes it")
    parser.add_argument('--exposure', default="auto", help="'auto' or a manual value (V4L2 100us units)")
    parser.add_argument('--gain', type=int, default=64)
    parser.add_argument('--target', type=int, default=30, help="new poses per camera")
    parser.add_argument('--quick', action='store_true',
                        help="stop at --target poses without requiring coverage of the whole view "
                             "(for check_station.py)")
    parser.add_argument('--shared-target', type=int, default=None,
                        help="stop once every pylon has this many poses that BOTH its cameras saw held "
                             "still together (for its stereo fit), instead of --target per camera")
    parser.add_argument('--still-frames', type=int, default=1,
                        help="frames kept per camera at each pose (the first is the one the calibration "
                             "reads; the rest, pose###_<serial>_f<k>.png, are for averaging later)")
    parser.add_argument('--preview', action=argparse.BooleanOptionalAction, default=True,
                        help="live view of every camera on the Pi's display, with the detected corners")
    parser.add_argument('--stable-polls', type=int, default=3)
    parser.add_argument('--max-minutes', type=float, default=40)
    parser.add_argument('--tree', default="192.168.0.213", help="the tree, for the status light ('' for none)")
    args = parser.parse_args()

    pylons = args.pylon or ["A:0:2", "B:4:6"]
    os.makedirs(args.out_dir, exist_ok=True)
    infos = [camera_identity(c) for c in args.cameras]
    for info in infos:
        print(f"camera {info['id']}: {info['model']} serial {info['serial']} ({info['usb_path']})")
    by_id = {info["id"]: info for info in infos}

    caps = neocam.initialize_video_capture(args.cameras)
    if caps is None:
        return
    manual = args.exposure != "auto"
    neocam.set_camera_settings(caps, args.width, args.height, exposure=int(args.exposure) if manual else 666,
                               gain=args.gain, focus=args.focus, fps=30)
    if not manual:
        for cap in caps:
            cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 3)   # aperture priority: exposure follows the room
    neocam.drain_for(caps, 1.0)
    sizes = {(int(c.get(cv2.CAP_PROP_FRAME_WIDTH)), int(c.get(cv2.CAP_PROP_FRAME_HEIGHT))) for c in caps}
    if sizes != {(args.width, args.height)}:
        print(f"ERROR: cameras gave {sizes}, not {args.width}x{args.height} - the calibration wouldn't match")
        for cap in caps:
            cap.release()
        return

    manifest_path = os.path.join(args.out_dir, "manifest.json")
    manifest = {
        "resolution": [args.width, args.height], "focus": args.focus, "setup": args.setup,
        "cameras": infos,
        "pylons": [{"name": n, "top": by_id[int(t)]["serial"], "bottom": by_id[int(b)]["serial"]}
                   for n, t, b in (p.split(":") for p in pylons)],
        "poses": [],
        # Every camera's frame is kept at every pose, lossless, so the board
        # can be re-detected later with other settings ("saved" = the cameras
        # that saw it held still, which the calibration uses).
        "image_ext": ".png",
    }

    detector = calib.make_detector()
    states = [CameraState(info, args.width, args.height) for info in infos]
    pylon_pairs = [(p["name"], p["top"], p["bottom"]) for p in manifest["pylons"]]
    shared = {name: 0 for name, _t, _b in pylon_pairs}
    preview = None
    if args.preview:
        try:
            import session_preview as preview
        except Exception as e:
            print(f"(no preview: {e})")
    role = {}
    for name, t, b in pylon_pairs:
        role[t], role[b] = f"{name} top", f"{name} bottom"
    STATE_COLORS = {"none": (90, 90, 90), "moving": (0, 160, 255), "still-old": (200, 0, 140),
                    "still-new": (0, 255, 0)}

    def all_done():
        if args.shared_target is not None:
            return all(n >= args.shared_target for n in shared.values())
        return all(s.done(args.target, args.quick) for s in states)
    light = TreeLight(args.tree)
    if args.shared_target is not None:
        print(f"\nHold the board still where BOTH cameras of the pylon see it (a new spot or tilt for each "
              f"extra pose). Target: {args.shared_target} shared pose(s) per pylon.\n")
    else:
        print(f"\nWalk the board around what the cameras see; hold still to capture. "
              f"Target: {args.target} poses per camera over its whole view.\n")
    t_end = time.time() + args.max_minutes * 60
    try:
        while time.time() < t_end:
            neocam.drain_until_live(caps, max_duration_s=0.3)
            frames = [neocam.capture_frame(c) for c in caps]
            dets = [detect(detector, f) for f in frames]
            for s, d in zip(states, dets):
                s.update(d)
            kinds = [s.classify(args.stable_polls) for s in states]
            if preview:
                def decorate(i, view, raw_w, dets=dets, kinds=kinds):
                    color = STATE_COLORS.get(kinds[i], (255, 255, 255))
                    for (x, y) in dets[i].values():
                        cv2.circle(view, preview.to_view(x, y, raw_w), 2, color, -1)
                    cv2.putText(view, f"{kinds[i]}  poses {len(states[i].captured)}", (6, view.shape[0] - 10),
                                cv2.FONT_HERSHEY_SIMPLEX, 0.5, color, 1, cv2.LINE_AA)
                labels = [f"{role.get(s.info['serial'], '?')} (cam{s.info['id']})" for s in states]
                banner = "shared poses: " + ", ".join(f"pylon {n} {c}" for n, c in shared.items()) + \
                    (f" / {args.shared_target}" if args.shared_target else "") + "   (q = finish)"
                if preview.show(preview.tile(frames, labels, decorate), banner) == ord("q"):
                    print("\nFinished from the preview window.")
                    break

            if any(k == "still-new" for k in kinds):
                pose = len(manifest["poses"])
                saved, new = [], []
                for s, f, d, k in zip(states, frames, dets, kinds):
                    if f is not None:
                        cv2.imwrite(os.path.join(args.out_dir, f"pose{pose:03d}_{s.info['serial']}.png"), f,
                                    [cv2.IMWRITE_PNG_COMPRESSION, 1])
                    if k in ("still-new", "still-old"):
                        saved.append(s.info["serial"])
                        if k == "still-new":
                            s.record(d)
                            new.append(s.info["serial"])
                for k in range(1, args.still_frames):
                    for s, c in zip(states, caps):
                        f2 = neocam.capture_frame(c)
                        if f2 is not None and s.info["serial"] in saved:
                            cv2.imwrite(os.path.join(args.out_dir, f"pose{pose:03d}_{s.info['serial']}_f{k}.png"),
                                        f2, [cv2.IMWRITE_PNG_COMPRESSION, 1])
                manifest["poses"].append({"pose": pose, "saved": saved, "new": new})
                for name, t, b in pylon_pairs:
                    if t in saved and b in saved:
                        shared[name] += 1
                with open(manifest_path, "w") as fh:
                    json.dump(manifest, fh, indent=2)
                light.show("capture")
                summary = ", ".join(f"cam{s.info['id']} {len(s.captured)}" for s in states)
                both = ", ".join(f"{n} {c}" for n, c in shared.items())
                print(f"pose {pose}: saved {len(saved)} camera(s) - totals: {summary} - "
                      f"shared per pylon: {both}", flush=True)
                for s in states:
                    if s.info["serial"] in new and not s.done(args.target, args.quick):
                        gaps = s.missing_cells()
                        if gaps:
                            print(f"    cam{s.info['id']} still needs: {', '.join(gaps)}", flush=True)
                time.sleep(0.6)
                for s in states:
                    s.still_polls = 0   # the next pose needs a fresh hold
                continue

            if all_done():
                light.show("done")
                print("\nEvery camera has its poses. Done.")
                time.sleep(2)
                break
            light.show("still-old" if "still-old" in kinds else "moving" if "moving" in kinds else "none")
    except KeyboardInterrupt:
        print("\nStopped.")
    finally:
        for cap in caps:
            cap.release()
        light.close()
        if preview:
            preview.close()

    print(f"\n{len(manifest['poses'])} poses saved in {args.out_dir}")
    print("shared poses (both cameras of a pylon): " + ", ".join(f"pylon {n} {c}" for n, c in shared.items()))
    for s in states:
        spread = max(s.sizes) / min(s.sizes) if s.sizes else 0
        print(f"  cam{s.info['id']} ({s.info['serial']}): {len(s.captured)} poses, "
              f"{len(s.cells)}/{GRID * GRID} cells, near/far size ratio {spread:.1f}")


if __name__ == "__main__":
    main()
