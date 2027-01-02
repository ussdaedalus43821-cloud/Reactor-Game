#!/usr/bin/env python3
"""
gen_conformance.py -- record what NovaLang must do, from the reference.

Runs a corpus of NovaLang programs through the Python reference
implementation and writes godot/scripts/nova/conformance.json: for each
case, the exact lines print() emitted and the exact error text (if any).
It also records a deterministic reactor trace -- reactor_rules.nova driven
through a scripted rod program with the fault injector disabled -- so the
whole stack, not just the language, is pinned -- and one trace per forced
fault at full power, for the trips only a fault can reach.

parity_check.gd replays that file inside Godot and diffs. That is how a
GDScript interpreter nobody can run from CI still gets verified: the
reference states the answer, the engine has to produce it.

Regenerate after any language change:
    python3 tools/gen_conformance.py
"""

from __future__ import annotations

import json
import os
import random
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "reference"))

import nova_evaluator as ev          # noqa: E402
import reactor_host as host          # noqa: E402
import reactor_physics as phys       # noqa: E402
from nova_vm import NovaVM           # noqa: E402

OUT_PATH = os.path.join(ROOT, "godot", "scripts", "nova", "conformance.json")

MODULES = {
    "lib/m.nova": (
        'export func twice(x) { return x * 2 }\n'
        'export let NAME = "m"\n'
        'let secret = 41\n'
    ),
    "lib/n.nova": (
        'import "lib/m.nova" as m\n'
        'export func quad(x) { return m.twice(m.twice(x)) }\n'
    ),
}

