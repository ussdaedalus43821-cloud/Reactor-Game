class_name NovaBridge
extends Node

## Connects NovaLang to Godot's physics and UI.
##
## This is the whole simulation host, and it is entirely in-engine: it owns
## the RK4 core (reactor_physics.gd), embeds the NovaLang VM
## (scripts/nova/), registers the reactor's vocabulary as host functions,
## and hands the panel one state Dictionary per frame.
##
## There is no Python here, no OS.execute, no socket and no fallback path.
## That is the point of the rewrite: the same code runs on macOS, iOS and
## Web, because it is only GDScript and a text file.
##
## Division of labour:
##   * physics  -- reactor_physics.gd, GDScript, the hot loop
##   * policy   -- res://scripts/reactor_rules.nova, interpreted
##   * panel    -- control_room.gd and scripts/widgets/
##
## The host functions registered below are the contract the policy is
## written against; reference/reactor_host.py registers exactly the same
## set, and tools/check_parity.py fails the build if they diverge.

signal engine_ready(label: String, info: Dictionary)
signal engine_error(message: String)

const RULES_PATH := "reactor_rules.nova"      # relative to res://scripts/

const GRID_N := 10
const MAX_STEPS_PER_TICK := 60
const RANGE_LIMIT_EVENT := "PHYSICS RANGE LIMIT -- CORE VALUES HELD AT THEIR LIMITS"

## Electrical output, not thermal: a real turbine-generator is a rated
## device, so it never sells more than its nameplate MW regardless of how
## hard the core is running, and it sells nothing at all with the turbine
## off or the coolant not moving heat to it -- see power_pct's own
## comment in _substep().
const RATED_ELECTRICAL_MW := 1000.0
const PRICE_PER_MWH := 45.0

## Exactly the names reference/reactor_host.py registers.
const HOST_FUNCTIONS := [
	"log", "alarm", "scram", "reset_trip", "meltdown", "victory",
	"inject_fault", "clear_fault",
]

var core := ReactorCore.new()
var vm: NovaVM = null
var vm_ready := false      # NOT "ready" -- that shadows Node's own `ready` signal
var error := ""
var backend_label := "GODOT / NovaLang"

var t_ms := 0
var step_count := 0

var rod_a: Dictionary = {}
var rod_b: Dictionary = {}
var rod_target_a: Dictionary = {}
var rod_target_b: Dictionary = {}

var scram := false
var scram_t_ms := 0
var flux_at_scram: Dictionary = {}

var game_over := false
var victory := false
var meltdown := false
var state_name := "STARTUP"
var alarm_level := 0
var alarm_text := ""

var flow_frac: Dictionary = {}
var load_frac: Dictionary = {}
var xenon_pcm: Dictionary = {}
var stuck_bank := ""

## Manual operator override for flow_frac/load_frac -- -1.0 means "hands
## off, let reactor_rules.nova's fault injector (or nothing) decide",
## 0.0..1.0 is an operator-commanded value that wins outright. Handed to the
## VM as a tick override, so the policy's trip channels see it too. See
## _substep().
var manual_flow_override := -1.0
var manual_load_override := -1.0

var power_pct := 0.0
var revenue_usd := 0.0

var scram_requested := false
var scram_reason := ""
var trip_reset := false

var pending_events: Array = []
var range_reported := false
var history: Array = []

var _rules_path := RULES_PATH


# ==========================================================================
# Lifecycle
# ==========================================================================

func start(rules_path: String = RULES_PATH, use_bytecode_vm: bool = true) -> void:
	_rules_path = rules_path
	vm = NovaVM.new()
	vm.use_bytecode_vm = use_bytecode_vm
	_register_host_functions()

	if not vm.load_file(rules_path):
		error = "NovaLang: " + vm.error
		vm_ready = false
		push_error("[NovaBridge] " + error)
		engine_error.emit(error)
	else:
		error = ""
		vm_ready = true

	reset(0)
	engine_ready.emit(backend_label, hello())


