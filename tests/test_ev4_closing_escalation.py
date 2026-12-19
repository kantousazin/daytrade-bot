import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.ev4_closing_escalation import (
    PRIORITY_HIGHEST,
    REASON_LIQUIDATION_RESULT_UNKNOWN,
    REASON_LIQUIDATION_UNFILLED,
    REASON_OVERNIGHT_CARRYOVER,
    SESSION_PRE_OPEN_AUCTION,
    ClosingEscalationManager,
    ExitKind,
    ExitOrder,
    ExitState,
)

JST = timezone(timedelta(hours=9))
D1 = date(2026, 12, 10)
D2 = date(2026, 12, 11)
D3 = date(2026, 12, 14)


def at(day, h, m, s=0):
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=JST)


class MockKabuBroker:
    """kabu 風ブローカーのモック。全呼び出しを記録するだけで何も発注しない。"""

    def __init__(self):
        self.calls = []
        self._n = 0

    def cancel_order(self, order_id):
        self.calls.append(("cancel_order", order_id))

    def replace_order(self, order_id, **kwargs):
        self.calls.append(("replace_order", order_id, kwargs))
        return "R" + order_id

    def place_closing_order(self, symbol, qty, **kwargs):
        self.calls.append(("place_closing_order", symbol, qty, kwargs))
        return "C1"

    def place_market_sell(self, symbol, qty, *, priority, session, reason):
        self._n += 1
        self.calls.append(("place_market_sell", symbol, qty,
                           {"priority": priority, "session": session, "reason": reason}))
        return f"L{self._n}"

    def named(self, name):
        return [c for c in self.calls if c[0] == name]

    def cancel_or_replace(self):
        return [c for c in self.calls if c[0] in ("cancel_order", "replace_order", "place_closing_order")]


