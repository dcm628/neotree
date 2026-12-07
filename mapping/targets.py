"""
Picks the LEDs a targeted re-sweep should go after, from a map_round.py solve
report (map_round.py solve ... --report led_report.csv), and the well-mapped
anchors that tie the new placements into the joint fit.

Candidates, scored by how much a new sighting would help:
  - not measured (never seen, one camera only, a solve the wiring check threw
    out, filled from neighbours): needs 2 new cameras (a stereo pair);
  - measured from one station only, or with few cameras / a large sigma:
    needs 1 new camera at a new place;
  - boosted when the neighbours can't vouch for it: a run of 2+ weak or
    missing LEDs in a row, or at a strand end / the end of an output, where
    the next LED is up to 300 mm of wire away.

Anchors: well-measured LEDs (several stations, small sigma, good fit) near
the targets (they share the targets' view, so a camera that sees a target
sees them) plus an even spread over the tree. The sweep lights the targets
and the anchors only, so a placement takes minutes, not the 17 of a full sweep.

Writes a JSON (default targets.json) with:
  hunt        - the top --hunt LEDs for the live hunt view (hunt.py), best first
  targets     - every candidate (the sweep lights them all)
  anchors     - the anchors
  sweep_leds  - targets + anchors, sorted (capture_sweep.py --leds-file)
  stations    - each phase-2 station's angle round the tree, for describing where an LED is

Usage (from mapping/):
    python3 targets.py led_report_round3.csv [--hunt 40] [--anchors 200]
"""
import argparse
import csv
import json
import math
import os

LINES = ((0, 200), (200, 500), (500, 800), (800, 1000))


def line_of(led):
    return next((a, b) for a, b in LINES if a <= led < b)


def num(v):
    return float(v) if v not in ("", None) else None


def load(path):
    rows = {}
    for r in csv.DictReader(open(path)):
        led = int(r["led"])
        rows[led] = {
            "led": led, "status": r["status"],
            "xyz": [num(r["x_mm"]), num(r["y_mm"]), num(r["z_mm"])] if r["x_mm"] else None,
            "radius": num(r["radius_mm"]), "angle": num(r["angle_deg"]),
            "sigma": num(r["sigma_mm"]), "n_stations": int(r["n_stations"]) if r["n_stations"] else 0,
            "n_cams": int(r["n_cams"] or 0), "rms": num(r["rms_px"]), "seen_from": r["seen_from"],
        }
    return rows


def stations_from(path):
    """Each station's angle round the tree (mean of its two cameras), from <report>_cameras.csv."""
    cams = os.path.splitext(path)[0] + "_cameras.csv"
    if not os.path.exists(cams):
        return {}
    acc = {}
    for r in csv.DictReader(open(cams)):
        acc.setdefault(r["station"], []).append((float(r["x_mm"]), float(r["y_mm"])))
    return {s: round(math.degrees(math.atan2(sum(p[1] for p in v), sum(p[0] for p in v))) % 360)
            for s, v in acc.items()}


def is_good(r):
    """Measured well enough that it can vouch for its neighbours."""
    return r["status"] == "measured" and r["n_stations"] >= 2 and (r["sigma"] or 99) <= 5.0


def assess(r):
    """(base score, cameras needed, reasons) for one LED; score 0 = not a candidate."""
    s, st = r["sigma"], r["status"]
    if st != "measured":
        why = {"unseen": "never seen", "one-camera": "one camera only", "dropped": "solve rejected",
               "unplaced": "not placeable", "filled": "filled from neighbours"}.get(st, st)
        if st == "filled":
            why = ("filled; never seen" if r["n_cams"] == 0 else
                   "filled; one camera" if r["n_cams"] == 1 else "filled; its solve was off the wiring")
        return 10.0, 2, [why]
    if r["n_stations"] == 1:
        return 6.0 + min((s or 0) / 4, 3), 1, [f"one station ({r['seen_from']}), sigma {s:.0f} mm"]
    if (s or 0) > 8:
        return 5.0, 1, [f"sigma {s:.0f} mm"]
    if (s or 0) > 6:
        return 3.0, 1, [f"{r['n_cams']} cameras, sigma {s:.0f} mm"]
    return 0.0, 0, []


