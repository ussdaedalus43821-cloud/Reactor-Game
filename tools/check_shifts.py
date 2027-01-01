#!/usr/bin/env python3
"""
check_shifts.py -- can a shift still be won?

Plays six full shifts (seeds 0-5) on the reference host with the fault
injector on, the way the game runs: both banks ramped to 72 % over the first
minute and then left alone, which holds the plant at about 107 % power. Every
shift must end in victory, with no SCRAM, no meltdown and no error in the
control rules. This is the check
that the common faults (turbine runback, one feedwater pump lost) can be
ridden out, and that the full losses that trip the plant are rare enough not
to make the 15-minute win a matter of luck.

Exits non-zero if any shift is lost. Takes about a minute.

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
LIMIT_S = 960.0       # the shift is 900 s of scram-free time; a little slack


def play(seed: int) -> dict:
    sim = host.ReactorHost(seed=seed)
    dt = float(phys.PHYSICS_DT)
    faults, trips = [], []
    snap = sim.snapshot()
    for i in range(int(LIMIT_S / dt)):
        target = ROD_TARGET * min(1.0, i * dt / RAMP_S)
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
            "trips": trips}


def main() -> int:
    lost = 0
    for seed in SEEDS:
        r = play(seed)
        won = r["victory"] and not r["trips"]
        lost += 0 if won else 1
        print("  seed %d: %s at %.0f s, %d faults%s"
              % (seed, "WON" if won else "LOST", r["t"], len(r["faults"]),
                 "" if won else " -- " + "; ".join(r["trips"] or ["no victory"])))
    if lost:
        print("%d of %d shifts lost" % (lost, len(SEEDS)))
        return 1
    print("all %d shifts won" % len(SEEDS))
    return 0


if __name__ == "__main__":
    sys.exit(main())
