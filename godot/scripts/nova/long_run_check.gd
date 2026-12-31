extends SceneTree

## Headless multi-hour physics run. Writes checkpoints every 10 in-game
## minutes so tools/check_long_run.py can require exact equality with the
## Python reference.
##
##   godot --headless --path godot --script res://scripts/nova/long_run_check.gd -- --hours=2

const CHECKPOINT_STEPS := 12000  # 600 s / 0.05 s


func _initialize() -> void:
	var hours := 2.0
	var out_path := "user://long_run_godot.json"
	for arg in OS.get_cmdline_user_args():
		var a := String(arg)
		if a.begins_with("--hours="):
			hours = float(a.substr(8))
		elif a.begins_with("--out="):
			out_path = a.substr(6)

	var steps := int(hours * 3600.0 / 0.05)
	var core := ReactorCore.new()
	var checkpoints: Array = []
	var windows: Array = []
	var peak_step_digits := 0
	var peak_stored_digits := 0
	var t0 := Time.get_ticks_msec()
	var window_t0 := t0
	var window_steps := 0

	for i in range(steps):
		var t := i * 0.05
		var target := 72.0
		if t < 60.0:
			target = 72.0 * (t / 60.0)
		core.step(ReactorCore.PHYSICS_DT, target, target, 1, 1, 0, 0)
		peak_step_digits = maxi(peak_step_digits, core.last_step_bits)
		peak_stored_digits = maxi(peak_stored_digits, core.state_max_bits())
		window_steps += 1
		if (i + 1) % CHECKPOINT_STEPS == 0 or i + 1 == steps:
			var now := Time.get_ticks_msec()
			windows.append({
				"step": i + 1,
				"avg_ms": float(now - window_t0) / float(window_steps),
				"stored_digits": peak_stored_digits,
				"step_digits": peak_step_digits,
			})
			checkpoints.append({
				"step": i + 1,
				"flux_pct": ExactMath.decimal_places(core.flux_percent_exact(), 12),
				"fuel_temp_c": ExactMath.decimal_places(core.fuel_temp_exact(), 12),
				"stored": core.stored.duplicate(),
				"rem": core.rem.duplicate(),
			})
			print("checkpoint step ", i + 1, " flux ", checkpoints[-1]["flux_pct"],
					" avg_ms ", windows[-1]["avg_ms"])
			window_t0 = now
			window_steps = 0

	var elapsed_ms := Time.get_ticks_msec() - t0
	var doc := {
		"steps": steps,
		"elapsed_ms": elapsed_ms,
		"avg_ms": float(elapsed_ms) / float(maxi(1, steps)),
		"peak_stored_digits": peak_stored_digits,
		"peak_step_digits": peak_step_digits,
		"windows": windows,
		"checkpoints": checkpoints,
	}
	var f := FileAccess.open(out_path, FileAccess.WRITE)
	if f == null:
		print("cannot write ", out_path)
		quit(2)
		return
	f.store_string(JSON.stringify(doc))
	f.close()
	print("wrote ", out_path, " avg_ms ", doc["avg_ms"])
	quit(0)