class TestEv4ClosingEscalation(unittest.TestCase):
    def setUp(self):
        self.broker = MockKabuBroker()
        self.sunk = []
        self.mgr = ClosingEscalationManager(self.broker, alert_sink=self.sunk.append)

    def _reg(self, oid="o1", symbol="72030", qty=100, kind=ExitKind.FORCED_CLOSE_1520, now=None):
        return self.mgr.register(ExitOrder(oid, symbol, qty, kind), now or at(D1, 15, 20))

    def _carry_overnight(self, oid="o1", symbol="72030", qty=100):
        self._reg(oid, symbol, qty)
        self.mgr.advance(at(D1, 15, 25))
        return self.mgr.on_closing_auction_result(oid, False, at(D1, 15, 30))

    def test_crossing_1525_zero_cancel_replace_and_carries_to_auction(self):
        # Regression: crossing 15:25 must not cancel/re-place as 引成; time priority preserved.
        self._reg("o1", kind=ExitKind.FORCED_CLOSE_1520)
        self._reg("o2", symbol="99840", kind=ExitKind.STOP_SELL, now=at(D1, 14, 50))
        moved = self.mgr.advance(at(D1, 15, 25))
        self.assertEqual(sorted(moved), ["o1", "o2"])
        self.assertEqual(self.mgr.status("o1").state, ExitState.CARRIED_TO_CLOSING_AUCTION)
        self.assertEqual(self.mgr.status("o2").state, ExitState.CARRIED_TO_CLOSING_AUCTION)
        self.mgr.advance(at(D1, 15, 28))
        self.assertEqual(self.broker.cancel_or_replace(), [])
        self.assertEqual(self.broker.calls, [])

    def test_before_1525_no_transition(self):
        # Regression: 15:24:59 is still continuous session; no state change, no broker calls.
        self._reg("o1")
        self.assertEqual(self.mgr.on_clock("o1", at(D1, 15, 24, 59)), ExitState.WORKING)
        self.assertEqual(self.mgr.advance(at(D1, 15, 24, 59)), [])
        self.assertEqual(self.broker.calls, [])

    def test_e4_morning_1125_crossing_and_1130_auction(self):
        # Regression: E4 morning close uses 11:25/11:30 analog with zero cancel/replace.
        self.mgr.register(ExitOrder("e4", "68570", 200, ExitKind.E4_MORNING_CLOSE), at(D1, 11, 0))
        self.assertEqual(self.mgr.on_clock("e4", at(D1, 11, 24)), ExitState.WORKING)
        self.assertEqual(self.mgr.on_clock("e4", at(D1, 11, 25)), ExitState.CARRIED_TO_CLOSING_AUCTION)
        with self.assertRaises(ValueError):
            self.mgr.on_closing_auction_result("e4", True, at(D1, 11, 29))
        st = self.mgr.on_closing_auction_result("e4", True, at(D1, 11, 30))
        self.assertEqual(st.state, ExitState.FILLED)
        self.assertEqual(self.broker.cancel_or_replace(), [])

    def test_e4_morning_unfilled_continues_to_afternoon_close(self):
        # Regression: E4 unfilled at 11:30 stays alive (no cancel) and then follows the 15:25 rule.
        self.mgr.register(ExitOrder("e4", "68570", 200, ExitKind.E4_MORNING_CLOSE), at(D1, 11, 0))
        self.mgr.advance(at(D1, 11, 26))
        st = self.mgr.on_closing_auction_result("e4", False, at(D1, 11, 30))
        self.assertEqual(st.state, ExitState.WORKING)
        self.assertEqual(self.mgr.on_clock("e4", at(D1, 15, 24)), ExitState.WORKING)
        self.assertEqual(self.mgr.on_clock("e4", at(D1, 15, 25)), ExitState.CARRIED_TO_CLOSING_AUCTION)
        self.assertEqual(self.broker.calls, [])

    def test_filled_orders_never_transition(self):
        # Regression: an order filled in continuous session must never be carried to the auction.
        self._reg("o1", now=at(D1, 15, 0))
        self.mgr.mark_filled("o1", at(D1, 15, 10))
        self.assertEqual(self.mgr.on_clock("o1", at(D1, 15, 26)), ExitState.FILLED)
        self.assertEqual(self.mgr.advance(at(D1, 15, 27)), [])
        with self.assertRaises(ValueError):
            self.mgr.on_closing_auction_result("o1", False, at(D1, 15, 30))
        self.assertEqual(self.broker.calls, [])

    def test_closing_auction_unfilled_carries_overnight_with_residual(self):
        # Regression: unfilled at 15:30 -> CARRIED_OVERNIGHT, residual recorded, CRITICAL alert.
        self._reg("o1", qty=300)
        self.mgr.advance(at(D1, 15, 25))
        st = self.mgr.on_closing_auction_result("o1", False, at(D1, 15, 30), residual_qty=200)
        self.assertEqual(st.state, ExitState.CARRIED_OVERNIGHT)
        self.assertEqual(st.residual_qty, 200)
        self.assertEqual(self.mgr.carryover_status("72030").qty, 200)
        self.assertEqual(self.mgr.alerts[-1].severity, "CRITICAL")
        self.assertEqual(self.broker.cancel_or_replace(), [])

    def test_carryover_detection_blocks_sells_once_and_alerts(self):
        # Regression: pre-open detection = entry block + exactly one highest-priority pre-open sell + CRITICAL.
        self._carry_overnight("o1", "72030", 100)
        placed = self.mgr.detect_carryover({"72030": 100}, D2, at(D2, 8, 45))
        self.assertEqual(placed, ["72030"])
        self.assertTrue(self.mgr.is_entry_blocked("72030", D2))
        sells = self.broker.named("place_market_sell")
        self.assertEqual(len(sells), 1)
        _, sym, qty, kw = sells[0]
        self.assertEqual((sym, qty), ("72030", 100))
        self.assertEqual(kw["priority"], PRIORITY_HIGHEST)
        self.assertEqual(kw["session"], SESSION_PRE_OPEN_AUCTION)
        crit = [a for a in self.mgr.alerts if a.reason_code == REASON_OVERNIGHT_CARRYOVER]
        self.assertEqual(len(crit), 1)
        self.assertEqual(crit[0].severity, "CRITICAL")
        self.assertEqual(crit[0].symbol, "72030")
        self.assertIn(crit[0], self.sunk)
        self.assertEqual(self.mgr.carryover_status("72030").state, ExitState.LIQUIDATION_PENDING)
        self.assertEqual(self.mgr.status("o1").state, ExitState.LIQUIDATION_PENDING)
        self.assertEqual(self.broker.cancel_or_replace(), [])

    def test_second_detection_same_day_is_idempotent(self):
        # Regression: re-running pre-open reconcile must not duplicate the sell or the alert.
        self._carry_overnight()
        self.mgr.detect_carryover({"72030": 100}, D2, at(D2, 8, 40))
        n_alerts = len(self.mgr.alerts)
        self.assertEqual(self.mgr.detect_carryover({"72030": 100}, D2, at(D2, 8, 48)), [])
        self.assertEqual(len(self.broker.named("place_market_sell")), 1)
        self.assertEqual(len(self.mgr.alerts), n_alerts)

    def test_other_symbol_and_other_day_not_blocked(self):
        # Regression: the block is scoped to the carryover symbol only.
        self._carry_overnight("o1", "72030")
        self.mgr.detect_carryover({"72030": 100}, D2, at(D2, 8, 45))
        self.assertFalse(self.mgr.is_entry_blocked("99840", D2))
        self.assertFalse(self.mgr.is_entry_blocked("72030", D1))

    def test_liquidation_filled_block_stays_today_clears_next_day(self):
        # Regression: 差金決済防止 — no same-day re-entry after liquidation, but no extension to next day.
        self._carry_overnight()
        self.mgr.detect_carryover({"72030": 100}, D2, at(D2, 8, 45))
        st = self.mgr.on_liquidation_result("72030", True, at(D2, 9, 0))
        self.assertEqual(st.state, ExitState.LIQUIDATED)
        self.assertEqual(self.mgr.status("o1").state, ExitState.LIQUIDATED)
        self.assertTrue(self.mgr.is_entry_blocked("72030", D2))
        self.assertFalse(self.mgr.is_entry_blocked("72030", D3))
        with self.assertRaises(ValueError):
            self.mgr.on_liquidation_result("72030", True, at(D2, 9, 1))

    def test_liquidation_unfilled_persists_and_repeats_next_day(self):
        # Regression: consecutive limit-down: carryover stays, keeps blocking, and re-sells next day.
        self._carry_overnight()
        self.mgr.detect_carryover({"72030": 100}, D2, at(D2, 8, 45))
        st = self.mgr.on_liquidation_result("72030", False, at(D2, 15, 30))
        self.assertEqual(st.state, ExitState.CARRIED_OVERNIGHT)
        self.assertTrue(any(a.reason_code == REASON_LIQUIDATION_UNFILLED for a in self.mgr.alerts))
        # 次営業日: 検出前でも遮断 (fail-closed)
        self.assertTrue(self.mgr.is_entry_blocked("72030", D3))
        # 同日の再検出では再発注しない
        self.assertEqual(self.mgr.detect_carryover({"72030": 100}, D2, at(D2, 15, 40)), [])
        placed = self.mgr.detect_carryover({"72030": 100}, D3, at(D3, 8, 30))
        self.assertEqual(placed, ["72030"])
        self.assertEqual(len(self.broker.named("place_market_sell")), 2)
        self.assertTrue(self.mgr.is_entry_blocked("72030", D3))
        self.assertEqual(self.broker.cancel_or_replace(), [])

    def test_pending_without_result_next_day_does_not_double_sell(self):
        # Regression: unknown liquidation result must not produce a second (oversell/short) order.
        self._carry_overnight()
        self.mgr.detect_carryover({"72030": 100}, D2, at(D2, 8, 45))
        self.assertEqual(self.mgr.detect_carryover({"72030": 100}, D3, at(D3, 8, 30)), [])
        self.assertEqual(len(self.broker.named("place_market_sell")), 1)
        self.assertTrue(self.mgr.is_entry_blocked("72030", D3))
        self.assertTrue(any(a.reason_code == REASON_LIQUIDATION_RESULT_UNKNOWN for a in self.mgr.alerts))

    def test_naive_datetime_fails_closed(self):
        # Regression: naive datetimes must be rejected everywhere (no implicit wall clock / tz).
        naive = datetime(2026, 12, 10, 15, 25)
        with self.assertRaises(ValueError):
            self.mgr.register(ExitOrder("o1", "72030", 100, ExitKind.STOP_SELL), naive)
        self._reg("o1")
        with self.assertRaises(ValueError):
            self.mgr.on_clock("o1", naive)
        with self.assertRaises(ValueError):
            self.mgr.advance(naive)
        with self.assertRaises(ValueError):
            self.mgr.detect_carryover({}, D2, datetime(2026, 12, 11, 8, 45))

    def test_unknown_order_and_duplicate_registration_fail_closed(self):
        # Regression: unknown ids and duplicate registration must raise, not silently no-op.
        with self.assertRaises(ValueError):
            self.mgr.on_clock("nope", at(D1, 15, 25))
        with self.assertRaises(ValueError):
            self.mgr.on_closing_auction_result("nope", False, at(D1, 15, 30))
        self._reg("o1")
        with self.assertRaises(ValueError):
            self._reg("o1")
        with self.assertRaises(ValueError):
            self.mgr.on_liquidation_result("72030", True, at(D2, 9, 0))

    def test_invalid_exit_order_fields_fail_closed(self):
        # Regression: invalid kind/symbol/qty must be rejected at construction.
        for args in [("o", "72030", 0, ExitKind.STOP_SELL), ("o", "72030", -1, ExitKind.STOP_SELL),
                     ("o", "", 100, ExitKind.STOP_SELL), ("o", "72030", 100, "STOP_SELL"),
                     ("o", "72030", True, ExitKind.STOP_SELL), (" o", "72030", 100, ExitKind.STOP_SELL)]:
            with self.assertRaises(ValueError):
                ExitOrder(*args)

    def test_terminal_and_time_reversal_fail_closed(self):
        # Regression: transitions out of terminal states and backwards clocks must raise.
        self._reg("o1")
        self.mgr.advance(at(D1, 15, 25))
        self.mgr.on_closing_auction_result("o1", True, at(D1, 15, 30))
        with self.assertRaises(ValueError):
            self.mgr.on_closing_auction_result("o1", False, at(D1, 15, 31))
        self._reg("o2", symbol="99840", now=at(D1, 15, 0))
        self.mgr.on_clock("o2", at(D1, 15, 10))
        with self.assertRaises(ValueError):
            self.mgr.on_clock("o2", at(D1, 15, 5))
        with self.assertRaises(ValueError):
            self.mgr.mark_filled("o2", at(D1, 15, 5))

    def test_carryover_positions_validation_and_no_snapshot_no_sell(self):
        # Regression: non-positive qty in snapshot raises; a recorded carryover missing from the
        # snapshot still blocks entries but never sells (cash only, no short).
        self._carry_overnight()
        with self.assertRaises(ValueError):
            self.mgr.detect_carryover({"72030": 0}, D2, at(D2, 8, 45))
        self.assertEqual(self.mgr.detect_carryover({}, D2, at(D2, 8, 45)), [])
        self.assertEqual(self.broker.named("place_market_sell"), [])
        self.assertTrue(self.mgr.is_entry_blocked("72030", D2))

    def test_mark_filled_refused_during_preclose(self):
        # Regression: no continuous executions between 15:25 and 15:30; fills only via auction result.
        self._reg("o1")
        self.mgr.advance(at(D1, 15, 26))
        with self.assertRaises(ValueError):
            self.mgr.mark_filled("o1", at(D1, 15, 27))


if __name__ == "__main__":
    unittest.main()
