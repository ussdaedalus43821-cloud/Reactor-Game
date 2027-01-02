# Architecture

## Why pure GDScript is better

The previous design shipped a Python daemon and spoke to it over a pipe,
with an in-engine GDScript mirror as a fallback for iOS and Web. It worked.
It was also the wrong shape, and the rewrite is worth explaining.

### 1. The fallback was the only path that worked everywhere

`OS.execute` and `OS.execute_with_pipe` do not exist on iOS or in the
browser. So the "real" backend — the Python one — was the one that ran on
the fewest targets, and the "fallback" was the one that had to be correct
everywhere. That is upside down. Every bug that mattered lived in the code
path labelled *fallback*, which is precisely the path that gets the least
attention.

Now there is one path. The code that runs on your Mac is the code that runs
on the phone.

### 2. Two implementations of the *policy engine* is a bug factory

The old design had NovaLang implemented twice and *both copies shipped*.
The parity checker compared their vocabularies, but nothing compared their
behaviour, because nothing could run GDScript in CI. Two shipped
interpreters means two chances to be wrong and one chance to notice.

There is still a second implementation — `reference/`, in Python — but it
**never ships and the game never runs it**. Its only job is to be the
oracle: it states what the answer is, `gen_conformance.py` records those
answers, and `parity_check.gd` makes the shipping interpreter reproduce
them inside Godot. One implementation ships; one implementation judges.

### 3. Process spawning is a liability the game gained nothing from

The pipe backend needed: unpacking `.py` files from the `.pck` to `user://`
because you cannot execute a file inside an archive; probing four
filesystem paths for `python3` because an app launched from Finder gets a
minimal `PATH`; a liveness check on every frame; a mid-run failover that
restarted the reactor from cold when the child died; and a documented
warning that a hung child would block the render thread on a pipe read.

All of that was infrastructure for crossing a process boundary that bought
the simulation nothing. The core is ten state variables and six precursor
groups — about 150 µs per step in pure Python and far less in GDScript. It
was never the bottleneck. Deleting the boundary deleted every failure mode
that came with it, and about 800 lines of code.

### 4. A distributable game should be one artifact

"Install Python, optionally install NumPy, then run the game" is not a
thing you can ship on the App Store. Now the deliverable is a `.app`, an
`.xcodeproj` and an `index.html`, and none of them have a runtime
dependency beyond Godot itself.

### What it costs

Honest accounting, because there are real trade-offs:

* **NumPy is gone.** The RK4 core is GDScript now. For a ten-element state
  vector that is fine — the vectorised path was never the reason the sim
  was fast — but a genuinely large model would want a `GDExtension`, not a
  subprocess.
* **A tree-walking interpreter is slower than CPython.** NovaLang runs
  *game logic*: ~25 rules at 20 Hz. Do not put a hot loop in it; that is
  what `reactor_physics.gd` is for. The step budget exists partly to make
  that boundary impossible to cross by accident.
* **The reference has to be kept in step by hand.** `check_parity.py` and
  the conformance goldens are what make that a mechanical check rather than
  a discipline.

## The three-layer split

| Layer | Owns | Files |
|---|---|---|
| **Physics** | integrating the core | `reactor_physics.gd` |
| **Policy** | what to do about it | `reactor_rules.nova` |
| **Panel** | showing it | `control_room.gd`, `scripts/widgets/` |

None of them reach into the others. The physics has no notion of a trip
setpoint; the policy has no notion of a pixel; the panel does no arithmetic
on reactor state beyond formatting it.

The seam between policy and everything else is the **host function
registry**. In the old design `scram()`, `log()` and `alarm()` were
hard-coded actions inside the interpreter — the language knew what a
reactor was. Now they are ordinary functions the host registers:

```gdscript
vm.register_function("scram", _fn_scram)
```

which is why a host can register a completely different vocabulary, and
why NovaLang is a general-purpose scripting language rather than a reactor
DSL with delusions.

## One frame

```
_process(delta)                          control_room.gd
  accumulate delta, take N whole 0.05 s steps
  bridge.tick(N, rod_target_a, rod_target_b, scram_pressed)
        │
   for each of the N substeps:           nova_bridge.gd
     1. drive the rods (20 %/s; a seized bank stays put)
     2. compute decay heat if the plant is tripped
     3. RK4 one 0.05 s step of the 10-element state vector
     4. vm.tick() -- fault scheduler, signals, rules in priority order;
        the policy's outputs become the plant's boundary conditions for
        the *next* substep
     5. append [flux, fuel_temp] to this reply's history
        │
  state Dictionary -> the instruments    control_room.gd
```

