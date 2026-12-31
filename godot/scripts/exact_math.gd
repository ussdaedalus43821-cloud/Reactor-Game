class_name ExactMath
extends RefCounted

## OmniCalc-style exact arithmetic for the reactor.
##
## Big integers are little-endian base-1e9 limbs. Rationals are reduced
## {num, den} pairs with den > 0. Rounding is half-up, away from zero.
## Python's reference/exact_math.py implements the same algorithms.

const BASE := 1000000000
const LN2_NUM_TEXT := "6931471805599453"
const LN2_DEN_TEXT := "10000000000000000"
const EXP_TAYLOR_TERMS := 48


# ==========================================================================
# Big integers: {sign: 1 or -1, limbs: Array of ints, least significant first}
# Zero is {sign: 1, limbs: [0]} after normalize, or empty limbs.
# ==========================================================================

static func bi_zero() -> Dictionary:
	return {"sign": 1, "limbs": [0]}


static func bi_from_int(v: int) -> Dictionary:
	if v == 0:
		return bi_zero()
	var sign := 1
	var n := v
	if n < 0:
		sign = -1
		n = -n
	var limbs: Array = []
	while n > 0:
		limbs.append(n % BASE)
		n = n / BASE
	return {"sign": sign, "limbs": limbs}


static func bi_copy(a: Dictionary) -> Dictionary:
	return {"sign": int(a["sign"]), "limbs": (a["limbs"] as Array).duplicate()}


static func bi_norm(a: Dictionary) -> Dictionary:
	var limbs: Array = a["limbs"]
	while limbs.size() > 1 and int(limbs[limbs.size() - 1]) == 0:
		limbs.pop_back()
	if limbs.is_empty():
		limbs.append(0)
	if limbs.size() == 1 and int(limbs[0]) == 0:
		a["sign"] = 1
	a["limbs"] = limbs
	return a


static func bi_is_zero(a: Dictionary) -> bool:
	var limbs: Array = a["limbs"]
	return limbs.size() == 1 and int(limbs[0]) == 0


static func bi_cmp_abs(a: Dictionary, b: Dictionary) -> int:
	var la: Array = a["limbs"]
	var lb: Array = b["limbs"]
	if la.size() != lb.size():
		return 1 if la.size() > lb.size() else -1
	for i in range(la.size() - 1, -1, -1):
		var xa := int(la[i])
		var xb := int(lb[i])
		if xa != xb:
			return 1 if xa > xb else -1
	return 0


static func bi_cmp(a: Dictionary, b: Dictionary) -> int:
	if bi_is_zero(a) and bi_is_zero(b):
		return 0
	if int(a["sign"]) != int(b["sign"]):
		return 1 if int(a["sign"]) > int(b["sign"]) else -1
	var c := bi_cmp_abs(a, b)
	return c if int(a["sign"]) > 0 else -c


static func bi_neg(a: Dictionary) -> Dictionary:
	var out := bi_copy(a)
	if not bi_is_zero(out):
		out["sign"] = -int(out["sign"])
	return out


static func bi_abs(a: Dictionary) -> Dictionary:
	var out := bi_copy(a)
	out["sign"] = 1
	return out


static func _add_abs(a: Dictionary, b: Dictionary) -> Dictionary:
	var la: Array = a["limbs"]
	var lb: Array = b["limbs"]
	var n := maxi(la.size(), lb.size())
	var limbs: Array = []
	var carry := 0
	for i in range(n):
		var s := carry
		if i < la.size():
			s += int(la[i])
		if i < lb.size():
			s += int(lb[i])
		limbs.append(s % BASE)
		carry = s / BASE
	if carry:
		limbs.append(carry)
	return bi_norm({"sign": 1, "limbs": limbs})


static func _sub_abs(a: Dictionary, b: Dictionary) -> Dictionary:
	# |a| >= |b|
	var la: Array = a["limbs"]
	var lb: Array = b["limbs"]
	var limbs: Array = []
	var borrow := 0
	for i in range(la.size()):
		var s := int(la[i]) - borrow
		if i < lb.size():
			s -= int(lb[i])
		if s < 0:
			s += BASE
			borrow = 1
		else:
			borrow = 0
		limbs.append(s)
	return bi_norm({"sign": 1, "limbs": limbs})


