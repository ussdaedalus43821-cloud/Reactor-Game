"""
reactor_physics.py -- the hot loop.

Six-group delayed-neutron point kinetics coupled to a lumped thermal-
hydraulic model, integrated with fixed-step classical RK4.

The integrator is fixed-scale integer arithmetic. Neutron density and
the precursors are held at 1e-15, temperatures at 1e-9 degC. Each
multiply-divide rounds half-up back to that working scale, so integer
width stays bounded inside the step. At the end of the step the working
value is stored at a coarser scale and the leftover working units are
carried as an integer remainder. No binary float enters the step.

This module is pure physics: no I/O, no control logic, no game rules.
Control logic lives in reactor_rules.nova.

IMPORTANT: every constant below is mirrored in
godot/scripts/reactor_physics.gd. tools/check_parity.py verifies that.
"""

from __future__ import annotations

from fractions import Fraction

import exact_math as xm

# --------------------------------------------------------------------------
# Delayed neutron data (U-235 thermal, six groups)
# --------------------------------------------------------------------------

BETA_I_TEXT = ["0.000215", "0.001424", "0.001274", "0.002568", "0.000748", "0.000273"]
LAMBDA_I_TEXT = ["0.0124", "0.0305", "0.111", "0.301", "1.14", "3.01"]
BETA_I = [xm.from_decimal(x) for x in BETA_I_TEXT]
LAMBDA_I = [xm.from_decimal(x) for x in LAMBDA_I_TEXT]
BETA_TOTAL = sum(BETA_I, Fraction(0))

# See the previous model note: generation time is lengthened so explicit
# RK4 stays stable at dt = 0.05 s.
LAMBDA_STAR = xm.from_decimal("0.01")

PHYSICS_DT = xm.from_decimal("0.05")
PHYSICS_HZ = 20

ROD_W_MIN_PCM = xm.from_decimal("-3000")
ROD_W_MAX_PCM = xm.from_decimal("6000")

ALPHA_FUEL_PCM_PER_C = xm.from_decimal("-1.8")
ALPHA_MOD_PCM_PER_C = xm.from_decimal("-6.0")
TF_REF_C = xm.from_decimal("300")
TM_REF_C = xm.from_decimal("290")

C_FUEL = xm.from_decimal("2.0")
C_MOD = xm.from_decimal("8.0")
HTC_FUEL_MOD = xm.from_decimal("1.6")
HTC_MOD_OUT = xm.from_decimal("1.2")
T_FEED_C = xm.from_decimal("270")
TAU_OUTLET = xm.from_decimal("3.0")
T_COLD_C = xm.from_decimal("270")

MIN_FLUX = xm.from_decimal("1e-12")
TEMP_FLOOR_C = xm.from_decimal("-50")
TEMP_CEILING_C = xm.from_decimal("12000")

PRESSURE_BASE_MPA = xm.from_decimal("15.5")
PRESSURE_PER_C = xm.from_decimal("0.02")
PRESSURE_MIN_MPA = xm.from_decimal("0.1")
PRESSURE_MAX_MPA = xm.from_decimal("22.0")

MAX_ROD_RATE_PCT_S = xm.from_decimal("20")

# Working scales used inside RK4. Stored scales are 1000 times coarser;
# the leftover working units are the carried remainder.
NW = 1000000000000000000       # 1e-18 on n and precursors
TW = 1000000000000             # 1e-12 degC
NS = 1000000000000             # stored neutron / precursor scale
TS = 1000000                   # stored micro-degC
NRS = NW                       # remainder scale equals the working scale
TRS = TW
FS = 1000000
PS = 1000000
RS = 1000000
PCM_U = 1000000                # micro-pcm
ROD_FULL = 100 * RS            # micro-percent at 100 % withdrawn
TIME_MS_PER_STEP = 50

# Integer forms kept so the parity checker can compare the two cores.
BETA_I_INT = [215000, 1424000, 1274000, 2568000, 748000, 273000]
LAMBDA_I_INT = [12400, 30500, 111000, 301000, 1140000, 3010000]
BETA_TOTAL_INT = sum(BETA_I_INT)

# beta as micro-pcm: reactivity fraction * 1e5 pcm * 1e6 micro-pcm.
BETA_UPCM = [21500000, 142400000, 127400000, 256800000, 74800000, 27300000]
BETA_TOTAL_UPCM = sum(BETA_UPCM)
# lambda numerator / 10000, from the decimal literals.
LAMBDA_NUM = [124, 305, 1110, 3010, 11400, 30100]
LAMBDA_DEN = 10000