### Fixed step, variable frame rate

The reactor always advances in exact 0.05 s ticks. `control_room.gd` keeps
an accumulator and asks for however many whole steps have elapsed, so a
dropped frame, a 120 Hz display and a stuttering browser tab all produce
identical physics. Catch-up is capped at 12 steps per frame: past that the
simulation drops time rather than spiralling.

Because one frame can advance several substeps, the reply carries a
`history` array with every substep's flux and fuel temperature. The strip
chart consumes all of them, so the trace stays continuous at the full 20 Hz
even though the panel polls at 60.

### The one-step lag

Within a substep the core is integrated *before* the policy runs, so
NovaLang's outputs (coolant flow, turbine load, any extra xenon worth, which
bank is seized) apply to the *next* substep. That is a deliberate 50 ms lag: it
keeps the loop acyclic and matches how a real protection system samples a
plant.

The one exception is a trip. `scram()` latches into the VM's globals
immediately, so the lower-priority state and alarm rules later in the same
tick already see a scrammed plant. A protection system that took 50 ms to
notice its own trip would be a bug.

## Interpreter internals

**Lexer** (`nova_lexer.gd`) — a hand-written scanner, no `RegEx`, because
the reference is hand-written too and the two must agree character for
character. It also owns `number_text()`, the one true way to render a
number as a string: `str(float)` disagrees between Python and GDScript, and
a value that reads differently in the two runtimes is a parity failure.

**Parser** (`nova_parser.gd`) — recursive descent, producing plain
`Dictionary` nodes with a `"k"` kind field. Dictionaries rather than
classes because the reference produces exactly the same shapes, which is
what lets the node vocabulary be diffed and the goldens be plain JSON. A
named `func f() {...}` desugars to `let f = func...`, which is where
recursion and closures come from for free.

**Evaluator** (`nova_evaluator.gd`) — a tree walker over a scope chain.
Closures capture their defining `Env`. GDScript has no exceptions, so
control flow uses none in either implementation: a statement returns `null`
for "fell off the end", or `{"flow": "return"|"break"|"continue", "value":
…}`. Errors set `error` and unwind the same way.

Three details are load-bearing for cross-runtime agreement:

* numbers are always floats, and `==` on them is **exact**, never
  approximate — `is_equal_approx` would quietly diverge from Python's `==`;
* `deep_equal` is hand-written rather than relying on either language's
  container comparison;
* the step budget and call-depth limit are the same numbers in both.

**VM** (`nova_vm.gd`) — the façade (`load_file` / `eval` / `call_function` /
`register_function`), the module cache, and the reactor rule engine that
runs `effects` → fault scheduler → `signals` → `rules` once per tick.

## Keeping the two implementations honest

`tools/check_parity.py` diffs the surfaces mechanically: every physics
constant, the lexer's keyword set and its *ordered* operator table (it is
scanned longest-first, so a reordering silently changes how `<=`
tokenises), the parser's node kinds, the evaluator's 33 builtins with their
arities, the runtime limits, and the reactor host-function registry. It
also rebuilds `conformance.json` from the reference and fails if the
committed file differs — so a reference change nobody regenerated is caught
rather than trusted.

`tools/check_project.py` covers the Godot side, where mistakes otherwise
surface only when you open the editor: every `res://` path resolves, every
scene parses with unique resource ids and no dangling `ExtResource()`,
every node's parent is defined before it, every `$NodePath` in
`control_room.gd` exists in `Main.tscn`, no duplicated `class_name`, every
`.nova` policy parses, every export preset still ships `scripts/*.nova` —
and, enforcing the rewrite itself, that there is no `.py` anywhere under
`godot/` and no `OS.execute` / `OS.execute_with_pipe` / `OS.create_process`
in any GDScript file.

`parity_check.gd` is the behavioural check the other two cannot be: it runs
the shipping interpreter against 51 recorded programs and a 900-step
reactor trace and diffs output, host calls, error text and plant state.

## Physics

Six delayed-neutron groups (U-235 thermal) coupled to a two-node lumped
thermal model (fuel and core coolant) plus a lagging hot leg, integrated as one 10-element
state vector by classical fourth-order Runge-Kutta at a fixed 0.05 s step.
Euler appears nowhere; `test_rk4_is_fourth_order` halves the step and
asserts the error drops by more than 8x, which a first-order method cannot
do.

