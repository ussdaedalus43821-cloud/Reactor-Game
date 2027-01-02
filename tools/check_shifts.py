#!/usr/bin/env python3
"""
check_shifts.py -- can a shift still be won?

Plays six full shifts (seeds 0-5) on the reference host with the fault
injector on, the way the game runs: both banks ramped to 72 % over the first
minute, then an operator who holds the flux near 100 % by nudging both banks
(the way a player withdraws rods as xenon-135 builds up). Every shift must
end in victory, with no SCRAM, no meltdown and no error in the control
rules. The one exception is a shift whose first SCRAM is the plant trip
caused by one of the rare full losses (a full turbine trip or all feedwater
pumps lost) that is active at that moment: those trip the plant by design and
cannot be ridden out. Even then at least MIN_WINS of the six must be won,
and a control-logic fault or a meltdown is never excused. This is the check
that the common faults (turbine runback, one feedwater pump lost) and the
xenon build-up can be ridden out.

Two more shifts run after the six. A fault-free shift under the same
operator must be won with the flux held near 100 % at the end, so a xenon
model that grew too strong shows up as a power loss, not as a hidden extra
rod pull. A hands-off shift (rods left at 72 %) is printed for information
only: xenon pulls its power down.

Exits non-zero on any failure. Takes about three minutes.

    python3 tools/check_shifts.py
"""

from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "reference"))

import reactor_host as host          # noqa: E402
import reactor_physics as phys       # noqa: E402

SEEDS = range(6)
MIN_WINS = 4
ROD_TARGET = 72.0
RAMP_S = 60.0
HOLD_FLUX_PCT = 100.0
HOLD_GAIN = 0.01      # rod % per second per % of flux error, like auto_regulate
LIMIT_S = 960.0       # the shift is 900 s of scram-free time; a little slack
# A full loss, and the plant trip it causes (plant_trip's SCRAM reason).
FULL_LOSS_TRIPS = {
    "TURBINE TRIP": "TURBINE TRIP",
    "ALL FEEDWATER PUMPS LOST": "LOSS OF COOLANT FLOW",
}
PLANT_TRIP_PREFIX = "AUTO SCRAM -- "     # plant_trip; coincidence trips differ
FINAL_FLUX_BAND = (95.0, 105.0)


def play(seed: int, faults_on: bool = True, hold: bool = True) -> dict:
    sim = host.ReactorHost(seed=seed)
    dt = float(phys.PHYSICS_DT)
    faults, trips, errors = [], [], []
    active = []           # faults that have struck and not yet cleared
    snap = sim.snapshot()
    target = 0.0
    for i in range(int(LIMIT_S / dt)):
        if i * dt < RAMP_S or not hold:
            target = ROD_TARGET * min(1.0, i * dt / RAMP_S)
        elif not snap["scram"]:
            error = HOLD_FLUX_PCT - snap["flux_pct"]
            target = min(100.0, max(0.0, target + HOLD_GAIN * error * dt))
        snap = sim.advance(1, target, target, False, faults_on)
        for event in snap["events"]:
            if event.startswith("ALARM: "):
                faults.append(event[len("ALARM: "):])
                active.append(event[len("ALARM: "):])
            elif event.endswith(" CLEARED") and event[:-len(" CLEARED")] in active:
                active.remove(event[:-len(" CLEARED")])
            if "CONTROL LOGIC FAULT" in event:
                errors.append(event)
            if "SCRAM" in event:
                # Which faults were still active at the time of this trip.
                trips.append((event, list(active)))
        if snap["game_over"]:
            break
    return {"seed": seed, "t": snap["t"], "victory": bool(snap["victory"]),
            "meltdown": bool(sim.meltdown), "faults": faults,
            "trips": trips, "errors": errors, "flux": snap["flux_pct"],
            "rods": target}


def excused(r: dict) -> bool:
    """Lost only because a full loss tripped the plant, as designed."""
    if r["errors"] or r["meltdown"] or not r["trips"]:
        return False
    first_trip, faults_before = r["trips"][0]
    if not first_trip.startswith(PLANT_TRIP_PREFIX) or "COINCIDENCE" in first_trip:
        return False
    reasons = first_trip[len(PLANT_TRIP_PREFIX):].split(" + ")
    return any(fault in faults_before and reason in reasons
               for fault, reason in FULL_LOSS_TRIPS.items())


def main() -> int:
    failed = False
    won = lost = 0
    for seed in SEEDS:
        r = play(seed)
        ok = r["victory"] and not r["trips"] and not r["errors"]
        if ok:
            verdict = "WON"
            won += 1
        elif excused(r):
            verdict = "LOST TO A FULL LOSS (by design)"
        else:
            verdict = "LOST"
            lost += 1
        why = [t for t, _ in r["trips"]] + r["errors"]
        print("  seed %d: %s at %.0f s, %d faults%s"
              % (seed, verdict, r["t"], len(r["faults"]),
                 "" if ok else " -- " + "; ".join(why or ["no victory"])))
    if lost:
        print("%d of %d shifts lost" % (lost, len(SEEDS)))
        failed = True
    if won < MIN_WINS:
        print("only %d of %d shifts won, at least %d must be"
              % (won, len(SEEDS), MIN_WINS))
        failed = True

    r = play(0, faults_on=False)
    lo, hi = FINAL_FLUX_BAND
    ok = (r["victory"] and not r["trips"] and not r["errors"]
          and lo <= r["flux"] <= hi and r["rods"] < 100.0)
    print("  fault-free, holding 100 %%: %s, final flux %.1f %%, rods %.1f %%"
          % ("WON" if ok else "FAILED", r["flux"], r["rods"]))
    failed = failed or not ok

    r = play(0, faults_on=False, hold=False)
    print("  fault-free, hands off at 72 %% (information only): %s, final "
          "flux %.2f %%" % ("won" if r["victory"] else "lost", r["flux"]))

    if failed:
        return 1
    print("%d of %d shifts won, %d lost to a full loss by design; "
          "fault-free shift held its power"
          % (won, len(SEEDS), len(SEEDS) - won))
    return 0


if __name__ == "__main__":
    sys.exit(main())
