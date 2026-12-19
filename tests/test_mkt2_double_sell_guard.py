"""MKT-2 二重売り防止ロック・寄前三点照合・停止中ハードストップのテスト。

退行検知: 有効売り注文や状態不明ロックを無視して 2 本目が出たら二重売りが復活する。
退行検知: 価格欠損時に 0 代入したら架空の全損評価でハードストップ判定が壊れる。
退行検知: 三点照合を飛ばして発注したら、裏約定済み建玉への空売りが復活する。
"""
import unittest
from decimal import Decimal

from daytrade_bot.mkt2_double_sell_guard import (
    HARD_STOP_LIMIT_YEN,
    REASON_ALREADY_FILLED,
    REASON_HALT_CONTINUES,
    REASON_HARD_STOP_CONFIRMED,
    REASON_HARD_STOP_PROVISIONAL,
    REASON_OPEN_SELL_EXISTS,
    REASON_ORDER_ACTIVE,
    REASON_ORDER_UNKNOWN_LOCKED,
    REASON_RECONCILIATION_MISMATCH,
    RESOLUTION_CANCELLED,
    RESOLUTION_FILLED,
    RESOLUTION_STILL_OPEN,
    SingleSellOrderLock,
    evaluate_hard_stop_confirmed,
    evaluate_hard_stop_provisional,
    evaluate_preopen_exit,
)

CODE = "72030"


class MockBroker:
    def __init__(self):
        self.calls = []

    def place_market_sell(self, symbol, qty, *, reason):
        self.calls.append((symbol, qty, reason))
        return f"ord-{len(self.calls)}"


def preopen(broker, lock=None, **over):
    kw = dict(recorded_qty=100, actual_qty=100, sellable_qty=100,
              open_sell_order_count=0, trading_halted_next_day=False)
    kw.update(over)
    return evaluate_preopen_exit(CODE, broker=broker, lock=lock, **kw)


class TestPreopenScenarios(unittest.TestCase):
    # 完了条件シナリオ1: 裏約定済 (残高 0) は発注せずスキップ、二重売り 0
    def test_scenario1_already_filled_behind_skips_without_order(self):
        b = MockBroker()
        d = preopen(b, actual_qty=0, sellable_qty=0)
        self.assertTrue(d.skipped_filled)
        self.assertFalse(d.placed)
        self.assertFalse(d.hard_locked)
        self.assertIn(REASON_ALREADY_FILLED, d.reasons)
        self.assertEqual(b.calls, [])

    # 完了条件シナリオ2: 既存売り注文残存はハードロック、二重売り 0
    def test_scenario2_open_sell_order_blocks_new_order(self):
        b = MockBroker()
        d = preopen(b, open_sell_order_count=1)
        self.assertTrue(d.hard_locked)
        self.assertFalse(d.placed)
        self.assertIn(REASON_OPEN_SELL_EXISTS, d.reasons)
        self.assertEqual(b.calls, [])
        # 保有 0 なのに有効注文が残る不整合でもロックが優先する
        d2 = preopen(b, actual_qty=0, sellable_qty=0, open_sell_order_count=1)
        self.assertTrue(d2.hard_locked)
        self.assertFalse(d2.skipped_filled)
        self.assertEqual(b.calls, [])

    # 完了条件シナリオ3: 正常持ち越しは三点一致で 1 本だけ発注
    def test_scenario3_normal_carryover_places_exactly_one_order(self):
        b = MockBroker()
        lock = SingleSellOrderLock()
        d = preopen(b, lock=lock)
        self.assertTrue(d.placed)
        self.assertEqual(d.sell_qty, 100)
        self.assertEqual(len(b.calls), 1)
        self.assertEqual(b.calls[0][1], 100)
        # ロック経由の 2 回目は台帳の有効注文で遮断される
        d2 = preopen(b, lock=lock)
        self.assertFalse(d2.placed)
        self.assertTrue(d2.hard_locked)
        self.assertEqual(len(b.calls), 1)

    # 完了条件シナリオ4a: 照会不整合はハードロック
    def test_scenario4_mismatch_hard_locks(self):
        b = MockBroker()
        for over in (dict(actual_qty=200), dict(sellable_qty=0),
                     dict(actual_qty=100, sellable_qty=50)):
            d = preopen(b, **over)
            self.assertTrue(d.hard_locked, over)
            self.assertIn(REASON_RECONCILIATION_MISMATCH, d.reasons)
        self.assertEqual(b.calls, [])

    # 完了条件シナリオ4b: 翌日停止継続はハードロック
    def test_scenario4_halt_continues_hard_locks(self):
        b = MockBroker()
        d = preopen(b, trading_halted_next_day=True)
        self.assertTrue(d.hard_locked)
        self.assertIn(REASON_HALT_CONTINUES, d.reasons)
        self.assertEqual(b.calls, [])