MIN_N_W = 10000                # 1e-12 flux == 1e-14 n, at NW = 1e18
TEMP_FLOOR_W = -50 * TW
TEMP_CEIL_W = 12000 * TW

BACKEND = "exact"


def clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def mul_div(a: int, b: int, den: int) -> int:
    """Half-up of (a * b) / den. den must be positive."""
    return xm.round_half_up(a * b, den)


def as_rat(v) -> Fraction:
    if isinstance(v, Fraction):
        return v
    if isinstance(v, int):
        return Fraction(v)
    if isinstance(v, str):
        return xm.from_decimal(v)
    scaled = xm.round_half_up(Fraction(v).numerator * RS, Fraction(v).denominator)
    return Fraction(scaled, RS)


def as_micro(v) -> int:
    r = as_rat(v)
    return xm.round_half_up(r.numerator * RS, r.denominator)


def as_upcm(v) -> int:
    r = as_rat(v)
    return xm.round_half_up(r.numerator * PCM_U, r.denominator)


def dt_ratio(dt) -> tuple[int, int]:
    """Return dt as a reduced positive rational of seconds."""
    r = as_rat(dt)
    if r <= 0:
        raise ValueError("dt must be positive")
    return r.numerator, r.denominator


def bank_worth_upcm(rod_micro: int) -> int:
    """Cubic rod worth in micro-pcm. rod_micro is micro-percent withdrawn."""
    rod = clamp(rod_micro, 0, ROD_FULL)
    # x = rod / ROD_FULL; worth_pcm = -3000 + 9000 * x^3
    # worth_upcm = -3000*PCM_U + 9000*PCM_U * rod^3 / ROD_FULL^3
    rod2 = mul_div(rod, rod, ROD_FULL)
    rod3 = mul_div(rod2, rod, ROD_FULL)
    return -3000 * PCM_U + mul_div(9000 * PCM_U, rod3, ROD_FULL)


def bank_worth_pcm(position_percent) -> Fraction:
    return Fraction(bank_worth_upcm(as_micro(position_percent)), PCM_U)


def doppler_upcm(fuel_w: int) -> int:
    # -1.8 pcm/C * (T - 300). T is at TW = 1e9.
    # micro-pcm = -1.8 * 1e6 * (fuel_w - 300*TW) / TW = -1800 * delta / 1e9
    return mul_div(-1800000, fuel_w - 300 * TW, TW)


def moderator_upcm(mod_w: int) -> int:
    # -6.0 pcm/C
    return mul_div(-6000000, mod_w - 290 * TW, TW)


def total_reactivity_upcm(rod_a_u, rod_b_u, fuel_w, mod_w, xenon_upcm) -> int:
    return (bank_worth_upcm(rod_a_u) + bank_worth_upcm(rod_b_u)
            + doppler_upcm(fuel_w) + moderator_upcm(mod_w) + xenon_upcm)


def doppler_reactivity_pcm(fuel_temp_c) -> Fraction:
    fuel_w = xm.round_half_up(as_rat(fuel_temp_c).numerator * TW,
                              as_rat(fuel_temp_c).denominator)
    return Fraction(doppler_upcm(fuel_w), PCM_U)


def moderator_reactivity_pcm(mod_temp_c) -> Fraction:
    mod_w = xm.round_half_up(as_rat(mod_temp_c).numerator * TW,
                             as_rat(mod_temp_c).denominator)
    return Fraction(moderator_upcm(mod_w), PCM_U)


def total_reactivity_pcm(rod_a, rod_b, fuel_temp_c, mod_temp_c, xenon_pcm):
    fuel_w = xm.round_half_up(as_rat(fuel_temp_c).numerator * TW,
                              as_rat(fuel_temp_c).denominator)
    mod_w = xm.round_half_up(as_rat(mod_temp_c).numerator * TW,
                             as_rat(mod_temp_c).denominator)
    return Fraction(total_reactivity_upcm(
        as_micro(rod_a), as_micro(rod_b), fuel_w, mod_w, as_upcm(xenon_pcm)), PCM_U)


def pressure_mpa(mod_temp_c) -> Fraction:
    mod_w = xm.round_half_up(as_rat(mod_temp_c).numerator * TW,
                             as_rat(mod_temp_c).denominator)
    # 15.5 + 0.02 * (T - 290), clamped. Result as micro-MPa then back.
    micro = 15500000 + mul_div(20000, mod_w - 290 * TW, TW)
    micro = clamp(micro, 100000, 22000000)
    return Fraction(micro, 1000000)


