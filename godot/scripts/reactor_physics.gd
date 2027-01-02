class_name ReactorCore
extends RefCounted

## Six-group point kinetics + lumped thermal-hydraulics, fixed-step RK4.
##
## Integer fixed-scale port of reference/reactor_physics.py. Working state
## is held at 1e-18 and 1e-12 degC. Each multiply-divide rounds half-up.
## The stored state is coarser, and the leftover working units are carried.
##
## A step of any length runs as equal substeps of at most 0.05 s, each cut
## into as many equal parts as _split_count() says explicit RK4 needs (at
## most MAX_SPLIT_K at a time, MAX_SPLIT_FACTOR in all). Every RK4 stage and result is checked against
## the range limits, so no wide product passes 1e36 and no stored value
## passes 2^63. See the reference module's docstring; the two must match
## bit for bit.

const BETA_I_TEXT := ["0.000215", "0.001424", "0.001274", "0.002568", "0.000748", "0.000273"]
const LAMBDA_I_TEXT := ["0.0124", "0.0305", "0.111", "0.301", "1.14", "3.01"]
const BETA_I_INT := [215000, 1424000, 1274000, 2568000, 748000, 273000]
const LAMBDA_I_INT := [12400, 30500, 111000, 301000, 1140000, 3010000]
const BETA_TOTAL_INT := 6502000

## Prompt-neutron generation time, as 1e11 * Lambda. TEMPORARY STAND-IN,
## NOT THE REAL VALUE: 0.001 s, against a real 0.00002 s. The real value
## needs 16 to 256 RK4 substeps per 0.05 s step, too slow for GDScript.
## PLAN: move to the real value when this core moves into the C++
## GDExtension plugin. See LAMBDA_STAR in reference/reactor_physics.py.
const LAMBDA_DIV := 100000000

const PHYSICS_DT := 0.05
const PHYSICS_HZ := 20
const TIME_MS_PER_STEP := 50

const NW := 1000000000000000000
const TW := 1000000000000
const NS := 1000000000000
const TS := 1000000
const NRS := NW
const TRS := TW
const RS := 1000000
const FS := 1000000
const PCM_U := 1000000
const ROD_FULL := 100000000

const BETA_UPCM := [21500000, 142400000, 127400000, 256800000, 74800000, 27300000]
const BETA_TOTAL_UPCM := 650200000
const LAMBDA_NUM := [124, 305, 1110, 3010, 11400, 30100]
const LAMBDA_DEN := 10000
const MIN_N_W := 10000

const MAX_SUBSTEP_NUM := 1
const MAX_SUBSTEP_DEN := 20
const MAX_SPLIT_FACTOR := 4096
const MAX_SPLIT_K := 16
const STIFF_RATE_BASE := 4

# Range limits in working units, as decimal strings for the wide integers:
# n <= 1e5, each precursor <= 5e6, |temperature| <= 1e5 degC.
# Xenon-135: iodine and xenon as fractions of their 100 % flux equilibrium,
# at XE_SCALE, stepped once per 0.05 s substep with an integer Heun step.
# XENON_TIME_SCALE = 60 IS A TEMPORARY STAND-IN, NOT REAL TIMING: xenon
# builds and peaks 60 times faster than in a real plant, so it shows within
# a 15-minute shift. See the reference core for the equations.
const XENON_TIME_SCALE := 60
const XE_SCALE := 1000000000000
const XE_RATE_DEN := 1000000000
const XE_LAMBDA_I := 29306
const XE_LAMBDA_X := 21066
const XE_MAX_SPLIT := 4096
const XE_BURN := 79500
const XE_F_I := 953
const XE_F_X := 47
const XE_WORTH_UPCM := 2700000000
# i <= 1e6, x <= 100: keeps n * (rho - beta) under 1e36 at the n limit.
const XE_I_LIMIT := 1000000000000000000
const XE_X_LIMIT := 100000000000000
const _XE_A_I := XENON_TIME_SCALE * XE_LAMBDA_I
const _XE_A_X := XENON_TIME_SCALE * XE_LAMBDA_X
const _XE_A_B := XENON_TIME_SCALE * XE_BURN
const _XE_A_XB := XENON_TIME_SCALE * (XE_LAMBDA_X + XE_BURN)

const N_LIMIT_W_TEXT := "100000000000000000000000"
const C_LIMIT_W_TEXT := "5000000000000000000000000"
const T_LIMIT_W_TEXT := "100000000000000000"

var stored: Array = []
var rem: Array = []
var reactivity_pcm: Dictionary = {}
var last_step_bits := 0
var last_substeps := 0
var range_limited := false
var iodine := 0
var xenon := 0
## false freezes iodine and xenon at zero, for tests of the kinetics alone;
## mirrors ReactorPhysics(model_xenon=...) in the reference.
var model_xenon := true

