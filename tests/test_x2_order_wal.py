import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.x2_order_wal import OrderState, OrderWal

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 10, 9, 0, tzinfo=JST)


def t(minutes=0):
    return T0 + timedelta(minutes=minutes)


class TestX2OrderWal(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "wal.jsonl"
        self.wal = OrderWal(self.path)

    def tearDown(self):
        self._tmp.cleanup()

    def _open_sell(self, oid="o1", symbol="72030"):
        self.wal.record_intent(oid, symbol, "sell", 100, at=t(0))
        return self.wal.mark_open(oid, at=t(1))

    def test_happy_path_intent_open_filled(self):
        # Regression: normal lifecycle must reach FILLED only via reconcile.
        self.wal.record_intent("o1", "72030", "buy", 100, at=t(0))
        rec = self.wal.mark_open("o1", at=t(1))
        self.assertEqual(rec.state, OrderState.OPEN)
        rec = self.wal.reconcile("o1", OrderState.FILLED, at=t(2))
        self.assertEqual(rec.state, OrderState.FILLED)
        self.assertTrue(rec.is_terminal)

    def test_unknown_blocks_new_orders_same_symbol(self):
        # Regression: UNKNOWN must block new/resend/duplicate-exit for the symbol.
        self.wal.record_intent("o1", "72030", "sell", 100, at=t(0))
        self.wal.mark_unknown("o1", at=t(1))
        self.assertFalse(self.wal.can_place_order("72030", "buy"))
        self.assertIn("unknown_unresolved", self.wal.blocking_reasons("72030", "buy"))
        with self.assertRaises(ValueError):
            self.wal.record_intent("o2", "72030", "buy", 100, at=t(2))

    def test_unknown_other_symbol_allowed(self):
        # Regression: UNKNOWN blocking is per-symbol, not global.
        self.wal.record_intent("o1", "72030", "sell", 100, at=t(0))
        self.wal.mark_unknown("o1", at=t(1))
        self.assertTrue(self.wal.can_place_order("67580", "buy"))

    def test_unknown_persists_across_restart(self):
        # Regression: after a restart the UNKNOWN state must still block (no blind resend).
        self.wal.record_intent("o1", "72030", "sell", 100, at=t(0))
        self.wal.mark_unknown("o1", at=t(1))
        wal2 = OrderWal(self.path)
        self.assertEqual(wal2.get("o1").state, OrderState.UNKNOWN)
        self.assertFalse(wal2.can_place_order("72030", "sell"))

    def test_mark_open_cannot_resolve_unknown(self):
        # Regression: UNKNOWN may only be resolved by reconciliation.
        self.wal.record_intent("o1", "72030", "buy", 100, at=t(0))
        self.wal.mark_unknown("o1", at=t(1))
        with self.assertRaises(ValueError):
            self.wal.mark_open("o1", at=t(2))

    def test_reconcile_resolves_unknown_and_unblocks(self):
        # Regression: reconciliation to a terminal state lifts the block.
        self.wal.record_intent("o1", "72030", "sell", 100, at=t(0))
        self.wal.mark_unknown("o1", at=t(1))
        rec = self.wal.reconcile("o1", "FILLED", at=t(5))
        self.assertEqual(rec.state, OrderState.FILLED)
        self.assertTrue(self.wal.can_place_order("72030", "buy"))

    def test_duplicate_sell_blocked_while_open(self):
        # Regression: at most one active sell per symbol/position (duplicate sells = 0).
        self._open_sell()
        with self.assertRaises(ValueError):
            self.wal.record_intent("o2", "72030", "sell", 100, at=t(2))
        sells = [r for r in self.wal.orders_for("72030") if r.side == "sell"]
        self.assertEqual(len(sells), 1)

    def test_cancel_blocks_replacement_until_confirmed(self):
        # Regression: no replacement sell between CANCEL_REQUESTED and CANCELED.
        self._open_sell()
        self.wal.request_cancel("o1", at=t(2), deadline=t(3))
        self.assertIn("cancel_unconfirmed", self.wal.blocking_reasons("72030", "sell"))
        with self.assertRaises(ValueError):
            self.wal.record_intent("o2", "72030", "sell", 100, at=t(2))
        self.wal.reconcile("o1", OrderState.CANCELED, at=t(3))
        rec = self.wal.record_intent("o2", "72030", "sell", 100, at=t(4))
        self.assertEqual(rec.state, OrderState.INTENT)

    def test_interleaved_fill_during_cancel(self):
        # Regression: an interleaved FILLED aborts the re-order plan (order is terminal).
        self._open_sell()
        self.wal.request_cancel("o1", at=t(2), deadline=t(10))
        rec = self.wal.reconcile("o1", OrderState.FILLED, at=t(3))
        self.assertEqual(rec.state, OrderState.FILLED)
        self.assertIsNone(self.wal.active_sell_order("72030"))

    def test_cancel_deadline_overdue_sets_persistent_alert(self):
        # Regression: overdue cancel raises HARD_STOP-equivalent alert, never blind-resends.
        self._open_sell()
        self.wal.request_cancel("o1", at=t(2), deadline=t(3))
        rec = self.wal.check_cancel_deadline("o1", at=t(4))
        self.assertTrue(rec.hard_stop_alert)
        self.assertEqual(rec.state, OrderState.CANCEL_REQUESTED)
        wal2 = OrderWal(self.path)
        self.assertTrue(wal2.get("o1").hard_stop_alert)
        self.assertFalse(wal2.can_place_order("72030", "sell"))

    def test_cancel_deadline_not_overdue_no_alert(self):
        # Regression: alert must not fire before the deadline.
        self._open_sell()
        self.wal.request_cancel("o1", at=t(2), deadline=t(10))
        rec = self.wal.check_cancel_deadline("o1", at=t(3))
        self.assertFalse(rec.hard_stop_alert)

    def test_corrupt_wal_line_fails_closed(self):
        # Regression: a corrupt WAL must refuse to load rather than guess state.
        self.wal.record_intent("o1", "72030", "buy", 100, at=t(0))
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write("{not json}\n")
        with self.assertRaises(ValueError):
            OrderWal(self.path)

    def test_naive_datetime_rejected(self):
        # Regression: naive datetimes are ambiguous and must be rejected.
        with self.assertRaises(ValueError):
            self.wal.record_intent("o1", "72030", "buy", 100, at=datetime(2026, 12, 10, 9, 0))

    def test_duplicate_order_id_rejected(self):
        # Regression: duplicate order_id would allow a disguised resend.
        self.wal.record_intent("o1", "72030", "buy", 100, at=t(0))
        with self.assertRaises(ValueError):
            self.wal.record_intent("o1", "67580", "buy", 100, at=t(1))

    def test_invalid_qty_and_side_rejected(self):
        # Regression: invalid qty/side must fail closed at intent recording.
        for bad_qty in (0, -1, True, 1.5, "100"):
            with self.assertRaises(ValueError):
                self.wal.record_intent("o1", "72030", "buy", bad_qty, at=t(0))
        with self.assertRaises(ValueError):
            self.wal.record_intent("o1", "72030", "short", 100, at=t(0))

    def test_request_cancel_from_intent_rejected(self):
        # Regression: an unsent order has nothing to cancel at the broker.
        self.wal.record_intent("o1", "72030", "buy", 100, at=t(0))
        with self.assertRaises(ValueError):
            self.wal.request_cancel("o1", at=t(1), deadline=t(2))

    def test_reconcile_from_intent_rejected(self):
        # Regression: reconciliation applies only after a send attempt exists.
        self.wal.record_intent("o1", "72030", "buy", 100, at=t(0))
        with self.assertRaises(ValueError):
            self.wal.reconcile("o1", OrderState.FILLED, at=t(1))

    def test_cancel_requested_rejects_open_reconcile(self):
        # Regression: CANCEL_REQUESTED may only resolve to CANCELED or FILLED.
        self._open_sell()
        self.wal.request_cancel("o1", at=t(2), deadline=t(10))
        with self.assertRaises(ValueError):
            self.wal.reconcile("o1", OrderState.OPEN, at=t(3))


if __name__ == "__main__":
    unittest.main()