func hello() -> Dictionary:
	var info := {
		"ok": vm_ready,
		"engine": "nova",
		"backend": "gdscript",
		"dt": ReactorCore.PHYSICS_DT,
		"hz": ReactorCore.PHYSICS_HZ,
		"grid": GRID_N,
		"error": error,
	}
	if vm_ready:
		var d := vm.describe()
		info["title"] = d["title"]
		info["rules_version"] = d["version"]
		info["rules"] = d["rules"].size()
		info["faults"] = d["faults"].size()
	else:
		info["title"] = "NO POLICY LOADED"
		info["rules_version"] = 0
	return info


func is_ready() -> bool:
	return vm_ready


func fixed_dt() -> float:
	return ReactorCore.PHYSICS_DT


## Re-read the .nova policy without restarting the game. Only useful in the
## editor, where res:// is a real directory and edits land immediately.
func reload_rules() -> Dictionary:
	start(_rules_path)
	return snapshot()


# ==========================================================================
# Host functions -- the vocabulary reactor_rules.nova is written against
# ==========================================================================

func _register_host_functions() -> void:
	vm.register_function("log", _fn_log)
	vm.register_function("alarm", _fn_alarm)
	vm.register_function("scram", _fn_scram)
	vm.register_function("reset_trip", _fn_reset_trip)
	vm.register_function("meltdown", _fn_meltdown)
	vm.register_function("victory", _fn_victory)
	vm.register_function("inject_fault", _fn_inject_fault)
	vm.register_function("clear_fault", _fn_clear_fault)


## Games embedding this bridge can add their own vocabulary on top.
func register_function(fn_name: String, fn: Callable) -> void:
	if vm != null:
		vm.register_function(fn_name, fn)


static func _arg_text(args: Array, index: int, fallback: String = "") -> String:
	return NovaEvaluator.text(args[index]) if args.size() > index else fallback


func _fn_log(args: Array):
	pending_events.append(_arg_text(args, 0))
	return null


func _fn_alarm(args: Array):
	if args.is_empty():
		return null
	var level := int(NovaEvaluator.to_number(args[0]))
	if level > alarm_level:
		alarm_level = level
		alarm_text = _arg_text(args, 1)
	return null


func _fn_scram(args: Array):
	# Latching in the VM's globals too means the lower-priority rules later
	# in this same tick already see a scrammed plant, so the state machine
	# never lags the trip.
	if scram:
		return null
	scram_requested = true
	scram_reason = _arg_text(args, 0, "SCRAM")
	vm.set_global("scram", true)
	pending_events.append(scram_reason)
	return null


func _fn_reset_trip(_args: Array):
	trip_reset = true
	vm.set_global("scram", false)
	return null


func _fn_meltdown(args: Array):
	if meltdown:
		return null
	meltdown = true
	_end_run()
	pending_events.append(_arg_text(args, 0, "MELTDOWN"))
	return null


func _fn_victory(args: Array):
	if victory:
		return null
	victory = true
	_end_run()
	pending_events.append(_arg_text(args, 0, "VICTORY"))
	return null


## `running` is an ordinary signal computed before the rules, so without
## this the state machine would see the run finish one tick late.
func _end_run() -> void:
	game_over = true
	vm.set_global("game_over", true)
	vm.set_global("meltdown", meltdown)
	vm.set_global("victory", victory)
	vm.set_global("running", false)


func _fn_inject_fault(args: Array):
	if not args.is_empty():
		vm.inject_fault(_arg_text(args, 0))
	return null


func _fn_clear_fault(_args: Array):
	vm.clear_fault()
	return null


## The operator's own hand on the fault injector -- clears whatever is
## currently running (inject_fault() otherwise refuses to override an
## active fault) and starts the named one immediately, full duration,
## exactly as if the scheduler had picked it.
func force_fault(fault_name: String) -> void:
	if vm != null:
		vm.clear_fault()
		vm.inject_fault(fault_name)


func clear_active_fault() -> void:
	if vm != null:
		vm.clear_fault()


# ==========================================================================
# Simulation
# ==========================================================================