var _y: Array = []
var _rod_a := 0
var _rod_b := 0
var _flow := 0
var _load := 0
var _xenon := 0
var _decay := 0


func _init() -> void:
	reset()


func reset() -> void:
	var n_w := ExactMath.w_from_int(NW / 1000000)
	var y: Array = [n_w]
	for i in range(6):
		var produced := ExactMath.w_mul_div(n_w, BETA_UPCM[i], LAMBDA_DIV)
		y.append(ExactMath.w_mul_div(produced, LAMBDA_DEN, LAMBDA_NUM[i]))
	var cold := ExactMath.w_from_int(292 * TW)
	y.append(cold)
	y.append(cold)
	y.append(cold)
	stored.resize(10)
	rem.resize(10)
	_store(y)
	iodine = 0
	xenon = 0
	reactivity_pcm = ExactMath.rat(0, 1)
	last_substeps = 0
	range_limited = false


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


static func _round_scaled(v, scale: int) -> int:
	# Boundary quantization to integer micro-units. Rationals that already
	# fit in native ints stay on the wide-integer path.
	if typeof(v) == TYPE_INT:
		return int(v) * scale
	if typeof(v) == TYPE_DICTIONARY and (v as Dictionary).has("num"):
		var r: Dictionary = v
		var num_ok: bool = r["num"]["limbs"].size() <= 2
		var den_ok: bool = r["den"]["limbs"].size() <= 2
		if num_ok and den_ok:
			var num := ExactMath.bi_to_int_checked(r["num"])
			var den := ExactMath.bi_to_int_checked(r["den"])
			return ExactMath.w_to_int(ExactMath.w_round_half_up(
					ExactMath.w_mul_int(ExactMath.w_from_int(num), scale),
					ExactMath.w_from_int(den)))
	var rat := as_rat(v)
	return ExactMath.round_half_up_int(ExactMath.bi_mul_int(rat["num"], scale), rat["den"])


static func as_micro(v) -> int:
	return _round_scaled(v, RS)


static func as_upcm(v) -> int:
	return _round_scaled(v, PCM_U)


static func _dt_ratio(dt) -> Array:
	if typeof(dt) == TYPE_DICTIONARY and (dt as Dictionary).has("num"):
		var r: Dictionary = dt
		if r["num"]["limbs"].size() <= 2 and r["den"]["limbs"].size() <= 2:
			return [ExactMath.bi_to_int_checked(r["num"]), ExactMath.bi_to_int_checked(r["den"])]
	var parsed := as_rat(dt)
	return [ExactMath.bi_to_int_checked(parsed["num"]), ExactMath.bi_to_int_checked(parsed["den"])]


static func bank_worth_upcm(rod_micro: int) -> int:
	var rod := clampi(rod_micro, 0, ROD_FULL)
	var rod2 := ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(rod), rod, ROD_FULL))
	var rod3 := ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(rod2), rod, ROD_FULL))
	var cubic := ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(9000 * PCM_U), rod3, ROD_FULL))
	return -3000 * PCM_U + cubic


static func bank_worth_pcm(position_percent) -> Dictionary:
	return ExactMath.rat(bank_worth_upcm(as_micro(position_percent)), PCM_U)


func _doppler_upcm(fuel_w: Array) -> int:
	var delta := ExactMath.w_sub(fuel_w, ExactMath.w_from_int(300 * TW))
	return ExactMath.w_to_int(ExactMath.w_mul_div(delta, -1800000, TW))


func _moderator_upcm(mod_w: Array) -> int:
	var delta := ExactMath.w_sub(mod_w, ExactMath.w_from_int(290 * TW))
	return ExactMath.w_to_int(ExactMath.w_mul_div(delta, -6000000, TW))


## te_w is the coolant energy temperature (y[8]).
func _rho_upcm(fuel_w: Array, te_w: Array) -> int:
	var cs := coolant_state(te_w)
	return _rho_parts(fuel_w, cs[0], int(cs[1]))


func _rho_parts(fuel_w: Array, tm_w: Array, void_u: int) -> int:
	return bank_worth_upcm(_rod_a) + bank_worth_upcm(_rod_b) \
			+ _doppler_upcm(fuel_w) + _moderator_upcm(tm_w) + void_upcm(void_u) + _xenon


# ---- boiling (see the reference core for the model) ----------------------

const TSAT_P_UMPA := [100000, 1000000, 2000000, 3000000, 4000000, 5000000,
		6000000, 7000000, 8000000, 9000000, 10000000, 11000000, 12000000,
		13000000, 14000000, 15000000, 16000000, 17000000, 18000000, 19000000,
		20000000, 21000000, 22000000]
const TSAT_MILLI_C := [99610, 179880, 212380, 233860, 250360, 263940, 275590,
		285830, 295010, 303350, 311000, 318080, 324680, 330830,
		336670, 342160, 347360, 352290, 356990, 361470, 365750,
		369830, 373710]