static func bi_add(a: Dictionary, b: Dictionary) -> Dictionary:
	if int(a["sign"]) == int(b["sign"]):
		var out := _add_abs(a, b)
		out["sign"] = int(a["sign"])
		return bi_norm(out)
	var c := bi_cmp_abs(a, b)
	if c == 0:
		return bi_zero()
	if c > 0:
		var out := _sub_abs(a, b)
		out["sign"] = int(a["sign"])
		return bi_norm(out)
	var out2 := _sub_abs(b, a)
	out2["sign"] = int(b["sign"])
	return bi_norm(out2)


static func bi_sub(a: Dictionary, b: Dictionary) -> Dictionary:
	return bi_add(a, bi_neg(b))


static func bi_mul(a: Dictionary, b: Dictionary) -> Dictionary:
	if bi_is_zero(a) or bi_is_zero(b):
		return bi_zero()
	var la: Array = a["limbs"]
	var lb: Array = b["limbs"]
	var limbs: Array = []
	limbs.resize(la.size() + lb.size())
	for i in range(limbs.size()):
		limbs[i] = 0
	for i in range(la.size()):
		var carry := 0
		for j in range(lb.size()):
			var tmp := int(limbs[i + j]) + int(la[i]) * int(lb[j]) + carry
			limbs[i + j] = tmp % BASE
			carry = tmp / BASE
		var k := i + lb.size()
		while carry:
			var tmp2 := int(limbs[k]) + carry
			limbs[k] = tmp2 % BASE
			carry = tmp2 / BASE
			k += 1
	var sign := 1 if int(a["sign"]) == int(b["sign"]) else -1
	return bi_norm({"sign": sign, "limbs": limbs})


static func bi_mul_int(a: Dictionary, m: int) -> Dictionary:
	# m may exceed one limb (scales such as 1e18), so multiply through bi_mul.
	return bi_mul(a, bi_from_int(m))


static func _bit_length(a: Dictionary) -> int:
	var limbs: Array = a["limbs"]
	var top := int(limbs[limbs.size() - 1])
	var bits := (limbs.size() - 1) * 30
	# BASE is 1e9, not a power of two; count bits of the top limb directly.
	bits = (limbs.size() - 1) * 30
	var t := top
	var extra := 0
	while t > 0:
		t = t / 2
		extra += 1
	return bits + extra


static func _shift_left_bits(a: Dictionary, bits: int) -> Dictionary:
	var out := bi_abs(a)
	while bits >= 30:
		# * 2^30 via repeated *2 is slow; multiply by 2^10 three times.
		out = bi_mul_int(out, 1024)
		out = bi_mul_int(out, 1024)
		out = bi_mul_int(out, 1024)
		bits -= 30
	for i in range(bits):
		out = bi_mul_int(out, 2)
	return out


static func _divmod_abs(a: Dictionary, b: Dictionary) -> Array:
	# Base-BASE schoolbook division. |a| / |b|, b != 0.
	if bi_cmp_abs(a, b) < 0:
		return [bi_zero(), bi_abs(a)]
	var dividend := bi_abs(a)
	var divisor := bi_abs(b)
	if divisor["limbs"].size() == 1:
		var small := bi_divmod_small(dividend, int(divisor["limbs"][0]))
		return [small[0], bi_from_int(int(small[1]))]
	var n: int = dividend["limbs"].size()
	var quot_limbs: Array = []
	quot_limbs.resize(n)
	for i in range(n):
		quot_limbs[i] = 0
	var rem := bi_zero()
	for i in range(n - 1, -1, -1):
		rem = bi_mul_int(rem, BASE)
		rem = bi_add(rem, bi_from_int(int(dividend["limbs"][i])))
		if bi_cmp_abs(rem, divisor) < 0:
			continue
		# Binary search the quotient digit. Each probe is one multiply.
		var lo := 1
		var hi := BASE - 1
		var qhat := 1
		while lo <= hi:
			var mid := (lo + hi) / 2
			var prod := bi_mul_int(divisor, mid)
			var cmp := bi_cmp_abs(prod, rem)
			if cmp <= 0:
				qhat = mid
				lo = mid + 1
			else:
				hi = mid - 1
		rem = bi_sub(rem, bi_mul_int(divisor, qhat))
		quot_limbs[i] = qhat
	return [bi_norm({"sign": 1, "limbs": quot_limbs}), bi_norm(rem)]


