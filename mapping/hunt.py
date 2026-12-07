"""
Live target hunt: lights the targeted LEDs (targets.py's hunt list) all at
once and shows every camera on the Pi's monitor with each visible target
labelled, so a pylon can be moved and aimed to find clear views through the
branches before a targeted sweep.

Which blob is which LED: the targets blink a code. Each target gets an
8-bit word with exactly four 1s (70 such words); a cycle is one frame with
everything off (background), one with every target on (reference), then
eight frames, the targets whose bit k is set lit in frame k. A blob is
labelled when its brightness in the eight frames spells a valid word. Two
targets merged into one blob, or a camera moved mid-cycle, give a word that
isn't four 1s and are shown as '?'. A label is CONFIRMED (solid) when the
same LED decodes at the same spot two cycles running. One cycle is ~10
frames, about 2-2.5 s at the sweep's 10 fps.

Each label is green when the blob would pass the sweep's own detector (20+
saturated pixels), yellow when it's only a glow (only a re-detection on the
saved frames might use it), and marked x2 when the LED shows as two blobs
(a reflection; the sweep rejects those). The panel lists the targets: which
cameras see each, and whether this placement would fix it - a target that
needs a stereo pair is fixed by 2 cameras, one that needs one more view by 1.

Keys in the window: space/Enter = done (keep this placement), m = toggle
steady (all targets on, no IDs - smooth live view while moving a camera) and
ID cycling, q = quit. Room lights OFF: the cameras run the sweep's exposure.

Usage (on the Pi, at its desktop, venv active, from mapping/):
    python3 hunt.py targets.json --pylon-a 6:2 --pylon-b 0:4
    python3 hunt.py --selftest
"""
import argparse
import json
import os
import struct
import time

os.environ.setdefault("DISPLAY", ":0")

import cv2
import numpy as np

CODES = [c for c in range(256) if bin(c).count("1") == 4]       # 70 words, 4 of 8 bits set
CODE_INDEX = {c: i for i, c in enumerate(CODES)}
BITS = 8
STRONG_LEVEL, STRONG_AREA = 250, 20     # the sweep detector: diff >= 250, 20+ pixels
GLOW_THRESHOLD, MIN_AREA = 30, 3
CONFIRM_PX = 25.0
PANEL_W = 430


# ------------------------------------------------------------------ decoding
def find_blobs(bg, ref):
    """Blobs in (reference - background): [{x, y, mask (bool), strong, area, peak}]."""
    g0 = cv2.cvtColor(bg, cv2.COLOR_BGR2GRAY) if bg.ndim == 3 else bg
    gr = cv2.cvtColor(ref, cv2.COLOR_BGR2GRAY) if ref.ndim == 3 else ref
    d = cv2.subtract(gr, g0)
    _, mask = cv2.threshold(d, GLOW_THRESHOLD, 255, cv2.THRESH_BINARY)
    mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (3, 3)))
    n, labels, stats, cents = cv2.connectedComponentsWithStats(mask, connectivity=8)
    out = []
    for i in range(1, n):
        area = int(stats[i, cv2.CC_STAT_AREA])
        if area < MIN_AREA:
            continue
        x0, y0, w, h = (int(stats[i, k]) for k in (cv2.CC_STAT_LEFT, cv2.CC_STAT_TOP,
                                                     cv2.CC_STAT_WIDTH, cv2.CC_STAT_HEIGHT))
        sl = (slice(y0, y0 + h), slice(x0, x0 + w))
        m = labels[sl] == i
        dd = d[sl]
        out.append({"x": float(cents[i][0]), "y": float(cents[i][1]), "box": sl, "m": m, "area": area,
                    "peak": int(dd[m].max()), "strong": int((dd[m] >= STRONG_LEVEL).sum()) >= STRONG_AREA})
    return out


def decode(bg, ref, bit_frames):
    """Labels for the blobs of one camera's cycle: [{x, y, code index or None, strong}]."""
    gray = lambda f: cv2.cvtColor(f, cv2.COLOR_BGR2GRAY) if f.ndim == 3 else f
    g0 = gray(bg).astype(np.int32)
    gr = gray(ref).astype(np.int32)
    gb = [gray(f).astype(np.int32) for f in bit_frames]
    out = []
    for b in find_blobs(bg, ref):
        sl, m = b["box"], b["m"]
        base = g0[sl][m]
        s_ref = np.clip(gr[sl][m] - base, 0, None).sum()
        # A lit bit carries ~all of the reference light, an unlit one ~none. In
        # between means two targets share the blob (or the camera moved): invalid.
        word, mixed = 0, False
        for k, f in enumerate(gb):
            frac = np.clip(f[sl][m] - base, 0, None).sum() / max(s_ref, 1)
            if frac > 0.7:
                word |= 1 << k
            elif frac > 0.3:
                mixed = True
        out.append({"x": b["x"], "y": b["y"], "id": None if mixed else CODE_INDEX.get(word), "word": word,
                    "strong": b["strong"], "area": b["area"]})
    return out


