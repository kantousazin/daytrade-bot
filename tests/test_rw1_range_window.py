"""RW-1 (ORB レンジ計測窓とブレイク確定定義) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.g1_runner import sensitivity_variants  # noqa: E402
from daytrade_bot.range_window import (  # noqa: E402
    breakout_fires, compute_rvol, cumulative_volume_until, extract_opening_window,
    perturbed_range_minutes,
)
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 12, 1)
PAST1 = date(2026, 11, 27)
PAST2 = date(2026, 11, 30)


def mk(day: date, hh: int, mm: int, o=1000, h=1010, l=990, c=1000, v: int = 100) -> MinuteBar:
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
                     close=Decimal(str(c)), volume=v)


def minutes(day: date, start: time, end: time, v_before=100, split: time | None = None,
            v_after=100) -> list[MinuteBar]:
    """[start, end] の連続1分足。split 以降は出来高 v_after。"""
    out = []
    t = datetime.combine(day, start, tzinfo=JST)
    last = datetime.combine(day, end, tzinfo=JST)
    while t <= last:
        v = v_after if split is not None and t.time() >= split else v_before
        out.append(mk(day, t.hour, t.minute, v=v))
        t += timedelta(minutes=1)
    return out


def bullish_window():
    # 窓 [09:00, 09:15): open=1000 (最初), close=1005 (最後), high=1010
    bars = [mk(DAY, 9, 0, o=1000, c=1001)] + [mk(DAY, 9, m) for m in range(1, 14)] \
        + [mk(DAY, 9, 14, o=1003, c=1005)]
    return extract_opening_window(bars, 15)


class TestBreakoutDefinition(unittest.TestCase):
    def test_close_equal_range_high_does_not_fire(self):
        # 退行: ブレイク判定が Close>=High (タッチ発火) やバッファ付きに変わると赤
        w = bullish_window()
        self.assertTrue(w.is_bullish)
        self.assertEqual(w.high, Decimal("1010"))
        self.assertFalse(breakout_fires(w, mk(DAY, 9, 15, o=1005, h=1012, l=1004, c=1010)))
        self.assertTrue(breakout_fires(w, mk(DAY, 9, 15, o=1005, h=1012, l=1004, c=1011)))

    def test_flat_range_close_equal_open_is_not_bullish(self):
        # 退行: 陽線判定が Range_Close>=Range_Open (同値で発火) に変わると赤
        flat = extract_opening_window(
            [mk(DAY, 9, m, o=1000, c=1000) for m in range(15)], 15)
        self.assertEqual(flat.range_open, flat.range_close)
        self.assertFalse(flat.is_bullish)
        self.assertFalse(breakout_fires(flat, mk(DAY, 9, 15, o=1011, h=1030, l=1011, c=1020)))
        w = bullish_window()
        self.assertTrue(w.range_close > w.range_open)
        self.assertTrue(breakout_fires(w, mk(DAY, 9, 15, o=1011, h=1030, l=1011, c=1020)))


class TestPerturbation(unittest.TestCase):
    def test_perturbed_range_minutes_rounding(self):
        # 退行: range_minutes 摂動の丸め規則 (max(1,round(W*0.8))/round(W*1.2)) がずれると赤
        self.assertEqual(perturbed_range_minutes(15), (12, 15, 18))
        self.assertEqual(perturbed_range_minutes(5), (4, 5, 6))
        self.assertEqual(perturbed_range_minutes(30), (24, 30, 36))
        with self.assertRaises(ValueError):
            perturbed_range_minutes(0)

    def test_g1_sensitivity_variants_range_minutes(self):
        # 退行: g1_runner.sensitivity_variants の range_minutes 摂動が 12/15/18 から変わると赤
        rms = {p.range_minutes for p in sensitivity_variants(OrbParams(range_minutes=15))}
        self.assertEqual(rms, {12, 15, 18})
        self.assertEqual(rms, set(perturbed_range_minutes(15)))


class TestWindowExtraction(unittest.TestCase):
    def test_sparse_bars_use_wall_clock_not_row_slice(self):
        # 退行: 窓抽出が行数スライス (先頭W本) に戻り t_end 以降のバーが混入すると赤
        times = [(9, 20), (9, 0), (9, 2), (9, 5), (9, 9), (9, 14), (9, 15)]  # 未ソート
        bars = [mk(DAY, hh, mm, v=10 * (i + 1)) for i, (hh, mm) in enumerate(times)]
        bars[6] = mk(DAY, 9, 15, h=2000, v=99999)   # t_end ちょうど = 窓外
        w = extract_opening_window(bars, 15)
        self.assertEqual(w.t_open, datetime.combine(DAY, time(9, 0), tzinfo=JST))
        self.assertEqual(w.t_end, datetime.combine(DAY, time(9, 15), tzinfo=JST))
        self.assertEqual([b.ts.time() for b in w.bars],
                         [time(9, 0), time(9, 2), time(9, 5), time(9, 9), time(9, 14)])
        self.assertEqual(w.high, Decimal("1010"))
        self.assertEqual(w.cumulative_volume, 20 + 30 + 40 + 50 + 60)

    def test_t_end_after_1130_is_excluded(self):
        # 退行: t_open+W>11:30 の日を対象外にせず窓を成立させると赤 (境界 11:30 ちょうどは成立)
        self.assertIsNone(extract_opening_window(
            minutes(DAY, time(11, 20), time(11, 30)), 15))
        ok = extract_opening_window(minutes(DAY, time(11, 15), time(11, 30)), 15)
        self.assertIsNotNone(ok)
        self.assertEqual(ok.t_end, datetime.combine(DAY, time(11, 30), tzinfo=JST))


class TestRvol(unittest.TestCase):
    def test_shifted_open_rvol_uses_0900_to_t_end_cumulative(self):
        # 退行: t_open=09:12 の日に RVOL の分母が過去日の [09:00, t_end=09:27) 以外
        # (09:27 以降を含む・09:00+W で切る・t_open 起点で切る) を参照すると赤
        today = minutes(DAY, time(9, 12), time(9, 40), v_before=100)
        past_huge = [minutes(PAST1, time(9, 0), time(9, 40), v_before=10,
                             split=time(9, 27), v_after=1_000_000),
                     minutes(PAST2, time(9, 0), time(9, 40), v_before=20,
                             split=time(9, 27), v_after=5_000_000)]
        past_zero_after = [minutes(PAST1, time(9, 0), time(9, 40), v_before=10,
                                   split=time(9, 27), v_after=0),
                           minutes(PAST2, time(9, 0), time(9, 40), v_before=20,
                                   split=time(9, 27), v_after=0)]
        t_end = datetime.combine(DAY, time(9, 27), tzinfo=JST)
        self.assertEqual(cumulative_volume_until(past_huge[0], t_end), 27 * 10)
        # 手計算: 分子 = 09:12..09:26 の15本 x100 = 1500、分母 = (270 + 540) / 2 = 405
        expected = Decimal(1500) / Decimal(405)
        self.assertEqual(compute_rvol(today, past_huge, 15), expected)
        self.assertEqual(compute_rvol(today, past_zero_after, 15), expected)

    def test_zero_denominator_or_no_past_days_is_none(self):
        # 退行: 過去平均分母0 や過去日なしで RVOL を返す (ZeroDivision や発火) と赤
        today = minutes(DAY, time(9, 0), time(9, 30), v_before=100)
        past_zero = [minutes(PAST1, time(9, 0), time(9, 14), v_before=0)
                     + minutes(PAST1, time(9, 15), time(9, 30), v_before=500),
                     minutes(PAST2, time(9, 0), time(9, 30), v_before=0)]
        self.assertIsNone(compute_rvol(today, past_zero, 15))
        self.assertIsNone(compute_rvol(today, [], 15))

    def test_normal_day_rvol_matches_legacy_definition(self):
        # 退行: 通常日 (t_open=09:00) の RVOL が従来定義 [09:00,09:15) 累積同士の比と一致しないと赤
        today = minutes(DAY, time(9, 0), time(9, 30), v_before=200)
        past = [minutes(PAST1, time(9, 0), time(9, 30), v_before=100,
                        split=time(9, 15), v_after=9999),
                minutes(PAST2, time(9, 0), time(9, 30), v_before=50,
                        split=time(9, 15), v_after=9999)]
        # 手計算: 分子 = 15 x 200 = 3000、分母 = (1500 + 750) / 2 = 1125
        self.assertEqual(compute_rvol(today, past, 15), Decimal(3000) / Decimal(1125))
        self.assertEqual(extract_opening_window(today, 15).t_open,
                         datetime.combine(DAY, time(9, 0), tzinfo=JST))


if __name__ == "__main__":
    unittest.main()
