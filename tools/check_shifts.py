#!/usr/bin/env python3
"""
check_shifts.py -- can a shift still be won?

Plays six full shifts (seeds 0-5) on the reference host with the fault
injector on, the way the game runs: both banks ramped to 72 % over the first
minute, then an operator who holds the flux near 100 % by nudging both banks
(the way a player withdraws rods as xenon-135 builds up). Every shift must
end in victory, with no SCRAM, no meltdown and no error in the control
rules, unless it drew one of the rare full losses (a full turbine trip or
all feedwater pumps lost), which trip the plant by design and cannot be
ridden out. This is the check that the common faults (turbine runback, one
feedwater pump lost) and the xenon build-up can be ridden out.

Exits non-zero if any shift is lost to anything else. Takes about two
minutes.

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
ROD_TARGET = 72.0
RAMP_S = 60.0
HOLD_FLUX_PCT = 100.0
HOLD_GAIN = 0.01      # rod % per second per % of flux error, like auto_regulate
# Faults that trip the plant on purpose (plant_trip). A shift that draws one
# is reported but not counted as a loss.
FULL_LOSSES = ("TURBINE TRIP", "ALL FEEDWATER PUMPS LOST")
LIMIT_S = 960.0       # the shift is 900 s of scram-free time; a little slack


def play(seed: int) -> dict:
    sim = host.ReactorHost(seed=seed)
    dt = float(phys.PHYSICS_DT)
    faults, trips = [], []
    snap = sim.snapshot()
    target = 0.0
    for i in range(int(LIMIT_S / dt)):
        if i * dt < RAMP_S:
            target = ROD_TARGET * min(1.0, i * dt / RAMP_S)
        elif not snap["scram"]:
            error = HOLD_FLUX_PCT - snap["flux_pct"]
            target = min(100.0, max(0.0, target + HOLD_GAIN * error * dt))
        snap = sim.advance(1, target, target, False, True)
        for event in snap["events"]:
            if event.startswith("ALARM: "):
                faults.append(event[len("ALARM: "):])
            if "SCRAM" in event or "CONTROL LOGIC FAULT" in event:
                trips.append(event)
        if snap["game_over"]:
            break
    return {"seed": seed, "t": snap["t"], "victory": bool(snap["victory"]),
            "faults": faults,
            "trips": trips,
            "full_loss": any(f in FULL_LOSSES for f in faults)}


def main() -> int:
    lost = excused = 0
    for seed in SEEDS:
        r = play(seed)
        won = r["victory"] and not r["trips"]
        if won:
            verdict = "WON"
        elif r["full_loss"]:
            verdict = "LOST TO A FULL LOSS (by design)"
            excused += 1
        else:
            verdict = "LOST"
            lost += 1
        print("  seed %d: %s at %.0f s, %d faults%s"
              % (seed, verdict, r["t"], len(r["faults"]),
                 "" if won else " -- " + "; ".join(r["trips"] or ["no victory"])))
    if lost:
        print("%d of %d shifts lost" % (lost, len(SEEDS)))
        return 1
    print("%d of %d shifts won, %d lost to a full loss by design"
          % (len(SEEDS) - excused, len(SEEDS), excused))
    return 0


if __name__ == "__main__":
    sys.exit(main())
