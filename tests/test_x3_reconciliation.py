"""X-3 テスト: 照合直列化＋起動時 VERIFYING ゲート。"""

import unittest
from datetime import datetime, timedelta, timezone

from daytrade_bot.x3_reconciliation import (
    BrokerSnapshot,
    HaltLevel,
    OrderUpdate,
    SerializedReconciler,
    StartupGate,
    StartupState,
)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 10, 8, 30, tzinfo=JST)


def upd(order_id, symbol, terminal, qty, at=T0):
    return OrderUpdate(order_id=order_id, symbol=symbol, terminal=terminal,
                       position_qty_after=qty, at=at)


def snap(positions, at=T0):
    return BrokerSnapshot(fetched_at=at, positions=positions)


class TestSerializedReconciler(unittest.TestCase):
    def test_matching_snapshot_no_halt(self):
        # 退行検知: 一致照合でも HARD_STOP になる誤判定の混入
        r = SerializedReconciler()
        r.submit_order_update(upd("o1", "72030", True, 100))
        r.submit_snapshot(snap({"72030": 100}))
        out = r.process_all()
        self.assertIs(out.halt, HaltLevel.NONE)
        self.assertEqual(out.confirmed_divergences, {})

    def test_race_fill_and_snapshot_no_false_hard_stop(self):
        # 退行検知: 照合が約定より先に処理されインフライト乖離を即違反化するレース
        r = SerializedReconciler()
        r.submit_order_update(upd("o1", "72030", False, 0))
        r.submit_snapshot(snap({"72030": 100}))  # 約定反映前の照合が先行
        r.submit_order_update(upd("o1", "72030", True, 100))
        r.submit_snapshot(snap({"72030": 100}))
        out = r.process_all()
        self.assertIs(out.halt, HaltLevel.NONE)
        self.assertEqual(out.confirmed_divergences, {})

    def test_inflight_divergence_held_pending(self):
        # 退行検知: インフライト中の乖離保留が消え即 HARD_STOP になる退行
        r = SerializedReconciler()
        r.submit_order_update(upd("o1", "72030", False, 0))
        r.submit_snapshot(snap({"72030": 100}))
        out = r.process_all()
        self.assertIs(out.halt, HaltLevel.NONE)
        self.assertEqual(out.pending_divergences, {"72030": 100})

    def test_barrier_reconcile_resolves(self):
        # 退行検知: バリア後再照合で解消した乖離が違反として残る退行
        r = SerializedReconciler()
        r.submit_order_update(upd("o1", "72030", False, 0))
        r.submit_snapshot(snap({"72030": 100}))
        r.submit_order_update(upd("o1", "72030", True, 100))
        r.submit_snapshot(snap({"72030": 100}))
        out = r.process_all()
        self.assertIs(out.halt, HaltLevel.NONE)
        self.assertEqual(out.pending_divergences, {})

    def test_barrier_reconcile_confirms_divergence(self):
        # 退行検知: バリア後も残る乖離が HARD_STOP にならない退行
        r = SerializedReconciler()
        r.submit_order_update(upd("o1", "72030", False, 0))
        r.submit_snapshot(snap({"72030": 100}))
        r.submit_order_update(upd("o1", "72030", True, 0))
        r.submit_snapshot(snap({"72030": 100}))
        out = r.process_all()
        self.assertIs(out.halt, HaltLevel.HARD_STOP)
        self.assertEqual(out.confirmed_divergences, {"72030": (0, 100)})
        self.assertIn("position_divergence_confirmed", out.reason_codes)
        self.assertFalse(out.correction_by_buy_allowed)

    def test_terminal_divergence_without_inflight_confirms(self):
        # 退行検知: 終端済み注文の建玉乖離を見逃す退行
        r = SerializedReconciler()
        r.submit_order_update(upd("o1", "72030", True, 100))
        r.submit_snapshot(snap({"72030": 0}))
        out = r.process_all()
        self.assertIs(out.halt, HaltLevel.HARD_STOP)

    def test_buy_correction_prohibited_for_diverged(self):
        # 退行検知: 乖離確定銘柄への買い増し補正が許可される退行
        r = SerializedReconciler()
        r.submit_order_update(upd("o1", "72030", True, 100))
        r.submit_snapshot(snap({"72030": 0}))
        r.process_all()
        with self.assertRaises(ValueError):
            r.assert_no_buy_correction("72030")
        r.assert_no_buy_correction("83060")  # 他銘柄は不干渉

    def test_stale_snapshot_rejected(self):
        # 退行検知: 既適用より古い照会レスポンスで状態が巻き戻る退行
        r = SerializedReconciler()
        r.submit_order_update(upd("o1", "72030", True, 100))
        r.submit_snapshot(snap({"72030": 100}, at=T0 + timedelta(minutes=5)))
        r.submit_snapshot(snap({"72030": 0}, at=T0))
        out = r.process_all()
        self.assertEqual(out.stale_snapshots_rejected, 1)
        self.assertIs(out.halt, HaltLevel.NONE)

    def test_naive_datetime_rejected(self):
        # 退行検知: tz-naive 時刻の混入で鮮度判定が壊れる退行
        with self.assertRaises(ValueError):
            BrokerSnapshot(fetched_at=datetime(2026, 12, 10, 8, 30), positions={})
        with self.assertRaises(ValueError):
            upd("o1", "72030", True, 0, at=datetime(2026, 12, 10, 8, 30))

    def test_negative_qty_rejected(self):
        # 退行検知: 負の建玉数量が照合をすり抜ける退行
        with self.assertRaises(ValueError):
            snap({"72030": -100})


