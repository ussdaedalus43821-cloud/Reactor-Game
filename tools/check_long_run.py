#!/usr/bin/env python3
"""
check_long_run.py -- multi-hour exact-math stability check.

Runs the Python reference for a few in-game hours with a fixed rod hold,
records stored-integer bit sizes and per-step time, and writes checkpoints
every 10 in-game minutes. A matching Godot script writes the same
checkpoints so the two runs can be required to agree exactly.

It also integrates the same equations in mpmath at high precision with no
per-step rounding to the stored scale, and reports how far the fixed-scale
result is from that reference at the end of the run.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "reference"))

import reactor_physics as phys  # noqa: E402
import exact_math as xm  # noqa: E402

try:
    import mpmath as mp
except ImportError:  # pragma: no cover
    mp = None


CHECKPOINT_S = 600.0  # 10 in-game minutes
DT = phys.PHYSICS_DT


def rod_target(step: int) -> float:
    t = step * float(DT)
    if t < 60.0:
        return 72.0 * (t / 60.0)
    return 72.0


def run_fixed(steps: int) -> dict:
    core = phys.ReactorPhysics()
    checkpoints = []
    peak_step_bits = 0
    peak_stored_bits = 0
    t0 = time.perf_counter()
    window_t0 = t0
    window_steps = 0
    windows = []
    for i in range(steps):
        target = rod_target(i)
        core.step(DT, target, target, 1, 1, 0, 0)
        peak_step_bits = max(peak_step_bits, core.last_step_bits)
        stored_bits = phys.state_bit_sizes(core.stored, core.rem)["max_bits"]
        peak_stored_bits = max(peak_stored_bits, stored_bits)
        window_steps += 1
        if (i + 1) % int(CHECKPOINT_S / float(DT)) == 0 or i + 1 == steps:
            now = time.perf_counter()
            windows.append({
                "step": i + 1,
                "avg_ms": (now - window_t0) * 1000.0 / window_steps,
                "stored_bits": stored_bits,
                "step_bits": peak_step_bits,
            })
            checkpoints.append({
                "step": i + 1,
                "t": xm.decimal_places(phys.as_rat(i + 1) * DT, 3),
                "flux_pct": xm.decimal_places(core.flux_percent_exact, 12),
                "fuel_temp_c": xm.decimal_places(core.fuel_temp_exact, 12),
                "stored": list(core.stored),
                "rem": list(core.rem),
            })
            window_t0 = now
            window_steps = 0
    elapsed = time.perf_counter() - t0
    return {
        "steps": steps,
        "elapsed_s": elapsed,
        "avg_ms": elapsed * 1000.0 / max(1, steps),
        "peak_step_bits": peak_step_bits,
        "peak_stored_bits": peak_stored_bits,
        "windows": windows,
        "checkpoints": checkpoints,
        "final": checkpoints[-1] if checkpoints else {},
    }


def run_mpmath(steps: int, dps: int = 50) -> dict:
    if mp is None:
        raise SystemExit("mpmath is required for the high-precision reference")
    mp.mp.dps = dps

    def F(text):
        return mp.mpf(text)

    beta = [F(x) for x in phys.BETA_I_TEXT]
    lam = [F(x) for x in phys.LAMBDA_I_TEXT]
    beta_total = sum(beta)
    lambda_star = F("0.01")
    dt = F("0.05")

    def clamp(v, lo, hi):
        return lo if v < lo else (hi if v > hi else v)

    def bank(pos):
        x = clamp(F(str(pos)), F(0), F(100)) / 100
        return F(-3000) + F(9000) * (x * x * x)

    def derivs(y, rod):
        n = y[0]
        tf, tm, tout = y[7], y[8], y[9]
        rho = (bank(rod) + bank(rod) + F("-1.8") * (tf - 300) + F("-6") * (tm - 290)) / 100000
        dn = ((rho - beta_total) / lambda_star) * n
        for i in range(6):
            dn += lam[i] * y[1 + i]
        out = [dn] + [F(0)] * 9
        for i in range(6):
            out[1 + i] = (beta[i] / lambda_star) * n - lam[i] * y[1 + i]
        out[7] = (n * 100 - F("1.6") * (tf - tm)) / 2
        out[8] = (F("1.6") * (tf - tm) - F("1.2") * (tm - 270)) / 8
        out[9] = (tm - tout) / 3
        return out

    def rk4(y, rod):
        k1 = derivs(y, rod)
        k2 = derivs([y[i] + dt / 2 * k1[i] for i in range(10)], rod)
        k3 = derivs([y[i] + dt / 2 * k2[i] for i in range(10)], rod)
        k4 = derivs([y[i] + dt * k3[i] for i in range(10)], rod)
        out = [y[i] + (dt / 6) * (k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]) for i in range(10)]
        if out[0] < F("1e-12"):
            out[0] = F("1e-12")
        for i in range(1, 7):
            if out[i] < 0:
                out[i] = F(0)
        for i in (7, 8, 9):
            out[i] = clamp(out[i], F(-50), F(12000))
        return out

    n0 = F("1e-6")
    y = [n0]
    for i in range(6):
        y.append((beta[i] / (lambda_star * lam[i])) * n0)
    y.extend([F(270), F(270), F(270)])
    checkpoints = []
    t0 = time.perf_counter()
    for i in range(steps):
        y = rk4(y, rod_target(i))
        if (i + 1) % int(CHECKPOINT_S / float(DT)) == 0 or i + 1 == steps:
            checkpoints.append({
                "step": i + 1,
                "flux_pct": mp.nstr(y[0] * 100, 20),
                "fuel_temp_c": mp.nstr(y[7], 20),
            })
    return {
        "dps": dps,
        "elapsed_s": time.perf_counter() - t0,
        "checkpoints": checkpoints,
        "final_flux_pct": mp.nstr(y[0] * 100, 30),
        "final_fuel_temp_c": mp.nstr(y[7], 30),
    }


def compare_godot(py_checkpoints: list, godot_path: str) -> list:
    with open(godot_path, encoding="utf-8") as fh:
        gd = json.load(fh)
    problems = []
    gd_by_step = {c["step"]: c for c in gd.get("checkpoints", [])}
    for cp in py_checkpoints:
        other = gd_by_step.get(cp["step"])
        if other is None:
            problems.append("missing Godot checkpoint at step %d" % cp["step"])
            continue
        for key in ("flux_pct", "fuel_temp_c", "stored", "rem"):
            if cp[key] != other.get(key):
                problems.append("step %d %s differs: python %s godot %s"
                                % (cp["step"], key, cp[key], other.get(key)))
    return problems


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=2.0)
    ap.add_argument("--godot-json", default="")
    ap.add_argument("--out", default=os.path.join(ROOT, "tools", "long_run_report.json"))
    ap.add_argument("--skip-mpmath", action="store_true")
    args = ap.parse_args()

    steps = int(args.hours * 3600.0 / float(DT))
    print("fixed-scale Python run: %d steps (%.2f in-game hours)" % (steps, args.hours))
    fixed = run_fixed(steps)
    print("  avg %.3f ms/step, peak stored bits %d, peak within-step bits %d"
          % (fixed["avg_ms"], fixed["peak_stored_bits"], fixed["peak_step_bits"]))
    for w in fixed["windows"]:
        print("  window step %d: avg %.3f ms, stored bits %d, step bits %d"
              % (w["step"], w["avg_ms"], w["stored_bits"], w["step_bits"]))

    report = {"fixed": fixed}
    if not args.skip_mpmath:
        print("mpmath reference, no per-step scale rounding")
        ref = run_mpmath(steps)
        report["mpmath"] = ref
        flux_fixed = mp.mpf(fixed["final"]["flux_pct"])
        fuel_fixed = mp.mpf(fixed["final"]["fuel_temp_c"])
        flux_ref = mp.mpf(ref["final_flux_pct"])
        fuel_ref = mp.mpf(ref["final_fuel_temp_c"])
        report["drift"] = {
            "flux_pct_abs": mp.nstr(abs(flux_fixed - flux_ref), 12),
            "fuel_temp_c_abs": mp.nstr(abs(fuel_fixed - fuel_ref), 12),
            "flux_pct_fixed": fixed["final"]["flux_pct"],
            "flux_pct_mpmath": ref["final_flux_pct"],
            "fuel_temp_c_fixed": fixed["final"]["fuel_temp_c"],
            "fuel_temp_c_mpmath": ref["final_fuel_temp_c"],
        }
        print("  final flux drift %s, fuel drift %s"
              % (report["drift"]["flux_pct_abs"], report["drift"]["fuel_temp_c_abs"]))

    if args.godot_json:
        problems = compare_godot(fixed["checkpoints"], args.godot_json)
        report["godot_problems"] = problems
        if problems:
            print("%d Godot checkpoint mismatch(es):" % len(problems))
            for p in problems[:20]:
                print("  FAIL", p)
            with open(args.out, "w", encoding="utf-8") as fh:
                json.dump(report, fh, indent=1)
            return 1
        print("Godot checkpoints match the Python reference exactly")

    with open(args.out, "w", encoding="utf-8") as fh:
        json.dump(report, fh, indent=1)
    print("wrote", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
