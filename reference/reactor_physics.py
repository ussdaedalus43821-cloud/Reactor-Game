"""
reactor_physics.py -- the hot loop.

Six-group delayed-neutron point kinetics coupled to a lumped thermal-
hydraulic model, integrated with fixed-step classical RK4.

Every physics value is an integer at a fixed scale, or a reduced
rational while a derivative is being formed. Remainders from storing
the state back at its scale are carried into the next step. Rounding
is half-up, away from zero, and happens only when a step writes the
state or when a host/policy boundary asks for a decimal.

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
# Written as decimal strings so the rational is the literal, not a float.
# --------------------------------------------------------------------------

BETA_I_TEXT = ["0.000215", "0.001424", "0.001274", "0.002568", "0.000748", "0.000273"]
LAMBDA_I_TEXT = ["0.0124", "0.0305", "0.111", "0.301", "1.14", "3.01"]
BETA_I = [xm.from_decimal(x) for x in BETA_I_TEXT]
LAMBDA_I = [xm.from_decimal(x) for x in LAMBDA_I_TEXT]
BETA_TOTAL = sum(BETA_I, Fraction(0))

# The true prompt-neutron generation time of a thermal reactor is ~2e-5 s.
# At the 0.05 s fixed step this simulation runs on, that makes the kinetics
# equation far too stiff for explicit RK4 (stability needs |dt*eig| < 2.785,
# which 2e-5 s violates by ~100x for realistic reactivity swings).
# LAMBDA_STAR is deliberately lengthened so RK4 stays inside its stability
# region at dt = 0.05 s while preserving the six-group structure and the
# qualitative dynamics operators actually feel.
LAMBDA_STAR = xm.from_decimal("0.01")

PHYSICS_DT = xm.from_decimal("0.05")
PHYSICS_HZ = 20

# --------------------------------------------------------------------------
# Reactivity model
# --------------------------------------------------------------------------

ROD_W_MIN_PCM = xm.from_decimal("-3000")
ROD_W_MAX_PCM = xm.from_decimal("6000")

ALPHA_FUEL_PCM_PER_C = xm.from_decimal("-1.8")
ALPHA_MOD_PCM_PER_C = xm.from_decimal("-6.0")
TF_REF_C = xm.from_decimal("300")
TM_REF_C = xm.from_decimal("290")

# --------------------------------------------------------------------------
# Lumped thermal-hydraulics
# --------------------------------------------------------------------------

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

# Stored-state scales. n and the precursors use 1e-15; temperatures use
# 1e-9 degC. Remainders are carried at 1e-24 and 1e-18 respectively.
N_SCALE = 10 ** 15
T_SCALE = 10 ** 9
N_REM_SCALE = 10 ** 18
T_REM_SCALE = 10 ** 15
PCM_SCALE = 10 ** 9
ROD_SCALE = 10 ** 6          # micro-percent withdrawn
TIME_MS_PER_STEP = 50

BACKEND = "exact"


def clamp(v, lo, hi):
    return lo if v < lo else (hi if v > hi else v)


def as_rat(v) -> Fraction:
    if isinstance(v, Fraction):
        return v
    if isinstance(v, int):
        return Fraction(v)
    if isinstance(v, str):
        return xm.from_decimal(v)
    # Host/UI boundary: a float is accepted only after half-up rounding
    # to micro-units, never by feeding the binary value into the core.
    scaled = xm.round_half_up(Fraction(v).numerator * ROD_SCALE,
                              Fraction(v).denominator)
    return Fraction(scaled, ROD_SCALE)


def rod_from_percent(position_percent) -> int:
    """Quantize a rod position to micro-percent, half-up."""
    r = as_rat(position_percent)
    return xm.round_half_up(r.numerator * ROD_SCALE, r.denominator)


def bank_worth_pcm(position_percent) -> Fraction:
    """Cubic rod worth: the last 10 % of withdrawal is worth far more than
    the first 10 %, which is what makes the endgame twitchy."""
    x = clamp(as_rat(position_percent), Fraction(0), Fraction(100)) / 100
    return ROD_W_MIN_PCM + (ROD_W_MAX_PCM - ROD_W_MIN_PCM) * (x * x * x)


def doppler_reactivity_pcm(fuel_temp_c) -> Fraction:
    return ALPHA_FUEL_PCM_PER_C * (as_rat(fuel_temp_c) - TF_REF_C)


def moderator_reactivity_pcm(mod_temp_c) -> Fraction:
    return ALPHA_MOD_PCM_PER_C * (as_rat(mod_temp_c) - TM_REF_C)


def total_reactivity_pcm(rod_a, rod_b, fuel_temp_c, mod_temp_c, xenon_pcm):
    return (bank_worth_pcm(rod_a) + bank_worth_pcm(rod_b)
            + doppler_reactivity_pcm(fuel_temp_c)
            + moderator_reactivity_pcm(mod_temp_c)
            + as_rat(xenon_pcm))


def pressure_mpa(mod_temp_c) -> Fraction:
    return clamp(PRESSURE_BASE_MPA + PRESSURE_PER_C * (as_rat(mod_temp_c) - TM_REF_C),
                 PRESSURE_MIN_MPA, PRESSURE_MAX_MPA)


# --------------------------------------------------------------------------
# Derivatives + RK4, exact rational path
# --------------------------------------------------------------------------
#
# State vector y (10 elements), each a Fraction while a step is formed:
#   y[0]      n           normalised neutron density (1.0 == 100 % power)
#   y[1..6]   C1..C6      delayed neutron precursor concentrations
#   y[7]      T_fuel      degC
#   y[8]      T_mod       degC
#   y[9]      T_out       degC (loop outlet, lags the moderator)
#
# `p` carries this tick's boundary conditions -- rod positions, coolant flow
# and turbine load fractions, xenon worth and decay heat. They are held
# constant across the four RK4 stages of one step.


# Stored-state scales. The integrator itself uses exact rationals, but
# only inside one step. At the end of the step each component is rounded
# half-up back to these scales, and the leftover is carried as an integer
# at the remainder scale. Both integers stay a fixed size for the life
# of the run.
NS = 1000000000000000  # neutron density / precursors
TS = 1000000           # micro-degC
NRS = 1000000000000000000  # remainder scale for n and precursors
TRS = 1000000000000        # remainder scale for temperatures
FS = 1000000
PS = 1000000
RS = 1000000

# Integer forms kept so the parity checker can compare the two cores.
BETA_I_INT = [215000, 1424000, 1274000, 2568000, 748000, 273000]
LAMBDA_I_INT = [12400, 30500, 111000, 301000, 1140000, 3010000]
BETA_TOTAL_INT = sum(BETA_I_INT)


def _scale_of(i: int) -> tuple[int, int]:
    if i < 7:
        return NS, NRS
    return TS, TRS


def _derivs(y, p):
    n = y[0]
    t_fuel, t_mod, t_out = y[7], y[8], y[9]

    rho_pcm = total_reactivity_pcm(p["rod_a"], p["rod_b"], t_fuel, t_mod,
                                   p["xenon_pcm"])
    rho = rho_pcm / 100000

    dn = ((rho - BETA_TOTAL) / LAMBDA_STAR) * n
    for i in range(6):
        dn += LAMBDA_I[i] * y[1 + i]

    out = [dn] + [Fraction(0)] * 9
    for i in range(6):
        out[1 + i] = (BETA_I[i] / LAMBDA_STAR) * n - LAMBDA_I[i] * y[1 + i]

    flow = p["flow_frac"]
    load = p["load_frac"]
    p_percent = n * 100 + p["decay_heat_pct"]

    out[7] = (p_percent - HTC_FUEL_MOD * flow * (t_fuel - t_mod)) / C_FUEL
    out[8] = (HTC_FUEL_MOD * flow * (t_fuel - t_mod)
              - HTC_MOD_OUT * load * flow * (t_mod - T_FEED_C)) / C_MOD
    out[9] = (t_mod - t_out) / TAU_OUTLET
    return out


def _rk4(y, dt, p):
    """Exact rational RK4. No rounding happens inside the step."""
    k1 = _derivs(y, p)
    y2 = [y[i] + dt / 2 * k1[i] for i in range(10)]
    k2 = _derivs(y2, p)
    y3 = [y[i] + dt / 2 * k2[i] for i in range(10)]
    k3 = _derivs(y3, p)
    y4 = [y[i] + dt * k3[i] for i in range(10)]
    k4 = _derivs(y4, p)
    out = [y[i] + (dt / 6) * (k1[i] + 2 * k2[i] + 2 * k3[i] + k4[i])
           for i in range(10)]
    return _sanitise(out)


def _sanitise(y):
    if y[0] < MIN_FLUX:
        y[0] = MIN_FLUX
    for i in range(1, 7):
        if y[i] < 0:
            y[i] = Fraction(0)
    for i in (7, 8, 9):
        y[i] = clamp(y[i], TEMP_FLOOR_C, TEMP_CEILING_C)
    return y


def state_bit_sizes(stored, rem) -> dict:
    """Largest numerator/denominator bit sizes of the stored integers.

    Stored state and carried remainders are plain integers, so the
    denominator is 1 and the size cannot grow with the length of the run.
    """
    widest = 1
    for value in list(stored) + list(rem):
        widest = max(widest, abs(int(value)).bit_length())
    return {"max_bits": widest, "den_bits": 1}


# --------------------------------------------------------------------------
# Core object
# --------------------------------------------------------------------------

class ReactorPhysics:
    """Integrates the core. Owns no policy -- rods are handed to it as
    positions, faults as flow/load/xenon multipliers."""

    def __init__(self):
        self.reset()

    def reset(self):
        n0 = Fraction(NS // 10 ** 6, NS)    # 1e-6
        y = [n0]
        for i in range(6):
            y.append((BETA_I[i] / (LAMBDA_STAR * LAMBDA_I[i])) * n0)
        y.extend([T_COLD_C, T_COLD_C, T_COLD_C])
        self.stored = [0] * 10
        self.rem = [0] * 10
        self._store(y)
        self.reactivity_pcm = Fraction(0)
        self.last_step_bits = 0

    def _rat_state(self):
        y = []
        for i in range(10):
            scale, rscale = _scale_of(i)
            y.append(Fraction(self.stored[i], scale) + Fraction(self.rem[i], rscale))
        return y

    def _store(self, y):
        """Round once, half-up, onto the fixed scales. Remainders stay integers."""
        widest = 1
        for i in range(10):
            scale, rscale = _scale_of(i)
            stored = xm.round_half_up(y[i].numerator * scale, y[i].denominator)
            leftover = y[i] - Fraction(stored, scale)
            rem = xm.round_half_up(leftover.numerator * rscale, leftover.denominator)
            self.stored[i] = stored
            self.rem[i] = rem
            widest = max(widest, y[i].numerator.bit_length(), y[i].denominator.bit_length(),
                         abs(stored).bit_length(), abs(rem).bit_length())
        self.last_step_bits = widest

    # -- accessors: exact rationals, plus boundary floats ------------------

    @property
    def n(self) -> Fraction:
        return Fraction(self.stored[0], NS) + Fraction(self.rem[0], NRS)

    @property
    def flux_percent_exact(self) -> Fraction:
        return self.n * 100

    @property
    def fuel_temp_exact(self) -> Fraction:
        return Fraction(self.stored[7], TS) + Fraction(self.rem[7], TRS)

    @property
    def mod_temp_exact(self) -> Fraction:
        return Fraction(self.stored[8], TS) + Fraction(self.rem[8], TRS)

    @property
    def out_temp_exact(self) -> Fraction:
        return Fraction(self.stored[9], TS) + Fraction(self.rem[9], TRS)

    @property
    def pressure_exact(self) -> Fraction:
        return pressure_mpa(self.mod_temp_exact)

    @property
    def flux_percent(self) -> float:
        return xm.float_from_scaled(
            xm.round_half_up(self.flux_percent_exact.numerator * 10 ** 9,
                             self.flux_percent_exact.denominator),
            10 ** 9)

    @property
    def fuel_temp(self) -> float:
        return xm.float_from_scaled(
            xm.round_half_up(self.fuel_temp_exact.numerator * 10 ** 9,
                             self.fuel_temp_exact.denominator),
            10 ** 9)

    @property
    def mod_temp(self) -> float:
        return xm.float_from_scaled(
            xm.round_half_up(self.mod_temp_exact.numerator * 10 ** 9,
                             self.mod_temp_exact.denominator),
            10 ** 9)

    @property
    def out_temp(self) -> float:
        return xm.float_from_scaled(
            xm.round_half_up(self.out_temp_exact.numerator * 10 ** 9,
                             self.out_temp_exact.denominator),
            10 ** 9)

    @property
    def pressure(self) -> float:
        p = self.pressure_exact
        return xm.float_from_scaled(
            xm.round_half_up(p.numerator * 10 ** 9, p.denominator), 10 ** 9)

    @property
    def reactivity_pcm_float(self) -> float:
        r = self.reactivity_pcm
        return xm.float_from_scaled(
            xm.round_half_up(r.numerator * 10 ** 9, r.denominator), 10 ** 9)

    # -- integration -----------------------------------------------------

    def step(self, dt, rod_a, rod_b, flow_frac, load_frac, xenon_pcm,
             decay_heat_pct):
        p = {
            "rod_a": as_rat(rod_a),
            "rod_b": as_rat(rod_b),
            "flow_frac": as_rat(flow_frac),
            "load_frac": as_rat(load_frac),
            "xenon_pcm": as_rat(xenon_pcm),
            "decay_heat_pct": as_rat(decay_heat_pct),
        }
        y = _rk4(self._rat_state(), as_rat(dt), p)
        self._store(y)
        self.reactivity_pcm = total_reactivity_pcm(
            p["rod_a"], p["rod_b"], self.fuel_temp_exact, self.mod_temp_exact,
            p["xenon_pcm"])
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
    """Move one rod bank toward its target at the finite drive rate.

    Positions are rationals in percent withdrawn. The drive step is
    exact: 20 %/s * 0.05 s = 1 % per tick.
    """
    if stuck:
        return as_rat(position)
    pos = as_rat(position)
    tgt = clamp(as_rat(target), Fraction(0), Fraction(100))
    diff = tgt - pos
    max_delta = MAX_ROD_RATE_PCT_S * as_rat(dt)
    if abs(diff) <= max_delta:
        return tgt
    stepped = pos + (max_delta if diff > 0 else -max_delta)
    return clamp(stepped, Fraction(0), Fraction(100))


def decay_heat_pct(flux_pct_at_scram, seconds_since_scram,
                   initial_frac, tau_s) -> Fraction:
    """Fission products keep making heat after the rods are in. Drops to
    ~7 % of pre-trip power immediately, then decays by the deterministic
    rational exp, not libm."""
    frac = as_rat(flux_pct_at_scram) / 100
    if frac < 0:
        frac = Fraction(0)
    exponent = -as_rat(seconds_since_scram) / as_rat(tau_s)
    return as_rat(initial_frac) * frac * xm.exp_rat(exponent)
