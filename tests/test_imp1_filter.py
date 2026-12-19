"""IMP-1 フィルター (imp1_filter.py + replay 組み込み) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
前提は test_replay.py と同じ価格帯・レンジ (H=1010/L=990/stop=1000)。
陽線窓は窓内最後のバーの close=1005 とし range_close(1005) > range_open(1000)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.config import CostConfig  # noqa: E402,F401
from daytrade_bot.imp1_filter import compute_rvol_map, imp1_allows  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
PAST1 = date(2026, 11, 27)
PAST2 = date(2026, 11, 30)
CODE = "11111"


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def window_bars(day: date, *, bullish: bool, v: int = 100) -> list[MinuteBar]:
    out = []
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    for i in range(15):
        ts = base + timedelta(minutes=i)
        close = Decimal("1005") if (bullish and i == 14) else Decimal("1000")
        out.append(MinuteBar(ts=ts, open=Decimal("1000"), high=Decimal("1010"),
                             low=Decimal("990"), close=close, volume=v))
    return out


def trade_bars(day: date, *, bullish: bool) -> list[MinuteBar]:
    return window_bars(day, bullish=bullish) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),   # ブレイク確定足
        bar(day, 9, 16, 1030, 1035, 1028, 1032),        # 約定足
        bar(day, 15, 20, 1040, 1042, 1038, 1040),       # 強制決済足
    ]


def run(days, engine_cfg):
    return run_historical_replay(
        days,
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=engine_cfg)


def imp1_engine(**kw) -> EngineConfig:
    kw.setdefault("volume_participation_rate", None)
    kw.setdefault("apply_imp1_filter", True)
    kw.setdefault("imp1_rvol_threshold", Decimal("1.5"))
    return EngineConfig(**kw)


def day_input(day: date, bars_by_code, rvol_by_code=None) -> DayInput:
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: Decimal("1000") for c in bars_by_code},
                    rvol_by_code=rvol_by_code or {})


class TestImp1Allows(unittest.TestCase):
    def test_allows_only_bullish_and_rvol_at_or_above_threshold(self):
        # 退行: 陽線でない/RVOL欠落/未満を通すとフィルターが無効化して赤
        self.assertFalse(imp1_allows(False, Decimal("9"), Decimal("1.5")))
        self.assertFalse(imp1_allows(True, None, Decimal("1.5")))
        self.assertFalse(imp1_allows(True, Decimal("1.49"), Decimal("1.5")))
        self.assertTrue(imp1_allows(True, Decimal("1.5"), Decimal("1.5")))
        self.assertTrue(imp1_allows(True, Decimal("2"), Decimal("1.5")))

    def test_nonpositive_threshold_raises(self):
        # 退行: 閾値0以下を許すと全銘柄が通過してしまうため赤
        with self.assertRaises(ValueError):
            imp1_allows(True, Decimal("2"), Decimal("0"))


class TestComputeRvolMap(unittest.TestCase):
    def test_rvol_is_today_over_past_average(self):
        # 退行: 分母を過去平均でなく合計や当日値で計算すると RVOL がずれて赤
        today = {CODE: window_bars(DAY1, bullish=True, v=200)}
        past = [{CODE: window_bars(PAST1, bullish=True, v=100)},
                {CODE: window_bars(PAST2, bullish=True, v=300)}]
        result = compute_rvol_map(today, past, 15)
        # 当日累積 200*15=3000、過去平均 (1500+4500)/2=3000 → RVOL=1
        self.assertEqual(result[CODE], Decimal("1"))

    def test_no_past_days_gives_none(self):
        # 退行: 過去日なしで数値を捏造すると fail-closed が崩れて赤
        today = {CODE: window_bars(DAY1, bullish=True, v=200)}
        self.assertIsNone(compute_rvol_map(today, [], 15)[CODE])


class TestReplayImp1(unittest.TestCase):
    def test_default_off_trades_even_without_bullish_window(self):
        # 退行: 既定OFFで陽線条件が効いてしまうと従来挙動が壊れて赤
        res = run([day_input(DAY1, {CODE: trade_bars(DAY1, bullish=False)})],
                  EngineConfig(volume_participation_rate=None))
        self.assertEqual(len(res.trades), 1)

    def test_on_not_bullish_blocks_and_records_once(self):
        # 退行: 陽線でない窓のブレイクを通す/理由を毎分重複記録すると赤
        res = run([day_input(DAY1, {CODE: trade_bars(DAY1, bullish=False)},
                             {CODE: Decimal("9")})], imp1_engine())
        self.assertEqual(res.trades, ())
        self.assertEqual(res.rejected_counts.get("not_bullish_imp1"), 1)

    def test_on_missing_rvol_is_fail_closed(self):
        # 退行: RVOL未供給で通すと PiT データなしに発火して赤
        res = run([day_input(DAY1, {CODE: trade_bars(DAY1, bullish=True)})],
                  imp1_engine())
        self.assertEqual(res.trades, ())
        self.assertEqual(res.rejected_counts.get("rvol_missing_imp1"), 1)

    def test_on_rvol_below_threshold_blocks(self):
        # 退行: 閾値未満のRVOLを通すとフィルターの意味がなくなり赤
        res = run([day_input(DAY1, {CODE: trade_bars(DAY1, bullish=True)},
                             {CODE: Decimal("1.4")})], imp1_engine())
        self.assertEqual(res.trades, ())
        self.assertEqual(res.rejected_counts.get("rvol_below_threshold_imp1"), 1)

    def test_on_rvol_at_threshold_trades(self):
        # 退行: 閾値ちょうど (>=) を弾くと境界仕様がずれて赤
        res = run([day_input(DAY1, {CODE: trade_bars(DAY1, bullish=True)},
                             {CODE: Decimal("1.5")})], imp1_engine())
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].code, CODE)

    def test_on_with_take_profit_rr_raises(self):
        # 退行: IMP-1で固定利確を併用できると廃止規約が崩れて赤
        with self.assertRaises(ValueError):
            imp1_engine(take_profit_rr=Decimal("2"))

    def test_rvol_priority_over_code_order(self):
        # 退行: 同時ブレイクでコード順に枠を埋めると RVOL順割当が崩れて赤
        codes = ["11111", "22222", "33333"]
        bars = {c: trade_bars(DAY1, bullish=True) for c in codes}
        rvol = {"11111": Decimal("2"), "22222": Decimal("5"),
                "33333": Decimal("3")}
        res = run([day_input(DAY1, bars, rvol)], imp1_engine())
        traded = sorted(t.code for t in res.trades)
        # Npos=2 のため RVOL 上位2件 (22222, 33333) のみが約定する
        self.assertEqual(traded, ["22222", "33333"])


if __name__ == "__main__":
    unittest.main()
