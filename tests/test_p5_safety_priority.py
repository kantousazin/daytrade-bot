"""P-5 tests: exit priority, priority-reserve token bucket, two-stage kill switch,
single-instance mutex, alert aggregation."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import os
import tempfile
import unittest
from dataclasses import FrozenInstanceError

from daytrade_bot.p5_safety_priority import (
    REASON_ENTRY_HALT_ACTIVE, REASON_HARD_STOP_ACTIVE, REASON_PMAX_EXCEEDED,
    REASON_RATE_GENERAL_EXHAUSTED, REASON_RATE_RESERVE_EXHAUSTED,
    REASON_SYMBOL_CAP_EXCEEDED, REASON_WAL_SETTLEMENT_LOCK,
    TOKEN_SOURCE_GENERAL, TOKEN_SOURCE_RESERVE,
    Alert, AlertAggregator, Decision, FileLockBackend, GuardOrder, KillLevel,
    KillSwitch, OrderKind, PriorityTokenBucket, SafetyGate, Severity,
    SingleInstanceError, SingleInstanceGuard, WindowsNamedMutexBackend,
    authorize, run_single_instance,
)

EXIT_KINDS = (OrderKind.EXIT_SELL, OrderKind.ESCALATION_SELL, OrderKind.CANCEL)


def _gate():
    return SafetyGate(wal_locked=frozenset({"7203"}), pmax=5000, symbol_cap=45)


class TestOrderKindAndDecision(unittest.TestCase):
    def test_exit_like_classification(self):
        # Regression: if NEW_BUY were ever treated as exit-like, every guard would be bypassed for entries.
        self.assertFalse(OrderKind.NEW_BUY.is_exit_like)
        for kind in EXIT_KINDS:
            self.assertTrue(kind.is_exit_like, kind)

    def test_denial_without_reason_is_rejected(self):
        # Regression: a denial with an empty reason code is a silent drop and must be unconstructible.
        with self.assertRaises(ValueError):
            Decision(False)
        with self.assertRaises(ValueError):
            Decision(False, "   ")
        with self.assertRaises(ValueError):
            Decision.deny()
        with self.assertRaises(ValueError):
            Decision(True, "pmax_exceeded")

    def test_decision_is_frozen(self):
        # Regression: a mutable decision could be flipped to allowed after the guard ran.
        d = Decision.deny(REASON_PMAX_EXCEEDED)
        with self.assertRaises(FrozenInstanceError):
            d.allowed = True


class TestSafetyGateExitPriority(unittest.TestCase):
    def test_wal_lock_blocks_new_buy(self):
        # Regression: buying a symbol still under C-1/WAL settlement lock re-creates the double-settlement accident.
        d = _gate().check(GuardOrder(OrderKind.NEW_BUY, "7203", price=1000, current_symbol_count=0))
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason_code, REASON_WAL_SETTLEMENT_LOCK)

    def test_pmax_blocks_new_buy(self):
        # Regression: entries above the Pmax cap must be rejected with a structured reason.
        d = _gate().check(GuardOrder(OrderKind.NEW_BUY, "6758", price=5000.5, current_symbol_count=0))
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason_code, REASON_PMAX_EXCEEDED)
        self.assertTrue(_gate().check(GuardOrder(OrderKind.NEW_BUY, "6758", price=5000)).allowed)

    def test_symbol_cap_blocks_new_buy(self):
        # Regression: the 45-symbol universe cap must stop the 46th entry.
        gate = _gate()
        self.assertTrue(gate.check(GuardOrder(OrderKind.NEW_BUY, "6758", price=100, current_symbol_count=44)).allowed)
        d = gate.check(GuardOrder(OrderKind.NEW_BUY, "6758", price=100, current_symbol_count=45))
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason_code, REASON_SYMBOL_CAP_EXCEEDED)

    def test_all_guard_reasons_reported_together(self):
        # Regression: reporting only the first reason hides additional violated guards from the audit trail.
        d = _gate().check(GuardOrder(OrderKind.NEW_BUY, "7203", price=99999, current_symbol_count=45))
        self.assertFalse(d.allowed)
        self.assertEqual(
            d.reason_codes,
            (REASON_WAL_SETTLEMENT_LOCK, REASON_PMAX_EXCEEDED, REASON_SYMBOL_CAP_EXCEEDED),
        )

    def test_guards_never_block_exit_like_orders(self):
        # Regression: a risk guard that blocks stop-loss / 15:30 escalation / cancel leaves positions stranded.
        gate = _gate()
        for kind in EXIT_KINDS:
            for order in (
                GuardOrder(kind, "7203"),                                   # WAL locked
                GuardOrder(kind, "6758", price=99999),                      # above Pmax
                GuardOrder(kind, "6758", current_symbol_count=45),          # at cap
                GuardOrder(kind, "7203", price=99999, current_symbol_count=999),  # all at once
            ):
                d = gate.check(order)
                self.assertTrue(d.allowed, (kind, order))
                self.assertEqual(d.reason_code, "")

    def test_invalid_inputs_fail_closed(self):
        # Regression: malformed orders or gate config must raise rather than silently pass the guard.
        with self.assertRaises(ValueError):
            GuardOrder("NEW_BUY", "7203")
        with self.assertRaises(ValueError):
            GuardOrder(OrderKind.NEW_BUY, "")
        with self.assertRaises(ValueError):
            GuardOrder(OrderKind.NEW_BUY, "7203", current_symbol_count=-1)
        with self.assertRaises(ValueError):
            GuardOrder(OrderKind.NEW_BUY, "7203", price=-1)
        with self.assertRaises(ValueError):
            SafetyGate(frozenset(), pmax=0)
        with self.assertRaises(ValueError):
            SafetyGate(frozenset(), pmax=-10)
        with self.assertRaises(ValueError):
            SafetyGate(frozenset(), pmax=100, symbol_cap=0)
        with self.assertRaises(ValueError):
            SafetyGate({"7203"}, pmax=100)  # not a frozenset
        with self.assertRaises(ValueError):
            KillSwitch().check("EXIT_SELL")


class TestPriorityTokenBucket(unittest.TestCase):
    def test_general_exhaustion_denies_buy_but_exit_uses_reserve(self):
        # Regression: when entries burn the shared API budget, exits must still get tokens from the reserve.
        b = PriorityTokenBucket(general_capacity=2, reserve_capacity=2)
        self.assertEqual(b.acquire(OrderKind.NEW_BUY, 0.0).detail, TOKEN_SOURCE_GENERAL)
        self.assertEqual(b.acquire(OrderKind.NEW_BUY, 0.0).detail, TOKEN_SOURCE_GENERAL)
        d = b.acquire(OrderKind.NEW_BUY, 0.0)
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason_code, REASON_RATE_GENERAL_EXHAUSTED)
        e = b.acquire(OrderKind.EXIT_SELL, 0.0)
        self.assertTrue(e.allowed)
        self.assertEqual(e.detail, TOKEN_SOURCE_RESERVE)
        self.assertEqual(b.reserve_tokens, 1.0)

    def test_reserve_never_usable_by_new_buy(self):
        # Regression: if new buys could dip into the reserve, a burst of entries could starve stop-loss sends.
        b = PriorityTokenBucket(general_capacity=0, reserve_capacity=5)
        for _ in range(3):
            d = b.acquire(OrderKind.NEW_BUY, 0.0)
            self.assertFalse(d.allowed)
            self.assertEqual(d.reason_code, REASON_RATE_GENERAL_EXHAUSTED)
        self.assertEqual(b.reserve_tokens, 5.0)

    def test_reserve_exhaustion_has_reason(self):
        # Regression: even exit denials (both pools empty) must carry a reason code, never drop silently.
        b = PriorityTokenBucket(general_capacity=0, reserve_capacity=1)
        self.assertTrue(b.acquire(OrderKind.CANCEL, 0.0).allowed)
        d = b.acquire(OrderKind.ESCALATION_SELL, 0.0)
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason_code, REASON_RATE_RESERVE_EXHAUSTED)

    def test_refill_restores_reserve_first(self):
        # Regression: refilling the general pool first would let entries re-consume capacity the exits need.
        b = PriorityTokenBucket(general_capacity=1, reserve_capacity=1, refill_per_second=1.0)
        self.assertTrue(b.acquire(OrderKind.NEW_BUY, 0.0).allowed)
        self.assertTrue(b.acquire(OrderKind.EXIT_SELL, 0.0).allowed)
        self.assertFalse(b.acquire(OrderKind.NEW_BUY, 1.0).allowed)  # 1 token went to reserve
        self.assertEqual(b.reserve_tokens, 1.0)
        self.assertTrue(b.acquire(OrderKind.NEW_BUY, 2.0).allowed)
        with self.assertRaises(ValueError):
            b.acquire(OrderKind.NEW_BUY, 1.5)  # time going backwards fails closed


class TestKillSwitch(unittest.TestCase):
    def test_entry_halt_blocks_only_new_buys(self):
        # Regression: ENTRY_HALT that also stopped exits would strand open positions during a halt.
        ks = KillSwitch()
        self.assertIs(ks.level, KillLevel.NONE)
        self.assertTrue(ks.check(OrderKind.NEW_BUY).allowed)
        ks.entry_halt("daily loss limit")
        self.assertIs(ks.level, KillLevel.ENTRY_HALT)
        d = ks.check(OrderKind.NEW_BUY)
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason_code, REASON_ENTRY_HALT_ACTIVE)
        for kind in EXIT_KINDS:
            self.assertTrue(ks.check(kind).allowed, kind)

    def test_hard_stop_blocks_everything(self):
        # Regression: HARD_STOP must stop every API send, including exits and cancels.
        ks = KillSwitch()
        ks.hard_stop("invariant violation")
        for kind in OrderKind:
            d = ks.check(kind)
            self.assertFalse(d.allowed, kind)
            self.assertEqual(d.reason_code, REASON_HARD_STOP_ACTIVE)

    def test_escalation_and_no_downgrade(self):
        # Regression: engaging ENTRY_HALT during HARD_STOP must not reopen exits/cancels sends.
        ks = KillSwitch()
        ks.entry_halt("a")
        self.assertIs(ks.hard_stop("b"), KillLevel.HARD_STOP)
        self.assertIs(ks.entry_halt("c"), KillLevel.HARD_STOP)
        self.assertIs(ks.level, KillLevel.HARD_STOP)
        self.assertFalse(ks.check(OrderKind.EXIT_SELL).allowed)
        with self.assertRaises(ValueError):
            ks.engage(KillLevel.NONE)
        self.assertFalse(hasattr(ks, "reset"))


class TestComposite(unittest.TestCase):
    def test_every_denial_has_reason_code(self):
        # Regression: any denial path returning an empty reason would hide why an order was dropped.
        ks = KillSwitch()
        ks.entry_halt()
        bucket = PriorityTokenBucket(general_capacity=0, reserve_capacity=1)
        orders = [
            GuardOrder(OrderKind.NEW_BUY, "7203", price=1),
            GuardOrder(OrderKind.NEW_BUY, "6758", price=99999),
            GuardOrder(OrderKind.NEW_BUY, "6758", price=1, current_symbol_count=45),
            GuardOrder(OrderKind.NEW_BUY, "6758", price=1),
        ]
        for order in orders:
            d = authorize(order, _gate(), ks, bucket, 0.0)
            self.assertFalse(d.allowed)
            self.assertTrue(d.reason_code.strip())
            self.assertTrue(all(c.strip() for c in d.reason_codes))
        ks.hard_stop()
        d = authorize(GuardOrder(OrderKind.CANCEL, "6758"), _gate(), ks, bucket, 0.0)
        self.assertFalse(d.allowed)
        self.assertEqual(d.reason_code, REASON_HARD_STOP_ACTIVE)
        self.assertEqual(bucket.reserve_tokens, 1.0)  # denied orders consume no tokens

    def test_wal_locked_general_exhausted_entry_halt_composite(self):
        # Regression: P-5 completion criterion -- under WAL lock + general exhaustion + ENTRY_HALT,
        # new buys are denied with reasons while exit/escalation sells go through on the reserve immediately.
        gate = _gate()
        ks = KillSwitch()
        bucket = PriorityTokenBucket(general_capacity=1, reserve_capacity=2)
        self.assertTrue(authorize(GuardOrder(OrderKind.NEW_BUY, "6758", price=100), gate, ks, bucket, 0.0).allowed)
        self.assertEqual(bucket.general_tokens, 0.0)
        ks.entry_halt("drawdown")

        buy = authorize(GuardOrder(OrderKind.NEW_BUY, "7203", price=100), gate, ks, bucket, 0.0)
        self.assertFalse(buy.allowed)
        self.assertEqual(buy.reason_code, REASON_ENTRY_HALT_ACTIVE)
        self.assertIn(REASON_WAL_SETTLEMENT_LOCK, buy.reason_codes)
        self.assertEqual(bucket.reserve_tokens, 2.0)

        ex = authorize(GuardOrder(OrderKind.EXIT_SELL, "7203", price=99999), gate, ks, bucket, 0.0)
        esc = authorize(GuardOrder(OrderKind.ESCALATION_SELL, "7203", current_symbol_count=45), gate, ks, bucket, 0.0)
        self.assertTrue(ex.allowed)
        self.assertTrue(esc.allowed)
        self.assertEqual(ex.detail, TOKEN_SOURCE_RESERVE)
        self.assertEqual(esc.detail, TOKEN_SOURCE_RESERVE)
        self.assertEqual(bucket.reserve_tokens, 0.0)


class _FakeBackend:
    def __init__(self, available=True):
        self.available = available
        self.events = []

    def acquire(self, name):
        self.events.append(("acquire", name))
        return self.available

    def release(self, name):
        self.events.append(("release", name))


class TestSingleInstance(unittest.TestCase):
    def test_second_instance_fails_before_main_and_wal(self):
        # Regression: a second bot process must abort before touching the WAL or broker (double-order accident).
        with tempfile.TemporaryDirectory() as d:
            first = FileLockBackend(d)
            second = FileLockBackend(d)
            self.assertTrue(first.acquire("daytrade"))
            wal_access = []

            def main():
                wal_access.append("wal_open")
                wal_access.append("broker_connect")
                return "ran"

            with self.assertRaises(SingleInstanceError):
                run_single_instance("daytrade", second, main)
            self.assertEqual(wal_access, [])
            first.release("daytrade")

    def test_fake_backend_failure_prevents_main(self):
        # Regression: the guard must honour any injected backend's refusal and never call main.
        backend = _FakeBackend(available=False)
        called = []
        with self.assertRaises(SingleInstanceError):
            run_single_instance("daytrade", backend, lambda: called.append(1))
        self.assertEqual(called, [])
        self.assertEqual(backend.events, [("acquire", "daytrade")])

    def test_success_runs_main_and_releases(self):
        # Regression: a lock left behind after a clean run would block the next day's startup.
        with tempfile.TemporaryDirectory() as d:
            backend = FileLockBackend(d)
            seen = []

            def main():
                seen.append(os.path.exists(backend.lock_path("daytrade")))
                return 42

            self.assertEqual(run_single_instance("daytrade", backend, main), 42)
            self.assertEqual(seen, [True])
            self.assertFalse(os.path.exists(backend.lock_path("daytrade")))
            self.assertTrue(FileLockBackend(d).acquire("daytrade"))

    def test_release_on_exception_and_order(self):
        # Regression: the mutex must be acquired before main and released even if main raises.
        backend = _FakeBackend()
        guard = SingleInstanceGuard("daytrade", backend)
        with self.assertRaises(RuntimeError):
            with guard:
                self.assertTrue(guard.held)
                backend.events.append(("main", "daytrade"))
                raise RuntimeError("boom")
        self.assertFalse(guard.held)
        self.assertEqual(
            backend.events,
            [("acquire", "daytrade"), ("main", "daytrade"), ("release", "daytrade")],
        )
        with self.assertRaises(ValueError):
            SingleInstanceGuard("", backend)

    @unittest.skipIf(sys.platform == "win32", "non-Windows behaviour")
    def test_windows_backend_refuses_non_win32(self):
        # Regression: the Windows mutex backend must not pretend to work on other platforms.
        with self.assertRaises(RuntimeError):
            WindowsNamedMutexBackend()


class TestAlertAggregator(unittest.TestCase):
    def test_aggregates_within_window_and_reemits_after(self):
        # Regression: an alert storm (same cause) must collapse into one alert with a duplicate count.
        agg = AlertAggregator(window_seconds=60)
        first = agg.emit(Alert("api_timeout", Severity.WARN, "t1", timestamp=0))
        self.assertIsNotNone(first)
        self.assertEqual(first.prior_suppressed, 0)
        self.assertIsNone(agg.emit(Alert("api_timeout", "WARN", "t2", timestamp=10)))
        self.assertIsNone(agg.emit(Alert("api_timeout", "WARN", "t3", timestamp=59.9)))
        self.assertEqual(agg.suppressed_count("api_timeout", "WARN"), 2)
        nxt = agg.emit(Alert("api_timeout", Severity.WARN, "t4", timestamp=60))
        self.assertIsNotNone(nxt)
        self.assertEqual(nxt.prior_suppressed, 2)
        self.assertEqual(nxt.window_start, 60.0)

    def test_severity_and_cause_are_separate_keys(self):
        # Regression: a CRITICAL must never be swallowed by an earlier WARN of the same cause.
        agg = AlertAggregator(window_seconds=60)
        self.assertIsNotNone(agg.emit(Alert("api_timeout", Severity.WARN, timestamp=0)))
        self.assertIsNotNone(agg.emit(Alert("api_timeout", Severity.CRITICAL, timestamp=1)))
        self.assertIsNotNone(agg.emit(Alert("wal_lag", Severity.WARN, timestamp=2)))
        self.assertIsNone(agg.emit(Alert("api_timeout", Severity.CRITICAL, timestamp=3)))

    def test_invalid_severity_and_time(self):
        # Regression: unknown severities (e.g. ERROR) or backwards timestamps must fail closed.
        with self.assertRaises(ValueError):
            Alert("x", "ERROR", timestamp=0)
        with self.assertRaises(ValueError):
            Alert("x", "warn", timestamp=0)
        with self.assertRaises(ValueError):
            AlertAggregator(window_seconds=0)
        agg = AlertAggregator(window_seconds=10)
        agg.emit(Alert("x", Severity.INFO, timestamp=5))
        with self.assertRaises(ValueError):
            agg.emit(Alert("x", Severity.INFO, timestamp=4))
        with self.assertRaises(ValueError):
            agg.emit(Alert("y", Severity.INFO))  # no timestamp and no clock

    def test_flush_reports_suppressed_and_injected_clock(self):
        # Regression: suppressed duplicates must be reported at window close, not dropped, and not double-counted.
        now = [0.0]
        agg = AlertAggregator(window_seconds=30, clock=lambda: now[0])
        self.assertIsNotNone(agg.emit(Alert("board_gap", Severity.CRITICAL)))
        now[0] = 5.0
        self.assertIsNone(agg.emit(Alert("board_gap", Severity.CRITICAL, "again")))
        self.assertEqual(agg.flush(29.0), ())
        summaries = agg.flush(30.0)
        self.assertEqual(len(summaries), 1)
        self.assertTrue(summaries[0].is_summary)
        self.assertEqual(summaries[0].suppressed_count, 1)
        self.assertEqual(summaries[0].message, "again")
        now[0] = 31.0
        again = agg.emit(Alert("board_gap", Severity.CRITICAL))
        self.assertIsNotNone(again)
        self.assertEqual(again.prior_suppressed, 0)


if __name__ == "__main__":
    unittest.main()