class TestSingleSellLock(unittest.TestCase):
    def test_second_sell_is_blocked_while_first_is_active(self):
        b = MockBroker()
        lock = SingleSellOrderLock()
        a1 = lock.place_sell(CODE, 100, broker=b)
        self.assertTrue(a1.placed)
        a2 = lock.place_sell(CODE, 100, broker=b)
        self.assertFalse(a2.placed)
        self.assertIn(REASON_ORDER_ACTIVE, a2.reasons)
        self.assertEqual(len(b.calls), 1)

    def test_unknown_state_locks_until_resolved_by_query(self):
        b = MockBroker()
        lock = SingleSellOrderLock()
        lock.place_sell(CODE, 100, broker=b)
        lock.mark_unknown(CODE)
        a = lock.place_sell(CODE, 100, broker=b)
        self.assertFalse(a.placed)
        self.assertIn(REASON_ORDER_UNKNOWN_LOCKED, a.reasons)
        self.assertEqual(len(b.calls), 1)
        # 推測の resolution は fail-closed
        with self.assertRaises(ValueError):
            lock.resolve_unknown(CODE, "probably_filled")
        self.assertTrue(lock.is_unknown_locked(CODE))
        # 照会で約定確定したらロック解除 + 有効注文も消える
        lock.resolve_unknown(CODE, RESOLUTION_FILLED)
        self.assertFalse(lock.is_unknown_locked(CODE))
        self.assertIsNone(lock.active_order(CODE))

    def test_unknown_resolved_still_open_keeps_single_order_cap(self):
        b = MockBroker()
        lock = SingleSellOrderLock()
        lock.place_sell(CODE, 100, broker=b)
        lock.mark_unknown(CODE)
        lock.resolve_unknown(CODE, RESOLUTION_STILL_OPEN)
        a = lock.place_sell(CODE, 100, broker=b)
        self.assertFalse(a.placed)
        self.assertIn(REASON_ORDER_ACTIVE, a.reasons)
        self.assertEqual(len(b.calls), 1)

    def test_unknown_resolved_cancelled_allows_one_new_order(self):
        b = MockBroker()
        lock = SingleSellOrderLock()
        lock.place_sell(CODE, 100, broker=b)
        lock.mark_unknown(CODE)
        lock.resolve_unknown(CODE, RESOLUTION_CANCELLED)
        a = lock.place_sell(CODE, 100, broker=b)
        self.assertTrue(a.placed)
        self.assertEqual(len(b.calls), 2)

    def test_register_active_rejects_overwrite(self):
        lock = SingleSellOrderLock()
        lock.register_active(CODE, "ord-x")
        with self.assertRaises(ValueError):
            lock.register_active(CODE, "ord-y")


class TestHardStopDuringHalt(unittest.TestCase):
    # 完了条件シナリオ5: 停止中価格欠損でも 0 代入せず直前有効価格で
    # -15,000 円到達を判定し、実損失は 100% 計上する
    def test_scenario5_provisional_uses_last_valid_price_not_zero(self):
        ev = evaluate_hard_stop_provisional(
            CODE, qty=100, entry_cost_total=Decimal("200000"),
            last_valid_price=Decimal("1800"), current_price=None)
        self.assertEqual(ev.stage, "provisional")
        self.assertEqual(ev.valuation_price, Decimal("1800"))
        self.assertEqual(ev.loss_yen, Decimal("20000"))
        self.assertEqual(ev.counted_loss_yen, ev.loss_yen)
        self.assertTrue(ev.hard_stop_reached)
        self.assertEqual(ev.reason, REASON_HARD_STOP_PROVISIONAL)

    def test_provisional_below_limit_does_not_trigger(self):
        ev = evaluate_hard_stop_provisional(
            CODE, qty=100, entry_cost_total=Decimal("200000"),
            last_valid_price=Decimal("1900"), current_price=None)
        self.assertEqual(ev.loss_yen, Decimal("10000"))
        self.assertFalse(ev.hard_stop_reached)
        self.assertIsNone(ev.reason)

    def test_provisional_without_last_valid_price_is_fail_closed(self):
        with self.assertRaises(ValueError):
            evaluate_hard_stop_provisional(
                CODE, qty=100, entry_cost_total=Decimal("200000"),
                last_valid_price=None, current_price=None)
        with self.assertRaises(ValueError):
            evaluate_hard_stop_provisional(
                CODE, qty=100, entry_cost_total=Decimal("200000"),
                last_valid_price=Decimal("0"), current_price=None)

    def test_confirmed_stage_counts_full_loss(self):
        ev = evaluate_hard_stop_confirmed(
            CODE, qty=100, entry_cost_total=Decimal("200000"),
            fill_price=Decimal("1850"))
        self.assertEqual(ev.stage, "confirmed")
        self.assertEqual(ev.loss_yen, Decimal("15000"))
        self.assertEqual(ev.counted_loss_yen, Decimal("15000"))
        self.assertTrue(ev.hard_stop_reached)
        self.assertEqual(ev.reason, REASON_HARD_STOP_CONFIRMED)
        self.assertEqual(HARD_STOP_LIMIT_YEN, Decimal("15000"))

    def test_confirmed_profit_is_not_a_loss(self):
        ev = evaluate_hard_stop_confirmed(
            CODE, qty=100, entry_cost_total=Decimal("200000"),
            fill_price=Decimal("2100"))
        self.assertEqual(ev.loss_yen, Decimal("0"))
        self.assertFalse(ev.hard_stop_reached)


class TestFailClosed(unittest.TestCase):
    def test_invalid_inputs(self):
        b = MockBroker()
        with self.assertRaises(ValueError):
            preopen(b, recorded_qty=0)
        with self.assertRaises(ValueError):
            preopen(b, actual_qty=-1)
        with self.assertRaises(ValueError):
            preopen(b, open_sell_order_count=True)
        with self.assertRaises(ValueError):
            preopen(b, trading_halted_next_day=1)
        with self.assertRaises(ValueError):
            evaluate_hard_stop_confirmed(
                CODE, qty=100, entry_cost_total=200000.0,
                fill_price=Decimal("1800"))
        self.assertEqual(b.calls, [])


if __name__ == "__main__":
    unittest.main()
