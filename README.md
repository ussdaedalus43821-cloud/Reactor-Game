# Reactor Sim — Godot + NovaLang

> **Powered by NovaLang.** The reactor's control policy
> (`godot/scripts/reactor_rules.nova`) is written in [NovaLang](https://github.com/ussdaedalus43821-cloud/Nova_Lang), and
> runs on the GDScript NovaLang engine that ships inside the game
> (`godot/scripts/nova/`). This repository is where that Godot engine is
> developed and checked against NovaLang's reference implementation; Daedalus
> uses the same engine.

A nuclear reactor control room, and the small language its control logic is
written in. Six-group delayed-neutron point kinetics integrated with
fixed-step RK4, a policy written in NovaLang, and a Godot panel with a GPU
core map, analog gauges, a strip-chart recorder and a scram button that
will not sit still.

**NovaLang is now a pure GDScript interpreter.** No Python, no
`OS.execute`, no sockets, no fallback path. The whole thing is GDScript and
a text file, so the same code runs on macOS, iOS and Web.

```
┌──────────────────────── Godot ────────────────────────┐
│  control_room.gd            the panel                 │
│        │                                              │
│  nova_bridge.gd             host: physics + policy    │
│        ├── reactor_physics.gd      RK4 core, GDScript │
│        └── scripts/nova/                              │
│              nova_lexer.gd      source  -> tokens     │
│              nova_parser.gd     tokens  -> AST        │
│              nova_evaluator.gd  AST     -> behaviour  │
│              nova_vm.gd         load / eval / call    │
│                    │                                  │
│              res://scripts/reactor_rules.nova         │
└───────────────────────────────────────────────────────┘
```

## Using the interpreter

```gdscript
var vm := NovaVM.new()

# NovaLang -> GDScript: expose your own functions.
vm.register_function("core_temp", func(args): return $Core.fuel_temp())
vm.register_function("log", func(args): $Log.add_line(str(args[0])))

# Load a policy from res://scripts/ (works in the editor and in a .pck).
if not vm.load_file("reactor_rules.nova"):
    push_error(vm.error)

# ...or evaluate source directly.
vm.eval('func greet(who) { return "hello " + who }')

# GDScript -> NovaLang: call a function the script defined.
print(vm.call_function("greet", ["operator"]))     # hello operator

# Read anything the program left in its globals.
print(vm.get_global("trip_flux_pct", 0.0))         # 150
```

`call_function()` is not spelled `call()` — every Godot `Object` already has
a `call()` method and shadowing it is a hard error, so both this and the
reference implementation use the longer name.

### Driving the rule engine

`rule`, `fault`, `effects` and `signals` declarations are run by
`vm.tick()`, once per simulation step:

```gdscript
vm.tick(0.05, {
    "flux_pct": core.flux_percent(),
    "fuel_temp_c": core.fuel_temp(),
    "scram": scram_latched,
}, true)                                  # true = fault injector enabled

flow_frac = vm.get_global("flow_frac", 1.0)
```

Everything the policy decided arrives two ways: values in globals (read
with `get_global`), and calls into the functions you registered.
`nova_bridge.gd` is the worked example — 8 host functions, one `tick()` per
substep, one state Dictionary out.

## The language

A superset of the original rules DSL. `reactor_rules.nova` is byte-for-byte
what it was and behaves identically; everything below is new.

```nova
import "lib/m.nova" as m                  # modules, with export/import

func fib(n) {                             # functions and recursion
    if n < 2 { return n }
    return fib(n - 1) + fib(n - 2)
}

func counter() {                          # closures
    let n = 0
    return func() { n = n + 1  return n }
}

let xs = [1, 2, 3]                        # lists and dicts
let d  = { name: "core", temp: 812.5 }
d.temp = d.temp + 1
while len(xs) > 0 { remove_at(xs, 0) }    # while / break / continue

print("twice:", m.twice(21))
```

Numbers, strings, booleans, lists, dicts, `null` and functions;
`and or not == != < > <= >= + - * / %`; 33 builtins. Full reference in
[docs/NOVALANG.md](docs/NOVALANG.md).

Two guards mean a bad policy file cannot take the game down: a step budget
(`while true {}` fails the tick instead of hanging the render thread) and a
call-depth limit (runaway recursion is an error, not a crash).

## Running it

Open `godot/` in Godot 4.3+ and press F5. There is nothing to install.

Edit `godot/scripts/reactor_rules.nova` and the reactor behaves differently
on the next reset — on every platform, with no rebuild.

## Playing it

You are holding a reactor at power for fifteen minutes while it tries to
get away from you.

* **Drag the two vertical sliders** to command control-rod bank A and B. Up
  is withdrawn. The bright handle is what you asked for; the filled column
  behind it is where the rods actually are — they move at 20 %/s, and rod
  worth is cubic, so the last few percent is worth far more than the first.
* **SCRAM** (the button, or `SPACE`) drops both banks instantly. Decay heat
  keeps the core warm for another ten minutes and the drives stay locked
  out until it has died away.
* **`R`** starts a new shift after a meltdown or a win.
* Every 45–90 s the fault injector picks something: a turbine runback (load
  cut to 50 %), a feedwater pump failure (one of four pumps lost) or a seized
  rod bank. You can ride all of these out. Rarely it picks
  a full loss instead, a turbine trip or all feedwater pumps lost, and the
  plant trips on its own the moment it happens, as a real one would.
* Don't want to wait for the injector? Force any of them yourself with
  **`1`/`2`/`3`** (rod stuck / turbine runback / feedwater pump failure) or
  **`5`/`6`** (full turbine trip / all feedwater pumps
  lost, both SCRAM at power) and clear whatever's running with **`0`**. **`E`/`D`** and
  **`T`/`G`** drag the coolant-flow and turbine-load valves by hand — push
  either below 100 % and it overrides the fault injector outright; push it
  back to 100 % and the automatic system has it again.
* The header's **OUTPUT** is what the turbine-generator is actually selling
  to the grid, not neutron flux — it's capped at 100 % of rated capacity and
  goes to zero the instant the turbine trips or coolant flow stalls, even
  if the core itself is still running hot. It counts decay heat too, so a
  SCRAM doesn't zero it out by itself — as long as the turbine's still
  spinning and coolant's still flowing, you keep selling whatever heat is
  still coming off the core as it cools. **SHIFT $** is cumulative revenue
  at a flat rate per MWh of that same output, so a trip or a choked valve
  costs cash, not just safety margin.

* **Xenon-135** builds up as you run at power and eats reactivity, so to hold
  your power you have to keep withdrawing rods as the shift goes on (from
  72 % to about 78 % by the end of a shift at 100 %). After a SCRAM it keeps
  building for about 9 minutes before it decays, which makes a restart
  harder. **XENON WORTH** in the readouts shows how much it is costing you.
  Xenon here builds 60 times faster than in a real plant, so that it shows
  within a 15-minute shift; the amounts are the real ones.

* **Real PWR temperatures and boiling.** At full power the core coolant
  averages about 308 °C (587 °F), the hot leg about 325 °C (617 °F) and the
  fuel about 620 °C (1,150 °F), at 15.5 MPa. Lose the heat sink without a
  SCRAM and the coolant heats until the safety valves hold the pressure at
  17.2 MPa, then boils at about 353 °C (668 °F). **COOLANT VOID** shows the
  steam. Steam shuts the chain reaction down (the void coefficient is
  negative, as in a real PWR), but it also stops cooling the fuel, so decay
  heat can still overheat it.

Hold fuel temperature under 1200 °C (2,192 °F, close to a real core's
2,200 °F cladding limit) for 15:00 and you survive the shift.
Let it sit above that for five continuous seconds and the core disassembles.

## Layout

```
godot/                          the Godot project — open this
  project.godot                 1440x900 design space, GL Compatibility
  export_presets.cfg            macOS / iOS / Web, all the same shape now
  scenes/                       Main.tscn + one scene per instrument
  scripts/
    control_room.gd             fixed-step loop, state fan-out
    nova_bridge.gd              NovaLang <-> reactor physics + UI
    reactor_physics.gd          RK4 six-group core
    reactor_theme.gd            shared palette
    reactor_rules.nova          >>> the reactor's control policy <<<
    nova/
      nova_lexer.gd             tokenizer
      nova_parser.gd            recursive-descent parser
      nova_evaluator.gd         tree-walking interpreter
      nova_vm.gd                load / eval / call + the rule engine
      parity_check.gd           replays the goldens in-engine
      conformance.json          generated goldens
    widgets/                    dial, core map, strip chart, scram button…
  shaders/                      core heatmap, industrial backdrop
reference/                      Python reference implementation (never ships)
  nova_lexer.py  nova_parser.py  nova_evaluator.py  nova_vm.py
  reactor_physics.py  reactor_host.py  tests/test_reactor.py
tools/
  run_checks.sh                 everything verifiable without Godot
  gen_conformance.py            record the goldens from the reference
  check_parity.py               reference vs GDScript, surface by surface
  check_project.py              scenes, paths, exports, Python-freeness
docs/  ARCHITECTURE.md  NOVALANG.md
reactor_simulator.py            the original standalone pygame prototype
```

## Why there is still Python in the repo

`reference/` is a second implementation of NovaLang, in Python. **It is
never shipped and the game never runs it.** It exists for one reason: a
2 500-line interpreter needs a specification you can execute.

* 77 unit tests run against it in CI.
* `tools/gen_conformance.py` runs a corpus of 51 NovaLang programs through
  it and records the exact output, host calls and error text of each, plus
  a 900-step reactor trace — into `conformance.json`.
* `parity_check.gd` replays all of that **inside Godot** and diffs.
* `tools/check_parity.py` compares the two implementations surface by
  surface — keywords, operators, AST node kinds, builtin arities, runtime
  limits, physics constants — and fails if `conformance.json` is stale.

Delete `reference/` and the game still runs. You just lose the ability to
prove the interpreter is correct.

## Verifying

```bash
./tools/run_checks.sh      # tests, parity, project structure, headless run
```

then, in Godot:

```bash
godot --headless --path godot --script res://scripts/nova/parity_check.gd
```

which replays the goldens through the shipping interpreter and exits
non-zero on any mismatch.

## Exporting

Install the export templates, then:

```bash
godot --path godot --headless --export-release "macOS" ../build/macos/ReactorSim.app
godot --path godot --headless --export-release "Web"   ../build/web/index.html
godot --path godot --headless --export-release "iOS"   ../build/ios/ReactorSim.xcodeproj
```

All three presets are now identical in shape, because all three targets run
the same interpreter. The one thing that matters is `include_filter`:
`.nova` files are not Godot resources, so without `scripts/*.nova` they are
silently dropped from the `.pck` and the exported build launches with no
control policy. `check_project.py` fails the build if a preset loses it.

* **macOS** — universal (arm64 + x86_64). Signing is off in the preset, so
  Gatekeeper wants a right-click → Open the first time.
* **iOS** — produces an Xcode project; set your team and build. The panel
  is touch-driven: the rod sliders and scram button handle
  `InputEventScreenTouch`.
* **Web** — serve over HTTP, not `file://`. GL Compatibility renderer, so
  no `SharedArrayBuffer` or cross-origin isolation headers needed.

## Modding

Every reactor policy is one text file, `godot/scripts/reactor_rules.nova` —
edit it in any text editor, save, and relaunch to try your change. No
compiler, no rebuild.

* **[MODDING_REACTOR.md](MODDING_REACTOR.md)** — the full guide: what's
  inside `reactor_rules.nova`, how to write a custom scenario (a
  coolant leak, a scripted meltdown chain), how to retune trip setpoints
  and fault behavior, worked example mods, and troubleshooting.
* **[MODDING_QUICKREF.md](MODDING_QUICKREF.md)** — a one-page cheat
  sheet of every moddable value in this game.

NovaLang is sandboxed: a `.nova` file has no file system or network
access, so the worst a bad mod does is fail to load or unbalance the
game.

## Daedalus — the other game built on this language

Daedalus is a separate, standalone Godot 4 space-combat game whose ship
stats, enemy AI and weapons logic are all written in NovaLang, using the
same interpreter (`scripts/nova/`) that runs the reactor above. It lives
in its own repository — [DaedalusGodot](https://github.com/ussdaedalus43821-cloud/DaedalusGodot)
— not in this one. CI still checks that the shared NovaLang runtime files
here match DaedalusGodot's copy. Nothing playable from Daedalus ships
with this repo.

## License

Licensed under either of

- Apache License, Version 2.0 ([`LICENSE-APACHE`](LICENSE-APACHE) or <http://www.apache.org/licenses/LICENSE-2.0>)
- MIT license ([`LICENSE-MIT`](LICENSE-MIT) or <http://opensource.org/licenses/MIT>)

at your option. The SPDX identifier is `MIT OR Apache-2.0`, the same as [NovaLang](https://github.com/ussdaedalus43821-cloud/Nova_Lang).

Unless you explicitly state otherwise, any contribution intentionally submitted for inclusion in Reactor Sim by you, as defined in the
Apache-2.0 license, shall be dual licensed as above, without any additional terms or conditions.