static func _bits_msb(a: Dictionary) -> Array:
	var bits: Array = []
	var v := bi_abs(a)
	while not bi_is_zero(v):
		var limbs: Array = v["limbs"]
		bits.append(int(limbs[0]) % 2)
		v = _shr1(v)
	bits.reverse()
	if bits.is_empty():
		bits.append(0)
	return bits


static func _test_bit(a: Dictionary, bit: int) -> bool:
	# value / 2^bit % 2
	var shifted := bi_copy(a)
	shifted["sign"] = 1
	var left := bit
	while left >= 30:
		shifted = _shr30(shifted)
		left -= 30
	for i in range(left):
		shifted = _shr1(shifted)
	var limbs: Array = shifted["limbs"]
	return int(limbs[0]) % 2 == 1


static func _set_bit(a: Dictionary, bit: int) -> Dictionary:
	var add := bi_from_int(1)
	var left := bit
	while left >= 10:
		add = bi_mul_int(add, 1024)
		left -= 10
	for i in range(left):
		add = bi_mul_int(add, 2)
	return bi_add(a, add)


static func _shr1(a: Dictionary) -> Dictionary:
	var limbs: Array = (a["limbs"] as Array).duplicate()
	var carry := 0
	for i in range(limbs.size() - 1, -1, -1):
		var cur := int(limbs[i]) + carry * BASE
		limbs[i] = cur / 2
		carry = cur % 2
	return bi_norm({"sign": 1, "limbs": limbs})


static func _shr30(a: Dictionary) -> Dictionary:
	var out := a
	for i in range(30):
		out = _shr1(out)
	return out


static func bi_divmod_small(a: Dictionary, den: int) -> Array:
	# Divide by a positive native int. Fast path for the physics core.
	if den <= 0:
		push_error("bi_divmod_small: den must be positive")
		return [bi_zero(), 0]
	var limbs: Array = a["limbs"]
	var out: Array = []
	out.resize(limbs.size())
	var rem := 0
	for i in range(limbs.size() - 1, -1, -1):
		var cur := rem * BASE + int(limbs[i])
		out[i] = cur / den
		rem = cur % den
	var q := bi_norm({"sign": int(a["sign"]), "limbs": out})
	if int(a["sign"]) < 0 and rem != 0:
		rem = -rem
	return [q, rem]


static func mul_div_round(a: int, b: int, den: int) -> int:
	var prod := bi_mul(bi_from_int(a), bi_from_int(b))
	return bi_to_int_checked(round_half_up(prod, bi_from_int(den)))


static func bi_divmod(a: Dictionary, b: Dictionary) -> Array:
	# truncated toward zero, matching typical integer division; remainder
	# has the sign of the dividend. Callers that need floor handle signs.
	if bi_is_zero(b):
		push_error("exact division by zero")
		return [bi_zero(), bi_zero()]
	var qr := _divmod_abs(a, b)
	var q: Dictionary = qr[0]
	var r: Dictionary = qr[1]
	if int(a["sign"]) != int(b["sign"]) and not bi_is_zero(q):
		q["sign"] = -1
	if int(a["sign"]) < 0 and not bi_is_zero(r):
		r["sign"] = -1
	return [bi_norm(q), bi_norm(r)]


static func bi_shr1(a: Dictionary) -> Dictionary:
	# Divide a non-negative bigint by 2. BASE is even, so the carry is one bit.
	var limbs: Array = (a["limbs"] as Array).duplicate()
	var carry := 0
	for i in range(limbs.size() - 1, -1, -1):
		var cur := int(limbs[i]) + carry * BASE
		limbs[i] = cur / 2
		carry = cur % 2
	return bi_norm({"sign": 1, "limbs": limbs})


static func bi_gcd(a: Dictionary, b: Dictionary) -> Dictionary:
	# Stein binary GCD: shifts and subtracts, no division.
	var x := bi_abs(a)
	var y := bi_abs(b)
	if bi_is_zero(x):
		return y
	if bi_is_zero(y):
		return x
	var shift := 0
	while true:
		var lx: Array = x["limbs"]
		var ly: Array = y["limbs"]
		if int(lx[0]) % 2 == 0 and int(ly[0]) % 2 == 0:
			x = bi_shr1(x)
			y = bi_shr1(y)
			shift += 1
		else:
			break
	while true:
		var lx2: Array = x["limbs"]
		if int(lx2[0]) % 2 == 1:
			break
		x = bi_shr1(x)
	while not bi_is_zero(y):
		while true:
			var ly2: Array = y["limbs"]
			if int(ly2[0]) % 2 == 1:
				break
			y = bi_shr1(y)
		if bi_cmp(x, y) > 0:
			var tmp := x
			x = y
			y = tmp
		y = bi_sub(y, x)
	for i in range(shift):
		x = bi_mul_int(x, 2)
	return x


