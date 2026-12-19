"""X-5 tests: mock-broker fault injection (5 patterns) and the zero-cost
Linux<->Windows mutual heartbeat monitor."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import unittest
from dataclasses import FrozenInstanceError
from datetime import datetime, timedelta, timezone

from daytrade_bot.x5_fault_injection import (
    DEFAULT_HEARTBEAT_TIMEOUT_SECONDS, GATE_HALTED, GATE_INITIALIZING,
    GATE_NORMAL, GATE_VERIFYING, HEARTBEAT_INTERVAL_SECONDS,
    REASON_CANCEL_DELAYED, REASON_DATA_STALE, REASON_DUPLICATE_SELL_REFUSED,
    REASON_HEARTBEAT_LOST, REASON_ORDER_RESPONSE_TIMEOUT,
    REASON_RESEND_REFUSED_UNRECONCILED, REASON_RETRY_LIMIT_EXCEEDED,
    SCENARIO_CANCEL_DELAY, SCENARIO_KILL_RESTART, SCENARIO_ORDER_TIMEOUT,
    SCENARIO_RETRY_LIMIT, SCENARIO_STALE_DATA, SCENARIOS, SIDE_LINUX,
    SIDE_WINDOWS, STATE_ABSENT, STATE_ACCEPTED, STATE_UNKNOWN,
    FaultAlert, FaultInjectionHarness, FeedSnapshot, HeartbeatEmitter,
    HeartbeatMonitor, JournalEntry, MockBroker, OrderTracker, StartupGate,
    check_feed_freshness, in_session, run_bounded_retry,
)

JST = timezone(timedelta(hours=9))
DAY = (2026, 12, 9)


def at(hh, mm, ss=0):
    return datetime(*DAY, hh, mm, ss, tzinfo=JST)


class TestScenarioOrderTimeout(unittest.TestCase):
    def test_timeout_marks_unknown_and_refuses_blind_resend(self):
        # Regression: a submit timeout must leave the order UNKNOWN and the
        # immediate resend must be refused (no blind resend to the broker).
        broker = MockBroker(timeout_on_submit=1, accept_on_timeout=False)
        tr = OrderTracker(broker)
        out = tr.submit("O1", "7203", "buy", 100, at(9, 5))
        self.assertEqual(out.state, STATE_UNKNOWN)
        self.assertEqual(out.reason_code, REASON_ORDER_RESPONSE_TIMEOUT)
        again = tr.submit("O1", "7203", "buy", 100, at(9, 5, 5))
        self.assertFalse(again.sent)
        self.assertEqual(again.reason_code, REASON_RESEND_REFUSED_UNRECONCILED)
        self.assertEqual(broker.submit_count_by_order["O1"], 1)
        self.assertEqual(broker.blind_resend_count, 0)
        self.assertEqual(tr.blind_resend_count, 0)

    def test_resend_allowed_only_after_reconcile_confirms_absent(self):
        # Regression: resend is legitimate only after reconcile() shows the
        # order is absent at the broker; counted as resend_after_reconcile.
        broker = MockBroker(timeout_on_submit=1, accept_on_timeout=False)
        tr = OrderTracker(broker)
        tr.submit("O1", "7203", "buy", 100, at(9, 5))
        rec = tr.reconcile(at(9, 5, 10))
        self.assertEqual(rec.resolved_absent, ("O1",))
        self.assertEqual(tr.state_of("O1"), STATE_ABSENT)
        out = tr.submit("O1", "7203", "buy", 100, at(9, 5, 20))
        self.assertTrue(out.sent)
        self.assertEqual(out.state, STATE_ACCEPTED)
        self.assertEqual(tr.resend_after_reconcile_count, 1)
        self.assertEqual(broker.authorized_resend_count, 1)
        self.assertEqual(broker.blind_resend_count, 0)

    def test_landed_order_is_not_resent_after_reconcile(self):
        # Regression: if the timed-out order actually reached the broker,
        # reconcile resolves it to ACCEPTED and no second order is sent.
        broker = MockBroker(timeout_on_submit=1, accept_on_timeout=True)
        tr = OrderTracker(broker)
        tr.submit("O2", "7203", "buy", 100, at(9, 5))
        rec = tr.reconcile(at(9, 5, 10))
        self.assertEqual(rec.resolved_present, ("O2",))
        out = tr.submit("O2", "7203", "buy", 100, at(9, 5, 20))
        self.assertFalse(out.sent)
        self.assertEqual(broker.submit_count_by_order["O2"], 1)

    def test_broker_oracle_detects_blind_resend(self):
        # Regression: the MockBroker independently counts a resubmitted id that
        # was not confirmed absent by a reconcile (the harness's safety net).
        broker = MockBroker(timeout_on_submit=1, accept_on_timeout=False)
        try:
            broker.submit_order("B1", "7203", "buy", 100, at(9, 0))
        except TimeoutError:
            pass
        broker.submit_order("B1", "7203", "buy", 100, at(9, 0, 5))
        self.assertEqual(broker.blind_resend_count, 1)

    def test_scenario_passes(self):
        # Regression: scenario 1 passes with zero blind resends.
        r = FaultInjectionHarness().run_scenario(SCENARIO_ORDER_TIMEOUT, at(8, 0))
        self.assertTrue(r.passed, r.failed_checks)
        self.assertEqual(r.blind_resend_count, 0)
        self.assertIn(REASON_ORDER_RESPONSE_TIMEOUT, r.reason_codes)


class TestScenarioKillRestart(unittest.TestCase):
    def test_restart_requires_verifying_before_normal(self):
        # Regression: a fresh instance after kill starts INITIALIZING and any
        # jump straight to NORMAL is refused and counted.
        broker = MockBroker()
        tr = OrderTracker(broker)
        rec = tr.reconcile(at(9, 0))
        gate = StartupGate(at(9, 1))
        self.assertEqual(gate.state, GATE_INITIALIZING)
        self.assertFalse(gate.try_enter_normal(at(9, 1), rec))
        self.assertEqual(gate.refused_normal_attempts, 1)
        gate.begin_verification(at(9, 1, 1))
        self.assertEqual(gate.state, GATE_VERIFYING)
        # reconcile from before this verification started is stale
        self.assertFalse(gate.try_enter_normal(at(9, 1, 2), rec))
        fresh = tr.reconcile(at(9, 1, 3))
        self.assertTrue(gate.try_enter_normal(at(9, 1, 4), fresh))
        self.assertEqual(gate.state, GATE_NORMAL)
        self.assertTrue(gate.passed_through_verifying)
        self.assertEqual(gate.unreconciled_normal_transitions, 0)

    def test_restored_unknown_blocks_normal_until_reconciled(self):
        # Regression: journal orders restored after restart are UNKNOWN; NORMAL
        # needs a reconcile with no unresolved UNKNOWN.
        broker = MockBroker()
        broker.submit_order("K1", "6758", "buy", 100, at(9, 0))
        tr = OrderTracker(broker)
        tr.restore_unknown([JournalEntry("K1", "6758", "buy", 100)])
        self.assertEqual(tr.unresolved_unknown, ("K1",))
        self.assertFalse(tr.submit("K1", "6758", "buy", 100, at(9, 2)).sent)
        gate = StartupGate(at(9, 2))
        gate.begin_verification(at(9, 2))
        self.assertFalse(gate.try_enter_normal(at(9, 2, 1), None))
        rec = tr.reconcile(at(9, 2, 2))
        self.assertEqual(rec.unresolved_unknown, ())
        self.assertTrue(gate.try_enter_normal(at(9, 2, 3), rec))

    def test_scenario_passes(self):
        # Regression: scenario 2 passes with zero unreconciled NORMAL transitions.
        r = FaultInjectionHarness().run_scenario(SCENARIO_KILL_RESTART, at(8, 0))
        self.assertTrue(r.passed, r.failed_checks)
        self.assertEqual(r.unreconciled_normal_transitions, 0)
        self.assertEqual(r.blind_resend_count, 0)


class TestScenarioStaleData(unittest.TestCase):
    def test_stale_rejected_fresh_passes(self):
        # Regression: snapshot older than threshold is rejected with reason code.
        now = at(10, 0)
        stale = check_feed_freshness(MockBroker(stale_lag_seconds=120).feed_snapshot("9984", now), now, 60)
        self.assertFalse(stale.fresh)
        self.assertEqual(stale.reason_code, REASON_DATA_STALE)
        fresh = check_feed_freshness(MockBroker(stale_lag_seconds=5).feed_snapshot("9984", now), now, 60)
        self.assertTrue(fresh.fresh)
        self.assertIsNone(fresh.reason_code)

    def test_exact_threshold_is_fresh_and_future_rejected(self):
        # Regression: age == threshold is fresh; a future timestamp (negative age) fails closed.
        now = at(10, 0)
        snap = FeedSnapshot("9984", now - timedelta(seconds=60), 1000.0)
        self.assertTrue(check_feed_freshness(snap, now, 60).fresh)
        with self.assertRaises(ValueError):
            check_feed_freshness(FeedSnapshot("9984", now + timedelta(seconds=1), 1000.0), now, 60)

    def test_scenario_passes(self):
        # Regression: scenario 3 passes.
        r = FaultInjectionHarness().run_scenario(SCENARIO_STALE_DATA, at(8, 0))
        self.assertTrue(r.passed, r.failed_checks)
        self.assertIn(REASON_DATA_STALE, r.reason_codes)


class TestScenarioRetryLimit(unittest.TestCase):
    def test_retry_limit_yields_structured_halt(self):
        # Regression: exceeding max_retries returns HALT + critical alert, with
        # exactly 1+max_retries broker calls (no infinite retry, no silence).
        broker = MockBroker(fail_get_orders=100)
        tr = OrderTracker(broker)
        now = at(9, 30)
        out = run_bounded_retry("reconcile", lambda: tr.reconcile(now), now, max_retries=3)
        self.assertFalse(out.succeeded)
        self.assertEqual(out.action, "HALT")
        self.assertEqual(out.attempts, 4)
        self.assertEqual(broker.calls["get_orders"], 4)
        self.assertEqual(out.alert.reason_code, REASON_RETRY_LIMIT_EXCEEDED)
        self.assertEqual(len(out.errors), 4)

    def test_retry_succeeds_within_limit(self):
        # Regression: transient failures within the limit recover with CONTINUE.
        broker = MockBroker(fail_get_orders=2)
        tr = OrderTracker(broker)
        now = at(9, 30)
        out = run_bounded_retry("reconcile", lambda: tr.reconcile(now), now, max_retries=3)
        self.assertTrue(out.succeeded)
        self.assertEqual(out.action, "CONTINUE")
        self.assertEqual(out.attempts, 3)

    def test_order_operations_cannot_be_retried(self):
        # Regression: the retry helper must never be used to resend orders.
        with self.assertRaises(ValueError):
            run_bounded_retry("submit_order", lambda: None, at(9, 30))

    def test_scenario_passes(self):
        # Regression: scenario 4 passes: halt, no order resend, gate not NORMAL.
        r = FaultInjectionHarness().run_scenario(SCENARIO_RETRY_LIMIT, at(8, 0))
        self.assertTrue(r.passed, r.failed_checks)
        self.assertIn(REASON_RETRY_LIMIT_EXCEEDED, r.reason_codes)
        self.assertEqual(r.blind_resend_count, 0)


class TestScenarioCancelDelay(unittest.TestCase):
    def test_no_duplicate_sell_while_cancel_unconfirmed(self):
        # Regression: when the 15:20 forced-close cancel isn't confirmed by the
        # deadline, cancel_delayed is recorded and no replacement sell is sent.
        broker = MockBroker(cancel_delay_seconds=120, holdings={"4063": 100})
        tr = OrderTracker(broker)
        tr.submit("EXIT", "4063", "sell", 100, at(14, 50))
        tr.cancel_forced_close("EXIT", at(15, 20))
        st = tr.check_cancel("EXIT", at(15, 20, 31), deadline_seconds=30)
        self.assertTrue(st.delayed)
        self.assertEqual(st.reason_code, REASON_CANCEL_DELAYED)
        dup = tr.submit("CLOSE", "4063", "sell", 100, at(15, 20, 31))
        self.assertFalse(dup.sent)
        self.assertEqual(dup.reason_code, REASON_DUPLICATE_SELL_REFUSED)
        self.assertEqual(broker.calls["submit_order"], 1)
        self.assertEqual(broker.oversell_attempts, 0)
        self.assertIn(REASON_CANCEL_DELAYED, [a.reason_code for a in tr.alerts])

    def test_within_deadline_not_delayed(self):
        # Regression: before the deadline an unconfirmed cancel is pending, not delayed.
        broker = MockBroker(cancel_delay_seconds=120, holdings={"4063": 100})
        tr = OrderTracker(broker)
        tr.submit("EXIT", "4063", "sell", 100, at(14, 50))
        tr.cancel_forced_close("EXIT", at(15, 20))
        st = tr.check_cancel("EXIT", at(15, 20, 30), deadline_seconds=30)
        self.assertFalse(st.delayed)
        self.assertFalse(st.confirmed)

    def test_scenario_passes(self):
        # Regression: scenario 5 passes.
        r = FaultInjectionHarness().run_scenario(SCENARIO_CANCEL_DELAY, at(8, 0))
        self.assertTrue(r.passed, r.failed_checks)
        self.assertIn(REASON_CANCEL_DELAYED, r.reason_codes)
        self.assertIn(REASON_DUPLICATE_SELL_REFUSED, r.reason_codes)


class TestRunAll(unittest.TestCase):
    def test_all_five_scenarios_pass(self):
        # Regression: completion condition — all 5 patterns pass with blind
        # resends == 0 and unreconciled NORMAL transitions == 0.
        report = FaultInjectionHarness().run_all(at(8, 0))
        self.assertEqual(tuple(r.name for r in report.results), SCENARIOS)
        self.assertEqual(len(report.results), 5)
        for r in report.results:
            self.assertTrue(r.passed, (r.name, r.failed_checks))
        self.assertTrue(report.all_passed)
        self.assertEqual(report.total_blind_resends, 0)
        self.assertEqual(report.total_unreconciled_normal_transitions, 0)

    def test_report_is_frozen_and_unknown_scenario_rejected(self):
        # Regression: report is immutable; unknown scenario names fail closed.
        h = FaultInjectionHarness()
        report = h.run_all(at(8, 0))
        with self.assertRaises(FrozenInstanceError):
            report.results = ()
        with self.assertRaises(ValueError):
            h.run_scenario("nope", at(8, 0))

    def test_mock_broker_is_never_real(self):
        # Regression: the harness only ever drives a fake broker.
        self.assertFalse(MockBroker.IS_REAL_BROKER)
        with self.assertRaises(ValueError):
            OrderTracker(object())


class TestHeartbeat(unittest.TestCase):
    def test_interval_constant_within_bounds(self):
        # Regression: emission interval must be 60-120 seconds.
        self.assertGreaterEqual(HEARTBEAT_INTERVAL_SECONDS, 60)
        self.assertLessEqual(HEARTBEAT_INTERVAL_SECONDS, 120)
        with self.assertRaises(ValueError):
            HeartbeatEmitter(SIDE_LINUX, lambda s, n: None, interval_seconds=30)
        with self.assertRaises(ValueError):
            HeartbeatEmitter(SIDE_LINUX, lambda s, n: None, interval_seconds=180)

    def test_beats_within_timeout_no_alert(self):
        # Regression: both sides beating regularly produce no alert.
        mon = HeartbeatMonitor()
        mon.heartbeat(SIDE_LINUX, at(10, 0))
        mon.heartbeat(SIDE_WINDOWS, at(10, 0, 30))
        self.assertEqual(mon.check(at(10, 2)), ())

    def test_peer_killed_alerts_within_timeout(self):
        # Regression: when Windows stops, the Linux side's peer check raises
        # heartbeat_lost once age exceeds 3 minutes (mutual, via emitters).
        linux_view = HeartbeatMonitor(timeout_seconds=180)
        windows_view = HeartbeatMonitor(timeout_seconds=180)
        em_linux = HeartbeatEmitter(SIDE_LINUX, windows_view.heartbeat)
        em_windows = HeartbeatEmitter(SIDE_WINDOWS, linux_view.heartbeat)
        t = at(10, 0)
        for _ in range(4):
            em_linux.tick(t)
            em_windows.tick(t)
            t += timedelta(seconds=HEARTBEAT_INTERVAL_SECONDS)
        kill_at = em_windows.last_emitted
        self.assertEqual(linux_view.check_peer(SIDE_LINUX, kill_at + timedelta(seconds=60)), ())
        # windows killed: only linux keeps emitting
        t = kill_at
        alerts = ()
        while not alerts:
            t += timedelta(seconds=30)
            em_linux.tick(t)
            alerts = linux_view.check_peer(SIDE_LINUX, t)
        self.assertLessEqual((t - kill_at).total_seconds(), 180 + 30)
        self.assertEqual(alerts[0].side, SIDE_WINDOWS)
        self.assertEqual(alerts[0].reason_code, REASON_HEARTBEAT_LOST)
        self.assertGreater(alerts[0].age_seconds, 180)
        self.assertEqual(alerts[0].severity, "critical")
        # symmetric: windows view of linux is still healthy
        self.assertEqual(windows_view.check_peer(SIDE_WINDOWS, t), ())

    def test_symmetric_check_reports_linux_loss(self):
        # Regression: mutual monitoring is symmetric — Linux loss is also detected.
        mon = HeartbeatMonitor()
        mon.heartbeat(SIDE_LINUX, at(11, 0))
        mon.heartbeat(SIDE_WINDOWS, at(11, 4))
        alerts = mon.check(at(11, 4))
        self.assertEqual([a.side for a in alerts], [SIDE_LINUX])
        self.assertEqual(mon.check_peer(SIDE_WINDOWS, at(11, 4))[0].side, SIDE_LINUX)

    def test_outside_session_no_alert(self):
        # Regression: outside 08:30-15:35 a silent peer is expected; no alert.
        mon = HeartbeatMonitor()
        mon.heartbeat(SIDE_WINDOWS, at(15, 30))
        self.assertEqual(mon.check(at(16, 30)), ())
        self.assertEqual(mon.check(at(7, 0)), ())
        self.assertFalse(in_session(at(15, 35, 1)))
        self.assertTrue(in_session(at(8, 30)))

    def test_yesterday_beat_measured_from_session_start(self):
        # Regression: a beat from the previous day doesn't trigger an alert at
        # 08:31; age counts from today's 08:30.
        mon = HeartbeatMonitor()
        mon.heartbeat(SIDE_LINUX, at(15, 30) - timedelta(days=1))
        mon.heartbeat(SIDE_WINDOWS, at(15, 30) - timedelta(days=1))
        self.assertEqual(mon.check(at(8, 31)), ())
        self.assertEqual(len(mon.check(at(8, 33, 1))), 2)

    def test_boundary_exactly_timeout_is_alive(self):
        # Regression: age == timeout is alive; alert only when age > timeout.
        mon = HeartbeatMonitor(timeout_seconds=DEFAULT_HEARTBEAT_TIMEOUT_SECONDS)
        mon.heartbeat(SIDE_LINUX, at(12, 0))
        mon.heartbeat(SIDE_WINDOWS, at(12, 0))
        self.assertEqual(mon.check(at(12, 3)), ())
        self.assertEqual(len(mon.check(at(12, 3, 1))), 2)

    def test_emitter_respects_interval_and_session(self):
        # Regression: emitter only fires during session, at most once per interval.
        sent = []
        em = HeartbeatEmitter(SIDE_LINUX, lambda s, n: sent.append((s, n)))
        self.assertFalse(em.tick(at(8, 0)))
        self.assertTrue(em.tick(at(9, 0)))
        self.assertFalse(em.tick(at(9, 0, 30)))
        self.assertTrue(em.tick(at(9, 1, 30)))
        self.assertEqual(len(sent), 2)


class TestFailClosed(unittest.TestCase):
    def test_naive_datetime_rejected(self):
        # Regression: naive datetimes fail closed everywhere.
        naive = datetime(2026, 12, 9, 10, 0)
        with self.assertRaises(ValueError):
            HeartbeatMonitor().heartbeat(SIDE_LINUX, naive)
        with self.assertRaises(ValueError):
            HeartbeatMonitor().check(naive)
        with self.assertRaises(ValueError):
            FaultInjectionHarness().run_all(naive)
        with self.assertRaises(ValueError):
            StartupGate(naive)
        with self.assertRaises(ValueError):
            OrderTracker(MockBroker()).submit("O", "7203", "buy", 100, naive)

    def test_unknown_side_rejected(self):
        # Regression: only "linux"/"windows" monitor sides; only buy/sell (no short).
        with self.assertRaises(ValueError):
            HeartbeatMonitor().heartbeat("mac", at(10, 0))
        with self.assertRaises(ValueError):
            HeartbeatMonitor().check_peer("mac", at(10, 0))
        with self.assertRaises(ValueError):
            OrderTracker(MockBroker()).submit("O", "7203", "short", 100, at(10, 0))

    def test_invalid_timeout_rejected(self):
        # Regression: non-positive timeouts/thresholds fail closed.
        for bad in (0, -1, -0.5):
            with self.assertRaises(ValueError):
                HeartbeatMonitor(timeout_seconds=bad)
        with self.assertRaises(ValueError):
            check_feed_freshness(FeedSnapshot("9984", at(10, 0), 1.0), at(10, 0), 0)

    def test_empty_ids_and_negative_values_rejected(self):
        # Regression: empty symbol / order id and negative ages fail closed.
        tr = OrderTracker(MockBroker())
        with self.assertRaises(ValueError):
            tr.submit("", "7203", "buy", 100, at(10, 0))
        with self.assertRaises(ValueError):
            tr.submit("O", "", "buy", 100, at(10, 0))
        with self.assertRaises(ValueError):
            tr.submit("O", "7203", "buy", 0, at(10, 0))
        with self.assertRaises(ValueError):
            MockBroker(stale_lag_seconds=-1)
        mon = HeartbeatMonitor()
        mon.heartbeat(SIDE_LINUX, at(10, 0))
        with self.assertRaises(ValueError):
            mon.check(at(9, 59))  # beat is in the future -> negative age
        with self.assertRaises(ValueError):
            mon.heartbeat(SIDE_LINUX, at(9, 0))  # time goes backwards

    def test_alert_is_frozen_dataclass(self):
        # Regression: alerts are structured and immutable.
        a = FaultAlert(REASON_DATA_STALE, "warning", at(10, 0))
        with self.assertRaises(FrozenInstanceError):
            a.severity = "info"
        with self.assertRaises(ValueError):
            FaultAlert(REASON_DATA_STALE, "loud", at(10, 0))

    def test_gate_halt_state(self):
        # Regression: halted gate never becomes NORMAL.
        gate = StartupGate(at(9, 0))
        gate.begin_verification(at(9, 0))
        gate.halt(at(9, 1), "retry limit")
        self.assertEqual(gate.state, GATE_HALTED)
        self.assertFalse(gate.try_enter_normal(at(9, 2), None))


if __name__ == "__main__":
    unittest.main()
