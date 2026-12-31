"""
exact_math.py -- OmniCalc-style exact arithmetic for the reactor.

Values that must agree between the Python reference and the GDScript
game are integers at a fixed scale, or reduced rationals {num, den}.
Remainders are carried. The one rounding rule is half-up, away from
zero, and it runs only when a value is stored back at its scale or
shown at a boundary.

No binary float is used in the physics core, and Python's decimal
module is not used. Transcendentals are a fixed rational algorithm so
Python and GDScript produce the same bits.
"""

from __future__ import annotations

from fractions import Fraction


def round_half_up(num: int, den: int) -> int:
    """Round num/den to the nearest integer; halves go away from zero.

    den must not be zero. A negative denominator is accepted and folded
    into the sign, matching OmniCalc's money.round_half_up.
    """
    if den == 0:
        raise ZeroDivisionError("round_half_up: zero denominator")
    if den < 0:
        num = -num
        den = -den
    if num >= 0:
        return (2 * num + den) // (2 * den)
    return -((2 * (-num) + den) // (2 * den))


def rat(num, den=1) -> Fraction:
    """Reduced rational with a positive denominator."""
    return Fraction(num, den)


def from_decimal(text: str) -> Fraction:
    """Parse a decimal literal exactly: '0.000215' -> 215/1000000."""
    return Fraction(text)


def quantize(value: Fraction, scale: int) -> tuple[int, Fraction]:
    """Store `value` as an integer at `scale`, returning (stored, remainder).

    stored / scale is the half-up rounding of value. remainder is the
    leftover rational, itself stored at a finer remainder scale by the
    caller if it needs to stay bounded.
    """
    stored = round_half_up(value.numerator * scale, value.denominator)
    remainder = value - Fraction(stored, scale)
    return stored, remainder


def quantize_carry(value: Fraction, scale: int, rem_scale: int,
                   remainder: Fraction) -> tuple[int, Fraction]:
    """Add the carried remainder, round half-up to `scale`, and carry a
    new remainder rounded half-up to `rem_scale`.

    The stored integer plus the carried remainder reconstruct the
    combined value to within half a unit of rem_scale. Both scales are
    powers of ten so Python and GDScript stay in decimal minor units.
    """
    combined = value + remainder
    stored, leftover = quantize(combined, scale)
    rem_stored, _ = quantize(leftover, rem_scale)
    return stored, Fraction(rem_stored, rem_scale)


def decimal_places(value: Fraction, places: int) -> str:
    """Half-up decimal text with exactly `places` digits after the point."""
    scale = 10 ** places
    n = round_half_up(value.numerator * scale, value.denominator)
    sign = "-" if n < 0 else ""
    n = abs(n)
    whole, frac = divmod(n, scale)
    if places == 0:
        return sign + str(whole)
    return "%s%d.%0*d" % (sign, whole, places, frac)


def float_from_scaled(stored: int, scale: int) -> float:
    """Boundary conversion for the panel and for NovaLang, which still
    speaks IEEE floats. The integer and the scale are the exact values;
    this division is the display/policy boundary, not a physics step.
    """
    return stored / scale


# --------------------------------------------------------------------------
# Deterministic exp
# --------------------------------------------------------------------------
#
# exp(x) for rational x:
#   1. if x > 0, return 1 / exp(-x)
#   2. write x = -n * LN2_RAT - r with r in [0, LN2_RAT), using a fixed
#      rational LN2_RAT (not libm)
#   3. Taylor-expand exp(-r) with a fixed term count
#   4. divide by 2^n
#
# LN2_RAT is 0.6931471805599453 as a decimal, which is the IEEE-754
# double nearest ln(2) written out far enough that the rational is
# fixed. The algorithm does not claim to equal mathematical exp; it
# claims to be the same sequence of integer operations in both runtimes.

LN2_RAT = Fraction(6931471805599453, 10 ** 16)
EXP_TAYLOR_TERMS = 48
EXP_CLAMP = Fraction(700)
EXP_SCALE = 10 ** 18


def _exp_taylor_neg(r: Fraction, terms: int = EXP_TAYLOR_TERMS) -> Fraction:
    """Fixed-point Taylor series for exp(-r), r >= 0.

    Each term is formed from the previous one and rounded half-up back
    to EXP_SCALE. That keeps the integer width bounded and gives Python
    and GDScript the same sequence of operations.
    """
    term = EXP_SCALE
    total = EXP_SCALE
    for k in range(1, terms + 1):
        term = round_half_up(term * (-r.numerator), r.denominator * k)
        total += term
        if term == 0:
            break
    return Fraction(total, EXP_SCALE)


def exp_rat(x: Fraction) -> Fraction:
    """Deterministic rational exp. Clamps the argument to +/- 700 first,
    matching the NovaLang builtin guard."""
    if x > EXP_CLAMP:
        x = EXP_CLAMP
    elif x < -EXP_CLAMP:
        x = -EXP_CLAMP
    if x == 0:
        return Fraction(1)
    if x > 0:
        return 1 / exp_rat(-x)

    # x < 0. Reduce by LN2_RAT so the Taylor argument stays small.
    # n = floor((-x) / LN2_RAT)
    ax = -x
    n = ax.numerator * LN2_RAT.denominator // (ax.denominator * LN2_RAT.numerator)
    # floor division above is toward -inf, and both sides are positive, so
    # this is floor(ax / LN2_RAT).
    r = ax - n * LN2_RAT
    # r should be in [0, LN2_RAT). Guard the rare equality case.
    if r >= LN2_RAT:
        n += 1
        r -= LN2_RAT
    y = _exp_taylor_neg(r)
    if n:
        y /= 1 << n
    return y


def exp_scaled(x: Fraction, scale: int) -> int:
    """exp(x) rounded half-up to integer minor units at `scale`."""
    return round_half_up(exp_rat(x).numerator * scale, exp_rat(x).denominator)


def mul_div_round(a: int, b: int, den: int) -> int:
    """Half-up of (a * b) / den. den must be positive."""
    return round_half_up(a * b, den)
