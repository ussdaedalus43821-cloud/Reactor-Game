extends SceneTree

## parity_check.gd -- verify the GDScript interpreter matches the reference.
##
## The NovaLang implementation that ships is this one, in GDScript. The
## reference implementation in reference/ is Python and never ships -- its
## job is to state, precisely, what the answer is supposed to be.
##
## tools/gen_conformance.py runs a corpus of NovaLang programs through the
## reference and records, for each, the exact lines print() emitted, the
## exact host calls made and the exact error text. It also records a
## deterministic reactor trace: reactor_rules.nova driven through a scripted
## rod program with the fault injector off -- plus one trace per fault that
## is forced at full power (fault_traces), for the trips only a fault can
## reach. This script replays all of it
## inside Godot, through *both* GDScript backends in turn (NovaVM2, the
## bytecode VM, and NovaEvaluator, the tree-walker kept as its reference),
## and diffs every one against the Python oracle.
##
## That is how an interpreter no CI machine can run still gets verified --
## and how the VM gets held to the exact same bar the tree-walker always
## has been, not just "doesn't crash" (nova_compiler_test.gd's job).
##
## Run it headless -- exits non-zero on any mismatch in either backend, so
## it drops straight into a build pipeline:
##
##     godot --headless --path godot --script res://scripts/nova/parity_check.gd
##
## Reactor-trace numbers are exact decimal strings produced by the integer
## physics core. The comparison is string equality, not a float tolerance.

const CONFORMANCE := "res://scripts/nova/conformance.json"

var failures: Array = []
var checked := 0

## Which backend every NovaVM this pass constructs should use -- set once
## per lap around the backend loop in _initialize(), read by _make_vm()
## and _check_reactor_trace().
var _use_vm2 := true


func _initialize() -> void:
	print("NovaLang parity check")
	print("  reference: reference/ (python), replayed in GDScript")

	var doc := _load_conformance()
	if doc.is_empty():
		_finish(2)
		return

	var overall_ok := true
	for use_vm2 in [true, false]:
		_use_vm2 = use_vm2
		var label := "bytecode VM" if use_vm2 else "tree-walker"
		failures = []
		checked = 0
		print("")
		print("---- backend: %s ----" % label)

		var modules: Dictionary = doc.get("modules", {})
		for entry in doc.get("cases", []):
			_check_case(entry, modules)

		if doc.has("reactor_trace"):
			_check_reactor_trace(doc["reactor_trace"])

		for fault_trace in doc.get("fault_traces", []):
			_check_reactor_trace(fault_trace)

		print("")
		if failures.is_empty():
			print("parity OK (%s) -- %d checks, GDScript matches the reference" % [label, checked])
		else:
			overall_ok = false
			print("%d parity failure(s) out of %d checks (%s):" % [failures.size(), checked, label])
			for f in failures:
				print("  FAIL  " + String(f))

	# The bare physics core does not depend on the NovaLang backend, so its
	# traces run once, after both backend laps.
	var core_traces: Array = doc.get("core_traces", [])
	if not core_traces.is_empty():
		failures = []
		checked = 0
		print("")
		print("---- physics core (substeps, splits, range limits) ----")
		for trace in core_traces:
			_check_core_trace(trace)
		print("")
		if failures.is_empty():
			print("core parity OK -- %d checks, ReactorCore matches the reference" % checked)
		else:
			overall_ok = false
			print("%d core parity failure(s) out of %d checks:" % [failures.size(), checked])
			for f in failures:
				print("  FAIL  " + String(f))

	_finish(0 if overall_ok else 1)


func _finish(code: int) -> void:
	quit(code)


## Every check below builds its own NovaVM(s) through this instead of
## `NovaVM.new(...)` directly, so each one picks up whichever backend the
## current lap of _initialize()'s loop is checking.
func _make_vm(generator: RandomNumberGenerator = null, reader: Callable = Callable()) -> NovaVM:
	var vm := NovaVM.new(generator, reader)
	vm.use_bytecode_vm = _use_vm2
	return vm


func _load_conformance() -> Dictionary:
	if not FileAccess.file_exists(CONFORMANCE):
		print("  missing %s -- run: python3 tools/gen_conformance.py" % CONFORMANCE)
		return {}
	var f := FileAccess.open(CONFORMANCE, FileAccess.READ)
	if f == null:
		print("  cannot open %s" % CONFORMANCE)
		return {}
	var parsed = JSON.parse_string(f.get_as_text())
	f.close()
	if typeof(parsed) != TYPE_DICTIONARY:
		print("  %s is not valid JSON" % CONFORMANCE)
		return {}
	return parsed


func _fail(name: String, what: String, expected, got) -> void:
	failures.append("%s: %s\n          expected %s\n          got      %s"
			% [name, what, JSON.stringify(expected), JSON.stringify(got)])


# ==========================================================================
# Language cases
# ==========================================================================

