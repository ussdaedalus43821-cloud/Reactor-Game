"""
reactor_physics.py -- the hot loop.

Six-group delayed-neutron point kinetics coupled to a lumped thermal-
hydraulic model, integrated with fixed-step classical RK4.

The integrator is fixed-scale integer arithmetic. Neutron density and
the precursors are held at 1e-18, temperatures at 1e-12 degC. Each
multiply-divide rounds half-up back to that working scale, so integer
width stays bounded inside the step. At the end of the step the working
value is stored at a coarser scale and the leftover working units are
carried as an integer remainder. No binary float enters the step.

Step control. A step of any length is split into equal substeps no longer
than MAX_SUBSTEP (0.05 s), so step(5) runs as 100 substeps of 0.05 s and
gives the same answer as 100 calls of step(0.05). A substep that the
stability test (_split_count) says is too long for explicit RK4 -- a very
negative reactivity, or a very high power driving the Doppler feedback --
is split into exactly as many equal parts as the test asks for (at most
MAX_SPLIT_K at a time), and each part is tested again from its own start,
until a 0.05 s step has been cut at most MAX_SPLIT_FACTOR ways. The test
and every split are integer arithmetic, so the schedule is the same in
both languages.

Range limits. Every RK4 stage and every result is checked against
N_LIMIT_W, C_LIMIT_W and T_LIMIT_W before it is used. Inside those limits
no intermediate value can exceed the GDScript port's 36-digit wide
integers or its signed 64-bit stored state. A stage outside them rejects
the substep, which is then halved. Only if that still fails at the deepest
split is the value held at the limit, and range_limited records it. The
temperature ceiling that used to be applied at every stage, at 12000 degC,
is gone: it was hiding RK4 instability, not modelling anything.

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

# Prompt-neutron generation time.
#
# TEMPORARY STAND-IN, NOT THE REAL VALUE. A thermal reactor's real
# generation time is about 0.00002 s (LAMBDA_STAR_REAL). At that value the
# kinetics are so stiff that explicit RK4 needs 16 substeps per 0.05 s at
# power and 256 after a SCRAM, far too slow for the GDScript core. 0.001 s
# is 50 times the real value, costs nothing at power and 4 substeps when
# shut down, and puts post-SCRAM power within a few percent of the real
# value after a trip from steady operation
# (test_post_scram_power_tracks_the_real_generation_time measures the gap).
# The old stand-in, 0.01 s, was 30 % off there. It is NOT close during a
# fast rod pull: the prompt pulse lands at a different time, and power
# after the trip can be tens of percent off (see "Known limitation: fast
# rod pulls" in docs/ARCHITECTURE.md).
#
# PLAN: move to LAMBDA_STAR_REAL when the physics core moves into the C++
# GDExtension plugin, where the extra substeps are affordable.
LAMBDA_STAR = xm.from_decimal("0.001")
LAMBDA_STAR_REAL = xm.from_decimal("0.00002")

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

# Substep control (see the module docstring).
MAX_SUBSTEP_NUM = 1            # 0.05 s, as a fraction of a second
MAX_SUBSTEP_DEN = 20
MAX_SPLIT_FACTOR = 4096        # a 0.05 s substep can be cut at most 4096 ways
MAX_SPLIT_K = 16               # ... and at most 16 ways at a time
# Stability test, for a substep of h seconds:
#   h * (|rho - beta| / Lambda + STIFF_RATE_BASE) <= 1
#   h^2 * STIFF_COUPLING * n <= 1
# |rho - beta| / Lambda in 1/s is |rho - beta|_upcm / lam_div, where
# lam_div = 1e11 * Lambda (1e8 at Lambda = 0.001). STIFF_RATE_BASE covers
# the fastest precursor (3.01/s) and the thermal rates (0.8 + 0.15 +
# 0.33/s). STIFF_COUPLING is the Doppler loop gain, |alpha_fuel| / Lambda *
# (100 / C_fuel) = 9e-4 / Lambda per s^2 per unit n, rounded up to 1e-3 /
# Lambda. Explicit RK4 is stable to about 2.8 on both axes, so these keep a
# factor of about 2.8 in hand.
STIFF_RATE_BASE = 4                        # /s

# Range limits, in working units. n <= 1e5 (flux 1e7 %), each precursor
# <= 5e6 (group 2 holds about 47 n at equilibrium at Lambda = 0.001),
# |temperature| <= 1e5 degC. At these limits the widest product in _derivs
# is about 1.6e35, under the GDScript wide integer's 1e36, and the widest
# stored value is 5e18, under 2^63.
N_LIMIT_W = 100000 * NW
C_LIMIT_W = 5000000 * NW
T_LIMIT_W = 100000 * TW

BACKEND = "exact"

# ---------------------------------------------------------------------------
# Xenon-135
#
# Iodine-135 (from fission) decays to xenon-135, which also comes straight
# from fission, decays on its own, and is burned off by neutrons. Xenon
# absorbs neutrons, so it is negative reactivity. Both are tracked as
# fractions of their equilibrium value at 100 % flux (i = 1, x = 1 there),
# in units of 1e-12 (XE_SCALE), and stepped once per 0.05 s substep, after
# the kinetics, with an exact integer Heun (second-order) step that uses the
# flux at the start and the end of the substep:
#     di/dt = S * lambda_I * (n - i)
#     dx/dt = S * [(lambda_X + s_phi0) * (f_X * n + f_I * i)
#                  - (lambda_X + s_phi0 * n) * x]
#     worth = -XE_WORTH_PCM * x
# n is the flux fraction (flux % / 100). Iodine's half-life is 6.57 h and
# xenon's 9.14 h; s_phi0 = 7.95e-5 /s is xenon's burn-off rate at 100 %
# flux; 95.3 % of the xenon comes through iodine and 4.7 % straight from
# fission; full-power equilibrium xenon is worth 2700 pcm.
#
# XENON_TIME_SCALE (S = 60) IS A TEMPORARY STAND-IN, NOT REAL TIMING. Real
# xenon takes about 9 hours to build to half strength, far longer than a
# 15-minute shift. At 60 times real speed it builds over a shift, and
# after a trip it peaks about 9 minutes later instead of 9 hours. Only the
# time axis is scaled: the amounts (equilibrium and peak worth) are the
# real ones. Setting XENON_TIME_SCALE = 1 gives the real timing.
# ---------------------------------------------------------------------------
XENON_TIME_SCALE = 60
XE_SCALE = 1000000000000                   # 1e-12
XE_RATE_DEN = 1000000000                   # rates below are in 1e-9 /s
XE_LAMBDA_I = 29306                        # ln 2 / 6.57 h
XE_LAMBDA_X = 21066                        # ln 2 / 9.14 h
XE_BURN = 79500                            # s_phi0, burn-off at 100 % flux
XE_F_I = 953                               # per mille through iodine
XE_F_X = 47                                # per mille straight from fission
XE_WORTH_UPCM = 2700 * 1000000             # equilibrium worth at 100 %
# Range limits. i <= 1e6 (it follows n, which is at most 1e5). x <= 100,
# worth at most 270,000 pcm: that keeps the total reactivity, and so the
# kinetics product n * (rho - beta), inside the GDScript wide integer's
# 1e36 at the n limit. Real xenon never passes about 2.5.
XE_I_LIMIT = 1000000 * XE_SCALE
XE_X_LIMIT = 100 * XE_SCALE

_XE_A_I = XENON_TIME_SCALE * XE_LAMBDA_I
_XE_A_X = XENON_TIME_SCALE * XE_LAMBDA_X
_XE_A_B = XENON_TIME_SCALE * XE_BURN
_XE_A_XB = XENON_TIME_SCALE * (XE_LAMBDA_X + XE_BURN)


def _xe_derivs(i, x, n12):
    """(di/dt, dx/dt) in XE_SCALE units per second. n12 is n at 1e-12."""
    di = mul_div(_XE_A_I, n12 - i, XE_RATE_DEN)
    burn = mul_div(n12, x, XE_SCALE)
    dx = (mul_div(_XE_A_XB, XE_F_X * n12 + XE_F_I * i, 1000 * XE_RATE_DEN)
          - mul_div(_XE_A_X, x, XE_RATE_DEN)
          - mul_div(_XE_A_B, burn, XE_RATE_DEN))
    return di, dx


def _xe_clip(v, limit):
    """Floor at 0 and hold at limit. Returns (value, held)."""
    if v < 0:
        return 0, False
    if v > limit:
        return limit, True
    return v, False


XE_MAX_SPLIT = 4096


def xenon_split_count(n0, n1, h_num, h_den) -> int:
    """How many equal Heun steps keep h * (fastest rate) <= 1/10. The
    fastest rate is lambda_I + lambda_X + s_phi0 * n (time-scaled). It is 1
    in normal play and only rises above about 400 times rated flux, where a
    single Heun step would lose accuracy and, past about 8,000 times, go
    unstable."""
    n_max = max(n0, n1)
    num = 10 * h_num * ((_XE_A_I + _XE_A_X) * XE_SCALE + _XE_A_B * n_max)
    den = h_den * XE_RATE_DEN * XE_SCALE
    k = (num + den - 1) // den
    return max(1, min(k, XE_MAX_SPLIT))


def xenon_step(i, x, n0_w, n1_w, h_num, h_den):
    """Advance iodine and xenon by h_num/h_den seconds with Heun steps,
    flux n0 at the start and n1 at the end (and linear in between when the
    step is split). Returns (i, x, held)."""
    ratio = NW // XE_SCALE
    n0 = xm.round_half_up(max(n0_w, 0), ratio)
    n1 = xm.round_half_up(max(n1_w, 0), ratio)
    k = xenon_split_count(n0, n1, h_num, h_den)
    held = False
    for j in range(k):
        na = n0 + mul_div(n1 - n0, j, k)
        nb = n0 + mul_div(n1 - n0, j + 1, k)
        i, x, h = _xenon_heun(i, x, na, nb, h_num, h_den * k)
        held = held or h
    return i, x, held


def _xenon_heun(i, x, n0, n1, h_num, h_den):
    di1, dx1 = _xe_derivs(i, x, n0)
    ip, _ = _xe_clip(i + mul_div(di1, h_num, h_den), XE_I_LIMIT)
    xp, _ = _xe_clip(x + mul_div(dx1, h_num, h_den), XE_X_LIMIT)
    di2, dx2 = _xe_derivs(ip, xp, n1)
    i_new, held_i = _xe_clip(i + mul_div(di1 + di2, h_num, 2 * h_den), XE_I_LIMIT)
    x_new, held_x = _xe_clip(x + mul_div(dx1 + dx2, h_num, 2 * h_den), XE_X_LIMIT)
    return i_new, x_new, held_i or held_x


def xenon_worth_upcm(x) -> int:
    return -mul_div(XE_WORTH_UPCM, x, XE_SCALE)


def lambda_div(generation_time) -> int:
    """1e11 * Lambda: the divisor that turns (rho - beta) in micro-pcm times
    n into dn/dt (reactivity fraction = upcm / 1e11). Must be an integer."""
    r = as_rat(generation_time) * 100000000000
    if r.denominator != 1 or r <= 0:
        raise ValueError("generation time must be a positive multiple of 1e-11 s")
    return r.numerator


LAMBDA_DIV = 100000000         # lambda_div(LAMBDA_STAR), mirrored in GDScript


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

    # dn = ((rho - beta) / Lambda) * n + sum(lambda_i * C_i), with the
    # reactivities in micro-pcm: (rho_upcm - beta_upcm) * n / (1e11 * Lambda)
    lam = p["lam"]
    dn = mul_div(rho - BETA_TOTAL_UPCM, n, lam)
    for i in range(6):
        dn += mul_div(y[1 + i], LAMBDA_NUM[i], LAMBDA_DEN)

    result = [dn, 0, 0, 0, 0, 0, 0, 0, 0, 0]
    for i in range(6):
        # (beta_i / Lambda) * n = beta_upcm * n / (1e11 * Lambda)
        produced = mul_div(BETA_UPCM[i], n, lam)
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
    return out


def _floors(y):
    """The model's own floors, applied once at the end of a substep: the
    neutron source keeps n at or above MIN_N_W, and a precursor population
    cannot be negative. Neither is a stability guard."""
    if y[0] < MIN_N_W:
        y[0] = MIN_N_W
    for i in range(1, 7):
        if y[i] < 0:
            y[i] = 0
    return y


def _limit(i):
    if i == 0:
        return N_LIMIT_W
    if i < 7:
        return C_LIMIT_W
    return T_LIMIT_W


def _in_range(y) -> bool:
    for i in range(10):
        lim = _limit(i)
        if y[i] > lim or y[i] < -lim:
            return False
    return True


def _hold_at_limits(y):
    held = False
    for i in range(10):
        lim = _limit(i)
        if y[i] > lim:
            y[i] = lim
            held = True
        elif y[i] < -lim:
            y[i] = -lim
            held = True
    return y, held


def _split_count(y, h_num, h_den, p) -> int:
    """How many equal parts an RK4 substep of h_num/h_den seconds must be
    cut into for the stability test to pass, between 1 and MAX_SPLIT_K:
        h * (|rho - beta| / Lambda + STIFF_RATE_BASE) <= 1
        h^2 * n * 1e-3 / Lambda <= 1
    1 means the substep is stable as it is. A part may still need cutting
    again, because the state changes across the substep."""
    rho = total_reactivity_upcm(p["rod_a"], p["rod_b"], y[7], y[8], p["xenon"])
    lam = p["lam"]
    rate = abs(rho - BETA_TOTAL_UPCM) + STIFF_RATE_BASE * lam
    # Rate test: k >= h * rate, i.e. k * h_den * lam >= h_num * rate.
    k = (h_num * rate + h_den * lam - 1) // (h_den * lam)
    if k >= MAX_SPLIT_K:
        return MAX_SPLIT_K
    # Coupling test, with n = y[0] / NW and Lambda = lam / 1e11:
    # k^2 * h_den^2 * lam * (NW / 1e6) >= h_num^2 * n_w * 100 (both sides
    # divided by 1e6 so the GDScript wide integers stay well under 1e36).
    n_w = y[0] if y[0] > 0 else 0
    need = h_num * h_num * n_w * 100
    unit = h_den * h_den * lam * (NW // 1000000)
    k = max(k, 1)
    while k < MAX_SPLIT_K and k * k * unit < need:
        k += 1
    return k


def _rk4(y, dt_num, dt_den, p, force=False):
    """One RK4 substep. Returns (state, held). Returns (None, False) when a
    stage or the result leaves the range limits and force is False; with
    force, out-of-range values are held at the limits and held is True."""
    held = False
    k1 = _derivs(y, p)
    y2 = _axpy(y, k1, dt_num, 2 * dt_den)
    if not _in_range(y2):
        if not force:
            return None, False
        y2, h = _hold_at_limits(y2)
        held = held or h
    k2 = _derivs(y2, p)
    y3 = _axpy(y, k2, dt_num, 2 * dt_den)
    if not _in_range(y3):
        if not force:
            return None, False
        y3, h = _hold_at_limits(y3)
        held = held or h
    k3 = _derivs(y3, p)
    y4 = _axpy(y, k3, dt_num, dt_den)
    if not _in_range(y4):
        if not force:
            return None, False
        y4, h = _hold_at_limits(y4)
        held = held or h
    k4 = _derivs(y4, p)
    out = [0] * 10
    for i in range(10):
        combo = k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i]
        out[i] = y[i] + mul_div(combo, dt_num, 6 * dt_den)
    if not _in_range(out):
        if not force:
            return None, False
        out, h = _hold_at_limits(out)
        held = held or h
    return _floors(out), held


def _integrate(y, h_num, h_den, p, budget):
    """Advance y by h_num/h_den seconds, cutting the substep into as many
    equal parts as _split_count asks for while budget (how many more ways it
    may still be cut) allows. Returns (state, held, substeps)."""
    if budget >= 2:
        k = min(_split_count(y, h_num, h_den, p), budget)
        if k > 1:
            return _integrate_parts(y, h_num, h_den, p, k, budget)
    out, held = _rk4(y, h_num, h_den, p, force=budget < 2)
    if out is None:
        # A stage left the range limits: halve and try again.
        return _integrate_parts(y, h_num, h_den, p, 2, budget)
    return out, held, 1


def _integrate_parts(y, h_num, h_den, p, k, budget):
    held_any = False
    total = 0
    for _ in range(k):
        y, held, n = _integrate(y, h_num, h_den * k, p, budget // k)
        held_any = held_any or held
        total += n
    return y, held_any, total


def reduce_ratio(num: int, den: int) -> tuple[int, int]:
    """num/den in lowest terms (both positive). Keeps the substep's
    denominator small, so it stays in a native int in the GDScript port."""
    a, b = num, den
    while b:
        a, b = b, a % b
    return num // a, den // a


def substep_count(dt_num: int, dt_den: int) -> int:
    """How many equal substeps of at most MAX_SUBSTEP a step of
    dt_num/dt_den seconds is split into (ceiling division)."""
    top = dt_num * MAX_SUBSTEP_DEN
    bottom = dt_den * MAX_SUBSTEP_NUM
    return max(1, (top + bottom - 1) // bottom)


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

    def __init__(self, generation_time=LAMBDA_STAR, model_xenon=True):
        # model_xenon=False freezes iodine and xenon at zero, for tests of the
        # kinetics and heat transfer alone. The game always models xenon.
        self.model_xenon = model_xenon
        # The game always runs LAMBDA_STAR. Tests build a second core at
        # LAMBDA_STAR_REAL to measure how far the stand-in is off.
        self.lam_div = lambda_div(generation_time)
        self.reset()

    def reset(self):
        n_w = NW // 1000000          # n = 1e-6
        y = [n_w]
        for i in range(6):
            # C = beta / (Lambda * lambda) * n; beta = beta_upcm / 1e11, so
            # beta / Lambda = beta_upcm / (1e11 * Lambda)
            produced = mul_div(BETA_UPCM[i], n_w, self.lam_div)
            y.append(mul_div(produced, LAMBDA_DEN, LAMBDA_NUM[i]))
        cold = 270 * TW
        y.extend([cold, cold, cold])
        self.stored = [0] * 10
        self.rem = [0] * 10
        self._store(y)
        # A clean core: no iodine or xenon yet.
        self.iodine = 0
        self.xenon = 0
        self.reactivity_pcm = Fraction(0)
        self.last_step_bits = 0
        self.last_substeps = 0
        self.range_limited = False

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

    def load_state(self, stored, rem, iodine=None, xenon=None):
        """Replace the integrator state (stored values and remainders, ten
        of each, and optionally iodine and xenon at XE_SCALE). For tests and
        conformance traces that start the core somewhere a normal run cannot
        reach quickly."""
        self.stored = [int(v) for v in stored]
        self.rem = [int(v) for v in rem]
        if iodine is not None:
            self.iodine = int(iodine)
        if xenon is not None:
            self.xenon = int(xenon)

    @property
    def xenon_worth_pcm_exact(self) -> Fraction:
        """The core's own xenon-135 reactivity, in pcm (zero or negative)."""
        return Fraction(xenon_worth_upcm(self.xenon), PCM_U)

    @property
    def xenon_worth_pcm(self) -> float:
        return self._boundary_float(self.xenon_worth_pcm_exact)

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
            # xenon_pcm is extra reactivity from the rules (zero unless a
            # mod sets it); the core's own xenon-135 is added per substep.
            "xenon": 0,
            "decay": as_micro(decay_heat_pct),
            "lam": self.lam_div,
        }
        # Equal substeps of at most 0.05 s, each cut further if _split_count
        # says so. range_limited latches until reset() if any value ever
        # had to be held at a range limit.
        count = substep_count(dt_num, dt_den)
        h_num, h_den = reduce_ratio(dt_num, dt_den * count)
        y = self._working()
        # A state already outside the limits (only load_state can make one)
        # is held at them before any arithmetic, so nothing overflows.
        if not _in_range(y):
            y, _ = _hold_at_limits(y)
            self.range_limited = True
        extra_upcm = as_upcm(xenon_pcm)
        i_xe, x_xe = self.iodine, self.xenon
        substeps = 0
        for _ in range(count):
            p["xenon"] = extra_upcm + xenon_worth_upcm(x_xe)
            n0 = y[0]
            y, held, n = _integrate(y, h_num, h_den, p, MAX_SPLIT_FACTOR)
            substeps += n
            if held:
                self.range_limited = True
            if self.model_xenon:
                i_xe, x_xe, held = xenon_step(i_xe, x_xe, n0, y[0], h_num, h_den)
                if held:
                    self.range_limited = True
        self.iodine, self.xenon = i_xe, x_xe
        p["xenon"] = extra_upcm + xenon_worth_upcm(x_xe)
        self.last_substeps = substeps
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