const BOIL_LATENT_C := 140
const BOIL_LATENT_W := 140000000000000
const STEAM_DENSITY_RATIO_NUM := 17
const STEAM_DENSITY_RATIO_DEN := 100
const VOID_FULL_UPCM := -12000000000
const VOID_U := 1000000
const DNB_LOSS_NUM := 9
const DNB_LOSS_DEN := 10


## Primary pressure in micro-MPa from the coolant energy temperature.
static func pressure_umpa(te_w: Array) -> int:
	var delta := ExactMath.w_sub(te_w, ExactMath.w_from_int(308500000000000))
	var micro := 15500000 + ExactMath.w_to_int(ExactMath.w_mul_div(delta, 50000, TW))
	return clampi(micro, 100000, 17200000)


## Saturation temperature at TW for a pressure in micro-MPa.
static func tsat_w(p_umpa: int) -> int:
	var last := TSAT_P_UMPA.size() - 1
	var p := clampi(p_umpa, int(TSAT_P_UMPA[0]), int(TSAT_P_UMPA[last]))
	var i := 0
	while i < last - 1 and p > int(TSAT_P_UMPA[i + 1]):
		i += 1
	var lo := int(TSAT_MILLI_C[i])
	var hi := int(TSAT_MILLI_C[i + 1])
	var scale := TW / 1000
	var step := ExactMath.w_mul_div(ExactMath.w_from_int((hi - lo) * scale),
			p - int(TSAT_P_UMPA[i]), int(TSAT_P_UMPA[i + 1]) - int(TSAT_P_UMPA[i]))
	return lo * scale + ExactMath.w_to_int(step)


## [coolant temperature (wide, TW), void fraction (micro), pressure (micro-MPa)]
## for a coolant energy temperature. Mirrors coolant_state in the reference.
static func coolant_state(te_w: Array) -> Array:
	var p := pressure_umpa(te_w)
	var sat := tsat_w(p)
	var excess := ExactMath.w_sub(te_w, ExactMath.w_from_int(sat))
	if ExactMath.w_cmp_signed(excess, ExactMath.w_zero()) <= 0:
		return [te_w, 0, p]
	if ExactMath.w_cmp_signed(excess, ExactMath.w_from_int(BOIL_LATENT_W)) >= 0:
		return [ExactMath.w_sub(te_w, ExactMath.w_from_int(BOIL_LATENT_W)), VOID_U, p]
	# Void from the excess at 1e-6 C, so the divisor stays under 1.4e10
	# (w_divmod is only exact for divisors below about 1.4e14).
	var ex := ExactMath.w_to_int(excess) / 1000000
	var lat := BOIL_LATENT_W / 1000000
	var den := STEAM_DENSITY_RATIO_DEN * ex + STEAM_DENSITY_RATIO_NUM * (lat - ex)
	var void_u := ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(ex),
			STEAM_DENSITY_RATIO_DEN * VOID_U, den))
	return [ExactMath.w_from_int(sat), void_u, p]


static func void_upcm(void_u: int) -> int:
	return ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(VOID_FULL_UPCM), void_u, VOID_U))


func _working() -> Array:
	var y: Array = []
	for i in range(10):
		var ratio := (NW / NS) if i < 7 else (TW / TS)
		var wide := ExactMath.w_mul_int(ExactMath.w_from_int(int(stored[i])), ratio)
		y.append(ExactMath.w_add(wide, ExactMath.w_from_int(int(rem[i]))))
	return y


func state_max_bits() -> int:
	var widest := 1
	for i in range(10):
		widest = maxi(widest, str(absi(int(stored[i]))).length())
		widest = maxi(widest, str(absi(int(rem[i]))).length())
	return widest


func _store(y: Array) -> void:
	var widest := 1
	for i in range(10):
		var ratio := (NW / NS) if i < 7 else (TW / TS)
		var stored_w := ExactMath.w_round_half_up(y[i], ExactMath.w_from_int(ratio))
		var stored_i := _wide_to_small(stored_w)
		var recon := ExactMath.w_mul_int(ExactMath.w_from_int(stored_i), ratio)
		var rem_i := _wide_to_small(ExactMath.w_sub(y[i], recon))
		stored[i] = stored_i
		rem[i] = rem_i
		widest = maxi(widest, ExactMath.w_bit_length_proxy(y[i]))
	last_step_bits = widest


static func _wide_to_small(a: Array) -> int:
	# Stored values and remainders fit in a signed 64-bit int.
	var v := 0
	var place := 1
	for i in range(1, 5):
		v += int(a[i]) * place
		place *= ExactMath.WBASE
	return v if int(a[0]) > 0 else -v


## Replace the integrator state (ten stored values and ten remainders). For
## conformance traces that start the core where a normal run cannot reach
## quickly; mirrors ReactorPhysics.load_state in the reference.
func load_state(new_stored: Array, new_rem: Array, new_iodine = null, new_xenon = null) -> void:
	for i in range(10):
		stored[i] = int(new_stored[i])
		rem[i] = int(new_rem[i])
	if new_iodine != null:
		iodine = int(new_iodine)
	if new_xenon != null:
		xenon = int(new_xenon)


