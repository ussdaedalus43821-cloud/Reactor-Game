extends SceneTree

## Headless timing of the integer physics step.
## First line, kept for CI: step_timing avg_ms <n> steps <n>
## Then the same at steady power and right after a SCRAM, with how many RK4
## substeps each 0.05 s step took there (LAMBDA_STAR = 0.001 s splits steps
## while the rods are in).


func _initialize() -> void:
	var steps := 400
	var core := ReactorCore.new()
	for i in range(20):
		core.step(ReactorCore.PHYSICS_DT, 74, 74, 1, 1, 0, 0)
	var t0 := Time.get_ticks_usec()
	for i in range(steps):
		core.step(ReactorCore.PHYSICS_DT, 74, 74, 1, 1, 0, 0)
	var avg_ms := float(Time.get_ticks_usec() - t0) / 1000.0 / float(steps)
	print("step_timing avg_ms ", avg_ms, " steps ", steps)

	# A plant brought up over 60 s to 72 % and held to 120 s, then tripped.
	var plant := ReactorCore.new()
	for i in range(2400):
		var rods := 72.0 * minf(1.0, float(i) * 0.05 / 60.0)
		plant.step(ReactorCore.PHYSICS_DT, rods, rods, 1, 1, 0, 0)
	var hot := ReactorCore.new()
	hot.load_state(plant.stored.duplicate(), plant.rem.duplicate())
	_time(plant, "at_power", 72.0, 200)
	_time(plant, "after_scram", 0.0, 200)
	# The same plant tripped with its fuel at 1661 C, the hot case that the
	# exact-count splits are for.
	var hot_stored: Array = hot.stored.duplicate()
	var hot_rem: Array = hot.rem.duplicate()
	hot_stored[7] = 1661 * ReactorCore.TS
	hot_rem[7] = 0
	hot.load_state(hot_stored, hot_rem)
	_time(hot, "after_hot_scram_1661c", 0.0, 200)
	quit(0)


func _time(core: ReactorCore, label: String, rods: float, steps: int) -> void:
	var substeps := 0
	var t0 := Time.get_ticks_usec()
	for i in range(steps):
		core.step(ReactorCore.PHYSICS_DT, rods, rods, 1, 1, 0, 0)
		substeps += core.last_substeps
	var avg_ms := float(Time.get_ticks_usec() - t0) / 1000.0 / float(steps)
	print("step_timing %s avg_ms %.3f substeps_per_step %.2f steps %d"
			% [label, avg_ms, float(substeps) / float(steps), steps])
