class_name ReactorCore
extends RefCounted

## Six-group point kinetics + lumped thermal-hydraulics, fixed-step RK4.
##
## Stored state is integers at fixed scales. Exact rationals are used only
## inside one step. At the end of the step each component is rounded
## half-up once, and the leftover is carried as an integer remainder.
## tools/check_parity.py checks the decimal constants against the reference.

const BETA_I_TEXT := ["0.000215", "0.001424", "0.001274", "0.002568", "0.000748", "0.000273"]
const LAMBDA_I_TEXT := ["0.0124", "0.0305", "0.111", "0.301", "1.14", "3.01"]
const BETA_I_INT := [215000, 1424000, 1274000, 2568000, 748000, 273000]
const LAMBDA_I_INT := [12400, 30500, 111000, 301000, 1140000, 3010000]
const BETA_TOTAL_INT := 6502000

const PHYSICS_DT := 0.05
const PHYSICS_HZ := 20
const TIME_MS_PER_STEP := 50

const NS := 1000000000000000
const TS := 1000000
const NRS := 1000000000000000000
const TRS := 1000000000000
const RS := 1000000

var stored: Array = []
var rem: Array = []
var reactivity_pcm: Dictionary = {}
var last_step_bits := 0

var _beta: Array = []
var _lambda: Array = []
var _beta_total: Dictionary = {}
var _lambda_star: Dictionary = {}
var _dt: Dictionary = {}
var _c_htc_fm: Dictionary = {}
var _c_htc_mo: Dictionary = {}
var _c_worth_span: Dictionary = {}
var _c_worth_min: Dictionary = {}
var _c_doppler: Dictionary = {}
var _c_mod: Dictionary = {}
var _c_pbase: Dictionary = {}
var _c_pslope: Dictionary = {}
var _c_pmin: Dictionary = {}
var _c_pmax: Dictionary = {}
var _c_min_flux: Dictionary = {}

var _rod_a: Dictionary = {}
var _rod_b: Dictionary = {}
var _flow: Dictionary = {}
var _load: Dictionary = {}
var _xenon: Dictionary = {}
var _decay: Dictionary = {}


func _init() -> void:
	_load_consts()
	reset()


func _load_consts() -> void:
	_beta.clear()
	_lambda.clear()
	_beta_total = ExactMath.rat(0, 1)
	for i in range(6):
		var b := ExactMath.rat_from_decimal(BETA_I_TEXT[i])
		var lam := ExactMath.rat_from_decimal(LAMBDA_I_TEXT[i])
		_beta.append(b)
		_lambda.append(lam)
		_beta_total = ExactMath.rat_add(_beta_total, b)
	_lambda_star = ExactMath.rat_from_decimal("0.01")
	_dt = ExactMath.rat_from_decimal("0.05")
	_c_htc_fm = ExactMath.rat_from_decimal("1.6")
	_c_htc_mo = ExactMath.rat_from_decimal("1.2")
	_c_worth_span = ExactMath.rat_from_decimal("9000")
	_c_worth_min = ExactMath.rat_from_decimal("-3000")
	_c_doppler = ExactMath.rat_from_decimal("-1.8")
	_c_mod = ExactMath.rat_from_decimal("-6.0")
	_c_pbase = ExactMath.rat_from_decimal("15.5")
	_c_pslope = ExactMath.rat_from_decimal("0.02")
	_c_pmin = ExactMath.rat_from_decimal("0.1")
	_c_pmax = ExactMath.rat_from_decimal("22.0")
	_c_min_flux = ExactMath.rat_from_decimal("1e-12")


func reset() -> void:
	var n0 := ExactMath.rat(NS / 1000000, NS)
	var y: Array = [n0]
	for i in range(6):
		y.append(ExactMath.rat_mul(
				ExactMath.rat_div(_beta[i], ExactMath.rat_mul(_lambda_star, _lambda[i])),
				n0))
	var cold := ExactMath.rat(270, 1)
	y.append(cold)
	y.append(cold)
	y.append(cold)
	stored.resize(10)
	rem.resize(10)
	_store(y)
	reactivity_pcm = ExactMath.rat(0, 1)


