"""
Walks the whole mapping session (docs/CALIBRATION.md, "Before the tree is
decorated"), one station pair at a time. Neighbouring stations are paired
(S1+S2, S3+S4, S5+S6, 60 degrees apart) and the cameras are re-aimed for
each pair, so each pair is its own setup, e.g. p2_S1S2:

  1. AIM    - a live, upright view of all four cameras on the Pi's display,
              with crosshairs. Place the pylons, aim, then Enter in the
              terminal (or space in the window).
  2. BOARD  - room lights ON. Two placements: the board where BOTH cameras
              of pylon A see it, held still, then the same for pylon B
              (capture_calibration_images.py with a live view; one folder per
              placement, 5 frames per camera kept as PNG). Another placement
              per pylon is offered each time.
  3. SWEEP  - room lights OFF, out of the cameras' view. capture_sweep.py with
              this pair's setup, stations, focus and LED range. Every frame is
              kept; the dim pass is on.
Don't touch the cameras between 2 and 3.

Phase 2 (whole tree, 2.3 m) runs first, then phase 1 (top, 1.1 m), which
starts with the focus finder (board_check.py focus).

Usage (on the Pi, at its desktop, venv active, from mapping/):
    python3 mapping_session.py
    python3 mapping_session.py --start-at p1_S3S4          # resume
    python3 mapping_session.py --phases 1 --phase1-focus 60  # just phase 1
    python3 mapping_session.py --targeted targets.json       # targeted placements:
        # HUNT (hunt.py live target view), BOARD, SWEEP of targets + anchors only
"""
import argparse
import json
import os
import re
import subprocess
import sys

os.environ.setdefault("DISPLAY", ":0")

import cv2

import neotree_camera as neocam

HERE = os.path.dirname(os.path.abspath(__file__))
CAMS = {"A_top": 0, "A_bottom": 2, "B_top": 4, "B_bottom": 6}
PAIRS = [("S1", "S2"), ("S3", "S4"), ("S5", "S6")]
PHASES = {
    "2": {"name": "phase 2 - the whole tree", "standoff": "2.3 m",
          "cameras": "bottom camera ~0.65 m, top ~1.25 m, both tilted ~7 deg toward the trunk at 0.94 m high",
          "aim": "crosshairs on the trunk at about 0.94 m high", "leds": (0, 1000)},
    "1": {"name": "phase 1 - the top section", "standoff": "1.1 m",
          "cameras": "bottom camera ~1.30 m, top ~1.90 m, both tilted ~15 deg toward the trunk at 1.6 m high",
          "aim": "crosshairs on the trunk at about 1.6 m high", "leds": (500, 500)},
}


class Control:
    """Answers from a file instead of the keyboard (--control), for a Pi with
    only a monitor: each line appended to the file answers the next prompt
    (an empty line = Enter / the default), e.g. from another machine:
        ssh treepi 'echo >> ~/workspace/neotree/mapping/session_control.txt'
        ssh treepi 'echo r >> ~/workspace/neotree/mapping/session_control.txt'"""

    def __init__(self, path):
        self.path = path
        open(path, "w").close()
        self.pos = 0
        self.pending = []

    def _read(self):
        with open(self.path, "rb") as f:
            f.seek(self.pos)
            data = f.read()
        if b"\n" in data:
            complete = data[:data.rindex(b"\n") + 1]
            self.pos += len(complete)
            self.pending += complete.decode().split("\n")[:-1]

    def poll(self):
        """The next answer if one is waiting, else None."""
        self._read()
        return self.pending.pop(0) if self.pending else None

    def wait(self):
        import time
        while True:
            line = self.poll()
            if line is not None:
                return line
            time.sleep(0.2)


CONTROL = None


def ask(prompt, default=""):
    if CONTROL:
        print(prompt + "  [waiting for Claude]", end="", flush=True)
        answer = CONTROL.wait().strip()
        print(f"  -> {answer or '(Enter)'}", flush=True)
        return answer or default
    try:
        answer = input(prompt).strip()
    except EOFError:
        answer = ""
    return answer or default


def run(args):
    print("\n$ " + " ".join(args[1:]) + "\n", flush=True)
    return subprocess.run(args, cwd=HERE, stdin=subprocess.DEVNULL if CONTROL else None).returncode