def selftest():
    """Synthetic frames: 12 targets as blobs (one dim, one pair merged, one with a
    reflection), decoded from the code frames."""
    rng = np.random.default_rng(1)
    H, W = 680, 1208
    pos = {i: (rng.uniform(40, W - 40), rng.uniform(40, H - 40)) for i in range(12)}
    pos[11] = (pos[10][0] + 4, pos[10][1] + 3)         # merged with 10
    bright = {i: 255 for i in pos}
    bright[3] = 70                                      # a glow through the branches
    extra = {5: (100.0, 100.0)}                         # a reflection of 5

    def frame(lit):
        img = rng.normal(3, 0.7, (H, W)).clip(0, 255)    # a dark room
        yy, xx = np.mgrid[0:H, 0:W]
        for i in lit:
            for (x, y) in [pos[i]] + ([extra[i]] if i in extra else []):
                img += bright[i] * 1.6 * np.exp(-((xx - x) ** 2 + (yy - y) ** 2) / (2 * 3.0 ** 2))
        return img.clip(0, 255).astype(np.uint8)

    bg = frame([])
    ref = frame(pos)
    bits = [frame([i for i in pos if CODES[i] >> k & 1]) for k in range(BITS)]
    got = decode(bg, ref, bits)
    ids = sorted(g["id"] for g in got if g["id"] is not None)
    bad = [g for g in got if g["id"] is None]
    expect = sorted(list(range(10)) + [5])              # 10/11 merge -> '?'; 5 twice
    print(f"decoded {ids}; {len(bad)} invalid word(s) {[bin(g['word']) for g in bad]}")
    strong = sorted({g["id"] for g in got if g["strong"] and g["id"] is not None})
    print(f"strong: {strong} (3 is the glow)")
    ok = ids == expect and len(bad) == 1 and strong == [i for i in range(10) if i != 3]
    print("PASS" if ok else f"FAIL (expected {expect} + one invalid)")
    return ok


# ------------------------------------------------------------------ tree
class Tree:
    """LED writes over the USB serial link (the sweep's link), without the
    per-message printing of neotree_serial.

    The firmware takes whatever one USB read holds as ONE message
    (serial_read_buffer), so two messages written back to back can merge and
    the second is lost. So each state is set explicitly - every target lit or
    off - in COLOR_GROUP_RGB_UPDATE messages of up to 12 LEDs, a few ms apart.
    The firmware echoes every byte it gets; that's drained here."""

    GAP_S = 0.008

    def __init__(self, targets, port="/dev/ttyACM0"):
        import serial
        self.targets = list(targets)
        self.ser = serial.Serial(port, 115200, timeout=1)
        time.sleep(0.25)
        self._write(struct.pack("<BBBB", 3, 0, 0, 0))                      # everything off once
        time.sleep(0.05)

    def _write(self, data):
        self.ser.write(data)
        self.ser.flush()
        time.sleep(self.GAP_S)
        self.ser.reset_input_buffer()

    def show(self, leds, level=255):
        on = set(leds)
        for k in range(0, len(self.targets), 12):
            chunk = self.targets[k:k + 12]
            self._write(struct.pack("<BB", 2, len(chunk)) + b"".join(
                struct.pack("<HBBB", l, *((level,) * 3 if l in on else (0, 0, 0))) for l in chunk))

    def close(self):
        try:
            self.ser.write(struct.pack("<BBBB", 3, 0, 0, 0))
            self.ser.flush()
            self.ser.close()
        except Exception:
            pass


def check_tree(host="192.168.0.213"):
    """Serial writes land on the Canvas: warn if the tree is off or running something else."""
    try:
        import neotree_net
        status = neotree_net.connect(host, timeout=3.0).get_status()
    except Exception as e:
        print(f"WARNING: couldn't check the tree over WiFi ({e}): it must be on, showing just Colors")
        return
    modes = [s.get("mode") for s in status.get("scene", {}).get("slots", []) if s.get("mode")]
    if not status.get("lights_on", True) or modes != ["canvas"] or status.get("scene", {}).get("show"):
        print(f"*** WARNING: the tree isn't ready for the hunt (lights_on={status.get('lights_on')}, "
              f"scene {modes}) - set the lights on and the scene to just Colors in the app ***")