func _scale_of(i: int) -> Array:
	if i < 7:
		return [NS, NRS]
	return [TS, TRS]


func _rat_state() -> Array:
	var y: Array = []
	for i in range(10):
		var scales := _scale_of(i)
		var base := ExactMath.rat(int(stored[i]), scales[0])
		var carried := ExactMath.rat(int(rem[i]), scales[1])
		y.append(ExactMath.rat_add(base, carried))
	return y


func _store(y: Array) -> void:
	var widest := 1
	for i in range(10):
		var scales := _scale_of(i)
		var yr: Dictionary = y[i]
		var stored_i := ExactMath.round_half_up_int(
				ExactMath.bi_mul_int(yr["num"], scales[0]), yr["den"])
		var stored_rat := ExactMath.rat(stored_i, scales[0])
		var leftover := ExactMath.rat_sub(yr, stored_rat)
		var rem_i := ExactMath.round_half_up_int(
				ExactMath.bi_mul_int(leftover["num"], scales[1]), leftover["den"])
		stored[i] = stored_i
		rem[i] = rem_i
		widest = maxi(widest, ExactMath.bi_to_string(yr["num"]).length())
		widest = maxi(widest, ExactMath.bi_to_string(yr["den"]).length())
	last_step_bits = widest


func state_max_bits() -> int:
	var widest := 1
	for i in range(10):
		widest = maxi(widest, str(absi(int(stored[i]))).length())
		widest = maxi(widest, str(absi(int(rem[i]))).length())
	return widest


static func as_rat(v) -> Dictionary:
	if typeof(v) == TYPE_DICTIONARY and (v as Dictionary).has("num"):
		return v
	if typeof(v) == TYPE_INT:
		return ExactMath.rat(int(v), 1)
	if typeof(v) == TYPE_STRING:
		return ExactMath.rat_from_decimal(String(v))
	var rf := ExactMath.rat_from_float(float(v))
	var scaled := ExactMath.round_half_up_int(
			ExactMath.bi_mul_int(rf["num"], RS), rf["den"])
	return ExactMath.rat(scaled, RS)


func bank_worth_pcm(position_percent) -> Dictionary:
	var x := ExactMath.clamp_rat(as_rat(position_percent), ExactMath.rat(0, 1), ExactMath.rat(100, 1))
	x = ExactMath.rat_div(x, ExactMath.rat(100, 1))
	return ExactMath.rat_add(_c_worth_min,
			ExactMath.rat_mul(_c_worth_span, ExactMath.rat_mul(x, ExactMath.rat_mul(x, x))))


func doppler_reactivity_pcm(fuel_temp_c) -> Dictionary:
	return ExactMath.rat_mul(_c_doppler,
			ExactMath.rat_sub(as_rat(fuel_temp_c), ExactMath.rat(300, 1)))


func moderator_reactivity_pcm(mod_temp_c) -> Dictionary:
	return ExactMath.rat_mul(_c_mod,
			ExactMath.rat_sub(as_rat(mod_temp_c), ExactMath.rat(290, 1)))


func total_reactivity_pcm(rod_a, rod_b, fuel_temp_c, mod_temp_c, xenon_pcm) -> Dictionary:
	var rho := ExactMath.rat_add(bank_worth_pcm(rod_a), bank_worth_pcm(rod_b))
	rho = ExactMath.rat_add(rho, doppler_reactivity_pcm(fuel_temp_c))
	rho = ExactMath.rat_add(rho, moderator_reactivity_pcm(mod_temp_c))
	return ExactMath.rat_add(rho, as_rat(xenon_pcm))


func pressure_from_mod_temp(mod_temp_c) -> Dictionary:
	var p := ExactMath.rat_add(_c_pbase,
			ExactMath.rat_mul(_c_pslope,
					ExactMath.rat_sub(as_rat(mod_temp_c), ExactMath.rat(290, 1))))
	return ExactMath.clamp_rat(p, _c_pmin, _c_pmax)


func n_exact() -> Dictionary:
	return ExactMath.rat_add(ExactMath.rat(int(stored[0]), NS), ExactMath.rat(int(rem[0]), NRS))