**Substeps and range limits.** `step(dt)` runs any `dt` as equal substeps
of at most 0.05 s, so `step(5)` is exactly 100 calls of `step(0.05)`. Before
each substep an integer stability test checks two things: how negative the
reactivity is, and how hard high power is driving the Doppler feedback. If
the substep is too long for explicit RK4, it is cut into exactly as many
equal parts as the test asks for (at most 16 at a time), and each part is
tested again, until a 0.05 s step has been cut at most 4096 ways. Cutting
to the exact count, not the next power of two, cuts a hot trip's
substeps by about a third. At power nothing is split. After a trip in
normal play a step runs as 4 to 6 substeps; in accidents it takes more
(Genesis measured up to 8 for a plant tripped from 1661 °C fuel, up to 10
from 2594 °C, and up to 11 after a fast rod pull).
Every RK4 stage is also checked against range limits (n at most 1e5, each
precursor at most 5e6, temperature within 1e5 °C). Inside those, no value
can overflow GDScript's 36-digit wide integers or its 64-bit stored state.
If a value still lands outside at the deepest split, it is held at the
limit, and the host logs `PHYSICS RANGE LIMIT` once. The old 12000 °C
ceiling, applied at every RK4 stage, is gone, because it was hiding
instability rather than modelling anything. `conformance.json`'s
`core_traces` pin the splits and the backstop integer for integer in Godot.

**`LAMBDA_STAR = 0.001` is a temporary stand-in, not the real value.** The
real prompt-neutron generation time of a thermal reactor is about
0.00002 s (`LAMBDA_STAR_REAL`). At that value the kinetics equation is far
too stiff for explicit RK4 at a 0.05 s step: stability needs
`|dt·λ| < 2.785`, so the step splitter would run 16 substeps per step at
power and 256 with the rods in, much too slow for the GDScript core. 0.001 s
(50 times the real value) costs nothing at power and 4 to 6 substeps while
the rods are in during normal play (more in accidents, see above). `test_post_scram_power_tracks_the_real_generation_time`
measures what that costs in realism for a trip from steady operation (a
60 s ramp to 72 %, held to 300 s so the slower, real-temperature coolant
has settled): power 1, 5, 10 and 30 s after the trip, as a fraction of the
power just before it, stays within 3 % of a core run at the real value
(0.1 to 0.5 % measured for the kinetics alone, 0.2 to 1.3 % with xenon).
The raw flux differs more with xenon, about 6 %, because the startup
excursion is far sharper at the real value (about 1,700 % peak against
235 %) and leaves a little more xenon behind: the fast-rod-pull
limitation below. The earlier stand-in, 0.01 s, is 6.5 % off 1 s after
the trip. Genesis found trips from hot held power (914 and
1661 °C) within 0.33 %.

**Known limitation: fast rod pulls.** The 3 % figure is for trips from
steady operation only. During a fast rod pull the stand-in's longer
generation time slows the prompt power rise and shifts the prompt pulse
against the Doppler feedback, so the two cores reach the trip at different
points on the pulse. Genesis measured power at the trip 86 % low to 618 %
high, and 30 s later up to 55 % off, for pulls of 0.25 to 4 s toward 100 %.
A small pull (72 % to 74 %, nearly one beta) was 8.5 % low one second
later. Pulls toward 100 % lasting 1 s or longer were within about 6 % from
one second after the trip on. The stand-in also makes accident transients faster than under
0.01 s: a rapid withdrawal from start-up trips and melts down sooner, and
the stuck-rod test now ends in a meltdown. Revisit all of this with the
real value in the C++ core.

**Plan:** move to the real 0.00002 s when the physics core moves into the
C++ GDExtension plugin, where the extra substeps are affordable.

**Decay heat** after a trip follows Way-Wigner, `P/P0 = 0.0622 ·
(t^-0.2 − (t + T)^-0.2)`, for a plant that ran a year (`T`), with `t`
counted from one second before the trip. That's about 6 % at once, 1.5 % at
ten minutes, 1 % at an hour and 0.7 % at four hours. `t^-0.2` is an exact
integer fifth root, worked out once per second of shutdown and joined by
straight lines in between, so it is the same in both languages. The old
model, 7 % falling with a 130 s time constant, was gone (0.07 %) after ten
minutes.

**Thermal model and boiling.** The thermal model is calibrated to a
four-loop PWR at 100 % power: cold leg 292 °C, core coolant average
308.5 °C, hot leg 325 °C, average fuel 620 °C, 15.5 MPa. Fuel to coolant
is `0.321 · flow · (Tf − Tm)` and coolant to the steam generators
`6.06 · load · flow · (Tm − 292)`, in % of rated power; the heat
capacities give the fuel a time constant of about 6 s and the coolant
about 10 s. The pressurizer holds 15.5 MPa at 308.5 °C, rising 0.05 MPa
per degree as the coolant swells, up to the safety valves at 17.2 MPa.
The cold start is hot standby, 292 °C.