static func bi_to_int_checked(a: Dictionary) -> int:
	# Only for values that fit in 64-bit; used at display boundaries.
	var n := 0
	var limbs: Array = a["limbs"]
	for i in range(limbs.size() - 1, -1, -1):
		n = n * BASE + int(limbs[i])
	return n * int(a["sign"])


static func bi_to_string(a: Dictionary) -> String:
	if bi_is_zero(a):
		return "0"
	var limbs: Array = a["limbs"]
	var s := str(int(limbs[limbs.size() - 1]))
	for i in range(limbs.size() - 2, -1, -1):
		var chunk := str(int(limbs[i]))
		while chunk.length() < 9:
			chunk = "0" + chunk
		s += chunk
	if int(a["sign"]) < 0:
		s = "-" + s
	return s


# ==========================================================================
# Rationals
# ==========================================================================

static func rat(num, den = 1) -> Dictionary:
	var n: Dictionary
	var d: Dictionary
	if typeof(num) == TYPE_DICTIONARY and (num as Dictionary).has("limbs"):
		n = bi_copy(num)
	else:
		n = bi_from_int(int(num))
	if typeof(den) == TYPE_DICTIONARY and (den as Dictionary).has("limbs"):
		d = bi_copy(den)
	else:
		d = bi_from_int(int(den))
	return rat_norm(n, d)


static func rat_orient(num: Dictionary, den: Dictionary) -> Dictionary:
	# Keep the denominator positive without reducing. Used between reductions.
	if bi_is_zero(den):
		push_error("rational denominator is zero")
		return {"num": bi_zero(), "den": bi_from_int(1)}
	if int(den["sign"]) < 0:
		num = bi_neg(num)
		den = bi_neg(den)
	if bi_is_zero(num):
		return {"num": bi_zero(), "den": bi_from_int(1)}
	return {"num": bi_norm(num), "den": bi_norm(den)}


static func rat_norm(num: Dictionary, den: Dictionary) -> Dictionary:
	if bi_is_zero(den):
		push_error("rational denominator is zero")
		return {"num": bi_zero(), "den": bi_from_int(1)}
	if int(den["sign"]) < 0:
		num = bi_neg(num)
		den = bi_neg(den)
	if bi_is_zero(num):
		return {"num": bi_zero(), "den": bi_from_int(1)}
	if den["limbs"].size() == 1 and int(den["limbs"][0]) == 1:
		return {"num": bi_norm(num), "den": den}
	var g := bi_gcd(num, den)
	if not (bi_cmp(g, bi_from_int(1)) == 0):
		if g["limbs"].size() == 1:
			var gd := int(g["limbs"][0])
			num = bi_divmod_small(num, gd)[0]
			den = bi_divmod_small(den, gd)[0]
		else:
			num = bi_divmod(num, g)[0]
			den = bi_divmod(den, g)[0]
	return {"num": bi_norm(num), "den": bi_norm(den)}


static func rat_from_float(v: float) -> Dictionary:
	# Exact binary rational of a finite IEEE-754 double. Scaling by 2 is
	# exact, so the mantissa recovered here is the float's own integer.
	if is_nan(v) or is_inf(v):
		push_error("rat_from_float: non-finite")
		return rat(0, 1)
	if v == 0.0:
		return rat(0, 1)
	var neg := v < 0.0
	var x := absf(v)
	var e := 0
	while x >= 1.0:
		x *= 0.5
		e += 1
	while x < 0.5:
		x *= 2.0
		e -= 1
	# x in [0.5, 1). Multiply by 2^53 to an integer mantissa.
	var mant_f := x * 9007199254740992.0
	var mant := int(mant_f)
	var num := bi_from_int(mant)
	var shift := e - 53
	if shift >= 0:
		for i in range(shift):
			num = bi_mul_int(num, 2)
		if neg:
			num = bi_neg(num)
		return rat_norm(num, bi_from_int(1))
	var den := bi_from_int(1)
	for i in range(-shift):
		den = bi_mul_int(den, 2)
	if neg:
		num = bi_neg(num)
	return rat_norm(num, den)


