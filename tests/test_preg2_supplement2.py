"""Pre-G2追補2 tests: ensure冪等化・規約安全分離・シャドー到達遅延実測。"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from daytrade_bot.preg2_supplement2 import (
    MAX_CLOCK_SKEW_MS, REASON_BOARD_STREAM_DOWN, REASON_CLOCK_SKEW,
    REASON_SYMBOLS_NOT_REGISTERED, REASON_TOKEN_INVALID,
    STATE_ALERT_NOT_LOGGED_IN, STATE_NOT_READY, STATE_PLANNED_HALT, STATE_READY,
    VERDICT_NOT_EVALUATED, VERDICT_PASS, VERDICT_STAGE2_RETEST,
    ApiProbe, DisabledLoginUiAdapter, GatewayHandoff, SessionEnsurer,
    ShadowArrivalObservation, compute_shadow_daily_report, evaluate_ensure,
    login_ui_adapter_available,
)

JST = timezone(timedelta(hours=9))


def at(h, m, s=0):
    return datetime(2026, 12, 10, h, m, s, tzinfo=JST)


def probe(**kw):
    base = dict(token_valid=True, symbols_registered=True, board_stream_ok=True,
                clock_skew_ms=0, checked_at=at(8, 30))
    base.update(kw)
    return ApiProbe(**base)


def obs(delay_s, ask, open_):
    t0 = at(9, 1)
    return ShadowArrivalObservation(
        bar_confirmed_at=t0,
        gateway_arrived_at=t0 + timedelta(seconds=delay_s),
        best_ask_at_arrival=Decimal(ask), next_bar_open=Decimal(open_))


class TestEnsure(unittest.TestCase):
    def test_logged_in_ensure_rerun_is_side_effect_free(self):
        # Regression: re-running ensure on a healthy session must succeed repeatedly with zero side effects.
        ensurer = SessionEnsurer()
        for _ in range(3):
            r = ensurer.ensure(probe(), now=at(8, 30))
            self.assertEqual(r.state, STATE_READY)
            self.assertTrue(r.ready)
            self.assertEqual(r.side_effects, ())
        self.assertEqual(ensurer.actions_taken, [])

    def test_clock_skew_boundary(self):
        # Regression: ±200ms must pass, 201ms must block (spec boundary).
        self.assertTrue(probe(clock_skew_ms=MAX_CLOCK_SKEW_MS).healthy)
        self.assertTrue(probe(clock_skew_ms=-MAX_CLOCK_SKEW_MS).healthy)
        r = evaluate_ensure(probe(clock_skew_ms=201), now=at(8, 30))
        self.assertEqual(r.state, STATE_NOT_READY)
        self.assertIn(REASON_CLOCK_SKEW, r.reason_codes)

    def test_board_and_registration_failures_block_without_halt_label(self):
        # Regression: non-login API failures must block readiness with explicit reasons.
        r = evaluate_ensure(probe(symbols_registered=False, board_stream_ok=False), now=at(8, 30))
        self.assertEqual(r.state, STATE_NOT_READY)
        self.assertEqual(r.reason_codes, (REASON_SYMBOLS_NOT_REGISTERED, REASON_BOARD_STREAM_DOWN))
        self.assertFalse(r.planned_halt)

    def test_not_logged_in_alerts_immediately_before_0855(self):
        # Regression: a not-logged-in detection must alert at once, not silently wait.
        r = evaluate_ensure(probe(token_valid=False), now=at(8, 31))
        self.assertEqual(r.state, STATE_ALERT_NOT_LOGGED_IN)
        self.assertTrue(r.alert)
        self.assertFalse(r.planned_halt)
        self.assertIn(REASON_TOKEN_INVALID, r.reason_codes)

    def test_not_logged_in_at_0855_transitions_to_planned_halt(self):
        # Regression: unresolved not-logged-in at 08:55 must become a planned halt.
        r = evaluate_ensure(probe(token_valid=False), now=at(8, 55))
        self.assertEqual(r.state, STATE_PLANNED_HALT)
        self.assertTrue(r.planned_halt)
        r2 = evaluate_ensure(probe(token_valid=False), now=at(9, 0))
        self.assertEqual(r2.state, STATE_PLANNED_HALT)

    def test_planned_halt_same_instant_jst_and_utc_agree(self):
        # Regression: the same instant in JST and UTC must give the same planned-halt result (judged in JST).
        for jst_now in (at(8, 55), at(9, 0), at(8, 54, 59), at(8, 31)):
            utc_now = jst_now.astimezone(timezone.utc)
            r_jst = evaluate_ensure(probe(token_valid=False), now=jst_now)
            r_utc = evaluate_ensure(probe(token_valid=False), now=utc_now)
            self.assertEqual(r_jst.state, r_utc.state)
            self.assertEqual(r_jst.planned_halt, r_utc.planned_halt)
            self.assertIs(r_utc.checked_at, utc_now)
        self.assertTrue(evaluate_ensure(
            probe(token_valid=False), now=at(9, 0).astimezone(timezone.utc)).planned_halt)

    def test_utc_wall_time_after_0855_but_jst_before_does_not_halt(self):
        # Regression: 23:30 UTC (=08:30 JST next day) was falsely halted by UTC wall-time comparison.
        utc_now = datetime(2026, 12, 9, 23, 30, tzinfo=timezone.utc)
        r = evaluate_ensure(probe(token_valid=False), now=utc_now)
        self.assertEqual(r.state, STATE_ALERT_NOT_LOGGED_IN)
        self.assertTrue(r.alert)
        self.assertFalse(r.planned_halt)
        self.assertIn(REASON_TOKEN_INVALID, r.reason_codes)
        self.assertEqual(r.side_effects, ())
        self.assertIs(r.checked_at, utc_now)
        self.assertEqual(r.checked_at.tzinfo, timezone.utc)

    def test_planned_halt_boundary_0855_jst_expressed_in_utc(self):
        # Regression: 23:55:00 UTC (=08:55:00 JST) must halt; 23:54:59 UTC (=08:54:59 JST) must not.
        boundary = datetime(2026, 12, 9, 23, 55, 0, tzinfo=timezone.utc)
        r = evaluate_ensure(probe(token_valid=False), now=boundary)
        self.assertEqual(r.state, STATE_PLANNED_HALT)
        self.assertTrue(r.planned_halt)
        before = boundary - timedelta(seconds=1)
        r2 = evaluate_ensure(probe(token_valid=False), now=before)
        self.assertEqual(r2.state, STATE_ALERT_NOT_LOGGED_IN)
        self.assertFalse(r2.planned_halt)

    def test_naive_datetimes_rejected(self):
        # Regression: naive datetimes would silently break the 08:55 / skew rules.
        with self.assertRaises(ValueError):
            ApiProbe(True, True, True, 0, datetime(2026, 12, 10, 8, 30))
        with self.assertRaises(ValueError):
            evaluate_ensure(probe(), now=datetime(2026, 12, 10, 8, 30))


class TestTermsSeparation(unittest.TestCase):
    def test_ui_adapter_disabled_until_terms_confirmed(self):
        # Regression: login UI automation must stay disabled/separated before terms confirmation.
        self.assertFalse(login_ui_adapter_available(False))
        adapter = DisabledLoginUiAdapter(terms_confirmed=False)
        self.assertFalse(adapter.enabled)
        with self.assertRaises(RuntimeError):
            adapter.attempt_login()


class TestHandoff(unittest.TestCase):
    def test_handoff_roundtrip(self):
        # Regression: the Windows handoff JSON must carry run_id, timestamp and API diagnostics intact.
        text = ('{"run_id": "r-1", "timestamp": "2026-12-10T08:30:00+09:00",'
                ' "api": {"token_valid": true, "symbols_registered": true,'
                ' "board_stream_ok": true, "clock_skew_ms": 12}}')
        h = GatewayHandoff.from_json(text)
        self.assertEqual(h.run_id, "r-1")
        self.assertTrue(h.probe.healthy)
        self.assertEqual(h.probe.clock_skew_ms, 12)

    def test_handoff_missing_or_unknown_keys_fail_closed(self):
        # Regression: an incomplete handoff must never be read as a healthy session.
        with self.assertRaises(ValueError):
            GatewayHandoff.from_json('{"run_id": "r-1"}')
        with self.assertRaises(ValueError):
            GatewayHandoff.from_json(
                '{"run_id": "r-1", "timestamp": "2026-12-10T08:30:00+09:00",'
                ' "api": {"token_valid": true, "symbols_registered": true,'
                ' "board_stream_ok": true, "clock_skew_ms": 0, "gui_window": true}}')


class TestShadowDailyReport(unittest.TestCase):
    def test_delay_distribution_and_pass(self):
        # Regression: delay distribution must be reported and a within-assumption day must pass.
        report = compute_shadow_daily_report(
            [obs(1, "1000", "1000"), obs(2, "1001", "1000"), obs(9, "1000", "1000")],
            stage2_assumed_one_way_bps=Decimal("5"))
        self.assertEqual(report.verdict, VERDICT_PASS)
        self.assertEqual(report.n, 3)
        self.assertEqual(report.delay_mean_seconds, Decimal("4"))
        self.assertEqual(report.delay_p50_seconds, Decimal("2"))
        self.assertEqual(report.delay_p90_seconds, Decimal("9"))
        self.assertEqual(report.delay_max_seconds, Decimal("9"))
        # mean slippage = (0 + 10 + 0)/3 bps < 5 bps assumed
        self.assertLess(report.mean_live_open_slippage_bps, Decimal("5"))
        self.assertIsNone(report.exec_drag_reverse_irradiation_bps)
        self.assertFalse(report.cost_relaxation_allowed)

    def test_excess_slippage_requires_stage2_retest(self):
        # Regression: mean Live_Open_Slippage above the Stage2 assumption must force reverse irradiation / retest.
        report = compute_shadow_daily_report(
            [obs(1, "1010", "1000"), obs(1, "1010", "1000")],
            stage2_assumed_one_way_bps=Decimal("5"))
        self.assertEqual(report.verdict, VERDICT_STAGE2_RETEST)
        self.assertEqual(report.mean_live_open_slippage_bps, Decimal("100"))
        self.assertEqual(report.exec_drag_reverse_irradiation_bps, Decimal("100"))

    def test_empty_is_not_evaluated(self):
        # Regression: a day with no observations must not fabricate a pass.
        report = compute_shadow_daily_report([], stage2_assumed_one_way_bps=Decimal("5"))
        self.assertEqual(report.verdict, VERDICT_NOT_EVALUATED)
        self.assertIsNone(report.delay_mean_seconds)
        self.assertIsNone(report.mean_live_open_slippage_bps)

    def test_arrival_before_confirmation_rejected(self):
        # Regression: negative delays indicate clock corruption and must fail closed.
        with self.assertRaises(ValueError):
            ShadowArrivalObservation(at(9, 1), at(9, 0), Decimal("1000"), Decimal("1000"))


if __name__ == "__main__":
    unittest.main()
