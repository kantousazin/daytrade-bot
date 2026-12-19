"""PLM-2 S2 判定切替のテスト。各テストに退行検知を1行明記。

前提: prev_close=1000 の標準上下限は上限1300／下限700 (price_limit_guard)。
フラグがある銘柄は標準値を使わず UL/LL＋単一価格＋日内極値で判定する。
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
    DayInput, EngineConfig, ExitReason, G1MathConfig, LockedSizingParams,
    _is_limit_down_locked, _is_limit_up_locked_open, run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
DAY2 = date(2026, 12, 2)
DAY3 = date(2026, 12, 3)
CODE = "11111"
CFG = EngineConfig(volume_participation_rate=None, apply_ev1_guards=True)


def bar(day, hh, mm, o, h, l, c, v=100):
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def range_bars(day, base=1000):
    out = []
    t0 = datetime.combine(day, time(9, 0), tzinfo=JST)
    for i in range(15):
        out.append(MinuteBar(ts=t0 + timedelta(minutes=i), open=Decimal(base),
                             high=Decimal(base + 10), low=Decimal(base - 10),
                             close=Decimal(base), volume=100))
    return out


def breakout(day, base=1000):
    return bar(day, 9, 15, base + 15, base + 25, base + 12, base + 20, 200)


def run(days):
    return run_historical_replay(
        days, math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=CFG)


def day(day_, bars, prev="1000", flags=None):
    return DayInput(trading_date=day_, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal(prev)},
                    limit_flags_by_code=flags or {})


class TestPlm2S2Helpers(unittest.TestCase):
    def test_up_new_formula_requires_ul_and_single_at_day_high(self):
        # 退行: UL=1でも単一価格でない/日内Highでないバーをロックすると赤
        single_high = bar(DAY1, 9, 16, 1250, 1250, 1250, 1250)
        self.assertTrue(_is_limit_up_locked_open(single_high, Decimal("1000"), (1, 0), Decimal("1250")))
        self.assertFalse(_is_limit_up_locked_open(single_high, Decimal("1000"), (0, 0), Decimal("1250")))
        peeled = bar(DAY1, 9, 16, 1250, 1250, 1200, 1210)
        self.assertFalse(_is_limit_up_locked_open(peeled, Decimal("1000"), (1, 0), Decimal("1250")))
        single_low = bar(DAY1, 9, 16, 1100, 1100, 1100, 1100)
        self.assertFalse(_is_limit_up_locked_open(single_low, Decimal("1000"), (1, 0), Decimal("1250")))

    def test_down_new_formula_and_both_flags_independent(self):
        # 退行: G8両立日で上側/下側が干渉する、またはLL=0で標準下限に倒れると赤
        single_low = bar(DAY1, 9, 20, 700, 700, 700, 700)
        self.assertTrue(_is_limit_down_locked(single_low, Decimal("1000"), (1, 1), Decimal("700")))
        self.assertFalse(_is_limit_down_locked(single_low, Decimal("1000"), (0, 0), Decimal("700")))
        single_high = bar(DAY1, 9, 20, 1250, 1250, 1250, 1250)
        self.assertFalse(_is_limit_down_locked(single_high, Decimal("1000"), (1, 1), Decimal("700")))
        self.assertTrue(_is_limit_up_locked_open(single_high, Decimal("1000"), (1, 1), Decimal("1250")))

    def test_missing_flags_fallback_is_conservative_not_fail_open(self):
        # 退行: S5経路②(表が空)で保守判定が発動し既定挙動が変わる/経路③で累積安値の保守判定が効かないと赤
        single_low = bar(DAY1, 9, 20, 900, 900, 900, 900)
        # 経路②: 標準下限は700なので従来式のみでは False (完全一致)
        self.assertFalse(_is_limit_down_locked(single_low, Decimal("1000"), None, Decimal("900")))
        # 経路③: 累積安値900を渡すと保守判定で True
        self.assertTrue(_is_limit_down_locked(
            single_low, Decimal("1000"), None, None,
            conservative_cum_low=Decimal("900")))
        normal = bar(DAY1, 9, 20, 900, 910, 890, 905)
        self.assertFalse(_is_limit_down_locked(
            normal, Decimal("1000"), None, None,
            conservative_cum_low=Decimal("890")))


class TestPlm2S2EndToEnd(unittest.TestCase):
    def test_base_price_divergence_up_lock_defers_entry(self):
        # 退行: 基準値段乖離で真の上限1250 (標準1300) の単一価格バーを約定させると赤
        bars = (range_bars(DAY1) + [breakout(DAY1),
                                    bar(DAY1, 9, 16, 1250, 1250, 1250, 1250),
                                    bar(DAY1, 9, 17, 1240, 1245, 1235, 1240),
                                    bar(DAY1, 15, 20, 1240, 1242, 1238, 1240)])
        res = run([day(DAY1, bars, flags={CODE: (1, 0)})])
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].entry_time,
                         datetime.combine(DAY1, time(9, 17), tzinfo=JST))
        # フラグ無し (従来式) では 1250<1300 で 9:16 約定する対照
        res_old = run([day(DAY1, bars)])
        self.assertEqual(res_old.trades[0].entry_time,
                         datetime.combine(DAY1, time(9, 16), tzinfo=JST))
        self.assertGreaterEqual(res.limit_flag_diagnostics.get("ul_single_at_day_high", 0), 1)

    def test_ul0_overrides_standard_upper(self):
        # 退行: UL=0 なのに標準上限1300到達だけで約定を繰り越すと赤 (G7)
        bars = (range_bars(DAY1) + [breakout(DAY1),
                                    bar(DAY1, 9, 16, 1300, 1305, 1295, 1300),
                                    bar(DAY1, 15, 20, 1240, 1242, 1238, 1240)])
        res = run([day(DAY1, bars, flags={CODE: (0, 0)})])
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].entry_time,
                         datetime.combine(DAY1, time(9, 16), tzinfo=JST))

    def test_limit_up_peeled_bearish_bar_fills_at_open(self):
        # 退行: ストップ高で剥がれた陰線バー (単一価格でない) をロック扱いすると赤
        bars = (range_bars(DAY1) + [breakout(DAY1),
                                    bar(DAY1, 9, 16, 1250, 1250, 1200, 1210),
                                    bar(DAY1, 15, 20, 1240, 1242, 1238, 1240)])
        res = run([day(DAY1, bars, flags={CODE: (1, 0)})])
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].entry_time,
                         datetime.combine(DAY1, time(9, 16), tzinfo=JST))
        self.assertEqual(res.trades[0].entry_ref, Decimal("1250"))

    def test_expanded_lower_limit_lock_carries_over(self):
        # 退行: 下限4倍拡大相当 (真の下限100、標準400) の張り付きを当日決済すると赤
        bars1 = (range_bars(DAY1, 500) + [breakout(DAY1, 500),
                                          bar(DAY1, 9, 16, 521, 524, 515, 520),
                                          bar(DAY1, 9, 20, 100, 100, 100, 100)])
        bars2 = [bar(DAY2, 9, 0, 505, 508, 502, 505)]
        res = run([day(DAY1, bars1, prev="500", flags={CODE: (0, 1)}),
                   day(DAY2, bars2, prev="500")])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE)
        self.assertEqual(t.exit_time, datetime.combine(DAY2, time(9, 0), tzinfo=JST))
        # LL=0 では同バーでストップ決済される対照
        res0 = run([day(DAY1, bars1, prev="500", flags={CODE: (0, 0)}),
                    day(DAY2, bars2, prev="500")])
        self.assertEqual(res0.trades[0].exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(res0.trades[0].trading_date, DAY1)

    def test_carryover_consecutive_limit_down_with_missing_flags(self):
        # 退行: S5分割後の正式供給版で連続ストップ安の持ち越しが即決済/例外停止すると赤
        bars1 = (range_bars(DAY1) + [breakout(DAY1),
                                     bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                     bar(DAY1, 9, 20, 700, 700, 700, 700)])
        bars2 = [bar(DAY2, 9, 0, 900, 900, 900, 900),
                 bar(DAY2, 15, 20, 900, 900, 900, 900)]
        bars3 = [bar(DAY3, 9, 0, 1005, 1008, 1002, 1005)]
        res = run([day(DAY1, bars1, flags={CODE: (0, 1)}),
                   day(DAY2, bars2, prev="1020", flags={CODE: (0, 1)}),
                   day(DAY3, bars3, prev="900")])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE)
        self.assertEqual(t.exit_time, datetime.combine(DAY3, time(9, 0), tzinfo=JST))
        self.assertGreaterEqual(res.limit_down_carryover_count, 2)
        self.assertEqual(res.eod_leak_days, ())

    def test_carryover_limit_down_route3_partial_missing_flags(self):
        # 退行: 経路③(表は他銘柄のみ・当該銘柄欠落)で累積安値の保守判定が効かず即決済すると赤
        bars1 = (range_bars(DAY1) + [breakout(DAY1),
                                     bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                     bar(DAY1, 9, 20, 700, 700, 700, 700)])
        bars2 = [bar(DAY2, 9, 0, 900, 900, 900, 900),
                 bar(DAY2, 15, 20, 900, 900, 900, 900)]
        bars3 = [bar(DAY3, 9, 0, 1005, 1008, 1002, 1005)]
        res = run([day(DAY1, bars1, flags={CODE: (0, 1)}),
                   day(DAY2, bars2, prev="1020", flags={"22222": (0, 0)}),
                   day(DAY3, bars3, prev="900")])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE)
        self.assertEqual(t.exit_time, datetime.combine(DAY3, time(9, 0), tzinfo=JST))
        self.assertGreaterEqual(
            res.limit_flag_diagnostics.get("missing_flag_conservative_skip", 0), 1)

    def test_g5_diagnostics_count_not_at_extreme(self):
        # 退行: G5診断が日内極値と一致しない単一価格バーを数えない/合否へ混入すると赤
        bars = (range_bars(DAY1) + [breakout(DAY1),
                                    bar(DAY1, 9, 16, 1100, 1100, 1100, 1100),
                                    bar(DAY1, 9, 17, 1240, 1250, 1235, 1240),
                                    bar(DAY1, 15, 20, 1240, 1242, 1238, 1240)])
        res = run([day(DAY1, bars, flags={CODE: (1, 0)})])
        self.assertGreaterEqual(res.limit_flag_diagnostics.get("ul_single_not_at_day_high", 0), 1)
        # 1100単一価格は日内High(1250)でないためロックされず 9:16 約定
        self.assertEqual(res.trades[0].entry_time,
                         datetime.combine(DAY1, time(9, 16), tzinfo=JST))


if __name__ == "__main__":
    unittest.main()
