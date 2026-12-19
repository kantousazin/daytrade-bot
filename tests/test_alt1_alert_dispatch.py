"""ALT-1: alert_sink 例外隔離と CRITICAL/HARD_STOP 集約抑制バイパス契約。

回帰の狙い:
- EV-4 の全 CRITICAL 発火経路で sink が例外を投げても、状態遷移・清算発注・
  決済系通過が正常 sink の場合と完全一致すること (通知障害が決済を止めない)。
- 複数銘柄の同時未約定がスコープ分離で互いを抑制しないこと、同一スコープの
  重複は抑制されるが状態悪化では窓内でも再発報すること、HARD_STOP は常に
  バイパスすること、WARN/INFO は即時配送されないこと。
実送信は行わない。
"""
import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.alt1_alert_dispatch import (
    REASON_HARD_STOP_BYPASS,
    REASON_IMMEDIATE_FIRST,
    REASON_SUMMARY_ONLY,
    REASON_SUPPRESSED_DUPLICATE,
    REASON_WORSENING_REEMIT,
    SCOPE_SYMBOL,
    SCOPE_SYSTEM,
    WORSENING_BECAME_POSITION,
    WORSENING_KILL_SWITCH_ESCALATED,
    WORSENING_LIQUIDATION_FAILED_OR_UNKNOWN,
    WORSENING_SCOPE_EXPANDED,
    AlertEvent,
    ImmediateAlertDispatcher,
    SafeAlertSink,
)
from daytrade_bot.ev4_closing_escalation import (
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


class MockBroker:
    def __init__(self, fail_symbols=()):
        self.calls = []
        self._n = 0
        self.fail_symbols = set(fail_symbols)

    def cancel_order(self, order_id):
        self.calls.append(("cancel_order", order_id))

    def replace_order(self, order_id, **kwargs):
        self.calls.append(("replace_order", order_id, kwargs))
        return "R" + order_id

    def place_closing_order(self, symbol, qty, **kwargs):
        self.calls.append(("place_closing_order", symbol, qty, kwargs))
        return "C1"

    def place_market_sell(self, symbol, qty, *, priority, session, reason):
        self.calls.append(("place_market_sell", symbol, qty,
                           {"priority": priority, "session": session, "reason": reason}))
        if symbol in self.fail_symbols:
            raise RuntimeError("broker down")
        self._n += 1
        return f"L{self._n}"

    def named(self, name):
        return [c for c in self.calls if c[0] == name]


def raising_sink(alert):
    raise RuntimeError("notification channel down")


def run_full_scenario(sink):
    """2銘柄同時持ち越し→寄前清算→1銘柄未約定→翌日再清算までを通す。"""
    broker = MockBroker()
    mgr = ClosingEscalationManager(broker, alert_sink=sink)
    for oid, sym in (("o1", "72030"), ("o2", "99840")):
        mgr.register(ExitOrder(oid, sym, 100, ExitKind.FORCED_CLOSE_1520), at(D1, 15, 20))
    mgr.advance(at(D1, 15, 25))
    for oid in ("o1", "o2"):
        mgr.on_closing_auction_result(oid, False, at(D1, 15, 30))
    placed = mgr.detect_carryover({"72030": 100, "99840": 100}, D2, at(D2, 8, 45))
    mgr.on_liquidation_result("72030", True, at(D2, 9, 5))
    mgr.on_liquidation_result("99840", False, at(D2, 9, 5))
    placed2 = mgr.detect_carryover({"99840": 100}, D3, at(D3, 8, 45))
    return broker, mgr, placed, placed2


class TestEv4SinkIsolation(unittest.TestCase):
    def test_raising_sink_matches_normal_sink_exactly(self):
        # Regression: sink 全例外でも遷移・発注・alerts が正常時と完全一致する。
        sunk = []
        b1, m1, p1, p2 = run_full_scenario(sunk.append)
        b2, m2, q1, q2 = run_full_scenario(raising_sink)
        self.assertEqual(p1, q1)
        self.assertEqual(p2, q2)
        self.assertEqual(b1.calls, b2.calls)
        self.assertEqual(len(b2.named("place_market_sell")), 3)
        self.assertEqual(
            [(a.symbol, a.severity, a.reason_code) for a in m1.alerts],
            [(a.symbol, a.severity, a.reason_code) for a in m2.alerts],
        )
        self.assertTrue(all(a.severity == "CRITICAL" for a in m2.alerts))
        self.assertEqual(m1.alert_sink_failures, 0)
        self.assertEqual(m2.alert_sink_failures, len(m2.alerts))
        self.assertGreater(len(m2.alerts), 0)
        self.assertEqual(len(sunk), len(m1.alerts))
        self.assertEqual(m2.carryover_status("72030").state, ExitState.LIQUIDATED)
        self.assertEqual(m2.carryover_status("99840").state, ExitState.LIQUIDATION_PENDING)
        self.assertTrue(m2.is_entry_blocked("99840", D3))

    def test_broker_failure_alert_isolated_and_reraised(self):
        # Regression: 清算発注失敗時の CRITICAL でも sink 例外が本来の例外を隠さない。
        broker = MockBroker(fail_symbols={"72030"})
        mgr = ClosingEscalationManager(broker, alert_sink=raising_sink)
        mgr.register(ExitOrder("o1", "72030", 100, ExitKind.FORCED_CLOSE_1520), at(D1, 15, 20))
        mgr.advance(at(D1, 15, 25))
        mgr.on_closing_auction_result("o1", False, at(D1, 15, 30))
        with self.assertRaises(RuntimeError):
            mgr.detect_carryover({"72030": 100}, D2, at(D2, 8, 45))
        reasons = [a.reason_code for a in mgr.alerts]
        self.assertIn("liquidation_order_failed", reasons)
        self.assertEqual(mgr.alert_sink_failures, len(mgr.alerts))
        self.assertTrue(mgr.is_entry_blocked("72030", D2))

    def test_missing_and_mismatch_alerts_isolated(self):
        # Regression: 記録持ち越しの欠落・数量不一致 CRITICAL でも遮断と売りが進む。
        broker = MockBroker()
        mgr = ClosingEscalationManager(broker, alert_sink=raising_sink)
        for oid, sym in (("o1", "72030"), ("o2", "99840")):
            mgr.register(ExitOrder(oid, sym, 100, ExitKind.FORCED_CLOSE_1520), at(D1, 15, 20))
        mgr.advance(at(D1, 15, 25))
        for oid in ("o1", "o2"):
            mgr.on_closing_auction_result(oid, False, at(D1, 15, 30))
        # 72030 は欠落 (missing)、99840 は数量不一致 (mismatch) で検出
        placed = mgr.detect_carryover({"99840": 300}, D2, at(D2, 8, 45))
        self.assertEqual(placed, ["99840"])
        reasons = [a.reason_code for a in mgr.alerts]
        self.assertIn("carryover_position_missing", reasons)
        self.assertIn("carryover_qty_mismatch", reasons)
        sells = broker.named("place_market_sell")
        self.assertEqual(len(sells), 1)
        self.assertEqual(sells[0][2], 300)
        self.assertEqual(mgr.alert_sink_failures, len(mgr.alerts))
        self.assertTrue(mgr.is_entry_blocked("72030", D2))


class TestDispatcher(unittest.TestCase):
    def setUp(self):
        self.d = ImmediateAlertDispatcher(window_seconds=300)

    def crit(self, symbol="72030", reason="overnight_carryover", **kw):
        return AlertEvent("CRITICAL", reason, SCOPE_SYMBOL, symbol, **kw)

    def test_hard_stop_always_bypasses(self):
        # Regression: HARD_STOP は窓内・反復でも一度も抑制されない。
        ev = AlertEvent("HARD_STOP", "hard_stop", SCOPE_SYSTEM)
        for i in range(5):
            dec = self.d.dispatch(ev, ts=1000.0 + i)
            self.assertTrue(dec.immediate)
            self.assertEqual(dec.reason, REASON_HARD_STOP_BYPASS)

    def test_warn_info_summary_only(self):
        # Regression: WARN/INFO は即時配送されず要約行きになる。
        for sev in ("WARN", "INFO"):
            dec = self.d.dispatch(AlertEvent(sev, "r", SCOPE_SYSTEM), ts=1000.0)
            self.assertFalse(dec.immediate)
            self.assertEqual(dec.reason, REASON_SUMMARY_ONLY)
        self.assertEqual(self.d.summary_only_count, 2)

    def test_critical_scopes_do_not_suppress_each_other(self):
        # Regression: 複数銘柄の同時 CRITICAL は銘柄スコープ分離で全て即時。
        d1 = self.d.dispatch(self.crit("72030"), ts=1000.0)
        d2 = self.d.dispatch(self.crit("99840"), ts=1001.0)
        d3 = self.d.dispatch(AlertEvent("CRITICAL", "overnight_carryover", SCOPE_SYSTEM), ts=1002.0)
        self.assertTrue(d1.immediate and d2.immediate and d3.immediate)
        self.assertEqual(d1.reason, REASON_IMMEDIATE_FIRST)

    def test_duplicate_suppressed_then_window_expiry_reemits(self):
        # Regression: 同一スコープ重複は抑制され、窓明けで再び即時になる。
        self.assertTrue(self.d.dispatch(self.crit(), ts=1000.0).immediate)
        dec = self.d.dispatch(self.crit(), ts=1100.0)
        self.assertFalse(dec.immediate)
        self.assertEqual(dec.reason, REASON_SUPPRESSED_DUPLICATE)
        self.assertEqual(self.d.suppressed_count("overnight_carryover", SCOPE_SYMBOL, "72030"), 1)
        dec2 = self.d.dispatch(self.crit(), ts=1300.0)
        self.assertTrue(dec2.immediate)
        self.assertEqual(dec2.suppressed_before, 1)

    def test_worsening_reemits_within_window(self):
        # Regression: 状態悪化 (新規悪化種別・対象増) は窓内でも即時再発報する。
        self.assertTrue(self.d.dispatch(self.crit(), ts=1000.0).immediate)
        dec = self.d.dispatch(self.crit(worsening=frozenset({WORSENING_BECAME_POSITION})), ts=1010.0)
        self.assertTrue(dec.immediate)
        self.assertEqual(dec.reason, REASON_WORSENING_REEMIT)
        # 同じ悪化の繰り返しは抑制される
        dec2 = self.d.dispatch(self.crit(worsening=frozenset({WORSENING_BECAME_POSITION})), ts=1020.0)
        self.assertFalse(dec2.immediate)
        # 別の悪化種別は再発報
        dec3 = self.d.dispatch(self.crit(worsening=frozenset({WORSENING_KILL_SWITCH_ESCALATED})), ts=1030.0)
        self.assertTrue(dec3.immediate)
        dec4 = self.d.dispatch(self.crit(worsening=frozenset({WORSENING_LIQUIDATION_FAILED_OR_UNKNOWN})), ts=1040.0)
        self.assertTrue(dec4.immediate)
        # 対象件数の増加も再発報 (scope_expanded は件数経路でも担保)
        dec5 = self.d.dispatch(self.crit(affected_count=3), ts=1050.0)
        self.assertTrue(dec5.immediate)
        dec6 = self.d.dispatch(self.crit(affected_count=3), ts=1060.0)
        self.assertFalse(dec6.immediate)
        dec7 = self.d.dispatch(self.crit(worsening=frozenset({WORSENING_SCOPE_EXPANDED}), affected_count=3), ts=1070.0)
        self.assertTrue(dec7.immediate)

    def test_invalid_inputs_fail_closed(self):
        # Regression: 不正な severity/スコープ/悪化種別/時刻は ValueError で止まる。
        with self.assertRaises(ValueError):
            AlertEvent("FATAL", "r", SCOPE_SYSTEM)
        with self.assertRaises(ValueError):
            AlertEvent("CRITICAL", "r", SCOPE_SYMBOL)  # symbol 必須
        with self.assertRaises(ValueError):
            AlertEvent("CRITICAL", "r", SCOPE_SYSTEM, "72030")  # SYSTEM に symbol 禁止
        with self.assertRaises(ValueError):
            AlertEvent("CRITICAL", "r", SCOPE_SYSTEM, worsening=frozenset({"bogus"}))
        with self.assertRaises(ValueError):
            AlertEvent("CRITICAL", "r", SCOPE_SYSTEM, affected_count=0)
        with self.assertRaises(ValueError):
            ImmediateAlertDispatcher(window_seconds=0)
        with self.assertRaises(ValueError):
            ImmediateAlertDispatcher(window_seconds=float("nan"))
        d = ImmediateAlertDispatcher(window_seconds=60)
        d.dispatch(AlertEvent("CRITICAL", "r", SCOPE_SYSTEM), ts=100.0)
        with self.assertRaises(ValueError):
            d.dispatch(AlertEvent("CRITICAL", "r", SCOPE_SYSTEM), ts=99.0)  # 時刻逆行

    def test_safe_alert_sink_isolates(self):
        # Regression: SafeAlertSink は例外を伝播せず失敗だけを数える。
        ok = []
        sink = SafeAlertSink(ok.append)
        self.assertTrue(sink("a"))
        bad = SafeAlertSink(raising_sink)
        self.assertFalse(bad("a"))
        self.assertFalse(bad("b"))
        self.assertEqual(bad.failures, 2)
        self.assertEqual(bad.delivered, 0)
        self.assertEqual(ok, ["a"])
        with self.assertRaises(ValueError):
            SafeAlertSink(None)


if __name__ == "__main__":
    unittest.main()
