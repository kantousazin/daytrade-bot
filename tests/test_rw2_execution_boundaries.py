"""RW-2: HistoricalReplay (replay.py) の執行境界の回帰テスト。

現行挙動を固定する回帰テストであり、仕様変更ではない。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
前提: 価格帯 1000 円前後 (呼値=1円・その他区分), CostConfig 既定 (slippage 2tick,
market_fill_price で買いは +2円)。
レンジ: 09:00-09:14 に H=1010/L=990/C=1000/V=100 → or_high=1010, or_low=990,
stop = 1010 - 0.5*20 = 1000。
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
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
CODE = "11111"


def at(hh: int, mm: int) -> datetime:
    return datetime.combine(DAY1, time(hh, mm), tzinfo=JST)


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def range_bars(day: date, start_minute: int = 0) -> list[MinuteBar]:
    out = []
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    for i in range(start_minute, 15):
        ts = base + timedelta(minutes=i)
        out.append(MinuteBar(ts=ts, open=Decimal("1000"), high=Decimal("1010"),
                             low=Decimal("990"), close=Decimal("1000"), volume=100))
    return out


def breakout(day: date, hh: int = 9, mm: int = 15, close=1020, v: int = 200) -> MinuteBar:
    return bar(day, hh, mm, 1015, 1025, 1012, close, v)


def math_cfg(capital: str = "1000000") -> G1MathConfig:
    return G1MathConfig(capital_c2=Decimal(capital), loss_streak_k=6)


def locked(r_trade: str = "2500") -> LockedSizingParams:
    return LockedSizingParams(r_trade=Decimal(r_trade), alpha_stop_p75=Decimal("0.02"),
                              p_max=Decimal("1250"))


def run(days, **kw):
    kw.setdefault("math_cfg", math_cfg())
    kw.setdefault("locked", locked())
    # test_replay.py と同じく既定はキャップ無効。キャップ検証は cap_run で明示指定する
    kw.setdefault("engine_cfg", EngineConfig(volume_participation_rate=None))
    return run_historical_replay(days, **kw)


def cap_run(days, r_trade: str = "14400", capital: str = "1000000", **kw):
    # 出来高キャップ 10% を明示し、r_trade/資金を十分大きくして数量をキャップ側で決める
    kw.setdefault("engine_cfg", EngineConfig(volume_participation_rate=Decimal("0.10")))
    return run(days, math_cfg=math_cfg(capital), locked=locked(r_trade), **kw)


def day_input(day: date, bars_by_code, prev: Decimal = Decimal("1000")) -> DayInput:
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: prev for c in bars_by_code})


class TestGapAcrossMissingBars(unittest.TestCase):
    def test_entry_fills_at_next_existing_bar_open_across_missing_minutes(self):
        # 退行: 欠落分 (09:16-09:19) に架空約定する, または次実在バー open 以外を基準にすると赤
        bars = range_bars(DAY1) + [
            breakout(DAY1),                                   # 09:15 close=1020 でブレイク確定
            # 09:16〜09:19 はバー自体が欠落 (出来高ゼロバーではない)
            bar(DAY1, 9, 20, 1030, 1035, 1028, 1032),
            bar(DAY1, 15, 20, 1040, 1042, 1038, 1040),
        ]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.entry_time, at(9, 20))
        self.assertEqual(t.entry_ref, Decimal("1030"))
        self.assertEqual(t.entry_exec_price, Decimal("1032"))  # market_fill_price: +2tick
        self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1520)
        self.assertEqual(t.exit_time, at(15, 20))
        self.assertEqual(t.exit_ref, Decimal("1040"))
        self.assertEqual(t.ambiguity, AmbiguityFlag.NONE)


class TestVolumeCapReferencesPrevExistingBar(unittest.TestCase):
    def test_cap_uses_prev_existing_bar_volume_not_entry_bar_across_gap(self):
        # 退行: キャップ参照が約定足自身の出来高 (未来参照) や欠落分の架空出来高に変わると赤
        def build(entry_bar_volume: int) -> list[MinuteBar]:
            return range_bars(DAY1) + [
                breakout(DAY1, v=2000),                        # 前実在バー: 出来高2000 → 10%=200株
                # 09:16〜09:19 は欠落
                bar(DAY1, 9, 20, 1030, 1035, 1028, 1032, entry_bar_volume),
                bar(DAY1, 15, 20, 1040, 1042, 1038, 1040, 1000),
            ]
        for v in (10, 1000000):
            with self.subTest(entry_bar_volume=v):
                res = cap_run([day_input(DAY1, {CODE: build(v)})])
                self.assertEqual(len(res.trades), 1)
                t = res.trades[0]
                # 発注数量 (r_trade=14400 → 500株以上) より小さい 200株で初回約定
                self.assertEqual(t.qty, 200)
                self.assertEqual(t.entry_time, at(9, 20))
                self.assertEqual(t.entry_ref, Decimal("1030"))
                self.assertEqual(t.entry_exec_price, Decimal("1032"))
                partial = [e for e in res.events if e.kind == "ENTRY_PARTIAL_FILL"]
                self.assertEqual([(e.code, e.at) for e in partial], [(CODE, at(9, 20))])
                # 残は 15:18 ゲートで部分未約定として取消し、200株のまま 15:20 強制決済
                self.assertEqual(res.rejected_counts.get("volume_cap_partial_unfilled"), 1)
                self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1520)


class TestEntryBarStopFirstBoundaries(unittest.TestCase):
    def test_3a_signal_bar_low_below_stop_is_not_stop_checked(self):
        # 退行: ポジション未保有のブレイク確定足 Low でストップ判定・シグナル破棄すると赤
        bars = range_bars(DAY1) + [
            bar(DAY1, 9, 15, 1015, 1025, 995, 1020, 200),     # low=995 < stop=1000, close=1020
            bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
            bar(DAY1, 15, 20, 1040, 1042, 1038, 1040),
        ]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.entry_time, at(9, 16))
        self.assertEqual(t.entry_ref, Decimal("1021"))
        self.assertNotEqual(t.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1520)
        self.assertEqual(t.ambiguity, AmbiguityFlag.NONE)

    def test_3b_entry_bar_open_at_or_below_stop_cancels_unfilled_order(self):
        # 退行: stop 以下の始値で新規約定し即ストップの往復損失を出す (取消しが消える) と赤
        for open_px in (980, 1000):  # 1000 は open == stop の境界 (≦ で取消し)
            with self.subTest(open=open_px):
                bars = range_bars(DAY1) + [
                    breakout(DAY1),
                    bar(DAY1, 9, 16, open_px, open_px + 5, open_px - 10, open_px),
                    bar(DAY1, 15, 20, 1040, 1042, 1038, 1040),
                ]
                res = run([day_input(DAY1, {CODE: bars})])
                self.assertEqual(res.trades, ())
                self.assertEqual(res.rejected_counts.get("stop_already_breached"), 1)
                # キャップ無効 (未キャップ注文) では CANCELLED_UNFILLED イベントは出さない
                self.assertNotIn("CANCELLED_UNFILLED", [e.kind for e in res.events])

    def test_3c_open_above_stop_low_at_or_below_stop_stops_on_entry_bar(self):
        # 退行: open > Stop ≧ Low の約定足でストップを見送る/exit_ref を open 基準にする/フラグが落ちると赤
        # (test_replay.py::test_entry_bar_stop_hit_is_flagged と同構成。ここでは境界条件として
        #  low < stop と low == stop の両端を固定する)
        for low_px in (995, 1000):
            with self.subTest(low=low_px):
                bars = range_bars(DAY1) + [
                    breakout(DAY1),
                    bar(DAY1, 9, 16, 1021, 1024, low_px, 1005),
                    bar(DAY1, 15, 20, 1040, 1042, 1038, 1040),
                ]
                res = run([day_input(DAY1, {CODE: bars})])
                self.assertEqual(len(res.trades), 1)
                t = res.trades[0]
                self.assertEqual(t.entry_time, at(9, 16))
                self.assertEqual(t.exit_time, at(9, 16))
                self.assertEqual(t.entry_ref, Decimal("1021"))
                self.assertEqual(t.exit_ref, Decimal("1000"))  # stop_price 基準 (open ではない)
                self.assertEqual(t.exit_reason, ExitReason.STOP_LOSS)
                self.assertEqual(t.ambiguity, AmbiguityFlag.ENTRY_BAR_STOP_HIT)


if __name__ == "__main__":
    unittest.main()
