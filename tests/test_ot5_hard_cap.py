import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.ot5_hard_cap import (
    ALLOWED_GUARD_MISS_RATE,
    HardCapLedger,
    HardCapOrder,
)

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 10)
T0 = datetime(2026, 12, 10, 9, 31, 0, tzinfo=JST)


def order(symbol="72030", qty=200, ref="1000", cap="1100", **kw):
    return HardCapOrder(symbol=symbol, qty=qty, reference_price=Decimal(ref),
                        hard_cap_price=Decimal(cap), ts=T0, **kw)


def ledger_with(n_filled=0, n_miss=0):
    led = HardCapLedger(DAY)
    for i in range(n_filled):
        s = f"F{i:04d}"
        led.register_signal(order(s))
        led.record_outcome(s, filled_qty=200, fill_price=Decimal("1001"), ts=T0)
    for i in range(n_miss):
        s = f"M{i:04d}"
        led.register_signal(order(s))
        led.record_outcome(s, filled_qty=0, ts=T0)
    return led


class TestHardCapOrder(unittest.TestCase):
    def test_frozen_sor_ioc_constants(self):
        # Regression: SOR(9)+IOC指値(27)以外になると手数料0円前提と即時失効が崩れる
        o = order()
        self.assertEqual((o.exchange, o.front_order_type, o.side), (9, 27, "buy"))

    def test_cap_must_exceed_reference(self):
        # Regression: 参照価格以下のキャップは通常約定まで遮断する隠れフィルターになる
        with self.assertRaises(ValueError):
            order(cap="1000")

    def test_changed_exchange_or_type_or_side_rejected(self):
        # Regression: 凍結した執行方式の差し替えは直積探索・DSR規律違反になる
        for kw in ({"exchange": 1}, {"front_order_type": 20}, {"side": "sell"}):
            with self.assertRaises(ValueError):
                order(**kw)

    def test_invalid_inputs_fail_closed(self):
        # Regression: 不正な数量・価格・naive時刻が素通りすると台帳が汚染される
        with self.assertRaises(ValueError):
            order(qty=0)
        with self.assertRaises(ValueError):
            order(qty=True)
        with self.assertRaises(ValueError):
            HardCapOrder("72030", 100, Decimal("NaN"), Decimal("1100"), T0)
        with self.assertRaises(ValueError):
            HardCapOrder("72030", 100, Decimal("1000"), Decimal("1100"),
                         datetime(2026, 12, 10, 9, 31))
        with self.assertRaises(ValueError):
            order(symbol="")


