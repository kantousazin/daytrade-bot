"""TS-3 Stage2構造診断 (D4〜D6) のテスト。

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

from daytrade_bot.mfe_mae import TradePathInput
from daytrade_bot.strategy_orb import MinuteBar
from daytrade_bot.ts3_structural import (
    MissedSignalInput, compute_d4_report, compute_d5_report,
    compute_d6_report, compute_lunch_gap, compute_phase_contribution,
    compute_stagnation, compute_ts3_report, is_stagnant_at,
)

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 6, 1)


def bar(hh: int, mm: int, o, h, l, c, v: int = 1000) -> MinuteBar:
    return MinuteBar(ts=datetime.combine(DAY, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def at(hh: int, mm: int) -> datetime:
    return datetime.combine(DAY, time(hh, mm), tzinfo=JST)


def trade(bars, entry=at(10, 0), exit_=at(15, 20), entry_ref="1000",
          exit_ref="1010", stop="990") -> TradePathInput:
    return TradePathInput(code="7203", trading_date=DAY, entry_time=entry,
                          exit_time=exit_, entry_ref=Decimal(entry_ref),
                          exit_ref=Decimal(exit_ref), stop_price=Decimal(stop),
                          bars=bars)


def lunch_bars(pm_open="1005", am_close="1002"):
    pm = Decimal(pm_open)
    return [bar(10, 0, 1000, 1004, 999, 1001),
            bar(11, 30, 1001, 1003, 1000, am_close),
            bar(12, 30, pm, max(pm, Decimal("1005")) + 1,
                min(pm, Decimal("1005")) - 1, 1005),
            bar(14, 0, 1005, 1007, 1004, 1006),
            bar(15, 20, 1006, 1010, 1005, 1010)]


class TestD4LunchGap(unittest.TestCase):
    def test_gap_and_no_penetration(self):
        # 退行検知: ギャップ基準を前場始値等に変えると gap=pm_open-am_close と乖離して赤になる
        g = compute_lunch_gap(trade(lunch_bars()))
        self.assertIsNotNone(g)
        self.assertEqual(g.gap_price, Decimal("3"))  # 1005-1002
        self.assertEqual(g.gap_r, Decimal("0.3"))
        self.assertFalse(g.stop_penetrated)
        self.assertEqual(g.excess_loss_r, Decimal("0"))

    def test_stop_penetration_counted(self):
        # 退行検知: 貫通判定を <= や終値基準に変えると頻度と超過損失が壊れて赤になる
        rep = compute_d4_report([trade(lunch_bars(pm_open="985"))])
        self.assertEqual(rep.penetration_count, 1)
        self.assertEqual(rep.penetration_ratio, Decimal("1"))
        g = rep.gaps[0]
        self.assertTrue(g.stop_penetrated)
        self.assertEqual(g.excess_loss_r, Decimal("0.5"))  # (990-985)/10
        self.assertEqual(rep.excess_loss_r_max, Decimal("0.5"))

    def test_non_crossing_trade_excluded(self):
        # 退行検知: 午前中で決済した玉を D4 対象に含めると n が膨らんで赤になる
        morning = trade([bar(10, 0, 1000, 1004, 999, 1003)], exit_=at(11, 0),
                        exit_ref="1003")
        rep = compute_d4_report([morning])
        self.assertEqual(rep.n_trades, 0)
        self.assertIsNone(rep.penetration_ratio)
        self.assertIsNone(rep.gap_r_quantiles[50])


class TestD5Stagnation(unittest.TestCase):
    def _stagnant_trade(self):
        bars = [bar(9, 30, 1000, 1002, 999, 1000),
                bar(10, 0, 1000, 1002, 998, 1001),   # tau=30, r=0.1R 膠着
                bar(10, 30, 1001, 1003, 999, 1001),  # tau=60, r=0.1R 膠着
                bar(11, 0, 1001, 1015, 1000, 1012)]  # tau=90, r=1.2R 非膠着
        return trade(bars, entry=at(9, 30), exit_=at(11, 0), exit_ref="1012")

    def test_stagnation_ratio(self):
        # 退行検知: tau 起点をエントリー時刻でなく 9:00 にすると適格分数が壊れて赤になる
        s = compute_stagnation(self._stagnant_trade())
        self.assertEqual(s.eligible_minutes, 3)
        self.assertEqual(s.stagnant_minutes, 2)
        self.assertEqual(s.ratio, Decimal(2) / Decimal(3))

    def test_missed_signal_attributed_only_when_stagnant(self):
        # 退行検知: 膠着玉の有無を区別せず数えると見送り件数が水増しされて赤になる
        t = self._stagnant_trade()
        during = MissedSignalInput(code="9999", signal_time=at(10, 15),
                                   heat_limit_reached=True)
        after_move = MissedSignalInput(code="8888", signal_time=at(11, 0),
                                       heat_limit_reached=True)
        not_heat = MissedSignalInput(code="7777", signal_time=at(10, 15),
                                     heat_limit_reached=False)
        rep = compute_d5_report([t], [during, after_move, not_heat],
                                total_valid_signals=10)
        self.assertTrue(is_stagnant_at(t, at(10, 15)))
        self.assertEqual(rep.missed_total, 2)
        self.assertEqual(rep.missed_due_stagnation, 1)
        self.assertEqual(rep.missed_ratio, Decimal("0.1"))

    def test_total_valid_signals_validation(self):
        # 退行検知: 分母検証を外すと見送り総数を超える分母で比率が捏造されて赤になる
        with self.assertRaises(ValueError):
            compute_d5_report([], [MissedSignalInput(
                code="1", signal_time=at(10, 0), heat_limit_reached=True)],
                total_valid_signals=0)


class TestD6Phases(unittest.TestCase):
    def test_additive_identity(self):
        # 退行検知: フェーズ境界価格の取り違えで合計が実現粗利と一致しなくなると赤になる
        c = compute_phase_contribution(trade(lunch_bars()))
        self.assertIsNotNone(c)
        # p: 1000 ->(11:20 LOCF=11:30? no, 11:20以前の最終バー終値) ...
        self.assertEqual(sum(c.phase_prices), c.total_price)
        self.assertEqual(c.total_price, Decimal("10"))
        rep = compute_d6_report([trade(lunch_bars())])
        self.assertEqual(sum(rep.phase_sum_prices), rep.total_sum_price)

    def test_phase_values(self):
        # 退行検知: 後場初値を前場終値で代用するとフェーズ2寄与が消えて赤になる
        bars = [bar(10, 0, 1000, 1004, 999, 1001),
                bar(11, 20, 1001, 1003, 1000, 1002),
                bar(11, 30, 1002, 1003, 1001, 1003),
                bar(12, 30, 1006, 1007, 1004, 1005),
                bar(14, 0, 1005, 1008, 1004, 1008),
                bar(15, 20, 1008, 1011, 1006, 1010)]
        c = compute_phase_contribution(trade(bars))
        # p0=1000, p1=1002(11:20), p2=1006(pm open), p3=1008(14:00), p4=1010
        self.assertEqual(c.phase_prices,
                         (Decimal("2"), Decimal("4"), Decimal("2"), Decimal("2")))

    def test_afternoon_entry_excluded(self):
        # 退行検知: 11:20生存条件を外すと後場エントリーが D6 に混入して赤になる
        pm_trade = trade(lunch_bars(), entry=at(13, 0))
        self.assertIsNone(compute_phase_contribution(pm_trade))

    def test_exit_before_1120_excluded(self):
        # 退行検知: 11:20 前決済の玉を含めるとフェーズ分解の前提が壊れて赤になる
        early = trade([bar(10, 0, 1000, 1004, 999, 1003)], exit_=at(11, 0),
                      exit_ref="1003")
        self.assertIsNone(compute_phase_contribution(early))


class TestEmptyReport(unittest.TestCase):
    def test_zero_inputs_no_fabrication(self):
        # 退行検知: 0件時に 0 や空比率を捏造すると not_evaluated 規約違反で赤になる
        rep = compute_ts3_report([])
        self.assertEqual(rep.d4.n_trades, 0)
        self.assertIsNone(rep.d5.aggregate_ratio)
        self.assertIsNone(rep.d5.missed_ratio)
        self.assertEqual(rep.d6.n_trades, 0)
        self.assertEqual(rep.d6.total_sum_price, Decimal("0"))


if __name__ == "__main__":
    unittest.main()