func flux_percent_exact() -> Dictionary:
	return ExactMath.rat_mul(n_exact(), ExactMath.rat(100, 1))


func fuel_temp_exact() -> Dictionary:
	return ExactMath.rat_add(ExactMath.rat(int(stored[7]), TS), ExactMath.rat(int(rem[7]), TRS))


func mod_temp_exact() -> Dictionary:
	return ExactMath.rat_add(ExactMath.rat(int(stored[8]), TS), ExactMath.rat(int(rem[8]), TRS))


func out_temp_exact() -> Dictionary:
	return ExactMath.rat_add(ExactMath.rat(int(stored[9]), TS), ExactMath.rat(int(rem[9]), TRS))


func pressure_exact() -> Dictionary:
	return pressure_from_mod_temp(mod_temp_exact())


func flux_percent() -> float:
	return ExactMath.rat_to_boundary_float(flux_percent_exact())


func fuel_temp() -> float:
	return ExactMath.rat_to_boundary_float(fuel_temp_exact())


func mod_temp() -> float:
	return ExactMath.rat_to_boundary_float(mod_temp_exact())


func out_temp() -> float:
	return ExactMath.rat_to_boundary_float(out_temp_exact())


func pressure() -> float:
	return ExactMath.rat_to_boundary_float(pressure_exact())


func reactivity_pcm_float() -> float:
	return ExactMath.rat_to_boundary_float(reactivity_pcm)


func _derivs(y: Array) -> Array:
	var n: Dictionary = y[0]
	var t_fuel: Dictionary = y[7]
	var t_mod: Dictionary = y[8]
	var t_out: Dictionary = y[9]
	var rho_pcm := total_reactivity_pcm(_rod_a, _rod_b, t_fuel, t_mod, _xenon)
	var rho := ExactMath.rat_div(rho_pcm, ExactMath.rat(100000, 1))
	var dn := ExactMath.rat_mul(
			ExactMath.rat_div(ExactMath.rat_sub(rho, _beta_total), _lambda_star), n)
	for i in range(6):
		dn = ExactMath.rat_add(dn, ExactMath.rat_mul(_lambda[i], y[1 + i]))
	var out: Array = [dn]
	for i in range(9):
		out.append(ExactMath.rat(0, 1))
	for i in range(6):
		out[1 + i] = ExactMath.rat_sub(
				ExactMath.rat_mul(ExactMath.rat_div(_beta[i], _lambda_star), n),
				ExactMath.rat_mul(_lambda[i], y[1 + i]))
	var p_percent := ExactMath.rat_add(ExactMath.rat_mul(n, ExactMath.rat(100, 1)), _decay)
	var htc_fm := _c_htc_fm
	var htc_mo := _c_htc_mo
	out[7] = ExactMath.rat_div(
			ExactMath.rat_sub(p_percent,
					ExactMath.rat_mul(htc_fm, ExactMath.rat_mul(_flow, ExactMath.rat_sub(t_fuel, t_mod)))),
			ExactMath.rat(2, 1))
	out[8] = ExactMath.rat_div(
			ExactMath.rat_sub(
					ExactMath.rat_mul(htc_fm, ExactMath.rat_mul(_flow, ExactMath.rat_sub(t_fuel, t_mod))),
					ExactMath.rat_mul(htc_mo, ExactMath.rat_mul(_load, ExactMath.rat_mul(_flow,
							ExactMath.rat_sub(t_mod, ExactMath.rat(270, 1)))))),
			ExactMath.rat(8, 1))
	out[9] = ExactMath.rat_div(ExactMath.rat_sub(t_mod, t_out), ExactMath.rat(3, 1))
	return out


