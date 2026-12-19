import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.ot4_stop_priority import (
    ForcedCloseExclusionLock,
    OrderIntent,
    PriceTick,
    PriorityOrderQueue,
    StopMonitor,
    forced_close_due,
)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=JST)


def tick(symbol, price, offset_sec=0):
    return PriceTick(symbol=symbol, price=Decimal(price), ts=T0 + timedelta(seconds=offset_sec))


def intent(kind, symbol, offset_sec=0):
    return OrderIntent(kind=kind, symbol=symbol, qty=100, ts=T0 + timedelta(seconds=offset_sec))


class TestStopMonitor(unittest.TestCase):
    def setUp(self):
        self.mon = StopMonitor()
        self.mon.register("72030", 100, Decimal("1000"), T0)

    def test_single_crossing_tick_fires_immediately(self):
        # Regression: 1分足確定を待たず単一の到達tickで発火しなければストップが遅延する
        trig = self.mon.on_tick(tick("72030", "999"))
        self.assertIsNotNone(trig)
        self.assertEqual(trig.order_kind, "stop_market_sell_sor")
        self.assertEqual(trig.qty, 100)

    def test_non_crossing_tick_does_not_fire(self):
        # Regression: 未到達tickで誤発火すると不要な決済売りになる
        self.assertIsNone(self.mon.on_tick(tick("72030", "1001")))

    def test_tick_at_exact_stop_fires(self):
        # Regression: ちょうどストップ価格への到達を取りこぼすと損失が拡大する
        self.assertIsNotNone(self.mon.on_tick(tick("72030", "1000")))

    def test_second_crossing_tick_does_not_double_fire(self):
        # Regression: 発火済みwatchが再発火すると同一建玉を二重に売る
        self.assertIsNotNone(self.mon.on_tick(tick("72030", "990", 0)))
        self.assertIsNone(self.mon.on_tick(tick("72030", "980", 1)))

    def test_unregistered_symbol_ignored(self):
        # Regression: 未登録銘柄のtickで例外や誤発火が起きると監視全体が止まる
        self.assertIsNone(self.mon.on_tick(tick("99999", "1")))

    def test_out_of_order_tick_fail_closed(self):
        # Regression: 過去tickの後付け処理は古い価格での誤発火を招く
        self.mon.on_tick(tick("72030", "1001", 10))
        with self.assertRaises(ValueError):
            self.mon.on_tick(tick("72030", "999", 5))

    def test_duplicate_register_rejected(self):
        # Regression: 二重登録で数量・ストップが上書きされると発火条件が壊れる
        with self.assertRaises(ValueError):
            self.mon.register("72030", 100, Decimal("900"), T0)


class TestForcedCloseLock(unittest.TestCase):
    def test_lock_suppresses_stop_same_symbol_and_records(self):
        # Regression: 15:20強制決済とストップが同時発火すると二重売りになる
        lock = ForcedCloseExclusionLock()
        mon = StopMonitor(lock=lock)
        mon.register("72030", 100, Decimal("1000"), T0)
        res = lock.acquire_forced_close("72030", T0, "E0_1520")
        self.assertTrue(res.acquired)
        self.assertIsNone(mon.on_tick(tick("72030", "900")))
        self.assertEqual(mon.suppressed_stop_count, 1)
        self.assertEqual(mon.suppressions[0].reason, "forced_close_lock")

    def test_lock_does_not_suppress_other_symbol(self):
        # Regression: 銘柄単位でないロックは無関係な銘柄のストップまで止める
        lock = ForcedCloseExclusionLock()
        mon = StopMonitor(lock=lock)
        mon.register("72030", 100, Decimal("1000"), T0)
        mon.register("83060", 100, Decimal("2000"), T0)
        lock.acquire_forced_close("72030", T0, "E0_1520")
        self.assertIsNotNone(mon.on_tick(tick("83060", "1900")))

    def test_stop_fired_blocks_forced_close_duplicate(self):
        # Regression: ストップ発火済み銘柄へ強制決済を重ねると二重売りになる
        lock = ForcedCloseExclusionLock()
        mon = StopMonitor(lock=lock)
        mon.register("72030", 100, Decimal("1000"), T0)
        self.assertIsNotNone(mon.on_tick(tick("72030", "900")))
        res = lock.acquire_forced_close("72030", T0 + timedelta(seconds=1), "E0_1520")
        self.assertFalse(res.acquired)
        self.assertEqual(res.reason, "already_exiting")

    def test_release_unlocked_raises(self):
        # Regression: 未ロック銘柄の解放が通るとロック状態管理が壊れる
        lock = ForcedCloseExclusionLock()
        with self.assertRaises(ValueError):
            lock.release("72030")

    def test_forced_close_due_times(self):
        # Regression: E0 15:20 / E4 11:20 の境界を取り違えると決済時刻がずれる
        self.assertFalse(forced_close_due(datetime(2026, 12, 10, 15, 19, tzinfo=JST), "E0_1520"))
        self.assertTrue(forced_close_due(datetime(2026, 12, 10, 15, 20, tzinfo=JST), "E0_1520"))
        self.assertFalse(forced_close_due(datetime(2026, 12, 10, 11, 19, tzinfo=JST), "E4_1120"))
        self.assertTrue(forced_close_due(datetime(2026, 12, 10, 11, 20, tzinfo=JST), "E4_1120"))