def aim_preview(phase, a, b, focus):
    """Live upright view of all four cameras until Enter/space (True) or q (False)."""
    caps = neocam.initialize_video_capture(list(CAMS.values()))
    if caps is None:
        print("Couldn't open the cameras for the preview.")
        return ask("Continue without it? [Y/n]: ", "y").lower() != "n"
    import session_preview as pv
    for cap in caps:
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        cap.set(cv2.CAP_PROP_FPS, 30)
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 3)     # room light, not the sweep's settings
        cap.set(cv2.CAP_PROP_AUTOFOCUS, 0)
        cap.set(cv2.CAP_PROP_FOCUS, focus)
    labels = [f"pylon A top ({a})", f"pylon A bottom ({a})", f"pylon B top ({b})", f"pylon B bottom ({b})"]
    banner = f"AIM: {PHASES[phase]['aim']}  -  space = aimed, q = stop the session"
    print(f"Aim preview open on the display. {PHASES[phase]['aim']}. Space when done (q stops).")
    ok = None
    try:
        while ok is None:
            frames = [neocam.capture_frame(c) for c in caps]
            key = pv.show(pv.tile(frames, labels, pv.crosshair), banner)
            line = CONTROL.poll() if CONTROL else None
            if key == ord("q") or (line is not None and line.strip() == "q"):
                ok = False
            elif key in (ord(" "), 13) or line is not None:
                ok = True
    finally:
        for cap in caps:
            cap.release()
        pv.close()
    return ok


def live_ask(prompt, cams, labels, focus, default=""):
    """ask() with a live view of `cams` on the display while waiting - with the
    ChArUco corners each camera detects marked, and whether it sees the board -
    so the board can be positioned by watching the monitor."""
    caps = neocam.initialize_video_capture(cams)
    if caps is None:
        print("(couldn't open the cameras for the live view)")
        return ask(prompt, default)
    import calibration_board as calib
    import session_preview as pv
    detector = calib.make_detector()
    for cap in caps:
        cap.set(cv2.CAP_PROP_FOURCC, cv2.VideoWriter_fourcc(*"MJPG"))
        cap.set(cv2.CAP_PROP_FRAME_WIDTH, 1280)
        cap.set(cv2.CAP_PROP_FRAME_HEIGHT, 720)
        cap.set(cv2.CAP_PROP_FPS, 30)
        cap.set(cv2.CAP_PROP_AUTO_EXPOSURE, 3)
        cap.set(cv2.CAP_PROP_AUTOFOCUS, 0)
        cap.set(cv2.CAP_PROP_FOCUS, focus)
    print(prompt + ("  [waiting for Claude]" if CONTROL else "  [Enter/space in the camera window]"),
          end="", flush=True)
    answer = None
    try:
        while answer is None:
            frames = [neocam.capture_frame(c) for c in caps]
            found = []
            for f in frames:
                pts = []
                if f is not None:
                    corners, ids, _a, _b = detector.detectBoard(cv2.cvtColor(f, cv2.COLOR_BGR2GRAY))
                    if ids is not None:
                        pts = [tuple(c.ravel()) for c in corners]
                found.append(pts)

            def decorate(i, view, raw_w):
                pv.crosshair(i, view, raw_w)
                ok = len(found[i]) >= calib.MIN_CORNERS_FOR_CAPTURE
                color = (0, 255, 0) if ok else (0, 160, 255) if found[i] else (0, 0, 255)
                for (x, y) in found[i]:
                    cv2.circle(view, pv.to_view(x, y, raw_w), 2, color, -1)
                text = f"BOARD SEEN ({len(found[i])} corners)" if ok else \
                    f"partly seen ({len(found[i])})" if found[i] else "no board"
                cv2.rectangle(view, (0, view.shape[0] - 30), (view.shape[1], view.shape[0]), (0, 0, 0), -1)
                cv2.putText(view, text, (6, view.shape[0] - 9), cv2.FONT_HERSHEY_SIMPLEX, 0.6, color, 2, cv2.LINE_AA)

            key = pv.show(pv.tile(frames, labels, decorate), "POSITION THE BOARD - both views need 'BOARD SEEN'")
            line = CONTROL.poll() if CONTROL else None
            if line is not None:
                answer = line.strip()
            elif key in (ord(" "), 13):
                answer = ""
            elif key != 255 and chr(key).isalpha():
                answer = chr(key)
    finally:
        for cap in caps:
            cap.release()
        pv.close()
    print(f"  -> {answer or '(Enter)'}", flush=True)
    return answer or default