# --------------------------------------------------------------------------
# Decay heat after a SCRAM
# --------------------------------------------------------------------------
#
# Way-Wigner, as given in Glasstone and Sesonske:
#     P(t) / P0 = 0.0622 * (t^-0.2 - (t + T)^-0.2)
# t is seconds since shutdown and T how long the core ran before it. The
# game's plant is taken to have run for a year (DECAY_T_OPERATE_MS), which
# is the long-run equilibrium. The formula has no value at t = 0, so t is
# counted from one second before the trip: 6.0 % just after the trip, 1.5 %
# at 10 minutes, 1.0 % at an hour, 0.7 % at four hours.
#
# Exact and deterministic: t^-0.2 is an integer fifth root at DECAY_SCALE,
# worked out for whole seconds only and joined by straight lines in between
# (half-up rounding), so each value is computed once per second of shutdown.

DECAY_COEF_NUM = 622           # 0.0622
DECAY_COEF_DEN = 10000
DECAY_T_OFFSET_MS = 1000
DECAY_T_OPERATE_MS = 31536000000   # 365 days
DECAY_SCALE = 1000000000000        # r(x) = x^-0.2 held at 1e-12


def iroot5(v: int) -> int:
    """Largest integer r with r^5 <= v, for v >= 0. Newton's method from an
    upper bound, in integers only, so both languages take the same steps."""
    if v < 2:
        return v
    r = 10 ** ((len(str(v)) + 4) // 5)        # 10^ceil(digits/5) >= v^(1/5)
    while True:
        s = (4 * r + v // (r ** 4)) // 5
        if s >= r:
            return r
        r = s


def _inv_fifth_root_ms(x_ms: int) -> int:
    """(x_ms / 1000 s)^-0.2 at DECAY_SCALE, rounded down."""
    return iroot5((1000 * DECAY_SCALE ** 5) // x_ms)


def decay_fraction_scaled(whole_s: int) -> int:
    """P / P0 at DECAY_SCALE, whole_s seconds after the trip."""
    t_ms = whole_s * 1000 + DECAY_T_OFFSET_MS
    r_now = _inv_fifth_root_ms(t_ms)
    r_then = _inv_fifth_root_ms(t_ms + DECAY_T_OPERATE_MS)
    return xm.round_half_up((r_now - r_then) * DECAY_COEF_NUM, DECAY_COEF_DEN)


_decay_cache = [-1, 0, 0]      # [whole second k, f(k), f(k + 1)]


def decay_heat_pct(flux_pct_at_scram, ms_since_scram: int) -> Fraction:
    """Decay heat in percent of rated power, ms_since_scram after a trip from
    flux_pct_at_scram percent."""
    p0 = as_rat(flux_pct_at_scram)
    if p0 < 0:
        p0 = Fraction(0)
    ms = max(0, int(ms_since_scram))
    k = ms // 1000
    if _decay_cache[0] != k:
        _decay_cache[0] = k
        _decay_cache[1] = decay_fraction_scaled(k)
        _decay_cache[2] = decay_fraction_scaled(k + 1)
    f_k, f_k1 = _decay_cache[1], _decay_cache[2]
    within = ms - k * 1000
    frac = f_k + xm.round_half_up((f_k1 - f_k) * within, 1000)
    return Fraction(xm.round_half_up(as_micro(p0) * frac, DECAY_SCALE), RS)