def score_all(rows):
    out = {}
    for led, r in rows.items():
        base, need, why = assess(r)
        if not base:
            continue
        a, b = line_of(led)
        # The run of not-good LEDs this one sits in, along its output.
        lo = led
        while lo - 1 >= a and not is_good(rows[lo - 1]):
            lo -= 1
        hi = led
        while hi + 1 < b and not is_good(rows[hi + 1]):
            hi += 1
        run = hi - lo + 1
        score = base
        if run >= 2:
            score += 2.0 * min(run - 1, 3)
            why.append(f"run of {run} weak/missing ({lo}-{hi})")
        if led in (a, b - 1):
            score += 3.0
            why.append("end of an output")
        elif led % 100 in (0, 99):
            score += 2.0
            why.append("strand end (300 mm joint)")
        out[led] = {"led": led, "score": round(score, 1), "need": need, "status": r["status"],
                    "reasons": why, "xyz": r["xyz"], "seen_from": r["seen_from"]}
    return out


def where(xyz, stations):
    """'z 14 cm, r 24 cm, toward S3' - for finding the LED on the tree."""
    if xyz is None:
        return "position unknown"
    x, y, z = xyz
    ang = math.degrees(math.atan2(y, x)) % 360
    near = ""
    if stations:
        offs = sorted(((s, (ang - a + 180) % 360 - 180) for s, a in stations.items()), key=lambda t: abs(t[1]))
        s, d = offs[0]
        if abs(d) <= 25:
            near = f", toward {s}" + (f"{d:+.0f}deg" if abs(d) >= 8 else "")
        else:
            other = next(o for o, e in offs[1:] if (e > 0) != (d > 0))
            near = f", between {s} and {other}"
    return f"z {z / 10:.0f} cm, r {math.hypot(x, y) / 10:.0f} cm, {ang:.0f}deg{near}"


def pick_anchors(rows, targets, total, near_mm):
    good = [r for r in rows.values() if r["led"] not in targets and r["status"] == "measured"
            and r["n_stations"] >= 3 and (r["sigma"] or 99) <= 3.0 and (r["rms"] or 99) <= 1.5]
    tpos = [t["xyz"] for t in targets.values() if t["xyz"]]

    def nearest(r):
        return min(math.dist(r["xyz"], p) for p in tpos) if tpos else 1e9

    near = sorted((nearest(r), r["led"]) for r in good)
    chosen = [led for d, led in near if d <= near_mm][: int(total * 0.6)]
    rest = sorted(r["led"] for r in good if r["led"] not in set(chosen))
    k = max(1, len(rest) // max(1, total - len(chosen)))
    chosen += rest[::k][: total - len(chosen)]
    return sorted(chosen)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("report", help="map_round.py solve --report CSV")
    p.add_argument("--hunt", type=int, default=40, help="how many targets the live hunt view lights (max 70)")
    p.add_argument("--anchors", type=int, default=200)
    p.add_argument("--near-mm", type=float, default=300.0, help="anchors this close to a target come first")
    p.add_argument("--out", default="targets.json")
    args = p.parse_args()
    if not 1 <= args.hunt <= 70:
        p.error("--hunt must be 1-70 (the hunt view's 4-of-8 code has 70 words)")
    rows = load(args.report)
    stations = stations_from(args.report)
    targets = score_all(rows)
    ranked = sorted(targets.values(), key=lambda t: (-t["score"], t["led"]))
    for t in ranked:
        t["where"] = where(t["xyz"], stations)
    anchors = pick_anchors(rows, targets, args.anchors, args.near_mm)
    hunt = ranked[: args.hunt]
    out = {"report": os.path.abspath(args.report), "stations": stations,
           "hunt": hunt, "targets": ranked, "anchors": anchors,
           "sweep_leds": sorted(set(targets) | set(anchors))}
    with open(args.out, "w") as f:
        json.dump(out, f, indent=1)
    need2 = sum(t["need"] == 2 for t in ranked)
    print(f"{len(ranked)} candidates ({need2} need a stereo pair, {len(ranked) - need2} one more camera); "
          f"{len(anchors)} anchors; sweep lights {len(out['sweep_leds'])} LEDs "
          f"(~{len(out['sweep_leds']) * 0.9 / 60:.0f} min per placement)")
    print(f"stations: {', '.join(f'{s} {a}deg' for s, a in sorted(stations.items()))}")
    print(f"\nhunt list (top {len(hunt)}):")
    for t in hunt:
        print(f"  {t['led']:4d}  score {t['score']:4.1f}  needs {t['need']}  {t['where']:<38}  {'; '.join(t['reasons'])}")
    rest = ranked[len(hunt):]
    if rest:
        print(f"\nalso swept, not hunted: {' '.join(str(t['led']) for t in rest)}")
    print(f"\nwrote {args.out}")


if __name__ == "__main__":
    main()
