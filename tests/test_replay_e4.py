"""HistoricalReplay E4 エグジット変種 (タスク E-2) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
前提は test_replay.py と同一: レンジ H=1010/L=990、stop=1000、avg_volume=100。
E4 仕様: 11:20 新規停止＋未約定取消、保有玉は 11:20 以降の最初の実在バー
open で FORCE_CLOSE_1120、open がストップ以下なら STOP_LOSS (Stop-First)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
CODE = "11111"


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def range_bars(day: date) -> list[MinuteBar]:
    out = []
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    for i in range(15):
        ts = base + timedelta(minutes=i)
        out.append(MinuteBar(ts=ts, open=Decimal("1000"), high=Decimal("1010"),
                             low=Decimal("990"), close=Decimal("1000"), volume=100))
    return out


def breakout(day: date, hh: int = 9, mm: int = 15, close=1020, v: int = 200) -> MinuteBar:
    return bar(day, hh, mm, 1015, 1025, 1012, close, v)


def run(days, variant: str = "E4"):
    return run_historical_replay(
        days,
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None,
                                exit_variant=variant))


def day_input(day: date, bars_by_code) -> DayInput:
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: Decimal("1000") for c in bars_by_code})


def morning_entry_bars(day: date) -> list[MinuteBar]:
    """09:15 ブレイク → 09:16 約定 (open 1021) までの共通フィクスチャ。"""
    return range_bars(day) + [breakout(day),
                              bar(day, 9, 16, 1021, 1024, 1015, 1020)]


class TestE4Variant(unittest.TestCase):
    def test_e0_explicit_matches_legacy_force_close_1520(self):
        # 退行: E0 明示指定で 11:20 決済が混入し従来出力が変わると赤
        bars = morning_entry_bars(DAY1) + [
            bar(DAY1, 11, 20, 1030, 1032, 1028, 1030),
            bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
        res = run([day_input(DAY1, {CODE: bars})], variant="E0")
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1520)
        self.assertEqual(t.exit_time, datetime.combine(DAY1, time(15, 20), tzinfo=JST))

    def test_e4_force_closes_at_1120_bar_open(self):
        # 退行: E4 で 11:20 強制決済が発火せず昼休み・後場へ持ち越すと赤
        bars = morning_entry_bars(DAY1) + [
            bar(DAY1, 11, 20, 1030, 1032, 1028, 1030),
            bar(DAY1, 12, 30, 1050, 1052, 1048, 1050),
            bar(DAY1, 15, 20, 1060, 1062, 1058, 1060)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1120)
        self.assertEqual(t.exit_time, datetime.combine(DAY1, time(11, 20), tzinfo=JST))
        self.assertEqual(t.exit_ref, Decimal("1030"))
        self.assertEqual(res.eod_leak_days, ())

    def test_e4_cancels_unfilled_pending_at_1120(self):
        # 退行: 11:18 シグナルの未約定注文が 11:20 で取消されず後場で約定すると赤
        bars = range_bars(DAY1) + [breakout(DAY1, 11, 18),
                                   bar(DAY1, 12, 30, 1030, 1032, 1028, 1030),
                                   bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(res.trades, ())
        self.assertGreaterEqual(
            res.rejected_counts.get("after_entry_cutoff_1120_e4", 0), 1)

    def test_e4_gap_through_stop_at_1120_is_stop_loss(self):
        # 退行: 11:20 バーが open でストップを割り込む場合に FORCE_CLOSE として
        # 記録し Stop-First (ギャップストップ) が崩れると赤
        bars = morning_entry_bars(DAY1) + [
            bar(DAY1, 11, 20, 990, 995, 980, 985)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(t.exit_ref, Decimal("990"))
        self.assertEqual(t.exit_time, datetime.combine(DAY1, time(11, 20), tzinfo=JST))

    def test_e4_no_afternoon_signals(self):
        # 退行: E4 で後場ブレイクに新規発注してしまうと赤
        bars = range_bars(DAY1) + [breakout(DAY1, 12, 35),
                                   bar(DAY1, 12, 36, 1030, 1032, 1028, 1030),
                                   bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(res.trades, ())

    def test_e4_missing_1120_bar_closes_on_next_real_bar(self):
        # 退行: 11:20 バー欠落で強制決済がスキップされ日跨ぎ異常になると赤
        bars = morning_entry_bars(DAY1) + [
            bar(DAY1, 12, 30, 1030, 1032, 1028, 1030)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1120)
        self.assertEqual(t.exit_time, datetime.combine(DAY1, time(12, 30), tzinfo=JST))
        self.assertEqual(res.eod_leak_days, ())

    def test_invalid_exit_variant_rejected(self):
        # 退行: 未登録のエグジット変種が黙って受理されると赤 (fail-closed)
        with self.assertRaises(ValueError):
            EngineConfig(exit_variant="E5")


if __name__ == "__main__":
    unittest.main()