def board_dir(setup):
    base = os.path.join("calib_images", setup)
    d, n = base, 1
    while os.path.exists(os.path.join(HERE, d)):
        n += 1
        d = f"{base}_{n}"
    return d


def shared_counts(out_dir):
    try:
        m = json.load(open(os.path.join(HERE, out_dir, "manifest.json")))
    except (OSError, ValueError):
        return {}
    counts = {}
    for p in m["pylons"]:
        counts[p["name"]] = sum(1 for pose in m["poses"] if p["top"] in pose["saved"] and p["bottom"] in pose["saved"])
    return counts


def find_focus():
    print("\nFOCUS (phase 1): hold the board still about 1.1 m in front of a pylon, facing it, room lights on.")
    while True:
        live_ask("Enter when the board is in place: ", list(CAMS.values()),
                 ["A top", "A bottom", "B top", "B bottom"], 30)
        proc = subprocess.Popen([sys.executable, "board_check.py", "focus", "--distance-mm", "1100"], cwd=HERE,
                                stdout=subprocess.PIPE, text=True)
        suggested = None
        for line in proc.stdout:
            print(line, end="", flush=True)
            m = re.search(r"suggested focus for every camera: (\d+)", line)
            if m:
                suggested = m.group(1)
        proc.wait()
        f = ask(f"Phase 1 focus [{suggested or 'type a value'}], or r to run it again (e.g. for the other "
                f"pylon): ", suggested or "")
        if f.lower() == "r":
            continue
        if f.isdigit():
            return int(f)


def station_pair(phase, a, b, focus, target, start_pylon="A", board_order="AB"):
    setup = f"p{phase}_{a}{b}"
    ph = PHASES[phase]
    print("\n" + "=" * 72)
    print(f"{ph['name'].upper()}: {setup} - pylon A at {a}, pylon B at {b} (60 deg apart), "
          f"{ph['standoff']} from the trunk")
    print(f"  {ph['cameras']}; focus {focus}")
    print("=" * 72)

    boards = []
    if start_pylon == "B":
        # Resuming: aimed already and pylon A's board captures kept.
        import glob
        boards = sorted(os.path.relpath(d, HERE) for d in glob.glob(os.path.join(HERE, "calib_images", f"{setup}_A*"))
                        if shared_counts(os.path.relpath(d, HERE)).get("A", 0))
        print(f"\nResuming at pylon B's board; keeping pylon A's: {', '.join(boards) or 'none found'}")
    else:
        print("\n1. AIM - room lights on. Move the pylons, then aim with the live view.")
        if not aim_preview(phase, a, b, focus):
            return False

    capture_boards(setup, a, b, focus, target, board_order, boards, skip_a=start_pylon == "B")
    out_dir = ", ".join(boards) or "none"

    first, count = PHASES[phase]["leds"]
    print(f"\n3. SWEEP - LEDs {first}-{first + count - 1}.")
    ask("   Room lights OFF, everyone out of the cameras' view, then Enter: ")
    code = run([sys.executable, "capture_sweep.py",
                "--pylon-a-top", str(CAMS["A_top"]), "--pylon-a-bottom", str(CAMS["A_bottom"]),
                "--pylon-b-top", str(CAMS["B_top"]), "--pylon-b-bottom", str(CAMS["B_bottom"]),
                "--focus", str(focus), "--setup", setup, "--station-a", a, "--station-b", b,
                "--start-led", str(first), "--count", str(count), "--no-repeat",
                "--notes", f"{setup}: {ph['name']}, A at {a}, B at {b}, board in {out_dir}"])
    if code != 0:
        return ask(f"   The sweep exited with {code}. Continue with the next pair anyway? [y/N]: ").lower() == "y"
    return True