func reset(seed_value: int = 0) -> Dictionary:
	core.reset()
	if vm != null:
		vm.reset(seed_value)
		if vm.error != "":
			error = "NovaLang: " + vm.error
			vm_ready = false

	t_ms = 0
	step_count = 0
	rod_a = ExactMath.rat(0, 1)
	rod_b = ExactMath.rat(0, 1)
	rod_target_a = ExactMath.rat(0, 1)
	rod_target_b = ExactMath.rat(0, 1)

	scram = false
	scram_t_ms = 0
	flux_at_scram = ExactMath.rat(0, 1)

	game_over = false
	victory = false
	meltdown = false
	state_name = "STARTUP"
	alarm_level = 0
	alarm_text = ""

	scram_requested = false
	scram_reason = ""
	trip_reset = false

	flow_frac = ExactMath.rat(1, 1)
	load_frac = ExactMath.rat(1, 1)
	xenon_pcm = ExactMath.rat(0, 1)
	stuck_bank = ""
	manual_flow_override = -1.0
	manual_load_override = -1.0
	power_pct = 0.0
	revenue_usd = 0.0

	pending_events.clear()
	pending_events.append("SIMULATION RESET -- REACTOR SUBCRITICAL")
	history.clear()
	range_reported = false
	return snapshot()


## Advance the plant by `steps` fixed PHYSICS_DT ticks. The operator's
## button press is an edge and belongs to the first step only.
func tick(steps: int, target_a: float, target_b: float,
		operator_scram: bool, faults_enabled: bool = true) -> Dictionary:
	steps = clampi(steps, 0, MAX_STEPS_PER_TICK)
	history.clear()

	if not game_over and not scram:
		rod_target_a = ExactMath.clamp_rat(ReactorCore.as_rat(target_a),
				ExactMath.rat(0, 1), ExactMath.rat(100, 1))
		rod_target_b = ExactMath.clamp_rat(ReactorCore.as_rat(target_b),
				ExactMath.rat(0, 1), ExactMath.rat(100, 1))

	for i in range(steps):
		_substep(ReactorCore.PHYSICS_DT, operator_scram and i == 0,
				faults_enabled)

	return snapshot()