# ---- xenon-135 -----------------------------------------------------------

static func _xe_derivs(i: Array, x: Array, n12: Array) -> Array:
	var di := ExactMath.w_mul_div(ExactMath.w_sub(n12, i), _XE_A_I, XE_RATE_DEN)
	var burn := ExactMath.w_mul_div(n12, x, XE_SCALE)
	var src := ExactMath.w_add(ExactMath.w_mul_int(n12, XE_F_X), ExactMath.w_mul_int(i, XE_F_I))
	var dx := ExactMath.w_mul_div(src, _XE_A_XB, 1000 * XE_RATE_DEN)
	dx = ExactMath.w_sub(dx, ExactMath.w_mul_div(x, _XE_A_X, XE_RATE_DEN))
	dx = ExactMath.w_sub(dx, ExactMath.w_mul_div(burn, _XE_A_B, XE_RATE_DEN))
	return [di, dx]


var _xe_held := false


## Floors at 0 and holds at limit; sets _xe_held when it holds.
func _xe_clip(v: Array, limit: int, note_held: bool) -> Array:
	if ExactMath.w_cmp_signed(v, ExactMath.w_zero()) < 0:
		return ExactMath.w_zero()
	var lim := ExactMath.w_from_int(limit)
	if ExactMath.w_cmp_signed(v, lim) > 0:
		if note_held:
			_xe_held = true
		return lim
	return v


static func _xe_n12(n_w: Array) -> Array:
	if ExactMath.w_cmp_signed(n_w, ExactMath.w_zero()) < 0:
		return ExactMath.w_zero()
	return ExactMath.w_round_half_up(n_w, ExactMath.w_from_int(NW / XE_SCALE))


## Advances iodine and xenon by h_num/h_den seconds (Heun), with the flux at
## the start (n0_w) and the end (n1_w). Mirrors xenon_step in the reference.
func _xenon_step(n0_w: Array, n1_w: Array, h_num: int, h_den: int) -> void:
	var n0 := _xe_n12(n0_w)
	var n1 := _xe_n12(n1_w)
	var k := xenon_split_count(n0, n1, h_num, h_den)
	var dn := ExactMath.w_sub(n1, n0)
	for j in range(k):
		var na := ExactMath.w_add(n0, ExactMath.w_mul_div(dn, j, k))
		var nb := ExactMath.w_add(n0, ExactMath.w_mul_div(dn, j + 1, k))
		_xenon_heun(na, nb, h_num, h_den * k)


## Equal Heun steps that keep h * (fastest rate) <= 1/10; 1 in normal play.
## Mirrors xenon_split_count in the reference.
static func xenon_split_count(n0: Array, n1: Array, h_num: int, h_den: int) -> int:
	var n_max: Array = n1 if ExactMath.w_cmp_signed(n1, n0) > 0 else n0
	var num := ExactMath.w_add(
			ExactMath.w_mul_int(ExactMath.w_from_int((_XE_A_I + _XE_A_X) * 10 * h_num), XE_SCALE),
			ExactMath.w_mul_int(n_max, _XE_A_B * 10 * h_num))
	var den := ExactMath.w_mul_int(ExactMath.w_from_int(h_den * XE_RATE_DEN), XE_SCALE)
	var q: Array = ExactMath.w_divmod(ExactMath.w_sub(ExactMath.w_add(num, den), ExactMath.w_from_int(1)), den)
	var cap := ExactMath.w_from_int(XE_MAX_SPLIT)
	var k_w: Array = q[0]
	if ExactMath.w_cmp_signed(k_w, cap) > 0:
		return XE_MAX_SPLIT
	return maxi(1, ExactMath.w_to_int(k_w))


func _xenon_heun(n0: Array, n1: Array, h_num: int, h_den: int) -> void:
	var i0 := ExactMath.w_from_int(iodine)
	var x0 := ExactMath.w_from_int(xenon)
	var k1 := _xe_derivs(i0, x0, n0)
	var ip := _xe_clip(ExactMath.w_add(i0, ExactMath.w_mul_div(k1[0], h_num, h_den)), XE_I_LIMIT, false)
	var xp := _xe_clip(ExactMath.w_add(x0, ExactMath.w_mul_div(k1[1], h_num, h_den)), XE_X_LIMIT, false)
	var k2 := _xe_derivs(ip, xp, n1)
	var i1 := _xe_clip(ExactMath.w_add(i0, ExactMath.w_mul_div(ExactMath.w_add(k1[0], k2[0]), h_num, 2 * h_den)), XE_I_LIMIT, true)
	var x1 := _xe_clip(ExactMath.w_add(x0, ExactMath.w_mul_div(ExactMath.w_add(k1[1], k2[1]), h_num, 2 * h_den)), XE_X_LIMIT, true)
	iodine = ExactMath.w_to_int(i1)
	xenon = ExactMath.w_to_int(x1)