func _check_case(entry: Dictionary, modules: Dictionary) -> void:
	var name := String(entry["name"])
	checked += 1

	var host_calls: Array = []
	var rng := RandomNumberGenerator.new()
	rng.seed = 12345
	var vm := _make_vm(rng, func(path): return modules.get(path))

	for fn_name in entry.get("_host", ["log", "alarm", "scram", "reset_trip",
			"meltdown", "victory", "inject_fault", "clear_fault"]):
		var captured := String(fn_name)
		vm.register_function(captured, func(args: Array):
			var parts: Array = []
			for a in args:
				parts.append(NovaEvaluator.text(a))
			host_calls.append(captured + "(" + ", ".join(parts) + ")")
			return null)

	var ok := vm.eval(String(entry["source"]), name)

	if ok != bool(entry["ok"]):
		_fail(name, "ok flag", entry["ok"], ok)
		return
	if vm.error != String(entry["error"]):
		_fail(name, "error text", entry["error"], vm.error)
		return

	var got_output := vm.drain_output()
	if not _same_string_list(got_output, entry["output"]):
		_fail(name, "print output", entry["output"], got_output)
		return
	if not _same_string_list(host_calls, entry["host_calls"]):
		_fail(name, "host calls", entry["host_calls"], host_calls)


func _same_string_list(got: Array, expected) -> bool:
	var want: Array = expected
	if got.size() != want.size():
		return false
	for i in range(got.size()):
		if String(got[i]) != String(want[i]):
			return false
	return true


# ==========================================================================
# End-to-end reactor trace
# ==========================================================================

func _check_reactor_trace(trace: Dictionary) -> void:
	var bridge := NovaBridge.new()
	bridge.start(String(trace.get("rules", "reactor_rules.nova")), _use_vm2)
	if not bridge.is_ready():
		failures.append("reactor trace: policy failed to load -- " + bridge.error)
		checked += 1
		return

	var program: Array = trace["rod_program"]
	var frames: Array = trace["frames"]
	var by_index := {}
	for entry in frames:
		var frame: Dictionary = entry
		by_index[int(frame["i"])] = frame

	# A fault trace names one fault to force just before step inject_at, the
	# way gen_conformance.py's fault_trace() does on the Python side.
	var fault_name := String(trace.get("fault", ""))
	var inject_at := int(trace.get("inject_at", -1))
	var label := "reactor trace" if fault_name == "" else "fault trace " + fault_name

	var steps := int(trace["steps"])
	for i in range(steps):
		var target := float(program[i])
		if fault_name != "" and i == inject_at:
			if not bridge.vm.inject_fault(fault_name):
				failures.append(label + ": cannot inject -- " + bridge.vm.error)
				checked += 1
				bridge.free()
				return
		var snap := bridge.tick(1, target, target, false, false)
		if not by_index.has(i):
			continue
		checked += 1
		_compare_frame(by_index[i], snap, i, label)

	bridge.free()


func _check_core_trace(trace: Dictionary) -> void:
	var label := "core trace " + String(trace["name"])
	var core := ReactorCore.new()
	var start: Dictionary = trace["start"]
	core.load_state(_ints(start["stored"]), _ints(start["rem"]),
			String(start["iodine"]).to_int(), String(start["xenon"]).to_int())
	var dt := String(trace["dt"])
	var rods := String(trace["rods"])
	var flow := String(trace["flow"])
	var load_frac := String(trace["load"])
	for entry in trace["frames"]:
		var frame: Dictionary = entry
		core.step(dt, rods, rods, flow, load_frac, "0", "0")
		checked += 1
		var where := "%s step %d" % [label, int(frame["i"])]
		for key in ["stored", "rem"]:
			var want: Array = frame[key]
			var got: Array = core.stored if key == "stored" else core.rem
			for i in range(10):
				if str(want[i]) != str(int(got[i])):
					_fail(where, "%s[%d]" % [key, i], want[i], int(got[i]))
					return
		if str(frame["iodine"]) != str(core.iodine):
			_fail(where, "iodine", frame["iodine"], core.iodine)
			return
		if str(frame["xenon"]) != str(core.xenon):
			_fail(where, "xenon", frame["xenon"], core.xenon)
			return
		if int(frame["substeps"]) != core.last_substeps:
			_fail(where, "substeps", frame["substeps"], core.last_substeps)
			return
		if bool(frame["range_limited"]) != core.range_limited:
			_fail(where, "range_limited", frame["range_limited"], core.range_limited)
			return


static func _ints(values: Array) -> Array:
	var out: Array = []
	for v in values:
		out.append(String(v).to_int())
	return out


func _compare_frame(want: Dictionary, got: Dictionary, index: int,
		trace_label: String = "reactor trace") -> void:
	var label := "%s frame %d (t=%s)" % [trace_label, index, str(want["t"])]
	for key in ["flux_pct", "fuel_temp_c", "pressure_mpa", "reactivity_pcm",
			"xenon_pcm", "void_pct", "rod_a", "t"]:
		var got_key: String = "t_text" if key == "t" else key + "_text"
		if str(want[key]) != str(got[got_key]):
			_fail(label, key, want[key], got[got_key])
			return
	if str(want["state"]) != str(got["state"]):
		_fail(label, "state", want["state"], got["state"])
		return
	if bool(want["scram"]) != bool(got["scram"]):
		_fail(label, "scram", want["scram"], got["scram"])
		return
	if int(want["alarm_level"]) != int(got["alarm_level"]):
		_fail(label, "alarm_level", want["alarm_level"], got["alarm_level"])
		return
	if not _same_string_list(got["events"], want["events"]):
		_fail(label, "events", want["events"], got["events"])
