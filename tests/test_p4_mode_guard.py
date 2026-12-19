"""P-4 tests: mode double physical blocking + kabu error classification."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import unittest
from dataclasses import FrozenInstanceError

from daytrade_bot.p4_mode_guard import (
    HARD_STOP, LOCK_SYMBOL_DAY, REAUTH_ONCE, RECONCILE_ORDERS,
    ErrorActionTracker, ExecutionMode, KabuErrorInfo, ModeGuard,
    VirtualPaperSink, classify_kabu_error, gateway_guard,
    resolve_execution_mode, select_order_adapter,
)


class TestModeResolution(unittest.TestCase):
    def test_shadow_and_live_resolve(self):
        # Regression: if env values stop mapping to the two modes, Paper/Live confusion returns.
        self.assertIs(resolve_execution_mode({"DAYTRADE_EXECUTION_MODE": "SHADOW_PAPER"}), ExecutionMode.SHADOW_PAPER)
        self.assertIs(resolve_execution_mode({"DAYTRADE_EXECUTION_MODE": "LIVE"}), ExecutionMode.LIVE)

    def test_missing_mode_fails_closed(self):
        # Regression: a silent default would let an unconfigured process trade live.
        with self.assertRaises(ValueError):
            resolve_execution_mode({})

    def test_invalid_mode_fails_closed(self):
        # Regression: per-symbol style values like "paper_for_this_symbol" must never be accepted.
        with self.assertRaises(ValueError):
            resolve_execution_mode({"DAYTRADE_EXECUTION_MODE": "paper_for_this_symbol"})

    def test_mode_guard_is_frozen(self):
        # Regression: runtime mode mutation would re-open the perkin mode-switch accident.
        guard = ModeGuard(ExecutionMode.SHADOW_PAPER)
        with self.assertRaises(FrozenInstanceError):
            guard.mode = ExecutionMode.LIVE

    def test_adapter_selection_is_mode_only(self):
        # Regression: SHADOW must never receive the live client and LIVE must never receive the sink.
        sink, live = VirtualPaperSink(), object()
        self.assertIs(select_order_adapter(ExecutionMode.SHADOW_PAPER, live_client=live, paper_sink=sink), sink)
        self.assertIs(select_order_adapter(ExecutionMode.LIVE, live_client=live, paper_sink=sink), live)
        with self.assertRaises(ValueError):
            select_order_adapter(ExecutionMode.SHADOW_PAPER, live_client=live, paper_sink=None)


class TestGatewayBlocking(unittest.TestCase):
    def _downstream(self, calls):
        def fn():
            calls.append(1)
            return 200, {"ok": True}
        return fn

    def test_shadow_sendorder_blocked_403_downstream_untouched(self):
        # Regression: if the gateway forwards sendorder in SHADOW, a paper run reaches kabu and really orders.
        calls = []
        r = gateway_guard(ExecutionMode.SHADOW_PAPER, "POST", "/kabusapi/sendorder", self._downstream(calls))
        self.assertEqual(r.status, 403)
        self.assertFalse(r.downstream_called)
        self.assertEqual(calls, [])

    def test_shadow_cancelorder_blocked_403(self):
        # Regression: cancel forwarding in SHADOW could cancel a real order from a paper process.
        calls = []
        r = gateway_guard(ExecutionMode.SHADOW_PAPER, "PUT", "/kabusapi/cancelorder", self._downstream(calls))
        self.assertEqual(r.status, 403)
        self.assertEqual(calls, [])

    def test_shadow_readonly_passes_through(self):
        # Regression: blocking reads too would break shadow reconciliation/board checks.
        calls = []
        r = gateway_guard(ExecutionMode.SHADOW_PAPER, "GET", "/kabusapi/orders", self._downstream(calls))
        self.assertEqual(r.status, 200)
        self.assertTrue(r.downstream_called)
        self.assertEqual(len(calls), 1)

    def test_live_sendorder_passes_through(self):
        # Regression: the 403 block must be shadow-only, otherwise LIVE could never order in phase 2.
        calls = []
        r = gateway_guard(ExecutionMode.LIVE, "POST", "/kabusapi/sendorder", self._downstream(calls))
        self.assertEqual(r.status, 200)
        self.assertEqual(len(calls), 1)

    def test_sink_records_without_downstream(self):
        # Regression: the paper sink must absorb orders itself; any downstream dependency risks real sends.
        sink = VirtualPaperSink()
        oid = sink.send_order({"symbol": "72030"})
        sink.cancel_order(oid)
        self.assertTrue(oid.startswith("PAPER-"))
        self.assertEqual(len(sink.sent), 1)
        self.assertEqual(sink.cancelled, [oid])


class TestErrorClassification(unittest.TestCase):
    def test_5xx_reconciles_without_resend(self):
        # Regression: resending after a 5xx can double-order when the first send actually landed.
        d = classify_kabu_error(KabuErrorInfo(http_status=503, symbol="72030"))
        self.assertEqual(d.category, RECONCILE_ORDERS)
        self.assertFalse(d.may_resend)
        self.assertTrue(d.requires_unfilled_check)

    def test_timeout_reconciles(self):
        # Regression: a timeout is indeterminate; treating it as failure-and-retry double-orders.
        d = classify_kabu_error(KabuErrorInfo(http_status=None, timed_out=True))
        self.assertEqual(d.category, RECONCILE_ORDERS)

    def test_token_expired_reauth_once_after_check(self):
        # Regression: reauth without an unfilled check, or repeated reauth, can resend a landed order.
        d = classify_kabu_error(KabuErrorInfo(http_status=401, error_code="TOKEN_EXPIRED"))
        self.assertEqual(d.category, REAUTH_ONCE)
        self.assertTrue(d.may_reauth)
        self.assertTrue(d.requires_unfilled_check)
        self.assertFalse(d.may_resend)

    def test_business_reject_locks_symbol_no_qty_change(self):
        # Regression: quantity-change retry on insufficient funds is the article's rejected pattern.
        d = classify_kabu_error(KabuErrorInfo(http_status=400, error_code="INSUFFICIENT_FUNDS", symbol="72030"))
        self.assertEqual(d.category, LOCK_SYMBOL_DAY)
        self.assertFalse(d.may_resend)
        self.assertFalse(d.may_change_quantity)
        tracker = ErrorActionTracker()
        tracker.apply(d)
        self.assertTrue(tracker.is_locked("72030"))
        self.assertFalse(tracker.is_locked("83060"))

    def test_unknown_4xx_locks_fail_closed(self):
        # Regression: unknown explicit rejects must not fall through to any retry path.
        d = classify_kabu_error(KabuErrorInfo(http_status=400, error_code="SOMETHING_NEW", symbol="67580"))
        self.assertEqual(d.category, LOCK_SYMBOL_DAY)

    def test_invariant_violation_hard_stop(self):
        # Regression: a margin/short parameter reject means a cash-only invariant broke; continuing is unsafe.
        d = classify_kabu_error(KabuErrorInfo(http_status=400, error_code="CASH_MARGIN_VIOLATION", message="CashMargin=2 rejected"))
        self.assertEqual(d.category, HARD_STOP)
        tracker = ErrorActionTracker()
        tracker.apply(d)
        self.assertTrue(tracker.hard_stop)

    def test_second_token_error_gets_no_second_reauth(self):
        # Regression: unlimited reauth loops can mask a broken session and eventually resend.
        tracker = ErrorActionTracker()
        d1 = tracker.apply(classify_kabu_error(KabuErrorInfo(http_status=401, error_code="TOKEN_EXPIRED")))
        self.assertEqual(d1.category, REAUTH_ONCE)
        d2 = tracker.apply(classify_kabu_error(KabuErrorInfo(http_status=401, error_code="TOKEN_EXPIRED")))
        self.assertEqual(d2.category, RECONCILE_ORDERS)
        self.assertFalse(d2.may_reauth)

    def test_no_decision_ever_allows_resend_or_qty_change(self):
        # Regression: any classification path that flips these flags reintroduces unauthorized retries.
        infos = [
            KabuErrorInfo(http_status=503), KabuErrorInfo(http_status=401),
            KabuErrorInfo(http_status=400, error_code="PRICE_LIMIT"),
            KabuErrorInfo(http_status=400, error_code="MARGIN_PROHIBITED"),
            KabuErrorInfo(http_status=400, error_code="UNKNOWN_X"),
        ]
        for info in infos:
            d = classify_kabu_error(info)
            self.assertFalse(d.may_resend, d)
            self.assertFalse(d.may_change_quantity, d)


if __name__ == "__main__":
    unittest.main()
