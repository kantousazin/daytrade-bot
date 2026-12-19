import unittest
from decimal import Decimal

from daytrade_bot.clk1_clock_gate import (
    FourTimestampSample, NtpStatus, evaluate_clock_gate)

D = Decimal


def ntp(offset="0", dispersion="0", delay="0", age="60"):
    return NtpStatus(D(offset), D(dispersion), D(delay), D(age), "os-ntp")


def sample(offset="0", rtt="100", dwell="10", age="0"):
    o, r, d = D(offset), D(rtt), D(dwell)
    return FourTimestampSample(D("0"), o + r / 2, o + r / 2 + d, r + d, D(age))


def burst(*items):
    items = list(items)
    while len(items) < 5:
        items.append(sample())
    return tuple(items[:5])


def evaluate(vm=None, pc=None, samples=None, max_age="1000"):
    return evaluate_clock_gate(vm_ntp=vm or ntp(), pc_ntp=pc or ntp(),
                               samples=samples or burst(),
                               max_sample_age_ms=D(max_age))


class TestClk1(unittest.TestCase):
    def test_sign_is_pc_minus_vm(self):
        # 退行: 符号反転でPC進み/遅れを取り違える
        self.assertEqual(sample(offset="250").offset_ms, D("250"))
        self.assertEqual(sample(offset="-250").offset_ms, D("-250"))

    def test_vm_uncertainty_boundary_and_common_mode(self):
        # 退行: 点推定のみ、または相対差0で共通モード誤差を通す
        exact = evaluate(vm=ntp("1900", "50", "100"))  # 1900+50+50
        self.assertTrue(exact.trading_allowed)
        over = evaluate(vm=ntp("1901", "50", "100"), pc=ntp("1901"))
        self.assertFalse(over.trading_allowed)
        self.assertIn("vm_ntp_bound_exceeded", over.reasons)
        self.assertEqual(over.selected.offset_ms, D("0"))

    def test_vm_pc_bound_and_sync_age(self):
        exact = evaluate(samples=burst(*[sample("4950", "100")] * 5))
        self.assertTrue(exact.trading_allowed)
        over = evaluate(samples=burst(*[sample("4951", "100")] * 5))
        self.assertIn("vm_pc_bound_exceeded", over.reasons)
        self.assertIn("vm_ntp_sync_stale",
                      evaluate(vm=ntp(age="3601")).reasons)
        self.assertTrue(evaluate(vm=ntp(age="3600")).trading_allowed)

    def test_rejection_majority_and_min_rtt(self):
        # 退行: 高RTT・負値・鮮度切れを採用、または過半数なしで通す
        items = (sample(rtt="1001"), sample(rtt="-2"),
                 sample(rtt="300"), sample(rtt="80"), sample(rtt="200"))
        r = evaluate(samples=items)
        self.assertEqual(r.valid_sample_count, 3)
        self.assertEqual(r.selected.rtt_ms, D("80"))
        stale = (sample(age="1001"), sample(age="1001"),
                 sample(dwell="-1"), sample(), sample())
        r = evaluate(samples=stale)
        self.assertFalse(r.trading_allowed)
        self.assertIsNone(r.selected)
        self.assertIn("vm_pc_burst_no_valid_majority", r.reasons)

    def test_telemetry_flag_does_not_stop_trading(self):
        r = evaluate(samples=burst(*[sample("600", "100")] * 5))
        self.assertTrue(r.trading_allowed)
        self.assertFalse(r.telemetry_ok)
        self.assertTrue(evaluate().telemetry_ok)

    def test_invalid_inputs(self):
        with self.assertRaises(ValueError):
            ntp(dispersion="-1")
        with self.assertRaises(ValueError):
            evaluate(samples=burst()[:4])
        with self.assertRaises(ValueError):
            FourTimestampSample(D("NaN"), D(0), D(0), D(0), D(0))


if __name__ == "__main__":
    unittest.main()