def _derivs(y, p):
    """Integer derivatives. y and the result are working-scale units per second."""
    n = y[0]
    fuel, mod, out = y[7], y[8], y[9]
    rho = total_reactivity_upcm(p["rod_a"], p["rod_b"], fuel, mod, p["xenon"])

    # dn = ((rho_pcm - beta_pcm) / 1000) * n + sum(lambda_i * C_i)
    # rho_pcm = rho_upcm / 1e6, so (rho_upcm - beta_upcm) * n / 1e9
    dn = mul_div(rho - BETA_TOTAL_UPCM, n, 1000000000)
    for i in range(6):
        dn += mul_div(y[1 + i], LAMBDA_NUM[i], LAMBDA_DEN)

    result = [dn, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    for i in range(6):
        # (beta_i / Lambda) * n = beta_upcm * n / 1e9, Lambda = 0.01
        produced = mul_div(BETA_UPCM[i], n, 1000000000)
        decayed = mul_div(y[1 + i], LAMBDA_NUM[i], LAMBDA_DEN)
        result[1 + i] = produced - decayed

    # p_percent at micro-percent: n * 100 * FS / NW
    p_upct = mul_div(n, 100 * FS, NW) + p["decay"]
    flow = p["flow"]
    load = p["load"]
    # heat_fuel = 1.6 * flow * (Tf - Tm), in micro-percent-equivalent
    # 1.6 * (flow/1e6) * (dT_w / TW) * 1e6 micro-percent
    # = 1.6 * flow * dT_w / 1e9
    d_fm = fuel - mod
    heat_fm = mul_div(mul_div(16, flow, 10), d_fm, TW)
    # dTf/dt = (p - heat) / 2, then * TW to working units per second
    # p is micro-percent, so p/1e6 is percent, numerically equal to the
    # power term used by the original model.
    result[7] = mul_div(p_upct - heat_fm, TW, 2 * FS)

    d_mo = mod - 270 * TW
    # 1.2 * load * flow * (Tm - 270), result in micro-percent.
    heat_mo = mul_div(12, load, 10)
    heat_mo = mul_div(heat_mo, flow, FS)
    heat_mo = mul_div(heat_mo, d_mo, TW)
    result[8] = mul_div(heat_fm - heat_mo, TW, 8 * FS)

    result[9] = mul_div(mod - out, 1, 3)
    return result


def _axpy(y, k, num, den):
    """y + (num/den) * k, each component rounded half-up to the working scale."""
    out = [0] * 10
    for i in range(10):
        out[i] = y[i] + mul_div(k[i], num, den)
    return _sanitise(out)


def _sanitise(y):
    if y[0] < MIN_N_W:
        y[0] = MIN_N_W
    for i in range(1, 7):
        if y[i] < 0:
            y[i] = 0
    for i in (7, 8, 9):
        y[i] = clamp(y[i], TEMP_FLOOR_W, TEMP_CEIL_W)
    return y


def _rk4(y, dt_num, dt_den, p):
    k1 = _derivs(y, p)
    y2 = _axpy(y, k1, dt_num, 2 * dt_den)
    k2 = _derivs(y2, p)
    y3 = _axpy(y, k2, dt_num, 2 * dt_den)
    k3 = _derivs(y3, p)
    y4 = _axpy(y, k3, dt_num, dt_den)
    k4 = _derivs(y4, p)
    out = [0] * 10
    for i in range(10):
        combo = k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]
        out[i] = y[i] + mul_div(combo, dt_num, 6 * dt_den)
    return _sanitise(out)


def state_bit_sizes(stored, rem) -> dict:
    widest = 1
    for value in list(stored) + list(rem):
        widest = max(widest, abs(int(value)).bit_length())
    return {"max_bits": widest, "den_bits": 1}


def _scale_pair(i: int) -> tuple[int, int]:
    if i < 7:
        return NS, NW
    return TS, TW


