"""CM-2: 最小ストップ幅フロア (max(2x往復コストM1, 20bps) 未満を約定前スキップ) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
前提: 価格帯1000円前後 (呼値=1円・その他区分), CostConfig 既定 (片道 = max(1x2, pricex0.0005) = 2円)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.backtester import CostModel  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    min_stop_width_required, passes_min_stop_width, roundtrip_cost_m1,
    run_historical_replay, stop_width_cost_ratio,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
CODE = "11111"
CODE_B = "22222"


def bar(day, hh, mm, o, h, l, c, v=100):
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
                     close=Decimal(str(c)), volume=v)


def range_bars(day, high=1010, low=990, mid="1000"):
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal(mid),
                      high=Decimal(str(high)), low=Decimal(str(low)),
                      close=Decimal(mid), volume=100) for i in range(15)]


def run(days, **kw):
    kw.setdefault("math_cfg", G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6))
    kw.setdefault("locked", LockedSizingParams(r_trade=Decimal("2500"),
                                               alpha_stop_p75=Decimal("0.02"),
                                               p_max=Decimal("1250")))
    kw.setdefault("engine_cfg", EngineConfig(volume_participation_rate=None))
    return run_historical_replay(days, **kw)


def day_input(day, bars_by_code):
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: Decimal("1000") for c in bars_by_code})


class TestHelpers(unittest.TestCase):
    def setUp(self):
        self.cm = CostModel()

    def test_roundtrip_and_required_standard(self):
        # 赤になる退行: 往復コストが片道のみで計算され required が半分になると赤
        entry, stop = Decimal("1020"), Decimal("1000")
        self.assertEqual(roundtrip_cost_m1(self.cm, entry, stop), Decimal("4"))
        self.assertEqual(min_stop_width_required(self.cm, entry, stop), Decimal("8"))
        self.assertTrue(passes_min_stop_width(self.cm, entry, stop))
        self.assertEqual(stop_width_cost_ratio(self.cm, entry, stop), Decimal("0.2"))

    def test_narrow_width_fails_and_equality_passes(self):
        # 赤になる退行: 未満ではなく以下をスキップする等、境界条件がずれると赤
        self.assertFalse(passes_min_stop_width(self.cm, Decimal("1020"), Decimal("1015")))
        # width=8, roundtrip=4, required=max(8, 2.016)=8 で等しい場合は通過
        self.assertTrue(passes_min_stop_width(self.cm, Decimal("1008"), Decimal("1000")))

    def test_bps_floor_dominates_when_tick_costs_tiny(self):
        # 赤になる退行: 20bpsフロア項が落ち、細かい呼値帯で required が 1.592 まで下がると赤
        # TOPIX500・800円: 片道 = max(0.1x2, 800x0.0005)=0.4。stop=792 では片道 max(0.2, 0.396)=0.396
        # 2x往復 = 1.592 < 800x0.0020 = 1.6 なのでフロアが支配する
        req = min_stop_width_required(self.cm, Decimal("800"), Decimal("792"),
                                      is_topix500=True)
        self.assertEqual(req, Decimal("1.6"))

    def test_cost_multiplier_doubles_required(self):
        # 赤になる退行: cost_multiplier が往復コストに伝播せずコスト2倍モードでガードが緩むと赤
        cm2 = CostModel(CostConfig(cost_multiplier=Decimal("2")))
        entry, stop = Decimal("1020"), Decimal("1000")
        self.assertEqual(roundtrip_cost_m1(cm2, entry, stop), Decimal("8"))
        self.assertEqual(min_stop_width_required(cm2, entry, stop), Decimal("16"))

    def test_ratio_rejects_nonpositive_width(self):
        # 赤になる退行: ストップ幅0以下で ZeroDivision や負の比率が素通りすると赤
        with self.assertRaises(ValueError):
            stop_width_cost_ratio(self.cm, Decimal("1000"), Decimal("1000"))


class TestReplayGuard(unittest.TestCase):
    def test_narrow_signal_skipped_and_counted(self):
        # 赤になる退行: CM-2ガードが外れ狭いストップ幅のシグナルが約定すると赤
        # レンジ H=1018/L=1016 → stop=1017。ブレイク close=1019 で幅=2 < required=8
        bars = range_bars(DAY1, high=1018, low=1016, mid="1017") + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1019, 200),
            bar(DAY1, 15, 20, 1040, 1042, 1038, 1040, 100),
        ]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(res.trades, ())
        self.assertEqual(res.rejected_counts.get("min_stop_width_cm2"), 1)
        self.assertEqual(res.min_stop_width_skip_count, 1)
        self.assertEqual(res.min_stop_width_skip_ratio, Decimal("1"))

    def test_wide_signal_fills_and_cost_ratio_within_half(self):
        # 赤になる退行: 広いストップ幅まで誤ってスキップする、または約定の1Rコスト比率が50%を超えると赤
        bars = range_bars(DAY1) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 200),
            bar(DAY1, 9, 16, 1030, 1035, 1028, 1032),
            bar(DAY1, 15, 20, 1040, 1042, 1038, 1040),
        ]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.min_stop_width_skip_count, 0)
        self.assertEqual(res.min_stop_width_skip_ratio, Decimal("0"))
        t = res.trades[0]
        # シグナル時点の entry_ref=1020 / stop=1000 (レンジ 1010-0.5x20)
        ratio = stop_width_cost_ratio(CostModel(), Decimal("1020"), Decimal("1000"))
        self.assertLessEqual(ratio, Decimal("0.5"))
        self.assertEqual(t.entry_ref, Decimal("1030"))

    def test_mixed_signals_ratio_half(self):
        # 赤になる退行: スキップ比率の分母が約定件数だけになり診断比率がずれると赤
        wide = range_bars(DAY1) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 200),
            bar(DAY1, 9, 16, 1030, 1035, 1028, 1032),
            bar(DAY1, 15, 20, 1040, 1042, 1038, 1040),
        ]
        narrow = range_bars(DAY1, high=1018, low=1016, mid="1017") + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1019, 200),
            bar(DAY1, 15, 20, 1040, 1042, 1038, 1040, 100),
        ]
        res = run([day_input(DAY1, {CODE: wide, CODE_B: narrow})])
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].code, CODE)
        self.assertEqual(res.min_stop_width_skip_count, 1)
        self.assertEqual(res.min_stop_width_skip_ratio, Decimal("0.5"))


if __name__ == "__main__":
    unittest.main()
