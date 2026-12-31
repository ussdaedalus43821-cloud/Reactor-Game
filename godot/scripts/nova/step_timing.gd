extends SceneTree

## Headless timing of the integer physics step.
## Prints one line: step_timing avg_ms <n> steps <n>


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
	quit(0)