# ------------------------------------------------------------------ the live view
def short_where(t):
    w = t.get("where", "")
    return w.replace(" cm", "").replace("toward ", "> ").replace("between ", "")


def run_hunt(cam_ids, cam_labels, targets_path, poll=None, focus=30, log_dir=None, exposure=666, gain=255,
             fps=10, width=1208, height=680):
    """The hunt view until done (True) or quit (False). cam_labels like
    ['A top', 'A bottom', 'B top', 'B bottom'], in the order of cam_ids."""
    import neotree_camera as neocam
    import session_preview as pv

    spec = json.load(open(targets_path))
    hunt = spec["hunt"][:len(CODES)]
    leds = [t["led"] for t in hunt]
    check_tree()
    caps = neocam.initialize_video_capture(cam_ids)
    if caps is None:
        print("Couldn't open the cameras for the hunt view.")
        return None
    neocam.set_camera_settings(caps, width=width, height=height, exposure=exposure, gain=gain, fps=fps, focus=focus)
    neocam.drain_for(caps, 0.3)
    tree = Tree(leds)
    pylon_of = [lab.split()[0] for lab in cam_labels]
    states = ["bg", "ref"] + [k for k in range(BITS)]
    lit = {"bg": [], "ref": leds}
    lit.update({k: [leds[i] for i in range(len(leds)) if CODES[i] >> k & 1] for k in range(BITS)})
    last = [None] * len(caps)            # latest frame per camera, for the display
    cycle = [dict() for _ in caps]       # this cycle's frames per camera
    prev = [[] for _ in caps]            # the previous cycle's decode, for confirming
    shown = [[] for _ in caps]           # labels on screen: decoded blobs with 'ok' (confirmed)
    seen = {}                            # led -> {camera index: strong?} from the latest confirmed decode
    steady = False
    t_cycle, cycle_s = time.time(), 0.0
    result = None

    def decorate(i, view, raw_w):
        for g in shown[i]:
            if g["id"] is None:
                x, y = pv.to_view(g["x"], g["y"], raw_w)
                cv2.putText(view, "?", (x + 4, y - 4), cv2.FONT_HERSHEY_SIMPLEX, 0.45, (0, 0, 255), 1, cv2.LINE_AA)
                continue
            led = leds[g["id"]]
            col = (0, 230, 0) if g["strong"] else (0, 220, 255)
            x, y = pv.to_view(g["x"], g["y"], raw_w)
            cv2.circle(view, (x, y), 7, col, 2 if g["ok"] else 1)
            twice = sum(1 for h in shown[i] if h["id"] == g["id"]) > 1
            cv2.putText(view, f"{led}{' x2' if twice else ''}", (x + 8, y - 6), cv2.FONT_HERSHEY_SIMPLEX,
                        0.5 if g["ok"] else 0.42, col, 2 if g["ok"] else 1, cv2.LINE_AA)
        n = sum(1 for g in shown[i] if g["ok"] and g["id"] is not None)
        cv2.rectangle(view, (0, view.shape[0] - 26), (view.shape[1], view.shape[0]), (0, 0, 0), -1)
        cv2.putText(view, f"{n} targets", (6, view.shape[0] - 8), cv2.FONT_HERSHEY_SIMPLEX, 0.55,
                    (255, 255, 255), 1, cv2.LINE_AA)

    def panel(h):
        img = np.full((h, PANEL_W, 3), 24, np.uint8)
        fixed = strong_fixed = 0
        rows = []
        for t in hunt:
            cams = seen.get(t["led"], {})
            ok = len(cams) >= t["need"]
            ok_strong = sum(cams.values()) >= t["need"]
            fixed += ok
            strong_fixed += ok_strong
            rows.append((t, cams, ok, ok_strong))
        y = 22
        cv2.putText(img, f"fixes {fixed}/{len(hunt)} ({strong_fixed} with strong blobs)", (8, y),
                    cv2.FONT_HERSHEY_SIMPLEX, 0.55, (255, 255, 255), 1, cv2.LINE_AA)
        y += 18
        cv2.putText(img, "LED need  " + " ".join(l.replace(" top", "t").replace(" bottom", "b") for l in cam_labels)
                    + "   where (z, r cm)", (8, y), cv2.FONT_HERSHEY_SIMPLEX, 0.38, (180, 180, 180), 1, cv2.LINE_AA)
        line_h = max(11, min(16, (h - y - 8) // max(1, len(rows))))
        for t, cams, ok, ok_strong in rows:
            y += line_h
            col = (0, 230, 0) if ok_strong else (0, 220, 255) if ok else (170, 170, 170)
            marks = " ".join(("#" if cams[c] else "o") if c in cams else "." for c in range(len(caps)))
            cv2.putText(img, f"{t['led']:4d}  {t['need']}   {marks}   {short_where(t)[:34]}", (8, y),
                        cv2.FONT_HERSHEY_SIMPLEX, 0.38, col, 1, cv2.LINE_AA)
        return img, fixed, strong_fixed

    try:
        k = 0
        while result is None:
            state = "ref" if steady else states[k]
            tree.show(lit[state])
            t_cmd = neocam.now_ms()          # after the last write: 130 ms from there
            neocam.wait_fresh(caps, t_cmd, 130.0, max_duration_s=1.0)
            frames = [neocam.capture_frame(c) for c in caps]
            for i, f in enumerate(frames):
                if f is not None:
                    last[i] = f
                    cycle[i][state] = f
            if not steady:
                k += 1
                if k == len(states):
                    k = 0
                    now = time.time()
                    cycle_s, t_cycle = now - t_cycle, now
                    seen = {}
                    for i in range(len(caps)):
                        c = cycle[i]
                        if not all(s in c for s in states):
                            shown[i] = []
                            continue
                        got = decode(c["bg"], c["ref"], [c[b] for b in range(BITS)])
                        for g in got:
                            g["ok"] = g["id"] is not None and any(
                                p["id"] == g["id"] and np.hypot(p["x"] - g["x"], p["y"] - g["y"]) < CONFIRM_PX
                                for p in prev[i])
                            if g["ok"]:
                                led = leds[g["id"]]
                                seen.setdefault(led, {})[i] = seen.get(led, {}).get(i, False) or g["strong"]
                        prev[i] = got
                        shown[i] = got
                        cycle[i] = {}
            img = pv.tile(last, cam_labels, decorate)
            side, fixed, strong_fixed = panel(img.shape[0])
            img = cv2.hconcat([img, side])
            mode = "STEADY (m = ID labels)" if steady else f"ID cycle {cycle_s:.1f}s (m = steady)"
            key = pv.show(img, f"HUNT - {mode} - fixes {fixed}/{len(hunt)} - space = keep this placement, q = quit")
            line = poll() if poll else None
            if key == ord("q") or (line is not None and line.strip() == "q"):
                result = False
            elif key == ord("m") or (line is not None and line.strip() == "m"):
                steady = not steady
                k = 0
                cycle = [dict() for _ in caps]
            elif key in (ord(" "), 13) or (line is not None):
                result = True
    finally:
        tree.close()
        for c in caps:
            c.release()
        pv.close()
    if log_dir:
        os.makedirs(log_dir, exist_ok=True)
        path = os.path.join(log_dir, f"hunt_{time.strftime('%Y%m%d_%H%M%S')}.json")
        json.dump({"targets": targets_path, "cameras": dict(zip(cam_labels, cam_ids)), "kept": bool(result),
                   "seen": {str(l): {cam_labels[i]: ("strong" if s else "glow") for i, s in c.items()}
                            for l, c in seen.items()},
                   "fixed": [t["led"] for t in hunt if len(seen.get(t["led"], {})) >= t["need"]]},
                  open(path, "w"), indent=1)
        print(f"hunt log: {path}")
    fixed = [t["led"] for t in hunt if len(seen.get(t["led"], {})) >= t["need"]]
    print(f"this placement fixes {len(fixed)}/{len(hunt)} hunted targets: {' '.join(map(str, fixed))}")
    return result


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("targets", nargs="?", default="targets.json")
    p.add_argument("--pylon-a", default="6:2", metavar="TOP:BOTTOM")
    p.add_argument("--pylon-b", default="0:4", metavar="TOP:BOTTOM", help="'' for pylon A only")
    p.add_argument("--focus", type=int, default=30)
    p.add_argument("--selftest", action="store_true", help="decode synthetic frames; no cameras or tree")
    args = p.parse_args()
    if args.selftest:
        raise SystemExit(0 if selftest() else 1)
    import neotree_camera as neocam
    ids, labels = [], []
    for name, spec in (("A", args.pylon_a), ("B", args.pylon_b)):
        if spec:
            top, bottom = (int(v) for v in spec.split(":"))
            ids += [top, bottom]
            labels += [f"{name} top", f"{name} bottom"]
    for i, l in zip(ids, labels):
        print(f"{l}: camera {i} (serial {neocam.camera_identity(i)['serial']})")
    run_hunt(ids, labels, args.targets, focus=args.focus, log_dir=os.path.join(os.path.dirname(
        os.path.abspath(__file__)), "hunt_logs"))


if __name__ == "__main__":
    main()