class TestStartupGate(unittest.TestCase):
    def _gate(self):
        g = StartupGate(max_snapshot_age_seconds=60)
        g.begin_verifying(wal_restored=True)
        return g

    def _kwargs(self, **over):
        kw = dict(
            now=T0 + timedelta(seconds=30),
            snapshot_fetched_at=T0,
            sections_present=["orders", "fills", "positions", "cash"],
            unresolved_unknown_symbols=[],
            broker_positions={"72030": 100},
            expected_positions={"72030": 100},
        )
        kw.update(over)
        return kw

    def test_normal_via_verifying(self):
        # 退行検知: 正常系でも NORMAL へ遷移できない退行
        g = self._gate()
        res = g.try_enter_normal(**self._kwargs())
        self.assertTrue(res.entered_normal)
        self.assertIs(g.state, StartupState.NORMAL)

    def test_cannot_skip_verifying(self):
        # 退行検知: INITIALIZING から直接 NORMAL へ遷移できる退行
        g = StartupGate()
        res = g.try_enter_normal(**self._kwargs())
        self.assertFalse(res.entered_normal)
        self.assertIs(g.state, StartupState.INITIALIZING)

    def test_unresolved_unknown_blocks(self):
        # 退行検知: 未解決 UNKNOWN があるのに起動が通る退行
        g = self._gate()
        res = g.try_enter_normal(
            **self._kwargs(unresolved_unknown_symbols=["72030"]))
        self.assertFalse(res.entered_normal)
        self.assertIs(g.state, StartupState.VERIFYING)
        self.assertTrue(any(r.startswith("unresolved_unknown")
                            for r in res.reasons))

    def test_unexpected_position_quarantined_and_blocks(self):
        # 退行検知: 想定外の持ち越し建玉が隔離されず NORMAL になる退行
        g = self._gate()
        res = g.try_enter_normal(**self._kwargs(
            broker_positions={"72030": 100, "99999": 100}))
        self.assertFalse(res.entered_normal)
        self.assertEqual(res.quarantined_symbols, ("99999",))

    def test_stale_snapshot_blocks(self):
        # 退行検知: 古い照会レスポンスで起動が通る退行
        g = self._gate()
        res = g.try_enter_normal(**self._kwargs(
            now=T0 + timedelta(seconds=120)))
        self.assertFalse(res.entered_normal)
        self.assertIn("stale_snapshot", res.reasons)

    def test_missing_section_blocks(self):
        # 退行検知: REST 照合の一部欠落で起動が通る退行
        g = self._gate()
        res = g.try_enter_normal(**self._kwargs(
            sections_present=["orders", "fills", "positions"]))
        self.assertFalse(res.entered_normal)
        self.assertTrue(any(r.startswith("missing_sections")
                            for r in res.reasons))

    def test_wal_not_restored_blocks(self):
        # 退行検知: WAL 未復元で起動が通る退行
        g = StartupGate()
        g.begin_verifying(wal_restored=False)
        res = g.try_enter_normal(**self._kwargs())
        self.assertFalse(res.entered_normal)
        self.assertIn("wal_not_restored", res.reasons)


if __name__ == "__main__":
    unittest.main()