class TestPriorityQueue(unittest.TestCase):
    def test_priority_ordering_stop_forced_entry(self):
        # Regression: 優先順位が崩れると新規エントリーが決済を追い越してAPI枠を奪う
        q = PriorityOrderQueue()
        q.enqueue(intent("new_entry", "11110"), T0)
        q.enqueue(intent("forced_close", "22220"), T0)
        q.enqueue(intent("stop_exit", "33330"), T0)
        out = q.dispatch(T0)
        self.assertEqual([i.kind for i in out], ["stop_exit", "forced_close", "new_entry"])

    def test_fifo_within_same_priority(self):
        # Regression: 同優先度内の順序が不定だと先着のストップが後回しになる
        q = PriorityOrderQueue()
        q.enqueue(intent("stop_exit", "11110"), T0)
        q.enqueue(intent("stop_exit", "22220"), T0)
        out = q.dispatch(T0)
        self.assertEqual([i.symbol for i in out], ["11110", "22220"])

    def test_rate_limit_10_per_second(self):
        # Regression: 秒間10件超の送信はkabu API制限違反で発注が弾かれる
        q = PriorityOrderQueue()
        for n in range(12):
            q.enqueue(intent("new_entry", f"{10000 + n}0"), T0)
        out = q.dispatch(T0)
        self.assertEqual(len(out), 10)
        self.assertEqual(q.pending_count, 2)
        self.assertEqual(q.dispatch(T0 + timedelta(milliseconds=500)), [])
        out2 = q.dispatch(T0 + timedelta(seconds=2))
        self.assertEqual(len(out2), 2)

    def test_duplicate_sell_suppressed(self):
        # Regression: 同一銘柄の売り意図が2件キューに入ると二重売りになる
        q = PriorityOrderQueue()
        r1 = q.enqueue(intent("stop_exit", "72030"), T0)
        r2 = q.enqueue(intent("forced_close", "72030"), T0)
        self.assertTrue(r1.queued)
        self.assertFalse(r2.queued)
        self.assertEqual(r2.reason, "duplicate_sell_suppressed")
        self.assertEqual(q.pending_count, 1)


class TestInvalidInputs(unittest.TestCase):
    def test_naive_datetime_rejected(self):
        # Regression: naive時刻はTZ解釈ずれで発火・ロック時刻が壊れる
        with self.assertRaises(ValueError):
            PriceTick(symbol="72030", price=Decimal("100"), ts=datetime(2026, 12, 10, 10, 0))

    def test_empty_symbol_and_bad_price_rejected(self):
        # Regression: 空銘柄・非正価格を通すと監視対象が silently 壊れる
        with self.assertRaises(ValueError):
            PriceTick(symbol="", price=Decimal("100"), ts=T0)
        with self.assertRaises(ValueError):
            PriceTick(symbol="72030", price=Decimal("0"), ts=T0)

    def test_unknown_kind_and_source_rejected(self):
        # Regression: 未知の種別を通すと優先順位・ロック判定が未定義になる
        with self.assertRaises(ValueError):
            intent("mystery", "72030")
        lock = ForcedCloseExclusionLock()
        with self.assertRaises(ValueError):
            lock.acquire_forced_close("72030", T0, "XX")


if __name__ == "__main__":
    unittest.main()