class TestHardCapLedger(unittest.TestCase):
    def setUp(self):
        self.led = HardCapLedger(DAY)
        self.led.register_signal(order())

    def test_full_fill_rests_nothing(self):
        # Regression: 全量約定でも板残りが計上されると二重建玉の誤認になる
        o = self.led.record_outcome("72030", filled_qty=200,
                                    fill_price=Decimal("1002"), ts=T0)
        self.assertEqual((o.status, o.resting_qty, o.expired_qty), ("filled", 0, 0))

    def test_guard_miss_rests_nothing_and_stays_in_population(self):
        # Regression: 未約定を母集団から落とすと生存者バイアスで未約定率が消える
        o = self.led.record_outcome("72030", filled_qty=0, ts=T0)
        self.assertEqual((o.status, o.resting_qty, o.expired_qty), ("guard_miss", 0, 200))
        log = self.led.daily_log()
        self.assertEqual(log["total_signals"], 1)
        self.assertEqual(log["records"][0]["status"], "guard_miss")

    def test_partial_fill_residual_expires(self):
        # Regression: 部分約定の残数量が板に残ると急落時の遅延高値掴みになる
        o = self.led.record_outcome("72030", filled_qty=100,
                                    fill_price=Decimal("1099"), ts=T0)
        self.assertEqual((o.status, o.filled_qty, o.expired_qty, o.resting_qty),
                         ("partial_expired", 100, 100, 0))

    def test_same_day_reorder_after_partial_blocked(self):
        # Regression: 残数量の追撃発注は同日再エントリー禁止と高値追撃防止に反する
        self.led.record_outcome("72030", filled_qty=100, fill_price=Decimal("1099"), ts=T0)
        with self.assertRaises(ValueError):
            self.led.register_signal(order(qty=100))

    def test_same_day_reorder_after_miss_blocked_other_symbol_ok(self):
        # Regression: 失効後の再発注遮断が別銘柄まで巻き込むと機会を不当に失う
        self.led.record_outcome("72030", filled_qty=0, ts=T0)
        with self.assertRaises(ValueError):
            self.led.register_signal(order())
        self.led.register_signal(order("67580"))

    def test_miss_rate_exactly_one_percent_no_return(self):
        # Regression: 境界ちょうどで差し戻すと事前登録枠より厳しい未登録基準になる
        log = ledger_with(n_filled=99, n_miss=1).daily_log()
        self.assertEqual(Decimal(log["guard_miss_rate"]), ALLOWED_GUARD_MISS_RATE)
        self.assertFalse(log["return_to_stage2"])

    def test_miss_rate_above_one_percent_returns_to_stage2(self):
        # Regression: 許容率超過を広げて誤魔化さずコストモデル破綻として差し戻す
        log = ledger_with(n_filled=98, n_miss=2).daily_log()
        self.assertTrue(log["return_to_stage2"])

    def test_empty_ledger_not_evaluated(self):
        # Regression: 0件で率やPnLを捏造すると未観測が合格に見える
        log = HardCapLedger(DAY).daily_log()
        self.assertEqual(log["status"], "not_evaluated")
        self.assertIsNone(log["guard_miss_rate"])
        self.assertIsNone(log["shadow_market_pnl_total"])
        self.assertFalse(log["return_to_stage2"])

    def test_shadow_pnl_computed_for_miss(self):
        # Regression: Shadow PnLが無いと未約定群の逆選択を診断できない
        o = self.led.record_outcome("72030", filled_qty=0, ts=T0,
                                    shadow_entry_price=Decimal("1110"),
                                    shadow_exit_price=Decimal("1150"))
        self.assertEqual(o.shadow_market_pnl, Decimal("8000"))
        self.assertEqual(self.led.daily_log()["shadow_market_pnl_total"], "8000")

    def test_shadow_pending_when_absent(self):
        # Regression: 仮想価格未供給で0円と記録すると逆選択が無かったことになる
        self.led.record_outcome("72030", filled_qty=0, ts=T0)
        log = self.led.daily_log()
        self.assertIsNone(log["shadow_market_pnl_total"])
        self.assertEqual(log["shadow_pending_count"], 1)

    def test_one_sided_shadow_prices_rejected(self):
        # Regression: 片側だけの仮想価格では損益が定義できない
        with self.assertRaises(ValueError):
            self.led.record_outcome("72030", filled_qty=0, ts=T0,
                                    shadow_entry_price=Decimal("1110"))

    def test_fill_price_above_cap_rejected(self):
        # Regression: キャップ超の約定はIOC指値では不可能で、記録異常の兆候
        with self.assertRaises(ValueError):
            self.led.record_outcome("72030", filled_qty=100,
                                    fill_price=Decimal("1101"), ts=T0)

    def test_filled_qty_range_and_fill_price_rules(self):
        # Regression: 注文超の約定や価格なし約定が入ると建玉数量が壊れる
        with self.assertRaises(ValueError):
            self.led.record_outcome("72030", filled_qty=201,
                                    fill_price=Decimal("1001"), ts=T0)
        with self.assertRaises(ValueError):
            self.led.record_outcome("72030", filled_qty=100, ts=T0)
        with self.assertRaises(ValueError):
            self.led.record_outcome("72030", filled_qty=0,
                                    fill_price=Decimal("1001"), ts=T0)

    def test_double_and_unregistered_outcome_rejected(self):
        # Regression: 結果の二重記録は未約定率と失効数量を二重計上する
        with self.assertRaises(ValueError):
            self.led.record_outcome("67580", filled_qty=0, ts=T0)
        self.led.record_outcome("72030", filled_qty=0, ts=T0)
        with self.assertRaises(ValueError):
            self.led.record_outcome("72030", filled_qty=0, ts=T0)

    def test_daily_log_totals_include_misses(self):
        # Regression: 日次ログの合計から未約定が抜けると乖離監視が機能しない
        self.led.register_signal(order("67580"))
        self.led.record_outcome("72030", filled_qty=0, ts=T0,
                                shadow_entry_price=Decimal("1110"),
                                shadow_exit_price=Decimal("1100"))
        log = self.led.daily_log()
        self.assertEqual((log["total_signals"], log["guard_misses"],
                          log["pending_outcomes"], log["resting_qty_total"],
                          log["expired_qty_total"]), (2, 1, 1, 0, 200))
        self.assertEqual(log["shadow_market_pnl_total"], "-2000")

    def test_wrong_date_order_rejected(self):
        # Regression: 別日のシグナル混入は日次未約定率の分母を汚染する
        bad = HardCapOrder("67580", 100, Decimal("1000"), Decimal("1100"),
                           T0 + timedelta(days=1))
        with self.assertRaises(ValueError):
            self.led.register_signal(bad)


if __name__ == "__main__":
    unittest.main()