static func xenon_worth_upcm(x: int) -> int:
	return -ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(XE_WORTH_UPCM), x, XE_SCALE))


## The core's own xenon-135 reactivity in pcm (zero or negative).
func xenon_worth_pcm_exact() -> Dictionary:
	return ExactMath.rat(xenon_worth_upcm(xenon), PCM_U)


func xenon_worth_pcm() -> float:
	return ExactMath.rat_to_boundary_float(xenon_worth_pcm_exact())


func n_exact() -> Dictionary:
	var n_w := ExactMath.w_add(
			ExactMath.w_mul_int(ExactMath.w_from_int(int(stored[0])), NW / NS),
			ExactMath.w_from_int(int(rem[0])))
	return _wide_rat(n_w, NW)


func flux_percent_exact() -> Dictionary:
	var n_w := ExactMath.w_add(
			ExactMath.w_mul_int(ExactMath.w_from_int(int(stored[0])), NW / NS),
			ExactMath.w_from_int(int(rem[0])))
	return _wide_rat(ExactMath.w_mul_int(n_w, 100), NW)


func _temp_exact(i: int) -> Dictionary:
	var t_w := ExactMath.w_add(
			ExactMath.w_mul_int(ExactMath.w_from_int(int(stored[i])), TW / TS),
			ExactMath.w_from_int(int(rem[i])))
	return _wide_rat(t_w, TW)


func fuel_temp_exact() -> Dictionary:
	return _temp_exact(7)


## The coolant's temperature (held at saturation while it boils).
func mod_temp_exact() -> Dictionary:
	return _wide_rat(coolant_state(_t8())[0], TW)


## y[8]: the coolant's energy as an all-liquid temperature.
func coolant_energy_temp_exact() -> Dictionary:
	return _temp_exact(8)


## Share of the core coolant volume that is steam, in percent.
func void_percent_exact() -> Dictionary:
	return ExactMath.rat(int(coolant_state(_t8())[1]) * 100, VOID_U)


func void_percent() -> float:
	return ExactMath.rat_to_boundary_float(void_percent_exact())


func _t8() -> Array:
	return ExactMath.w_add(
			ExactMath.w_mul_int(ExactMath.w_from_int(int(stored[8])), TW / TS),
			ExactMath.w_from_int(int(rem[8])))


func out_temp_exact() -> Dictionary:
	return _temp_exact(9)


func pressure_exact() -> Dictionary:
	return ExactMath.rat(pressure_umpa(_t8()), 1000000)


static func _wide_rat(num: Array, den: int) -> Dictionary:
	# Boundary rational. The numerator can exceed 64 bits, so build it
	# through the bigint path only when a decimal string is requested.
	var text := _wide_text(num)
	return ExactMath.rat_div(ExactMath.rat_from_decimal(text), ExactMath.rat(den, 1))


static func _wide_text(a: Array) -> String:
	var limbs: Array = []
	var started := false
	for i in range(4, 0, -1):
		var limb := int(a[i])
		if not started and limb == 0 and i > 1:
			continue
		started = true
		if limbs.is_empty():
			limbs.append(str(limb))
		else:
			limbs.append("%09d" % limb)
	var body := "".join(limbs) if not limbs.is_empty() else "0"
	if int(a[0]) < 0 and body != "0":
		return "-" + body
	return body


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
	var n: Array = y[0]
	var fuel: Array = y[7]
	var cs := coolant_state(y[8])
	var mod: Array = cs[0]
	var void_u := int(cs[1])
	var out_t: Array = y[9]
	var rho := _rho_parts(fuel, mod, void_u)
	var dn := ExactMath.w_mul_div(n, rho - BETA_TOTAL_UPCM, LAMBDA_DIV)
	for i in range(6):
		dn = ExactMath.w_add(dn, ExactMath.w_mul_div(y[1 + i], LAMBDA_NUM[i], LAMBDA_DEN))
	var result: Array = [dn]
	for i in range(9):
		result.append(ExactMath.w_zero())
	for i in range(6):
		var produced := ExactMath.w_mul_div(n, BETA_UPCM[i], LAMBDA_DIV)
		var decayed := ExactMath.w_mul_div(y[1 + i], LAMBDA_NUM[i], LAMBDA_DEN)
		result[1 + i] = ExactMath.w_sub(produced, decayed)

	var p_upct := ExactMath.w_to_int(ExactMath.w_mul_div(n, 100 * FS, NW)) + _decay
	var d_fm := ExactMath.w_sub(fuel, mod)
	var g := _flow - ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(_flow),
			DNB_LOSS_NUM * void_u, DNB_LOSS_DEN * VOID_U))
	var htc := ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(321), g, 1000))
	var heat_fm := ExactMath.w_to_int(ExactMath.w_mul_div(d_fm, htc, TW))
	result[7] = ExactMath.w_mul_div(ExactMath.w_from_int(p_upct - heat_fm), TW, 2 * FS)

	var d_mo := ExactMath.w_sub(mod, ExactMath.w_from_int(292 * TW))
	var heat_mo := ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(606), _load, 100))
	heat_mo = ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(heat_mo), _flow, FS))
	heat_mo = ExactMath.w_to_int(ExactMath.w_mul_div(d_mo, heat_mo, TW))
	result[8] = ExactMath.w_mul_div(ExactMath.w_from_int(heat_fm - heat_mo), TW, 64 * FS)
	var hot_leg := ExactMath.w_sub(ExactMath.w_mul_int(mod, 2), ExactMath.w_from_int(292 * TW))
	result[9] = ExactMath.w_mul_div(ExactMath.w_sub(hot_leg, out_t), 1, 3)
	return result