# Each case: (name, source). A case that should fail names its expected
# error by simply producing one -- the generator records whatever the
# reference says, and Godot has to match it word for word.
CASES = [
    ("literals", 'print(1, 2.5, "s", true, false, null)'),
    ("arithmetic", "print(2 + 3 * 4, (2 + 3) * 4, 10 / 4, 7 % 4, -3 + 1)"),
    ("precedence", "print(1 + 2 < 4 and not false, 2 * 3 == 6 or 1 / 0 > 0)"),
    ("comparisons", "print(1 < 2, 2 <= 2, 3 > 4, 3 >= 3, 1 == 1, 1 != 2)"),
    ("short_circuit", "print(false and nope(), true or nope())"),
    ("string_concat", 'print("n=" + 42, "f=" + 1.5, "b=" + true, "x" + null)'),
    ("number_format", "print(1, 1.5, 1/3, -0.25, 1000000, 2/3 * 3)"),
    ("unary", "print(-(2 + 3), - -4, not 0, not \"\", not [])"),

    ("let_and_assign", "let a = 1  a = a + 1  let b = a * 2  print(a, b)"),
    ("blocks_scope", "let x = 1  { let x = 2  print(x) }  print(x)"),
    ("if_else_chain", "let r = []  let i = 0  while i < 4 { "
                      "if i == 0 { append(r, \"z\") } else if i < 3 "
                      "{ append(r, i) } else { append(r, \"big\") } "
                      "i = i + 1 }  print(r)"),
    ("while_break_continue", "let s = 0  let i = 0  while true { i = i + 1 "
                             "if i > 10 { break }  if i % 2 == 0 { continue } "
                             "s = s + i }  print(s, i)"),

    ("functions", "func add(a, b) { return a + b }  print(add(2, 3), add(-1, 1))"),
    ("recursion", "func fib(n) { if n < 2 { return n } "
                  "return fib(n-1) + fib(n-2) }  print(fib(18))"),
    ("mutual_recursion", "func even(n) { if n == 0 { return true } "
                         "return odd(n - 1) }  "
                         "func odd(n) { if n == 0 { return false } "
                         "return even(n - 1) }  print(even(10), odd(7))"),
    ("closures", "func counter() { let n = 0  return func() { n = n + 1 "
                 "return n } }  let a = counter()  let b = counter()  "
                 "a() a()  print(a(), b())"),
    ("closure_capture_loop", "let fns = []  let i = 0  "
                             "while i < 3 { let k = i  "
                             "append(fns, func() { return k * 10 })  "
                             "i = i + 1 }  print(fns[0](), fns[2]())"),
    ("higher_order", "func apply(f, v) { return f(v) }  "
                     "print(apply(func(x) { return x + 1 }, 41))"),
    ("implicit_null_return", "func f() { let a = 1 }  print(f())"),

    ("lists", "let l = [3, 1, 2]  append(l, 9)  l[0] = 7  "
              "print(l, len(l), l[-1], slice(l, 1, 3))"),
    ("list_ops", "print(remove_at([1,2,3], 1), has([1,2], 2), "
                 "range(4), range(2, 5))"),
    ("list_concat", "print([1,2] + [3], [] + [])"),
    ("dicts", 'let d = { a: 1 }  d.b = 2  d["c"] = 3  '
              'print(d, len(d), d.a, d["b"], has(d, "z"), get(d, "z", 0))'),
    ("dict_keys", 'let d = { b: 1, a: 2 }  print(keys(d))'),
    ("computed_keys", 'let k = "x"  let d = { [k + "1"]: 5 }  print(d)'),
    ("nesting", 'print([1, "two", [true, null], {a: [1]}])'),
    ("deep_equality", 'print([1,[2]] == [1,[2]], {a:1} == {a:1}, '
                      '[1] == [1,2], 1 == "1", null == null)'),

    ("builtins_math", "print(abs(-2), min(3,1,2), max(3,1,2), clamp(5,0,1), "
                      "floor(1.7), round(1.5), round(-1.5), pow(2,10))"),
    ("builtins_more", "print(exp(0), sqrt(9), ramp(1.5), ramp(-1), "
                      "lerp(0, 10, 0.25), lerp(0, 10, 2))"),
    ("builtins_types", 'func f() { }  print(type(1), type("s"), type([]), '
                       'type({}), type(null), type(f), type(true))'),
    ("builtins_convert", 'print(num("2.5"), num("bad"), int(2.9), int(-2.9), '
                         'str(3), str([1]), bool(""), bool(0), bool([1]))'),
    ("builtins_strings", 'print(upper("aB"), lower("aB"), split("a,b,c", ","), '
                         'split("ab", ""), join(["a","b"], "-"), '
                         'contains("abc", "bc"), len("abc"), "abc"[1])'),

    ("import_alias", 'import "lib/m.nova" as m\nprint(m.twice(21), m.NAME)'),
    ("import_bare", 'import "lib/m.nova"\nprint(twice(4), NAME)'),
    ("import_nested", 'import "lib/n.nova" as n\nprint(n.quad(3))'),
    ("import_cached", 'import "lib/m.nova" as a\nimport "lib/m.nova" as b\n'
                      'print(a.NAME + b.NAME)'),

    ("err_unknown_ident", "print(nope)"),
    ("err_unknown_func", "nope()"),
    ("err_call_number", "let x = 1  x()"),
    ("err_builtin_arity", "print(clamp(1))"),
    ("err_user_arity", "func f(a, b) { return a }  f(1)"),
    ("err_list_range", "let l = [1]  print(l[5])"),
    ("err_dict_key", "let d = {}  print(d.missing)"),
    ("err_type", 'print("a" - 1)'),
    ("err_depth", "func f(n) { return f(n + 1) }  f(0)"),
    ("err_steps", "while true { }"),
    ("err_parse", "let = 3"),
    ("err_lex", 'let s = "unterminated'),
    ("err_module_missing", 'import "nope.nova"'),
    ("err_private_export", 'import "lib/m.nova"\nprint(secret)'),

    ("non_callable_binding_falls_through",
     'let scram = false  scram("TRIP")  print("ok")'),
]


def run_case(name: str, source: str) -> dict:
    vm = NovaVM(random.Random(12345), module_reader=MODULES.get)
    calls = []
    for fn_name in host.HOST_FUNCTIONS:
        vm.register_function(
            fn_name,
            (lambda n: lambda args: calls.append(
                n + "(" + ", ".join(ev.text(a) for a in args) + ")"))(fn_name))
    ok = vm.eval(source, name)
    return {
        "name": name,
        "source": source,
        "ok": bool(ok),
        "error": vm.error,
        "output": vm.drain_output(),
        "host_calls": calls,
    }