func _substep(dt: float, operator_scram: bool, faults_enabled: bool) -> void:
	t_ms += ReactorCore.TIME_MS_PER_STEP
	step_count += 1

	# 1. Rod drives -- finite speed, and a seized bank does not move.
	rod_a = ReactorCore.drive_rod(rod_a, rod_target_a, ExactMath.rat_from_decimal("0.05"), stuck_bank == "A")
	rod_b = ReactorCore.drive_rod(rod_b, rod_target_b, ExactMath.rat_from_decimal("0.05"), stuck_bank == "B")

	# 2. Decay heat keeps the core warm long after the rods are in.
	var decay: Dictionary = ExactMath.rat(0, 1)
	if scram:
		decay = ReactorCore.decay_heat_pct(flux_at_scram, t_ms - scram_t_ms)

	# 3. Integrate the core.
	core.step(dt, rod_a, rod_b, flow_frac, load_frac, xenon_pcm, decay)
	# The integrator's last-resort backstop held a value at its range limit.
	# It never should; if it does, say so once (mirrors reactor_host.py).
	if core.range_limited and not range_reported:
		range_reported = true
		pending_events.append(RANGE_LIMIT_EVENT)

	if not vm_ready:
		history.append([core.flux_percent(), core.fuel_temp()])
		return

	# 4. Run the policy. Its outputs are the plant's boundary conditions for
	#    the *next* substep -- one 50 ms lag, which keeps the loop acyclic
	#    and is mirrored exactly by the Python reference.
	scram_requested = false
	scram_reason = ""
	trip_reset = false
	alarm_level = 0
	alarm_text = ""

	var inputs := {
		"t": _bound(t_exact()),
		"flux_pct": core.flux_percent(),
		"fuel_temp_c": core.fuel_temp(),
		"mod_temp_c": core.mod_temp(),
		"out_temp_c": core.out_temp(),
		"pressure_mpa": core.pressure(),
		"reactivity_pcm": core.reactivity_pcm_float(),
		"decay_heat_pct": _bound(decay),
		"xenon_worth_pcm": core.xenon_worth_pcm(),
		"void_pct": core.void_percent(),
		"rod_a": _bound(rod_a),
		"rod_b": _bound(rod_b),
		"rod_target_a": _bound(rod_target_a),
		"rod_target_b": _bound(rod_target_b),
		"scram": scram,
		"scram_elapsed": _bound(scram_elapsed_exact()),
		"operator_scram": operator_scram,
		"game_over": game_over,
		"victory": victory,
		"meltdown": meltdown,
	}

	# The operator's valves are forced inside the VM, after the fault bodies
	# and before the signals -- so they beat any fault, and the loss-of-flow
	# trip channel sees an operator-closed valve exactly like a failed pump.
	var overrides := {}
	if manual_flow_override >= 0.0:
		overrides["flow_frac"] = manual_flow_override
	if manual_load_override >= 0.0:
		overrides["load_frac"] = manual_load_override

	if not vm.tick(dt, inputs, faults_enabled, overrides):
		error = "NovaLang: " + vm.error
		push_error("[NovaBridge] " + error)
		vm_ready = false
		pending_events.append("CONTROL LOGIC FAULT -- " + vm.error)
		engine_error.emit(error)
		return

	flow_frac = ReactorCore.as_rat(vm.get_global("flow_frac", 1.0))
	load_frac = ReactorCore.as_rat(vm.get_global("load_frac", 1.0))

	# Electrical output, not neutron flux: neutron flux is fission power
	# only, but the heat actually available to make steam is fission
	# *plus* decay heat (`decay`, above) -- real plants absolutely do sell
	# power off decay heat, so a SCRAM does not zero this out by itself.
	# It's still capped at rated capacity (a generator does not sell
	# 150 % of nameplate just because the core is running a spike), and
	# still zeroed by a tripped turbine or stalled coolant flow, because
	# heat nobody is carrying to a spinning generator earns nothing.
	var thermal := ExactMath.rat_add(core.flux_percent_exact(), decay)
	thermal = ExactMath.clamp_rat(thermal, ExactMath.rat(0, 1), ExactMath.rat(100, 1))
	var power := ExactMath.rat_mul(ExactMath.rat_mul(thermal, flow_frac), load_frac)
	power_pct = _bound(power)
	# revenue += power/100 * 1000 MW * 45 $/MWh * 0.05/3600 h
	#         = power * 45 / 7200 = power / 160
	var earned := ExactMath.rat_div(power, ExactMath.rat(160, 1))
	revenue_usd = _bound(ExactMath.rat_add(ReactorCore.as_rat(revenue_usd), earned))

	xenon_pcm = ReactorCore.as_rat(vm.get_global("xenon_pcm", 0.0))
	stuck_bank = String(vm.get_global("stuck_bank", ""))
	state_name = String(vm.get_global("state", "STARTUP"))
	# NovaLang may drive the rods itself (the optional autopilot rule).
	rod_target_a = ReactorCore.as_rat(vm.get_global("rod_target_a", _bound(rod_target_a)))
	rod_target_b = ReactorCore.as_rat(vm.get_global("rod_target_b", _bound(rod_target_b)))

	if scram_requested and not scram:
		_latch_scram()
	elif trip_reset and scram:
		scram = false

	for line in vm.drain_output():
		pending_events.append(String(line))

	history.append([core.flux_percent(), core.fuel_temp()])


## Rods slam in -- a real scram drops them under gravity, bypassing the
## normal drive-rate limit on purpose -- except a bank a rod_stuck fault
## has already seized stays exactly where it is, gravity or not. That is
## what lets the automatic trip still fail you if you push the plant
## while a bank is already seized: the alarm still fires and the other
## bank still drops on schedule, but a genuinely stuck rod does not
## un-stick itself just because the protection system asked it to. Only
## one bank is ever stuck at a time (see reactor_rules.nova's fault
## injector), so a scram is never fully inert -- just possibly not
## enough on its own.
func _latch_scram() -> void:
	flux_at_scram = core.flux_percent_exact()
	scram = true
	scram_t_ms = t_ms
	if stuck_bank != "A":
		rod_a = ExactMath.rat(0, 1)
	if stuck_bank != "B":
		rod_b = ExactMath.rat(0, 1)
	rod_target_a = ExactMath.rat(0, 1)
	rod_target_b = ExactMath.rat(0, 1)


