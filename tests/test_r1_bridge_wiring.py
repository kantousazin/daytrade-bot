"""R-1追補2: 日跨ぎ分割調整ブリッジの消費側配線 (natr_filter / imp1_filter).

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

from daytrade_bot.imp1_filter import compute_rvol_map  # noqa: E402
from daytrade_bot.natr_filter import DailyBar, natr14  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CODE = "11111"
TRADE_DATE = date(2026, 1, 20)


def _split_daily_bars() -> list[DailyBar]:
    """16本: 前半9本は分割前 (H210/L190/C200)、10本目が1:2分割日
    (AdjFactor=0.5, H105/L95/C100)、残りは分割後スケール。"""
    bars: list[DailyBar] = []
    base = date(2025, 12, 22)
    for i in range(16):
        d = base + timedelta(days=i)
        if i < 9:
            bars.append(DailyBar(day=d, high=Decimal("210"), low=Decimal("190"),
                                 close=Decimal("200")))
        elif i == 9:
            bars.append(DailyBar(day=d, high=Decimal("105"), low=Decimal("95"),
                                 close=Decimal("100"), adj_factor=Decimal("0.5")))
        else:
            bars.append(DailyBar(day=d, high=Decimal("105"), low=Decimal("95"),
                                 close=Decimal("100")))
    return bars


def _window_bars(day: date, v: int) -> list[MinuteBar]:
    out = []
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    for i in range(15):
        ts = base + timedelta(minutes=i)
        out.append(MinuteBar(ts=ts, open=Decimal("1000"), high=Decimal("1010"),
                             low=Decimal("990"), close=Decimal("1000"), volume=v))
    return out


class TestNatrBridge(unittest.TestCase):
    def test_split_bridged_natr_matches_post_split_scale(self):
        # 退行検知: ブリッジを外すと分割跨ぎ TR が105へ膨らみ NATR が 0.1 からずれる
        value = natr14(_split_daily_bars(), TRADE_DATE)
        self.assertEqual(value, Decimal("0.1"))

    def test_no_factor_matches_unbridged(self):
        # 退行検知: adj_factor 既定1の経路が従来計算とずれる (全バー同一値なら TR=幅)
        bars = [DailyBar(day=date(2025, 12, 22) + timedelta(days=i),
                         high=Decimal("110"), low=Decimal("90"),
                         close=Decimal("100")) for i in range(16)]
        self.assertEqual(natr14(bars, TRADE_DATE), Decimal("0.2"))

    def test_trade_date_factor_not_referenced(self):
        # 退行検知: 当日バーの係数・価格を参照すると先読みになり値が変わる
        bars = _split_daily_bars()
        poisoned = bars + [DailyBar(day=TRADE_DATE, high=Decimal("9999"),
                                    low=Decimal("9000"), close=Decimal("9500"),
                                    adj_factor=Decimal("0.1"))]
        self.assertEqual(natr14(poisoned, TRADE_DATE), Decimal("0.1"))

    def test_invalid_adj_factor_rejected(self):
        # 退行検知: 不正な係数 (0・負) を fail-closed で弾かなくなる
        with self.assertRaises(ValueError):
            DailyBar(day=date(2026, 1, 1), high=Decimal("10"), low=Decimal("9"),
                     close=Decimal("10"), adj_factor=Decimal("0"))


class TestRvolBridge(unittest.TestCase):
    def test_rvol_with_split_scale_undistorted(self):
        # 退行検知: 過去出来高を scale で割らないと分割前の小さい出来高で分母が半分になり RVOL が2倍に歪む
        today = _window_bars(date(2026, 1, 5), v=200)
        past = _window_bars(date(2026, 1, 2), v=100)  # 分割前: 株数スケールは半分
        result = compute_rvol_map({CODE: today}, [{CODE: past}], 15,
                                  past_day_scales=[{CODE: Decimal("0.5")}])
        # 過去累積 1500 / 0.5 = 3000、当日累積 3000 → RVOL = 1
        self.assertEqual(result[CODE], Decimal("1"))

    def test_rvol_without_scales_unchanged(self):
        # 退行検知: scales 未指定の従来経路が変わる
        today = _window_bars(date(2026, 1, 5), v=200)
        past = _window_bars(date(2026, 1, 2), v=100)
        result = compute_rvol_map({CODE: today}, [{CODE: past}], 15)
        self.assertEqual(result[CODE], Decimal("2"))

    def test_invalid_scale_rejected(self):
        # 退行検知: 不正な scale (0) を fail-closed で弾かなくなる
        today = _window_bars(date(2026, 1, 5), v=200)
        past = _window_bars(date(2026, 1, 2), v=100)
        with self.assertRaises(ValueError):
            compute_rvol_map({CODE: today}, [{CODE: past}], 15,
                             past_day_scales=[{CODE: Decimal("0")}])

    def test_scale_length_mismatch_rejected(self):
        # 退行検知: scales と過去日列の長さ不一致を黙って進めるようになる
        today = _window_bars(date(2026, 1, 5), v=200)
        past = _window_bars(date(2026, 1, 2), v=100)
        with self.assertRaises(ValueError):
            compute_rvol_map({CODE: today}, [{CODE: past}], 15,
                             past_day_scales=[])


if __name__ == "__main__":
    unittest.main()
