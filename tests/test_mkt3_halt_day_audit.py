"""MKT-3 tests. Regression: halt days must not inflate counts, residual>0
must never be auto-exempted, zero-bar Pre-G2 days must not pass as 0/0,
halt-mask replay must be deterministic, post-hoc exclusion must be refused."""
import hashlib
import unittest
from datetime import date

from daytrade_bot.mkt3_halt_day_audit import (
    EvidenceBundle, HaltDayRecord, Preg2DayRecord, ReplayEvent,
    audit_preg2_days, count_effective_days, evaluate_residual_1523,
    replay_output_digest, replay_with_halt_mask, request_posthoc_exclusion,
)

H = hashlib.sha256(b"x").hexdigest()
D1, D2, D3 = date(2026, 1, 5), date(2026, 1, 6), date(2026, 1, 7)


def bundle(**kw):
    base = dict(jpx_announcement_sha256=H, cross_halt_board_log_sha256=H,
                api_responses_1518_1520_sha256=H,
                three_point_reconciliation_ok=True, user_approved=True)
    base.update(kw)
    return EvidenceBundle(**base)


class TestResidual(unittest.TestCase):
    def test_zero_residual_passes(self):
        v = evaluate_residual_1523(residual_shares=0, realized_loss_yen=0)
        self.assertTrue(v.passed)
        self.assertFalse(v.halt_required)

    def test_residual_no_exemption_without_evidence(self):
        # regression: residual>0 auto-exemption would pass here
        v = evaluate_residual_1523(residual_shares=100, realized_loss_yen=12000)
        self.assertFalse(v.passed)
        self.assertTrue(v.halt_required and v.reset_required)
        self.assertEqual(v.counted_loss_yen, 12000)  # 100% counted
        self.assertFalse(v.remedy_satisfied)

    def test_residual_complete_evidence_is_remedy_not_exemption(self):
        v = evaluate_residual_1523(
            residual_shares=100, realized_loss_yen=15000, evidence=bundle(),
            production_logic_unchanged=True, regression_test_added=True)
        self.assertTrue(v.remedy_satisfied)
        self.assertFalse(v.passed)  # still HALT+reset, never exempted
        self.assertTrue(v.halt_required)

    def test_residual_incomplete_evidence_not_remedy(self):
        v = evaluate_residual_1523(
            residual_shares=100, realized_loss_yen=100,
            evidence=bundle(user_approved=False),
            production_logic_unchanged=True, regression_test_added=True)
        self.assertFalse(v.remedy_satisfied)
        self.assertIn("user_approval_missing", v.reasons)

    def test_bad_hash_rejected(self):
        with self.assertRaises(ValueError):
            bundle(jpx_announcement_sha256="not-a-hash")


class TestEffectiveDays(unittest.TestCase):
    def test_halt_zero_residual_day_extended_not_counted(self):
        eff = count_effective_days([
            HaltDayRecord(D1, False, 0, False, 10),
            HaltDayRecord(D2, True, 0, False, 0),   # halt, clean -> extension
            HaltDayRecord(D3, False, 0, False, 5),
        ])
        self.assertEqual(eff.counted_dates, (D1, D3))
        self.assertEqual(eff.extended_dates, (D2,))
        self.assertEqual(eff.counted_round_trips, 15)

    def test_halt_day_with_residual_is_counted_not_extended(self):
        eff = count_effective_days([HaltDayRecord(D1, True, 100, True, 0)])
        self.assertEqual(eff.counted_dates, (D1,))
        self.assertEqual(eff.extended_dates, ())

    def test_halt_extension_with_trips_rejected(self):
        with self.assertRaises(ValueError):
            count_effective_days([HaltDayRecord(D1, True, 0, False, 3)])


class TestPreg2(unittest.TestCase):
    def test_zero_bar_pass_claim_rejected(self):
        # completion ①: 0/0 pass inflation must be refused
        a = audit_preg2_days([Preg2DayRecord(D1, 0, True),
                              Preg2DayRecord(D2, 300, True)])
        self.assertFalse(a.passed)
        self.assertIn("zero_bar_day_pass_claim_rejected", a.reasons)
        self.assertEqual(a.extended_dates, (D1,))
        self.assertEqual(a.counted_dates, (D2,))

    def test_zero_bar_not_claimed_extends_without_failure(self):
        a = audit_preg2_days([Preg2DayRecord(D1, 0, False)])
        self.assertTrue(a.passed)
        self.assertEqual(a.counted_dates, ())


class TestHaltReplay(unittest.TestCase):
    def test_deterministic_and_order_independent(self):
        # completion ③: same mask+events -> identical output regardless of order
        evs = [ReplayEvent(D1, "72030", False), ReplayEvent(D1, "67580", False),
               ReplayEvent(D1, "72030", True)]
        mask = [(D1, "72030")]
        out1 = replay_with_halt_mask(evs, mask)
        out2 = replay_with_halt_mask(list(reversed(evs)), mask)
        self.assertEqual(out1, out2)
        self.assertEqual(replay_output_digest(out1), replay_output_digest(out2))
        # new entry for halted code blocked, its exit passes, other code passes
        self.assertEqual([(e.code, e.is_exit) for e in out1],
                         [("67580", False), ("72030", True)])

    def test_bad_mask_rejected(self):
        with self.assertRaises(ValueError):
            replay_with_halt_mask([], [("2026-01-05", "72030")])


class TestExclusion(unittest.TestCase):
    def test_single_failure_posthoc_exclusion_forbidden(self):
        # completion ④
        v = request_posthoc_exclusion(is_single_failure_day=True, verifiable=True)
        self.assertFalse(v.allowed)

    def test_unverifiable_requires_five_day_rerun(self):
        v = request_posthoc_exclusion(is_single_failure_day=True, verifiable=False)
        self.assertFalse(v.allowed)
        self.assertEqual(v.required_rerun_days, 5)


if __name__ == "__main__":
    unittest.main()