def reactor_trace(steps: int = 900) -> dict:
    """A deterministic end-to-end run: fault injector off, so nothing
    depends on either language's RNG, and a scripted rod ramp that takes
    the plant from cold to a trip."""
    sim = host.ReactorHost(seed=1)
    frames = []
    program = []
    for i in range(steps):
        # ramp to 74 % over 40 s, hold, then yank to 100 % to force a trip
        t = i * 0.05
        if t < 40.0:
            target = 74.0 * (t / 40.0)
        elif t < 42.0:
            target = 74.0
        else:
            target = 100.0
        program.append(round(target, 6))
        snap = sim.advance(1, target, target, False, faults_enabled=False)
        if i % 25 == 0 or snap["events"]:
            frames.append({
                "i": i,
                "t": snap["t_text"],
                "flux_pct": snap["flux_pct_text"],
                "fuel_temp_c": snap["fuel_temp_c_text"],
                "pressure_mpa": snap["pressure_mpa_text"],
        "void_pct": snap["void_pct_text"],
                "void_pct": snap["void_pct_text"],
                "reactivity_pcm": snap["reactivity_pcm_text"],
                "xenon_pcm": snap["xenon_pcm_text"],
                "rod_a": snap["rod_a_text"],
                "state": snap["state"],
                "scram": snap["scram"],
                "alarm_level": snap["alarm_level"],
                "events": snap["events"],
            })
    return {"rules": "reactor_rules.nova", "steps": steps,
            "rod_program": program, "frames": frames}


def _frame(i, snap):
    return {
        "i": i,
        "t": snap["t_text"],
        "flux_pct": snap["flux_pct_text"],
        "fuel_temp_c": snap["fuel_temp_c_text"],
        "pressure_mpa": snap["pressure_mpa_text"],
        "reactivity_pcm": snap["reactivity_pcm_text"],
        "xenon_pcm": snap["xenon_pcm_text"],
        "rod_a": snap["rod_a_text"],
        "state": snap["state"],
        "scram": snap["scram"],
        "alarm_level": snap["alarm_level"],
        "events": snap["events"],
    }


# Faults forced at full power, one trace each. The random injector stays off;
# the fault is started by name just before step `inject_at`, the same way a
# test or the operator's fault panel does, so both languages see it on the
# same tick. These pin the direct plant trips (loss of flow, turbine trip),
# which the faults-off trace above never reaches, and the partial faults
# that must not trip.
FAULT_TRACES = (
    ("feedwater_total_loss", 2400, 2500),
    ("turbine_trip", 2400, 2500),
    ("feedwater_failure", 2400, 2600),
    ("turbine_runback", 2400, 2600),
)


def fault_trace(fault: str, inject_at: int, steps: int) -> dict:
    """Ramp both banks to 72 % over 60 s, hold (about 107 % power by 120 s),
    force `fault` at step `inject_at`, then run to `steps`."""
    sim = host.ReactorHost(seed=1)
    frames = []
    program = []
    for i in range(steps):
        t = i * 0.05
        target = 72.0 * min(1.0, t / 60.0)
        program.append(round(target, 6))
        if i == inject_at:
            sim.vm.inject_fault(fault)
        snap = sim.advance(1, target, target, False, faults_enabled=False)
        # sparse on the way up, every step for the 2 s after the fault
        just_after = inject_at <= i < inject_at + 40
        if i % 100 == 0 or just_after or snap["events"]:
            frames.append(_frame(i, snap))
    return {"rules": "reactor_rules.nova", "steps": steps, "fault": fault,
            "inject_at": inject_at, "rod_program": program, "frames": frames}