`y[8]` is the coolant's energy, written as the temperature it would have
if it were all liquid. Below the saturation temperature at the current
pressure (IAPWS steam tables at 0.1 MPa and every whole MPa up to 22,
joined by straight lines) that is its temperature. Above it, the coolant
stays at saturation and the rest is steam: quality
`x = (T_e − T_sat) / 140 °C` (latent heat over specific heat near 16 MPa)
and, in the homogeneous model at a steam-to-water density ratio of 0.17,
void `x / (x + 0.17 · (1 − x))`. Steam is −12,000 pcm at full void
(about −120 pcm per % void, a PWR's negative void coefficient), and cuts
the fuel's heat transfer to 10 % at full void (departure from nucleate
boiling). In normal play and through the common faults nothing boils;
losing the heat sink at power without a SCRAM drives the pressure to
17.2 MPa and the coolant to boiling at about 353 °C, and the steam shuts
the reactor down. The stability test adds a third check for the
n → fuel → steam → reactivity loop, `h³ · 1.3 · n ≤ 1`, which only
splits steps above about 6,000 % flux. `core_traces` pin a boiling run in
both languages.

The rules' setpoints are set around these temperatures: fuel warning
800 °C, overheat 900 °C, trip 1000 °C, meltdown 1200 °C (close to the
2,200 °F cladding limit); pressure warning 16.2 MPa and trip 16.6 MPa.

**Xenon-135** is modelled in the core, not in the rules. Iodine-135 comes
from fission (95.3 % of the xenon arrives this way) and decays to xenon
with a 6.57 h half-life; xenon also comes straight from fission (4.7 %),
decays with a 9.14 h half-life, and is burned off by neutrons (7.95e-5 /s at
100 % flux). Iodine and xenon are kept as fractions of their 100 % flux
equilibrium, at 1e-12, and stepped once per 0.05 s substep after the
kinetics, with an exact integer Heun step that uses the flux at both ends
of the substep. Above about 400 times rated flux, where one Heun step
would lose accuracy (and past about 8,000 times go unstable), the xenon
step is split into equal pieces so that each keeps `h · rate <= 1/10`,
with the flux linear in between; in normal play it is never split.
Iodine is held at most 1e6 times equilibrium and xenon at 100 times
(270,000 pcm), which keeps the kinetics product `n · (rho − beta)` inside
GDScript's wide integers at the n limit. Full-power equilibrium xenon is worth 2700 pcm, and after a
trip from equilibrium it climbs to about twice that before it decays.
`core_traces` pin the build-up, the rise after a trip and the range
backstop in both languages, integer for integer.

**`XENON_TIME_SCALE = 60` is a temporary stand-in, not real timing.** Real
xenon takes about 9 hours to build to half strength and peaks 9 to 11
hours after a trip, far longer than a 15-minute shift (from a clean start a
real shift would build only about 16 pcm). At 60 times real speed it builds
to about 1,900 pcm over a shift at 100 %, so the operator has to withdraw
rods (from 72 % to about 78 %) to hold power, and after a trip it peaks
about 9 minutes later. Only the time axis is scaled: the equilibrium and
peak worths are the real ones. `XENON_TIME_SCALE = 1` gives the real
timing. The old `xenon_poisoning` fault (400 pcm in 60 s) is gone, since
real xenon cannot move that fast; `xenon_pcm` stays as an output a mod's
rules can set to add reactivity on top of the core's own xenon, and
`xenon_worth_pcm` is a new input with the core's xenon worth.

**Cubic rod worth.** `bank_worth_pcm` is cubic in withdrawal, so 90 %→100 %
is worth roughly fifty times what 0 %→10 % is. That single non-linearity is
most of the difficulty: the rods feel dead until suddenly they are not.

Both temperature coefficients are negative, so the core is self-regulating,
and `test_reaches_a_stable_operating_point` asserts it settles within
20 pcm of critical.

## The core map

The 10×10 fuel-channel display is one `ColorRect` running
`core_heatmap.gdshader`. All 100 channel temperatures are reconstructed in
the fragment shader from four numbers the reply already carries — bulk fuel
temperature, a peaking tilt (x, y) and an amplitude — using the same law
the CPU uses:

```
T(i,j) = T_ref + (T_fuel - T_ref) · ((1 - amp) + amp · cos(r · π/2))
```

with `r` the normalised radius from the tilted flux centroid. Asymmetric
rod insertion tilts the centroid toward the withdrawn bank; losing coolant
flow pushes the hot spot toward the outlet. One draw call, zero per-frame
bandwidth, and it would cost the same at 100×100.
