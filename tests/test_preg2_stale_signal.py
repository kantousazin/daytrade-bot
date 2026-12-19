import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.p5_safety_priority import OrderKind
from daytrade_bot.preg2_stale_signal import (
    FUTURE_SIGNAL, STALE_SIGNAL, FreshnessDecision, SignalFreshnessGuard,
)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 10, 9, 15, tzinfo=JST)
TTL = timedelta(seconds=10)


class TestSignalFreshnessGuard(unittest.TestCase):
    def setUp(self):
        self.guard = SignalFreshnessGuard(TTL)

    def test_fresh_entry_allowed(self):
        # 退行: TTL内の新規買いまで破棄すると赤
        d = self.guard.evaluate(OrderKind.NEW_BUY, "72030", T0, T0 + timedelta(seconds=3))
        self.assertTrue(d.allowed)
        self.assertIsNone(d.discard_reason)
        self.assertEqual(d.age, timedelta(seconds=3))

    def test_boundary_exactly_ttl_allowed(self):
        # 退行: 「超過」を >= と誤ると境界ちょうどで赤
        d = self.guard.evaluate(OrderKind.NEW_BUY, "72030", T0, T0 + TTL)
        self.assertTrue(d.allowed)

    def test_stale_entry_discarded_with_reason(self):
        # 退行: 古いシグナルで新規買いを通す／無言破棄すると赤
        d = self.guard.evaluate(
            OrderKind.NEW_BUY, "72030", T0, T0 + TTL + timedelta(microseconds=1))
        self.assertFalse(d.allowed)
        self.assertEqual(d.discard_reason, STALE_SIGNAL)

    def test_exit_like_never_blocked_by_staleness(self):
        # 退行: 鮮度ガードが決済・取消を止めて建玉が残ると赤
        for kind in (OrderKind.EXIT_SELL, OrderKind.ESCALATION_SELL, OrderKind.CANCEL):
            d = self.guard.evaluate(kind, "72030", T0, T0 + timedelta(hours=6))
            self.assertTrue(d.allowed, kind)
            self.assertEqual(d.observation, STALE_SIGNAL)

    def test_future_entry_fail_closed_but_exit_passes(self):
        # 退行: 未来時刻の新規買いを通す、または決済まで止めると赤
        d = self.guard.evaluate(OrderKind.NEW_BUY, "72030", T0 + timedelta(seconds=1), T0)
        self.assertFalse(d.allowed)
        self.assertEqual(d.discard_reason, FUTURE_SIGNAL)
        e = self.guard.evaluate(OrderKind.EXIT_SELL, "72030", T0 + timedelta(seconds=1), T0)
        self.assertTrue(e.allowed)
        self.assertEqual(e.observation, FUTURE_SIGNAL)

    def test_zero_ttl_only_same_instant(self):
        # 退行: TTL=0を無効化扱いすると赤
        g = SignalFreshnessGuard(timedelta(0))
        self.assertTrue(g.evaluate(OrderKind.NEW_BUY, "72030", T0, T0).allowed)
        self.assertFalse(
            g.evaluate(OrderKind.NEW_BUY, "72030", T0, T0 + timedelta(microseconds=1)).allowed)

    def test_timezone_normalised_age(self):
        # 退行: tzの違う時刻を壁時計の差で比べると赤
        utc = T0.astimezone(timezone.utc)
        d = self.guard.evaluate(OrderKind.NEW_BUY, "72030", utc, T0 + timedelta(seconds=5))
        self.assertTrue(d.allowed)
        self.assertEqual(d.age, timedelta(seconds=5))

    def test_invalid_inputs_fail_closed(self):
        # 退行: naive時刻・負TTL・空銘柄・未知種別を黙って受けると赤
        with self.assertRaises(ValueError):
            SignalFreshnessGuard(timedelta(seconds=-1))
        with self.assertRaises(ValueError):
            SignalFreshnessGuard(10)
        with self.assertRaises(ValueError):
            self.guard.evaluate(OrderKind.NEW_BUY, "72030", datetime(2026, 12, 10, 9, 15), T0)
        with self.assertRaises(ValueError):
            self.guard.evaluate(OrderKind.NEW_BUY, "  ", T0, T0)
        with self.assertRaises(ValueError):
            self.guard.evaluate("NEW_BUY", "72030", T0, T0)

    def test_decision_invariants(self):
        # 退行: 理由なし破棄／理由付き許可を構築できると赤
        with self.assertRaises(ValueError):
            FreshnessDecision(False, "72030", OrderKind.NEW_BUY, TTL)
        with self.assertRaises(ValueError):
            FreshnessDecision(True, "72030", OrderKind.NEW_BUY, TTL,
                              discard_reason=STALE_SIGNAL)


if __name__ == "__main__":
    unittest.main()