# The bare core, no policy, driven straight through ReactorPhysics.step. These
# pin the substep schedule, the stability splits and the range backstop in
# both languages, integer for integer. Each entry: name, dt, rods, flow,
# load, steps, and an optional start state (n, fuel degC) loaded before the
# first step; None starts from a cold core.
CORE_TRACES = (
    ("dt5_at_power", "5", "72", "1", "1", 40, None),
    ("dt5_rods_out_no_cooling", "5", "100", "0", "0", 40, None),
    ("stiff_50000c", "0.05", "0", "1", "1", 40, (1, 50000)),
    ("range_backstop", "0.05", "100", "0", "0", 1, (100000, 99000)),
    ("start_above_range", "0.05", "100", "0", "0", 1, (1000000, 200000)),
    # Xenon-135: building up at power over 200 s in 5 s steps, then a core
    # that starts at full-power equilibrium iodine and xenon and is tripped
    # (rods in), where xenon rises toward its peak.
    ("xenon_buildup_dt5", "5", "72", "1", "1", 40, None),
    ("xenon_after_trip", "5", "0", "1", "1", 40, (1, 300, "equilibrium")),
    # Boiling: a plant brought up with no heat sink (turbine load 0) in 5 s
    # steps, so the coolant heats to saturation at the safety-valve
    # pressure and boils.
    ("boiling_no_heat_sink_dt5", "5", "72", "1", "0", 40, None),
    # Iodine and xenon held at their limit at very high flux.
    ("xenon_range_backstop", "0.05", "100", "0", "0", 1,
     (100000, 99000, "limit")),
)


def core_trace(name, dt, rods, flow, load, steps, start) -> dict:
    core = phys.ReactorPhysics()
    if start is not None:
        y = core._working()
        y[0] = start[0] * phys.NW
        if start[0] >= 100000:
            for i in range(1, 7):
                y[i] = 0
        y[7] = start[1] * phys.TW
        core._store(y)
        if len(start) > 2 and start[2] == "equilibrium":
            core.iodine = phys.XE_SCALE
            core.xenon = phys.XE_SCALE
        elif len(start) > 2 and start[2] == "limit":
            core.iodine = phys.XE_I_LIMIT
            core.xenon = phys.XE_X_LIMIT
    begin = {"stored": [str(v) for v in core.stored],
             "rem": [str(v) for v in core.rem],
             "iodine": str(core.iodine), "xenon": str(core.xenon)}
    frames = []
    for i in range(steps):
        core.step(dt, rods, rods, flow, load, "0", "0")
        frames.append({
            "i": i,
            "stored": [str(v) for v in core.stored],
            "rem": [str(v) for v in core.rem],
            "iodine": str(core.iodine),
            "xenon": str(core.xenon),
            "substeps": core.last_substeps,
            "range_limited": core.range_limited,
        })
    return {"name": name, "dt": dt, "rods": rods, "flow": flow, "load": load,
            "start": begin, "frames": frames}


def build_doc() -> dict:
    """The whole golden document. check_parity.py rebuilds this and diffs it
    against the committed file, so a reference change that nobody
    regenerated is caught rather than silently trusted."""
    return {
        "_comment": "GENERATED by tools/gen_conformance.py from the Python "
                    "reference in reference/. Do not hand-edit. "
                    "parity_check.gd replays this inside Godot.",
        "version": 2,
        "modules": MODULES,
        "cases": [run_case(name, src) for name, src in CASES],
        "reactor_trace": reactor_trace(),
        "fault_traces": [fault_trace(f, at, n) for f, at, n in FAULT_TRACES],
        "core_traces": [core_trace(*t) for t in CORE_TRACES],
    }


def main() -> int:
    doc = build_doc()
    cases = doc["cases"]
    os.makedirs(os.path.dirname(OUT_PATH), exist_ok=True)
    with open(OUT_PATH, "w", encoding="utf-8") as fh:
        json.dump(doc, fh, indent=1, sort_keys=False)
        fh.write("\n")

    failures = sum(1 for c in cases if not c["ok"])
    print("wrote %s" % os.path.relpath(OUT_PATH, ROOT))
    print("  %d cases (%d expected-error), %d reactor frames, %d fault traces, "
          "%d core traces"
          % (len(cases), failures, len(doc["reactor_trace"]["frames"]),
             len(doc["fault_traces"]), len(doc["core_traces"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