def capture_boards(setup, a, b, focus, target, board_order, boards, skip_a=False):
    """Board placements per pylon, each held where BOTH of its cameras see it;
    the folders that got a shared pose are appended to boards."""
    print("\n2. BOARD - room lights ON. Don't touch the cameras from here until the sweep is done.")
    print("   Two placements per pylon, held still where BOTH of its cameras see it: square-on, then tilted.")
    placements = [
        "SQUARE-ON: facing the pylon, about 0.8-1.1 m away, at the height midway between its two cameras",
        "TILTED: the same distance and height, moved a little, with the board turned ~25 deg left or right "
        "(or tipped back ~20 deg) - well under 45 deg",
    ]
    for pylon in board_order:
        if skip_a and pylon == "A":
            continue
        top, bottom = CAMS[f"{pylon}_top"], CAMS[f"{pylon}_bottom"]
        station = a if pylon == "A" else b
        view_labels = [f"pylon {pylon} top ({station})", f"pylon {pylon} bottom ({station})"]
        n = 0
        k = 0
        while True:
            how = placements[k] if k < len(placements) else "ANOTHER: a new spot and angle, well under 45 deg"
            live_ask(f"\n   PYLON {pylon} (at {station}), placement {k + 1} - {how}. Enter to capture: ",
                     [top, bottom], view_labels, focus)
            placement_dir = board_dir(f"{setup}_{pylon}")
            run([sys.executable, "capture_calibration_images.py", "--out-dir", placement_dir,
                 "--cameras", str(top), str(bottom), "--pylon", f"{pylon}:{top}:{bottom}",
                 "--focus", str(focus), "--setup", setup, "--quick", "--shared-target", str(target),
                 "--still-frames", "5"])
            got = shared_counts(placement_dir).get(pylon, 0)
            n += got
            if got:
                boards.append(placement_dir)
            print(f"   pylon {pylon}: {got} pose(s) seen by both cameras in {placement_dir} ({n} at this station)")
            if got == 0:
                if live_ask("   Not seen by both cameras. Reposition, then [r]etry, or [s]kip this placement? [r]: ",
                            [top, bottom], view_labels, focus, "r").lower().startswith("s"):
                    k += 1
                    if k >= len(placements):
                        break
                continue
            k += 1
            if k >= len(placements) and not ask(
                    f"   Another placement for pylon {pylon}? [y/N]: ").lower().startswith("y"):
                break


