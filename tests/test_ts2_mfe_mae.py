"""TS-2 MFE/MAE 診断算出器 (D1〜D3) のテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.mfe_mae import (
    TradePathInput, compute_mfe_mae_report, compute_trade_excursion,
    trading_minutes_between,
)
from daytrade_bot.strategy_orb import MinuteBar

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 6, 1)


def bar(hh: int, mm: int, o, h, l, c, v: int = 1000) -> MinuteBar:
    return MinuteBar(ts=datetime.combine(DAY, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def at(hh: int, mm: int) -> datetime:
    return datetime.combine(DAY, time(hh, mm), tzinfo=JST)


def trade(bars, entry=at(9, 16), exit_=at(10, 0), entry_ref="1000",
          exit_ref="1010", stop="990") -> TradePathInput:
    return TradePathInput(code="7203", trading_date=DAY, entry_time=entry,
                          exit_time=exit_, entry_ref=Decimal(entry_ref),
                          exit_ref=Decimal(exit_ref), stop_price=Decimal(stop),
                          bars=bars)


class TestTradingMinutes(unittest.TestCase):
    def test_lunch_break_excluded(self):
        # 退行検知: 昼休みを数えると 11:20->12:35 が 75分になり tau 判定が壊れる
        self.assertEqual(trading_minutes_between(at(11, 20), at(12, 35)), 15)
        self.assertEqual(trading_minutes_between(at(9, 0), at(11, 30)), 150)
        self.assertEqual(trading_minutes_between(at(12, 30), at(15, 30)), 180)

    def test_lunch_spanning_snapshot(self):
        # 退行検知: 昼休み跨ぎで tau=15 の評価が後場バーに届かないと赤になる
        bars = [bar(11, 20, 1000, 1005, 998, 1002),
                bar(12, 35, 1002, 1010, 1000, 1008)]
        ex = compute_trade_excursion(trade(bars, entry=at(11, 20), exit_=at(12, 35),
                                           exit_ref="1008"))
        self.assertEqual(ex.exit_elapsed_min, 15)
        self.assertEqual(ex.snapshots[10].r_r, Decimal("0.2"))   # LOCF=11:20終値1002
        self.assertEqual(ex.snapshots[15].r_r, Decimal("0.8"))   # 実現損益で固定
        self.assertEqual(ex.snapshots[15].mfe_strict_r, Decimal("1"))


class TestLocfAndSnapshots(unittest.TestCase):
    def test_missing_bars_use_locf(self):
        # 退行検知: 欠落分を0埋め/補間すると tau 評価損益が LOCF と乖離して赤になる
        bars = [bar(9, 16, 1000, 1004, 999, 1003),
                bar(9, 40, 1003, 1006, 1001, 1005)]
        ex = compute_trade_excursion(trade(bars, exit_=at(9, 40), exit_ref="1005"))
        # tau=10 (09:26) 時点の実在バーは 09:16 のみ -> 終値1003で評価
        self.assertEqual(ex.snapshots[10].r_r, Decimal("0.3"))
        self.assertEqual(ex.snapshots[10].mfe_strict_r, Decimal("0.4"))

    def test_cohorts_split(self):
        # 退行検知: 保有継続コホートに決済済み玉が混ざると D1 の2表が壊れて赤になる
        short = trade([bar(9, 16, 1000, 1004, 999, 1003)], exit_=at(9, 20),
                      exit_ref="1003")
        long = trade([bar(9, 16, 1000, 1004, 999, 1003),
                      bar(10, 0, 1003, 1009, 1002, 1008)], exit_=at(10, 0),
                     exit_ref="1008")
        rep = compute_mfe_mae_report([short, long])
        self.assertEqual(rep.d1[30]["all_entries"].n, 2)
        self.assertEqual(rep.d1[30]["still_holding"].n, 1)
        self.assertFalse(rep.trades[0].snapshots[30].still_holding)
        self.assertTrue(rep.trades[1].snapshots[5].still_holding)


class TestStopFirst(unittest.TestCase):
    def test_ambiguous_bar_strict_vs_optimistic(self):
        # 退行検知: Stop-First を外すと曖昧バーの高値が strict に混入して赤になる
        bars = [bar(9, 16, 1000, 1002, 999, 1001),
                bar(9, 17, 1001, 1030, 985, 990),   # low<=stop かつ high>entry = 曖昧
                bar(9, 18, 990, 1040, 988, 995)]    # strict は以降も累積しない
        ex = compute_trade_excursion(trade(bars, exit_=at(9, 18), exit_ref="995"))
        self.assertTrue(ex.ambiguous)
        self.assertEqual(ex.mfe_strict_r, Decimal("0.2"))
        self.assertEqual(ex.mfe_optimistic_r, Decimal("4"))
        self.assertEqual(ex.mae_r, Decimal("1.5"))

    def test_no_ambiguity_when_high_below_entry(self):
        # 退行検知: ストップ到達だけのバーを曖昧扱いするとフラグ率が膨らんで赤になる
        bars = [bar(9, 16, 995, 999, 985, 990)]
        ex = compute_trade_excursion(trade(bars, exit_=at(9, 16), exit_ref="990"))
        self.assertFalse(ex.ambiguous)
        self.assertEqual(ex.mfe_strict_r, Decimal("0"))


class TestD2D3(unittest.TestCase):
    def test_arrival_order_same_bar(self):
        # 退行検知: 同一足で MFE/MAE 両極値が出た場合を先行扱いすると赤になる
        bars = [bar(9, 16, 1000, 1020, 980, 1005),
                bar(9, 30, 1005, 1010, 995, 1008)]
        ex = compute_trade_excursion(trade(bars, exit_=at(9, 30), exit_ref="1008",
                                           stop="970"))
        self.assertEqual(ex.arrival_order, "same_bar_ambiguous")
        self.assertEqual(ex.arrival_mfe_min, 0)
        self.assertEqual(ex.arrival_mae_min, 0)

    def test_arrival_order_mfe_first(self):
        # 退行検知: 到達時刻の比較が逆転すると順序比率が壊れて赤になる
        bars = [bar(9, 16, 1000, 1020, 999, 1015),
                bar(9, 30, 1015, 1016, 980, 1000)]
        ex = compute_trade_excursion(trade(bars, exit_=at(9, 30), exit_ref="1000"))
        self.assertEqual(ex.arrival_order, "mfe_first")
        self.assertEqual(ex.arrival_mfe_min, 0)
        self.assertEqual(ex.arrival_mae_min, 14)

    def test_eta_subset_and_giveback(self):
        # 退行検知: eta を MFE<0.5R にも計算するとゼロ除算回避の規約が壊れて赤になる
        rich = trade([bar(9, 16, 1000, 1020, 999, 1015)], exit_=at(9, 16),
                     exit_ref="1010")
        poor = trade([bar(9, 16, 1000, 1002, 999, 1001)], exit_=at(9, 16),
                     exit_ref="1001")
        rep = compute_mfe_mae_report([rich, poor])
        self.assertEqual(rep.trades[0].eta, Decimal("0.5"))  # 実現1R / MFE2R
        self.assertIsNone(rep.trades[1].eta)                  # MFE 0.2R < 0.5R
        self.assertEqual(rep.d3_eta_n, 1)
        self.assertEqual(rep.trades[0].giveback_r, Decimal("1"))

    def test_zero_mfe_trade_is_safe(self):
        # 退行検知: MFE=0 トレードで除算すると ZeroDivisionError で赤になる
        flat = trade([bar(9, 16, 1000, 1000, 995, 998)], exit_=at(9, 16),
                     exit_ref="998")
        rep = compute_mfe_mae_report([flat])
        self.assertEqual(rep.trades[0].mfe_strict_r, Decimal("0"))
        self.assertIsNone(rep.trades[0].eta)
        self.assertEqual(rep.trades[0].giveback_r, Decimal("0.2"))
        self.assertEqual(rep.d3_eta_n, 0)
        self.assertIsNone(rep.d3_eta_mean)

    def test_empty_report_does_not_fabricate(self):
        # 退行検知: 0件レポートで分位や比率を捏造すると赤になる
        rep = compute_mfe_mae_report([])
        self.assertEqual(rep.n_trades, 0)
        self.assertIsNone(rep.ambiguous_flag_rate)
        self.assertIsNone(rep.d1[5]["all_entries"].mfe_strict_r[50])
        self.assertIsNone(rep.d2_order_ratios["mfe_first"])


class TestFailClosed(unittest.TestCase):
    def test_invalid_inputs_rejected(self):
        # 退行検知: stop>=entry や逆順バーを受け付けると R 正規化が壊れて赤になる
        with self.assertRaises(ValueError):
            trade([bar(9, 16, 1000, 1001, 999, 1000)], stop="1000")
        with self.assertRaises(ValueError):
            trade([bar(9, 17, 1000, 1001, 999, 1000),
                   bar(9, 16, 1000, 1001, 999, 1000)])
        with self.assertRaises(ValueError):
            trade([bar(9, 16, 1000, 999, 1001, 1000)])  # OHLC矛盾


if __name__ == "__main__":
    unittest.main()