func _rk4(y: Array, dt: Dictionary) -> Array:
	var half := ExactMath.rat_div(dt, ExactMath.rat(2, 1))
	var k1 := _derivs(y)
	var y2: Array = []
	for i in range(10):
		y2.append(ExactMath.rat_add(y[i], ExactMath.rat_mul(half, k1[i])))
	var k2 := _derivs(y2)
	var y3: Array = []
	for i in range(10):
		y3.append(ExactMath.rat_add(y[i], ExactMath.rat_mul(half, k2[i])))
	var k3 := _derivs(y3)
	var y4: Array = []
	for i in range(10):
		y4.append(ExactMath.rat_add(y[i], ExactMath.rat_mul(dt, k3[i])))
	var k4 := _derivs(y4)
	var sixth := ExactMath.rat_div(dt, ExactMath.rat(6, 1))
	var out: Array = []
	for i in range(10):
		var combo := ExactMath.rat_add(k1[i], ExactMath.rat_mul(ExactMath.rat(2, 1), k2[i]))
		combo = ExactMath.rat_add(combo, ExactMath.rat_mul(ExactMath.rat(2, 1), k3[i]))
		combo = ExactMath.rat_add(combo, k4[i])
		out.append(ExactMath.rat_add(y[i], ExactMath.rat_mul(sixth, combo)))
	return _sanitise(out)


func _sanitise(y: Array) -> Array:
	var min_flux := _c_min_flux
	if ExactMath.rat_cmp(y[0], min_flux) < 0:
		y[0] = min_flux
	for i in range(1, 7):
		if ExactMath.rat_cmp(y[i], ExactMath.rat(0, 1)) < 0:
			y[i] = ExactMath.rat(0, 1)
	var floor_t := ExactMath.rat(-50, 1)
	var ceil_t := ExactMath.rat(12000, 1)
	for i in range(7, 10):
		y[i] = ExactMath.clamp_rat(y[i], floor_t, ceil_t)
	return y


func step(dt, rod_a, rod_b, flow_frac, load_frac, xenon_pcm, decay_pct) -> Dictionary:
	_rod_a = as_rat(rod_a)
	_rod_b = as_rat(rod_b)
	_flow = as_rat(flow_frac)
	_load = as_rat(load_frac)
	_xenon = as_rat(xenon_pcm)
	_decay = as_rat(decay_pct)
	var dt_r := _dt
	if typeof(dt) == TYPE_DICTIONARY and (dt as Dictionary).has("num"):
		dt_r = dt
	elif typeof(dt) == TYPE_STRING:
		dt_r = ExactMath.rat_from_decimal(String(dt))
	elif typeof(dt) == TYPE_FLOAT or typeof(dt) == TYPE_INT:
		dt_r = as_rat(dt)
	var y := _rk4(_rat_state(), dt_r)
	_store(y)
	reactivity_pcm = total_reactivity_pcm(_rod_a, _rod_b, fuel_temp_exact(),
			mod_temp_exact(), _xenon)
	return reactivity_pcm


static func drive_rod(position, target, dt, stuck: bool):
	if stuck:
		return as_rat(position)
	var pos := as_rat(position)
	var tgt := ExactMath.clamp_rat(as_rat(target), ExactMath.rat(0, 1), ExactMath.rat(100, 1))
	var diff := ExactMath.rat_sub(tgt, pos)
	var max_delta := ExactMath.rat_mul(ExactMath.rat(20, 1), as_rat(dt))
	if ExactMath.rat_cmp(ExactMath.rat_abs(diff), max_delta) <= 0:
		return tgt
	var stepped := ExactMath.rat_add(pos, max_delta if ExactMath.rat_cmp(diff, ExactMath.rat(0, 1)) > 0 else ExactMath.rat_neg(max_delta))
	return ExactMath.clamp_rat(stepped, ExactMath.rat(0, 1), ExactMath.rat(100, 1))


static func decay_heat_pct(flux_pct_at_scram, seconds_since_scram, initial_frac, tau_s) -> Dictionary:
	var frac := ExactMath.rat_div(as_rat(flux_pct_at_scram), ExactMath.rat(100, 1))
	if ExactMath.rat_cmp(frac, ExactMath.rat(0, 1)) < 0:
		frac = ExactMath.rat(0, 1)
	var exponent := ExactMath.rat_neg(ExactMath.rat_div(as_rat(seconds_since_scram), as_rat(tau_s)))
	return ExactMath.rat_mul(as_rat(initial_frac), ExactMath.rat_mul(frac, ExactMath.exp_rat(exponent)))