static func rat_from_decimal(text: String) -> Dictionary:
	var s := text.strip_edges()
	var sign := 1
	if s.begins_with("-"):
		sign = -1
		s = s.substr(1)
	elif s.begins_with("+"):
		s = s.substr(1)
	if s.contains("e") or s.contains("E"):
		# 1e-12 style
		var parts := s.to_lower().split("e")
		var mant := rat_from_decimal(parts[0])
		var expn := int(parts[1])
		if expn >= 0:
			return rat_mul(mant, rat(bi_pow10(expn), 1))
		return rat_div(mant, rat(bi_pow10(-expn), 1))
	var den_pow := 0
	if s.contains("."):
		var bits := s.split(".")
		den_pow = bits[1].length()
		s = bits[0] + bits[1]
	while s.length() > 1 and s.begins_with("0") and not s.begins_with("0."):
		s = s.substr(1)
	var num := bi_zero()
	for i in range(s.length()):
		var ch := s.substr(i, 1)
		num = bi_add(bi_mul_int(num, 10), bi_from_int(int(ch)))
	if sign < 0:
		num = bi_neg(num)
	return rat_norm(num, bi_pow10(den_pow))


static func bi_pow10(n: int) -> Dictionary:
	var out := bi_from_int(1)
	for i in range(n):
		out = bi_mul_int(out, 10)
	return out


static func rat_reduce_if_wide(r: Dictionary) -> Dictionary:
	var nlimbs: int = r["num"]["limbs"].size()
	var dlimbs: int = r["den"]["limbs"].size()
	if nlimbs > 24 or dlimbs > 24:
		return rat_norm(r["num"], r["den"])
	return r


static func rat_add(a: Dictionary, b: Dictionary) -> Dictionary:
	var num := bi_add(bi_mul(a["num"], b["den"]), bi_mul(b["num"], a["den"]))
	var den := bi_mul(a["den"], b["den"])
	return rat_reduce_if_wide(rat_orient(num, den))


static func rat_sub(a: Dictionary, b: Dictionary) -> Dictionary:
	var num := bi_sub(bi_mul(a["num"], b["den"]), bi_mul(b["num"], a["den"]))
	var den := bi_mul(a["den"], b["den"])
	return rat_reduce_if_wide(rat_orient(num, den))


static func rat_mul(a: Dictionary, b: Dictionary) -> Dictionary:
	return rat_reduce_if_wide(rat_orient(bi_mul(a["num"], b["num"]), bi_mul(a["den"], b["den"])))


static func rat_div(a: Dictionary, b: Dictionary) -> Dictionary:
	return rat_reduce_if_wide(rat_orient(bi_mul(a["num"], b["den"]), bi_mul(a["den"], b["num"])))


static func rat_neg(a: Dictionary) -> Dictionary:
	return {"num": bi_neg(a["num"]), "den": bi_copy(a["den"])}


static func rat_abs(a: Dictionary) -> Dictionary:
	return {"num": bi_abs(a["num"]), "den": bi_copy(a["den"])}


static func rat_cmp(a: Dictionary, b: Dictionary) -> int:
	var left := bi_mul(a["num"], b["den"])
	var right := bi_mul(b["num"], a["den"])
	return bi_cmp(left, right)


static func rat_is_zero(a: Dictionary) -> bool:
	return bi_is_zero(a["num"])


static func clamp_rat(v: Dictionary, lo: Dictionary, hi: Dictionary) -> Dictionary:
	if rat_cmp(v, lo) < 0:
		return lo
	if rat_cmp(v, hi) > 0:
		return hi
	return v


# ==========================================================================
# Rounding, quantize, decimal text
# ==========================================================================

static func round_half_up(num: Dictionary, den: Dictionary) -> Dictionary:
	if bi_is_zero(den):
		push_error("round_half_up: zero denominator")
		return bi_zero()
	var n := bi_copy(num)
	var d := bi_copy(den)
	if int(d["sign"]) < 0:
		n = bi_neg(n)
		d = bi_neg(d)
	if int(n["sign"]) >= 0:
		# (2n + d) / (2d)
		var nn := bi_add(bi_mul_int(n, 2), d)
		var dd := bi_mul_int(d, 2)
		return _div_round_operands(nn, dd)
	var nn2 := bi_add(bi_mul_int(bi_neg(n), 2), d)
	var dd2 := bi_mul_int(d, 2)
	return bi_neg(_div_round_operands(nn2, dd2))