def targeted(targets_path, focus, target, board_order):
    """Targeted placements (targets.py): for each, HUNT with the live target
    view, the BOARD per pylon, then a SWEEP of only the targets + anchors."""
    import hunt
    spec = json.load(open(targets_path))
    print("\n" + "=" * 72)
    print(f"TARGETED PLACEMENTS - {len(spec['hunt'])} targets in the hunt view, the sweep lights "
          f"{len(spec['sweep_leds'])} LEDs ({len(spec['targets'])} targets + {len(spec['anchors'])} anchors)")
    print("  Ideas: a low pylon (bottom camera ~0.25 m, tilted up under the lowest branches) for the bottom;")
    print("  the wall side through gaps in the branches. Keep the focus at", focus)
    print("=" * 72)
    n = 0
    while True:
        name = ask("\nName for this placement (e.g. T1), or q to finish: ")
        if not name or name.lower() == "q":
            break
        name = re.sub(r"[^A-Za-z0-9]", "", name)
        where_a = ask("  Where is pylon A (e.g. 'low, 1.3 m out, between S6 and S1')? ")
        where_b = ask("  Where is pylon B? ")
        setup = f"t_{name}"
        a, b = f"{name}A", f"{name}B"
        print(f"\n1. HUNT ({setup}) - room lights OFF. Move and aim the pylons with the live view: each "
              f"label is a target; the panel says which this placement fixes. m = steady view, space = keep.")
        ids = [CAMS["A_top"], CAMS["A_bottom"], CAMS["B_top"], CAMS["B_bottom"]]
        kept = hunt.run_hunt(ids, ["A top", "A bottom", "B top", "B bottom"], targets_path,
                             poll=CONTROL.poll if CONTROL else None, focus=focus,
                             log_dir=os.path.join(HERE, "hunt_logs", setup))
        if not kept:
            if ask("   Hunt stopped. [s]kip this placement or [q]uit? [s]: ", "s").lower().startswith("q"):
                break
            continue
        boards = []
        capture_boards(setup, a, b, focus, target, board_order, boards)
        print(f"\n3. SWEEP - {len(spec['sweep_leds'])} LEDs from {targets_path}.")
        ask("   Room lights OFF, everyone out of the cameras' view, then Enter: ")
        code = run([sys.executable, "capture_sweep.py",
                    "--pylon-a-top", str(CAMS["A_top"]), "--pylon-a-bottom", str(CAMS["A_bottom"]),
                    "--pylon-b-top", str(CAMS["B_top"]), "--pylon-b-bottom", str(CAMS["B_bottom"]),
                    "--focus", str(focus), "--setup", setup, "--station-a", a, "--station-b", b,
                    "--leds-file", targets_path, "--no-repeat",
                    "--notes", f"{setup}: targeted; A {where_a}; B {where_b}; board in "
                               f"{', '.join(boards) or 'none'}"])
        n += 1
        if code != 0 and ask(f"   The sweep exited with {code}. Carry on? [y/N]: ").lower() != "y":
            break
    print(f"\n{n} targeted placement(s) swept.")


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phases", default="2,1", help="order of phases (default: 2 then 1)")
    # Confirmed by covering each lens, 2026-12-06 (the cameras moved between
    # pylons when the rig was rebuilt downstairs).
    parser.add_argument("--pylon-a", default="6:2", metavar="TOP:BOTTOM",
                        help="pylon A's camera ids, top:bottom (check with the aim view)")
    parser.add_argument("--pylon-b", default="0:4", metavar="TOP:BOTTOM")
    parser.add_argument("--control", default=None,
                        help="read answers from this file instead of the keyboard (see Control)")
    parser.add_argument("--start-at", default=None, help="resume at this setup, e.g. p2_S3S4")
    parser.add_argument("--start-pylon", choices=["A", "B"], default="A",
                        help="with --start-at: B resumes at pylon B's board (aimed, pylon A's board kept)")
    parser.add_argument("--board-order", choices=["AB", "BA"], default="AB",
                        help="which pylon's board placements come first at each pair")
    parser.add_argument("--phase2-focus", type=int, default=30)
    parser.add_argument("--phase1-focus", type=int, default=None, help="skip the focus finder")
    parser.add_argument("--shared-target", type=int, default=1,
                        help="still board poses both cameras of a pylon must see, per placement")
    parser.add_argument("--targeted", default=None, metavar="TARGETS_JSON",
                        help="targeted placements instead of the phases: hunt view, board, then a sweep of "
                             "targets.py's targets + anchors only")
    parser.add_argument("--focus", type=int, default=30, help="with --targeted")
    args = parser.parse_args()
    global CONTROL
    (CAMS["A_top"], CAMS["A_bottom"]), (CAMS["B_top"], CAMS["B_bottom"]) = (
        tuple(int(v) for v in args.pylon_a.split(":")), tuple(int(v) for v in args.pylon_b.split(":")))
    for name, cam in CAMS.items():
        print(f"{name}: camera {cam} (serial {neocam.camera_identity(cam)['serial']})")
    if args.control:
        CONTROL = Control(args.control)
        print(f"Answers come from {args.control} (Claude), not the keyboard.")
    if args.targeted:
        targeted(args.targeted, args.focus, args.shared_target, args.board_order)
        return

    steps = [(ph, a, b) for ph in args.phases.split(",") for a, b in PAIRS]
    if args.start_at:
        names = [f"p{ph}_{a}{b}" for ph, a, b in steps]
        if args.start_at not in names:
            parser.error(f"--start-at must be one of {names}")
        steps = steps[names.index(args.start_at):]
    print("Session plan: " + ", ".join(f"p{ph}_{a}{b}" for ph, a, b in steps))

    focus = {"2": args.phase2_focus, "1": args.phase1_focus}
    for n_step, (ph, a, b) in enumerate(steps):
        if focus[ph] is None:
            print("\nPhase 1 setup: move the pylons to the phase-1 positions first (1.1 m), cameras at "
                  "~1.30/1.90 m.")
            focus[ph] = find_focus()
            print(f"Phase 1 focus: {focus[ph]} (resume later with --phase1-focus {focus[ph]})")
        if not station_pair(ph, a, b, focus[ph], args.shared_target,
                            args.start_pylon if n_step == 0 else "A", args.board_order):
            print(f"\nStopped before finishing p{ph}_{a}{b}. Resume with --start-at p{ph}_{a}{b}"
                  + (f" --phase1-focus {focus['1']}" if focus["1"] else ""))
            return
    print("\nSession complete. Copy mapping/sweep_images/ and mapping/calib_images/ off the Pi.")


if __name__ == "__main__":
    main()