## Two scalars and an amplitude are all the GPU needs to draw the whole
## 10x10 core map. Asymmetric insertion tilts the flux toward the withdrawn
## bank; losing flow pushes the hot spot toward the outlet.
func _peaking() -> Dictionary:
	return {
		"tilt_x": _bound(ExactMath.clamp_rat(
				ExactMath.rat_div(ExactMath.rat_sub(rod_a, rod_b), ExactMath.rat(100, 1)),
				ExactMath.rat(-1, 1), ExactMath.rat(1, 1))),
		"tilt_y": _bound(ExactMath.clamp_rat(
				ExactMath.rat_mul(ExactMath.rat_sub(ExactMath.rat(1, 1), flow_frac),
						ExactMath.rat_from_decimal("0.6")),
				ExactMath.rat(-1, 1), ExactMath.rat(1, 1))),
		"amp": 0.65,
		"n": GRID_N,
	}


func t_exact() -> Dictionary:
	return ExactMath.rat_div(ExactMath.rat(t_ms, 1), ExactMath.rat(1000, 1))


func scram_elapsed_exact() -> Dictionary:
	if not scram:
		return ExactMath.rat(0, 1)
	return ExactMath.rat_div(ExactMath.rat(t_ms - scram_t_ms, 1), ExactMath.rat(1000, 1))


func _bound(value: Dictionary) -> float:
	return ExactMath.rat_to_boundary_float(value)


func snapshot() -> Dictionary:
	var events: Array = pending_events.duplicate()
	pending_events.clear()

	var fault = null
	if vm_ready and vm.active_fault != null:
		var f: Dictionary = vm.active_fault
		fault = {
			"name": f["name"],
			"label": f["label"],
			"elapsed": float(vm.get_global("fault_elapsed", 0.0)),
			"duration": float(vm.get_global("fault_duration", 0.0)),
		}

	return {
		"ok": error == "",
		"t": _bound(t_exact()),
		"t_text": ExactMath.decimal_places(t_exact(), 3),
		"steps": step_count,
		"flux_pct": core.flux_percent(),
		"flux_pct_text": ExactMath.decimal_places(core.flux_percent_exact(), 12),
		"fuel_temp_c": core.fuel_temp(),
		"fuel_temp_c_text": ExactMath.decimal_places(core.fuel_temp_exact(), 12),
		"mod_temp_c": core.mod_temp(),
		"out_temp_c": core.out_temp(),
		"pressure_mpa": core.pressure(),
		"pressure_mpa_text": ExactMath.decimal_places(core.pressure_exact(), 12),
		"void_pct": core.void_percent(),
		"void_pct_text": ExactMath.decimal_places(core.void_percent_exact(), 12),
		"reactivity_pcm": core.reactivity_pcm_float(),
		"reactivity_pcm_text": ExactMath.decimal_places(core.reactivity_pcm, 12),
		"xenon_pcm_text": ExactMath.decimal_places(ExactMath.rat_add(xenon_pcm, core.xenon_worth_pcm_exact()), 12),
		"rod_a": _bound(rod_a),
		"rod_a_text": ExactMath.decimal_places(rod_a, 6),
		"rod_b": _bound(rod_b),
		"rod_target_a": _bound(rod_target_a),
		"rod_target_b": _bound(rod_target_b),
		"flow_frac": _bound(flow_frac),
		"load_frac": _bound(load_frac),
		"power_pct": power_pct,
		"revenue_usd": revenue_usd,
		# The core's own xenon-135 plus any extra a mod's rules add.
		"xenon_pcm": _bound(ExactMath.rat_add(xenon_pcm, core.xenon_worth_pcm_exact())),
		"stuck_bank": stuck_bank,
		"scram": scram,
		"scram_elapsed": _bound(scram_elapsed_exact()),
		"state": state_name,
		"alarm_level": alarm_level,
		"alarm_text": alarm_text,
		"fault": fault,
		"peak": _peaking(),
		"game_over": game_over,
		"victory": victory,
		"events": events,
		"history": history.duplicate(),
		"backend": "gdscript",
		"error": error,
	}