func _axpy(y: Array, k: Array, num: int, den: int) -> Array:
	var out: Array = []
	for i in range(10):
		out.append(ExactMath.w_add(y[i], ExactMath.w_mul_div(k[i], num, den)))
	return out


## The model's own floors, once at the end of a substep: the neutron source
## keeps n at or above MIN_N_W, and no precursor population is negative.
func _floors(y: Array) -> Array:
	if ExactMath.w_cmp_signed(y[0], ExactMath.w_from_int(MIN_N_W)) < 0:
		y[0] = ExactMath.w_from_int(MIN_N_W)
	for i in range(1, 7):
		if int(y[i][0]) < 0:
			y[i] = ExactMath.w_zero()
	return y


static func _w_from_text(text: String) -> Array:
	# Decimal digits into the [sign, limb0..limb3] base-1e9 layout.
	var out := [1, 0, 0, 0, 0]
	var end := text.length()
	var i := 1
	while end > 0 and i <= 4:
		var start := maxi(0, end - 9)
		out[i] = int(text.substr(start, end - start))
		end = start
		i += 1
	return out


static var _limits: Array = []


static func _limit(i: int) -> Array:
	if _limits.is_empty():
		_limits = [_w_from_text(N_LIMIT_W_TEXT), _w_from_text(C_LIMIT_W_TEXT),
				_w_from_text(T_LIMIT_W_TEXT)]
	if i == 0:
		return _limits[0]
	if i < 7:
		return _limits[1]
	return _limits[2]


func _in_range(y: Array) -> bool:
	for i in range(10):
		if ExactMath.w_cmp_abs(y[i], _limit(i)) > 0:
			return false
	return true


## Holds every value outside its limit at the limit, keeping its sign.
## Returns true if anything was held.
func _hold_at_limits(y: Array) -> bool:
	var held := false
	for i in range(10):
		var lim: Array = _limit(i)
		if ExactMath.w_cmp_abs(y[i], lim) > 0:
			var v: Array = [int(y[i][0]), int(lim[1]), int(lim[2]), int(lim[3]), int(lim[4])]
			y[i] = v
			held = true
	return held


## How many equal parts an RK4 substep of h_num/h_den seconds must be cut
## into for the stability test to pass, 1 to MAX_SPLIT_K. Mirrors
## _split_count in reference/reactor_physics.py.
func _split_count(y: Array, h_num: int, h_den: int) -> int:
	var rho := _rho_upcm(y[7], y[8])
	var rate := absi(rho - BETA_TOTAL_UPCM) + STIFF_RATE_BASE * LAMBDA_DIV
	var den := h_den * LAMBDA_DIV
	var k := (h_num * rate + den - 1) / den
	if k >= MAX_SPLIT_K:
		return MAX_SPLIT_K
	# k^2 * h_den^2 * LAMBDA_DIV * (NW / 1e6) >= h_num^2 * n_w * 100
	var n_w: Array = y[0] if int(y[0][0]) > 0 else ExactMath.w_zero()
	var need := ExactMath.w_mul_int(ExactMath.w_mul_int(n_w, h_num * h_num), 100)
	var unit := ExactMath.w_mul_int(
			ExactMath.w_mul_int(ExactMath.w_from_int(h_den * h_den), LAMBDA_DIV),
			NW / 1000000)
	k = maxi(k, 1)
	while k < MAX_SPLIT_K and ExactMath.w_cmp_signed(ExactMath.w_mul_int(unit, k * k), need) < 0:
		k += 1
	# Void loop, third order: 13 * h_num^3 * n6 <= 10 * k^3 * h_den^3 * 1e12.
	var n6: Array = ExactMath.w_divmod_int(n_w, 1000000)[0]
	var need3 := ExactMath.w_mul_int(n6, 13 * h_num * h_num * h_num)
	var unit3 := ExactMath.w_mul_int(ExactMath.w_from_int(10 * h_den * h_den * h_den), NW / 1000000)
	while k < MAX_SPLIT_K and ExactMath.w_cmp_signed(ExactMath.w_mul_int(unit3, k * k * k), need3) < 0:
		k += 1
	return k