class ReactorPhysics:
    """Integrates the core. Owns no policy -- rods are handed to it as
    positions, faults as flow/load/xenon multipliers."""

    def __init__(self):
        self.reset()

    def reset(self):
        n_w = NW // 1000000          # n = 1e-6
        y = [n_w]
        for i in range(6):
            # C = beta / (Lambda * lambda) * n = beta_upcm * n_w / (1e9 * lambda)
            # Lambda = 0.01, beta = beta_upcm / 1e11, so beta/Lambda = beta_upcm / 1e9
            produced = mul_div(BETA_UPCM[i], n_w, 1000000000)
            y.append(mul_div(produced, LAMBDA_DEN, LAMBDA_NUM[i]))
        cold = 270 * TW
        y.extend([cold, cold, cold])
        self.stored = [0] * 10
        self.rem = [0] * 10
        self._store(y)
        self.reactivity_pcm = Fraction(0)
        self.last_step_bits = 0

    def _working(self):
        y = [0] * 10
        for i in range(10):
            stored_scale, work_scale = _scale_pair(i)
            y[i] = self.stored[i] * (work_scale // stored_scale) + self.rem[i]
        return y

    def _store(self, y):
        widest = 1
        for i in range(10):
            stored_scale, work_scale = _scale_pair(i)
            ratio = work_scale // stored_scale
            stored = xm.round_half_up(y[i], ratio)
            rem = y[i] - stored * ratio
            self.stored[i] = stored
            self.rem[i] = rem
            widest = max(widest, abs(y[i]).bit_length(), abs(stored).bit_length(),
                         abs(rem).bit_length())
        self.last_step_bits = widest

    def _n_w(self) -> int:
        return self.stored[0] * (NW // NS) + self.rem[0]

    def _t_w(self, i: int) -> int:
        return self.stored[i] * (TW // TS) + self.rem[i]

    @property
    def n(self) -> Fraction:
        return Fraction(self._n_w(), NW)

    @property
    def flux_percent_exact(self) -> Fraction:
        return Fraction(self._n_w() * 100, NW)

    @property
    def fuel_temp_exact(self) -> Fraction:
        return Fraction(self._t_w(7), TW)

    @property
    def mod_temp_exact(self) -> Fraction:
        return Fraction(self._t_w(8), TW)

    @property
    def out_temp_exact(self) -> Fraction:
        return Fraction(self._t_w(9), TW)

    @property
    def pressure_exact(self) -> Fraction:
        return pressure_mpa(self.mod_temp_exact)

    def _boundary_float(self, value: Fraction) -> float:
        return xm.float_from_scaled(
            xm.round_half_up(value.numerator * 10 ** 9, value.denominator),
            10 ** 9)

    @property
    def flux_percent(self) -> float:
        return self._boundary_float(self.flux_percent_exact)

    @property
    def fuel_temp(self) -> float:
        return self._boundary_float(self.fuel_temp_exact)

    @property
    def mod_temp(self) -> float:
        return self._boundary_float(self.mod_temp_exact)

    @property
    def out_temp(self) -> float:
        return self._boundary_float(self.out_temp_exact)

    @property
    def pressure(self) -> float:
        return self._boundary_float(self.pressure_exact)

    @property
    def reactivity_pcm_float(self) -> float:
        return self._boundary_float(self.reactivity_pcm)

    def step(self, dt, rod_a, rod_b, flow_frac, load_frac, xenon_pcm,
             decay_heat_pct):
        dt_num, dt_den = dt_ratio(dt)
        p = {
            "rod_a": as_micro(rod_a),
            "rod_b": as_micro(rod_b),
            "flow": as_micro(flow_frac),
            "load": as_micro(load_frac),
            "xenon": as_upcm(xenon_pcm),
            "decay": as_micro(decay_heat_pct),
        }
        y = _rk4(self._working(), dt_num, dt_den, p)
        self._store(y)
        self.reactivity_pcm = Fraction(total_reactivity_upcm(
            p["rod_a"], p["rod_b"], self._t_w(7), self._t_w(8), p["xenon"]), PCM_U)
        return self.reactivity_pcm

    def snapshot(self) -> dict:
        return {
            "flux_pct": self.flux_percent,
            "fuel_temp_c": self.fuel_temp,
            "mod_temp_c": self.mod_temp,
            "out_temp_c": self.out_temp,
            "pressure_mpa": self.pressure,
            "reactivity_pcm": self.reactivity_pcm_float,
        }


def drive_rod(position, target, dt, stuck: bool):
    if stuck:
        return as_rat(position)
    pos = as_micro(position)
    tgt = clamp(as_micro(target), 0, ROD_FULL)
    diff = tgt - pos
    dt_num, dt_den = dt_ratio(dt)
    # 20 %/s = 20 * RS micro-percent per second
    max_delta = mul_div(20 * RS, dt_num, dt_den)
    if abs(diff) <= max_delta:
        return Fraction(tgt, RS)
    stepped = pos + (max_delta if diff > 0 else -max_delta)
    stepped = clamp(stepped, 0, ROD_FULL)
    return Fraction(stepped, RS)


def decay_heat_pct(flux_pct_at_scram, seconds_since_scram,
                   initial_frac, tau_s) -> Fraction:
    frac = as_rat(flux_pct_at_scram) / 100
    if frac < 0:
        frac = Fraction(0)
    exponent = -as_rat(seconds_since_scram) / as_rat(tau_s)
    return as_rat(initial_frac) * frac * xm.exp_rat(exponent)
