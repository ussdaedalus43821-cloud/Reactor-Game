"""Exact-math primitives: half-up rounding, remainders, deterministic exp."""

import os
import sys
import unittest
from fractions import Fraction

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import exact_math as xm  # noqa: E402


class TestRoundHalfUp(unittest.TestCase):

    def test_halves_go_away_from_zero(self):
        self.assertEqual(xm.round_half_up(5, 2), 3)
        self.assertEqual(xm.round_half_up(-5, 2), -3)
        self.assertEqual(xm.round_half_up(7, 3), 2)
        self.assertEqual(xm.round_half_up(8, 3), 3)
        self.assertEqual(xm.round_half_up(-8, 3), -3)
        self.assertEqual(xm.round_half_up(1, -2), -1)
        self.assertEqual(xm.round_half_up(0, 5), 0)

    def test_zero_denominator_is_rejected(self):
        with self.assertRaises(ZeroDivisionError):
            xm.round_half_up(1, 0)


class TestQuantizeCarry(unittest.TestCase):

    def test_remainder_is_carried_into_the_next_store(self):
        scale = 100
        rem_scale = 10000
        stored, rem = xm.quantize_carry(Fraction(1, 3), scale, rem_scale, Fraction(0))
        # 1/3 at scale 100 is 33, with the leftover carried.
        self.assertEqual(stored, 33)
        stored2, rem2 = xm.quantize_carry(Fraction(1, 3), scale, rem_scale, rem)
        # Two additions of 1/3 reconstruct 2/3. Carrying the leftover
        # stores 33 then 34 (total 67). Dropping it would store 33 twice.
        self.assertEqual(stored2, 34)
        self.assertEqual(stored + stored2, 67)
        self.assertNotEqual(stored2, 33)

    def test_decimal_text_is_half_up(self):
        self.assertEqual(xm.decimal_places(Fraction(1, 2), 0), "1")
        self.assertEqual(xm.decimal_places(Fraction(-1, 2), 0), "-1")
        self.assertEqual(xm.decimal_places(Fraction(1, 3), 4), "0.3333")
        self.assertEqual(xm.decimal_places(Fraction(2, 3), 4), "0.6667")


class TestExpRat(unittest.TestCase):

    def test_exp_zero_is_one(self):
        self.assertEqual(xm.exp_rat(Fraction(0)), 1)

    def test_exp_is_deterministic(self):
        a = xm.exp_rat(Fraction(-1, 2))
        b = xm.exp_rat(Fraction(-1, 2))
        self.assertEqual(a, b)

    def test_exp_negative_is_reciprocal(self):
        x = Fraction(3, 2)
        prod = xm.exp_rat(x) * xm.exp_rat(-x)
        # Fixed Taylor + range reduction, so the product is close to 1
        # but the identity we pin is that both sides are stable rationals.
        self.assertGreater(prod, Fraction(999, 1000))
        self.assertLess(prod, Fraction(1001, 1000))

    def test_decay_step_matches_itself(self):
        # 0.05 / 130, the first decay-heat tick
        x = Fraction(-1, 20) / 130
        y = xm.exp_scaled(x, 10 ** 12)
        self.assertEqual(y, xm.exp_scaled(x, 10 ** 12))
        self.assertGreater(y, 0)
        self.assertLess(y, 10 ** 12)


if __name__ == "__main__":
    unittest.main()