var _rk4_held := false


## One RK4 substep. Returns [] when a stage or the result leaves the range
## limits and force is false; with force, out-of-range values are held at
## the limits and _rk4_held is set.
func _rk4(y: Array, dt_num: int, dt_den: int, force: bool = false) -> Array:
	_rk4_held = false
	var k1 := _derivs(y)
	var y2 := _axpy(y, k1, dt_num, 2 * dt_den)
	if not _in_range(y2):
		if not force:
			return []
		_rk4_held = _hold_at_limits(y2) or _rk4_held
	var k2 := _derivs(y2)
	var y3 := _axpy(y, k2, dt_num, 2 * dt_den)
	if not _in_range(y3):
		if not force:
			return []
		_rk4_held = _hold_at_limits(y3) or _rk4_held
	var k3 := _derivs(y3)
	var y4 := _axpy(y, k3, dt_num, dt_den)
	if not _in_range(y4):
		if not force:
			return []
		_rk4_held = _hold_at_limits(y4) or _rk4_held
	var k4 := _derivs(y4)
	var out: Array = []
	for i in range(10):
		var combo := ExactMath.w_add(k1[i], ExactMath.w_mul_int(k2[i], 2))
		combo = ExactMath.w_add(combo, ExactMath.w_mul_int(k3[i], 2))
		combo = ExactMath.w_add(combo, k4[i])
		out.append(ExactMath.w_add(y[i], ExactMath.w_mul_div(combo, dt_num, 6 * dt_den)))
	if not _in_range(out):
		if not force:
			return []
		_rk4_held = _hold_at_limits(out) or _rk4_held
	return _floors(out)


var _held_in_step := false
var _substeps_in_step := 0


## Advances y by h_num/h_den seconds, cutting the substep into as many
## equal parts as _split_count asks for while budget allows.
func _integrate(y: Array, h_num: int, h_den: int, budget: int) -> Array:
	if budget >= 2:
		var k := mini(_split_count(y, h_num, h_den), budget)
		if k > 1:
			return _integrate_parts(y, h_num, h_den, k, budget)
	var out := _rk4(y, h_num, h_den, budget < 2)
	if out.is_empty():
		# A stage left the range limits: halve and try again.
		return _integrate_parts(y, h_num, h_den, 2, budget)
	if _rk4_held:
		_held_in_step = true
	_substeps_in_step += 1
	return out


func _integrate_parts(y: Array, h_num: int, h_den: int, k: int, budget: int) -> Array:
	var cur := y
	for _i in range(k):
		cur = _integrate(cur, h_num, h_den * k, budget / k)
	return cur


## num/den in lowest terms, both positive.
static func reduce_ratio(num: int, den: int) -> Array:
	var a := num
	var b := den
	while b != 0:
		var t := a % b
		a = b
		b = t
	return [num / a, den / a]


## Equal substeps of at most 0.05 s that a step of dt_num/dt_den s needs.
static func substep_count(dt_num: int, dt_den: int) -> int:
	var top := dt_num * MAX_SUBSTEP_DEN
	var bottom := dt_den * MAX_SUBSTEP_NUM
	return maxi(1, (top + bottom - 1) / bottom)


func step(dt, rod_a, rod_b, flow_frac, load_frac, xenon_pcm, decay_pct) -> Dictionary:
	_rod_a = as_micro(rod_a)
	_rod_b = as_micro(rod_b)
	_flow = as_micro(flow_frac)
	_load = as_micro(load_frac)
	# xenon_pcm is extra reactivity from the rules (zero unless a mod sets
	# it); the core's own xenon-135 is added per substep.
	var extra_upcm := as_upcm(xenon_pcm)
	_decay = as_micro(decay_pct)
	var ratio := _dt_ratio(dt)
	var count := substep_count(ratio[0], ratio[1])
	var h := reduce_ratio(ratio[0], ratio[1] * count)
	var y := _working()
	_held_in_step = false
	_substeps_in_step = 0
	# A state already outside the limits (only load_state can make one) is
	# held at them before any arithmetic, so nothing overflows.
	if not _in_range(y):
		_hold_at_limits(y)
		_held_in_step = true
	_xe_held = false
	for _i in range(count):
		_xenon = extra_upcm + xenon_worth_upcm(xenon)
		var n0: Array = y[0]
		y = _integrate(y, h[0], h[1], MAX_SPLIT_FACTOR)
		if model_xenon:
			_xenon_step(n0, y[0], h[0], h[1])
	if _xe_held:
		_held_in_step = true
	_xenon = extra_upcm + xenon_worth_upcm(xenon)
	last_substeps = _substeps_in_step
	if _held_in_step:
		range_limited = true
	_store(y)
	var rho := _rho_upcm(
			ExactMath.w_add(ExactMath.w_mul_int(ExactMath.w_from_int(int(stored[7])), TW / TS), ExactMath.w_from_int(int(rem[7]))),
			ExactMath.w_add(ExactMath.w_mul_int(ExactMath.w_from_int(int(stored[8])), TW / TS), ExactMath.w_from_int(int(rem[8]))))
	reactivity_pcm = ExactMath.rat(rho, PCM_U)
	return reactivity_pcm


