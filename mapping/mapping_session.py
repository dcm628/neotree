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


def ask(prompt, default=""):
    try:
        answer = input(prompt).strip()
    except EOFError:
        answer = ""
    return answer or default


def run(args):
    print("\n$ " + " ".join(args[1:]) + "\n", flush=True)
    return subprocess.run(args, cwd=HERE).returncode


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
            if key in (ord(" "), 13):
                ok = True
            elif key == ord("q"):
                ok = False
    finally:
        for cap in caps:
            cap.release()
        pv.close()
    return ok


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
        ask("Enter when the board is in place: ")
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


def station_pair(phase, a, b, focus, target):
    setup = f"p{phase}_{a}{b}"
    ph = PHASES[phase]
    print("\n" + "=" * 72)
    print(f"{ph['name'].upper()}: {setup} - pylon A at {a}, pylon B at {b} (60 deg apart), "
          f"{ph['standoff']} from the trunk")
    print(f"  {ph['cameras']}; focus {focus}")
    print("=" * 72)

    print("\n1. AIM - room lights on. Move the pylons, then aim with the live view.")
    if not aim_preview(phase, a, b, focus):
        return False

    print("\n2. BOARD - room lights ON. Don't touch the cameras from here until the sweep is done.")
    print("   Two placements per pylon, held still where BOTH of its cameras see it: square-on, then tilted.")
    placements = [
        "SQUARE-ON: facing the pylon, about 0.8-1.1 m away, at the height midway between its two cameras",
        "TILTED: the same distance and height, moved a little, with the board turned ~25 deg left or right "
        "(or tipped back ~20 deg) - well under 45 deg",
    ]
    boards = []
    for pylon, top, bottom in (("A", CAMS["A_top"], CAMS["A_bottom"]), ("B", CAMS["B_top"], CAMS["B_bottom"])):
        n = 0
        k = 0
        while True:
            how = placements[k] if k < len(placements) else "ANOTHER: a new spot and angle, well under 45 deg"
            ask(f"\n   PYLON {pylon} (at {a if pylon == 'A' else b}), placement {k + 1} - {how}. "
                f"Enter to capture: ")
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
                if ask("   Not seen by both cameras. [r]etry or [s]kip this placement? [r]: ",
                       "r").lower().startswith("s"):
                    k += 1
                    if k >= len(placements):
                        break
                continue
            k += 1
            if k >= len(placements) and not ask(
                    f"   Another placement for pylon {pylon}? [y/N]: ").lower().startswith("y"):
                break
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


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--phases", default="2,1", help="order of phases (default: 2 then 1)")
    parser.add_argument("--start-at", default=None, help="resume at this setup, e.g. p2_S3S4")
    parser.add_argument("--phase2-focus", type=int, default=30)
    parser.add_argument("--phase1-focus", type=int, default=None, help="skip the focus finder")
    parser.add_argument("--shared-target", type=int, default=1,
                        help="still board poses both cameras of a pylon must see, per placement")
    args = parser.parse_args()

    steps = [(ph, a, b) for ph in args.phases.split(",") for a, b in PAIRS]
    if args.start_at:
        names = [f"p{ph}_{a}{b}" for ph, a, b in steps]
        if args.start_at not in names:
            parser.error(f"--start-at must be one of {names}")
        steps = steps[names.index(args.start_at):]
    print("Session plan: " + ", ".join(f"p{ph}_{a}{b}" for ph, a, b in steps))

    focus = {"2": args.phase2_focus, "1": args.phase1_focus}
    for ph, a, b in steps:
        if focus[ph] is None:
            print("\nPhase 1 setup: move the pylons to the phase-1 positions first (1.1 m), cameras at "
                  "~1.30/1.90 m.")
            focus[ph] = find_focus()
            print(f"Phase 1 focus: {focus[ph]} (resume later with --phase1-focus {focus[ph]})")
        if not station_pair(ph, a, b, focus[ph], args.shared_target):
            print(f"\nStopped before finishing p{ph}_{a}{b}. Resume with --start-at p{ph}_{a}{b}"
                  + (f" --phase1-focus {focus['1']}" if focus["1"] else ""))
            return
    print("\nSession complete. Copy mapping/sweep_images/ and mapping/calib_images/ off the Pi.")


if __name__ == "__main__":
    main()