static func _div_round_operands(nn: Dictionary, dd: Dictionary) -> Dictionary:
	# dd is positive. Use native division when the denominator fits.
	if dd["limbs"].size() <= 2:
		var den := bi_to_int_checked(dd)
		if den > 0 and den <= 1000000000:
			return bi_divmod_small(nn, den)[0]
	return bi_divmod(nn, dd)[0]


static func round_half_up_int(num: Dictionary, den: Dictionary) -> int:
	return bi_to_int_checked(round_half_up(num, den))


static func quantize_carry(value: Dictionary, scale: int, rem_scale: int,
		remainder: Dictionary) -> Dictionary:
	var combined := rat_add(value, remainder)
	var stored := round_half_up(bi_mul_int(combined["num"], scale), combined["den"])
	var stored_rat := rat(stored, scale)
	var leftover := rat_sub(combined, stored_rat)
	var rem_stored := round_half_up(bi_mul_int(leftover["num"], rem_scale), leftover["den"])
	return {"stored": bi_to_int_checked(stored), "remainder": rat(rem_stored, rem_scale)}


static func decimal_places(value: Dictionary, places: int) -> String:
	var scale := 1
	for i in range(places):
		scale *= 10
	# scale may exceed 32-bit for places>9; use bigint scale via pow10
	var scale_bi := bi_pow10(places)
	var n := round_half_up(bi_mul(value["num"], scale_bi), value["den"])
	var sign := ""
	if int(n["sign"]) < 0:
		sign = "-"
		n = bi_neg(n)
	var qr := bi_divmod(n, scale_bi)
	var whole := bi_to_string(qr[0])
	if places == 0:
		return sign + whole
	var frac := bi_to_string(qr[1])
	while frac.length() < places:
		frac = "0" + frac
	return sign + whole + "." + frac


static func float_from_scaled(stored: int, scale: int) -> float:
	return float(stored) / float(scale)


static func rat_to_boundary_float(value: Dictionary, nano: int = 1000000000) -> float:
	var stored := round_half_up_int(bi_mul_int(value["num"], nano), value["den"])
	return float_from_scaled(stored, nano)


# ==========================================================================
# Deterministic exp -- same algorithm as reference/exact_math.py
# ==========================================================================

static func exp_rat(x: Dictionary) -> Dictionary:
	var clamp := rat(700, 1)
	if rat_cmp(x, clamp) > 0:
		x = clamp
	elif rat_cmp(x, rat_neg(clamp)) < 0:
		x = rat_neg(clamp)
	if rat_is_zero(x):
		return rat(1, 1)
	if int(x["num"]["sign"]) > 0:
		return rat_div(rat(1, 1), exp_rat(rat_neg(x)))

	var ax := rat_neg(x)
	var ln2 := ExactMath.rat_div(rat_from_decimal(LN2_NUM_TEXT), rat_from_decimal(LN2_DEN_TEXT))
	# n = floor(ax / ln2) = floor(ax.num * ln2.den / (ax.den * ln2.num))
	var numer := bi_mul(ax["num"], ln2["den"])
	var denom := bi_mul(ax["den"], ln2["num"])
	var n_bi: Dictionary = bi_divmod(numer, denom)[0]
	var n := bi_to_int_checked(n_bi)
	var r := rat_sub(ax, rat_mul(rat(n, 1), ln2))
	if rat_cmp(r, ln2) >= 0:
		n += 1
		r = rat_sub(r, ln2)
	var y := _exp_taylor_neg(r)
	if n > 0:
		# divide by 2^n
		var pow2 := bi_from_int(1)
		for i in range(n):
			pow2 = bi_mul_int(pow2, 2)
		y = rat_div(y, rat(pow2, 1))
	return y


static func _exp_taylor_neg(r: Dictionary) -> Dictionary:
	# Fixed-point Taylor at 1e18, matching reference/exact_math.py.
	var scale := bi_pow10(18)
	var term := bi_copy(scale)
	var total := bi_copy(scale)
	for k in range(1, EXP_TAYLOR_TERMS + 1):
		# term = round_half_up(term * (-r.num) / (r.den * k))
		var numer := bi_mul(term, bi_neg(r["num"]))
		var denom := bi_mul_int(r["den"], k)
		term = round_half_up(numer, denom)
		total = bi_add(total, term)
		if bi_is_zero(term):
			break
	return rat_norm(total, scale)