static func drive_rod(position, target, dt, stuck: bool):
	if stuck:
		return as_rat(position)
	var pos := as_micro(position)
	var tgt := clampi(as_micro(target), 0, ROD_FULL)
	var diff := tgt - pos
	var ratio := _dt_ratio(dt)
	var max_delta := ExactMath.w_to_int(ExactMath.w_mul_div(ExactMath.w_from_int(20 * RS), ratio[0], ratio[1]))
	if absi(diff) <= max_delta:
		return ExactMath.rat(tgt, RS)
	var stepped := pos + (max_delta if diff > 0 else -max_delta)
	stepped = clampi(stepped, 0, ROD_FULL)
	return ExactMath.rat(stepped, RS)


# --------------------------------------------------------------------------
# Decay heat after a SCRAM -- Way-Wigner, mirrors reference/reactor_physics.py
#     P(t) / P0 = 0.0622 * (t^-0.2 - (t + T)^-0.2),  T = 365 days,
# t counted from 1 s before the trip, t^-0.2 as an integer fifth root at
# 1e-12, worked out for whole seconds and joined by straight lines.
# --------------------------------------------------------------------------

const DECAY_COEF_NUM := 622
const DECAY_COEF_DEN := 10000
const DECAY_T_OFFSET_MS := 1000
const DECAY_T_OPERATE_MS := 31536000000
const DECAY_SCALE := 1000000000000


## Largest integer r with r^5 <= v, for v >= 0. Newton from 10^ceil(digits/5).
static func iroot5(v: Dictionary) -> int:
	if ExactMath.bi_cmp(v, ExactMath.bi_from_int(2)) < 0:
		return ExactMath.bi_to_int_checked(v)
	var digits := ExactMath.bi_to_string(v).length()
	var r := 1
	for _i in range((digits + 4) / 5):
		r *= 10
	while true:
		var r_bi := ExactMath.bi_from_int(r)
		var r4 := ExactMath.bi_mul(ExactMath.bi_mul(r_bi, r_bi), ExactMath.bi_mul(r_bi, r_bi))
		var q := ExactMath.bi_to_int_checked(ExactMath.bi_divmod(v, r4)[0])
		var nxt := (4 * r + q) / 5
		if nxt >= r:
			return r
		r = nxt
	return r


static func _inv_fifth_root_ms(x_ms: int) -> int:
	var num := ExactMath.bi_mul_int(ExactMath.bi_pow10(60), 1000)
	return iroot5(ExactMath.bi_divmod(num, ExactMath.bi_from_int(x_ms))[0])


static func decay_fraction_scaled(whole_s: int) -> int:
	var t_ms := whole_s * 1000 + DECAY_T_OFFSET_MS
	var r_now := _inv_fifth_root_ms(t_ms)
	var r_then := _inv_fifth_root_ms(t_ms + DECAY_T_OPERATE_MS)
	return ExactMath.round_half_up_int(
			ExactMath.bi_from_int((r_now - r_then) * DECAY_COEF_NUM),
			ExactMath.bi_from_int(DECAY_COEF_DEN))


static var _decay_cache: Array = [-1, 0, 0]


## Decay heat in percent of rated power, ms_since_scram after a trip from
## flux_pct_at_scram percent.
static func decay_heat_pct(flux_pct_at_scram, ms_since_scram: int) -> Dictionary:
	var p0 := as_rat(flux_pct_at_scram)
	if ExactMath.rat_cmp(p0, ExactMath.rat(0, 1)) < 0:
		p0 = ExactMath.rat(0, 1)
	var ms := maxi(0, ms_since_scram)
	var k := ms / 1000
	if int(_decay_cache[0]) != k:
		_decay_cache[0] = k
		_decay_cache[1] = decay_fraction_scaled(k)
		_decay_cache[2] = decay_fraction_scaled(k + 1)
	var f_k := int(_decay_cache[1])
	var f_k1 := int(_decay_cache[2])
	var within := ms - k * 1000
	var frac := f_k + ExactMath.round_half_up_int(
			ExactMath.bi_from_int((f_k1 - f_k) * within), ExactMath.bi_from_int(1000))
	var out := ExactMath.round_half_up_int(
			ExactMath.bi_mul(ExactMath.bi_from_int(as_micro(p0)), ExactMath.bi_from_int(frac)),
			ExactMath.bi_from_int(DECAY_SCALE))
	return ExactMath.rat(out, RS)
