"""P-1追補: 日内分足時刻での切断再計算検査 + ゴールデン一致検査。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.intraday_cut import (  # noqa: E402
    CutConsistencyError, assert_cut_consistency, golden_digest,
    outputs_up_to, truncate_day_at, truncate_days_at,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams, ReplayTrade,
    run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 12, 1)
A, B = "11111", "22222"


def _bar(day, hh, mm, o, h, l, c, v=100):
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def _range_bars(day):
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(15)]


def _day():
    a = _range_bars(DAY)
    a += [_bar(DAY, 9, 15, 1015, 1025, 1012, 1020, 200),   # A ブレイク
          _bar(DAY, 9, 16, 1030, 1035, 1028, 1032),        # A 約定バー
          _bar(DAY, 10, 0, 1025, 1026, 990, 1005)]         # A ストップ決済
    b = _range_bars(DAY)
    b += [_bar(DAY, 13, 0, 1015, 1025, 1012, 1020, 200),   # B ブレイク
          _bar(DAY, 13, 1, 1030, 1035, 1028, 1032),        # B 約定バー
          _bar(DAY, 15, 20, 1040, 1042, 1038, 1040)]       # B 強制決済
    return DayInput(trading_date=DAY, bars_by_code={A: a, B: b},
                    prev_closes={A: Decimal("1000"), B: Decimal("1000")})


def _run(days):
    return run_historical_replay(
        days,
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None))


CUTOFFS = [datetime.combine(DAY, time(h, m), tzinfo=JST)
           for h, m in ((9, 30), (10, 30), (13, 30))]


class TestTruncate(unittest.TestCase):
    def test_truncate_keeps_only_bars_before_cutoff(self):
        # 退行: cutoff 以後のバーが切断入力に残ると未来参照の温床になり赤
        cut = truncate_day_at(_day(), CUTOFFS[0])
        for bars in cut.bars_by_code.values():
            self.assertTrue(all(b.ts < CUTOFFS[0] for b in bars))
        self.assertEqual(cut.prev_closes, _day().prev_closes)

    def test_truncate_rejects_wrong_date_and_naive_cutoff(self):
        # 退行: 別日や tz なし cutoff を黙って受けると切断位置がずれ赤
        with self.assertRaises(ValueError):
            truncate_day_at(_day(), datetime(2026, 12, 2, 9, 30, tzinfo=JST))
        with self.assertRaises(ValueError):
            truncate_day_at(_day(), datetime(2026, 12, 1, 9, 30))

    def test_truncate_days_drops_later_days(self):
        # 退行: cutoff より後の営業日が残ると日跨ぎの未来参照になり赤
        later = replace(_day(), trading_date=date(2026, 12, 2))
        out = truncate_days_at([_day(), later], CUTOFFS[0])
        self.assertEqual([d.trading_date for d in out], [DAY])


class TestIntradayCutConsistency(unittest.TestCase):
    def test_fixture_has_two_completed_trades(self):
        # 退行: フィクスチャ自体の約定が消えると切断検査が空転し赤
        full = _run([_day()])
        self.assertEqual(len(full.trades), 2)
        self.assertEqual(full.trades[0].exit_time,
                         datetime.combine(DAY, time(10, 0), tzinfo=JST))
        self.assertEqual(full.trades[1].exit_time,
                         datetime.combine(DAY, time(15, 20), tzinfo=JST))

    def test_cut_consistency_at_all_cutoffs(self):
        # 退行: cutoff 以後のバーが <=cutoff の約定/イベントを変えると赤
        for cutoff in CUTOFFS:
            assert_cut_consistency([_day()], cutoff, _run)

    def test_outputs_up_to_grows_with_cutoff(self):
        # 退行: 確定済みトレードの取り出し境界 (exit_time < cutoff) がずれると赤
        full = _run([_day()])
        self.assertEqual(len(outputs_up_to(full, CUTOFFS[0])[0]), 0)
        self.assertEqual(len(outputs_up_to(full, CUTOFFS[1])[0]), 1)
        self.assertEqual(len(outputs_up_to(full, CUTOFFS[2])[0]), 1)

    def test_same_day_close_dummy_feature_is_detected(self):
        # 退行: 当日終値 (最終バー終値) を参照する特徴量が混入しても検出できないと赤
        def leaky(days):
            result = _run(days)
            day = days[0]
            last_close = max(b.close for bars in day.bars_by_code.values()
                             for b in bars)
            if last_close <= Decimal("1035"):
                return result
            fake = ReplayTrade(
                code=A, trading_date=DAY, qty=100,
                entry_time=datetime.combine(DAY, time(9, 19), tzinfo=JST),
                exit_time=datetime.combine(DAY, time(9, 20), tzinfo=JST),
                entry_ref=Decimal("1000"), exit_ref=Decimal("1010"),
                entry_exec_price=Decimal("1000"),
                exit_exec_price=Decimal("1010"), net_pnl=Decimal("1000"),
                exit_reason=result.trades[0].exit_reason,
                ambiguity=result.trades[0].ambiguity)
            return replace(result, trades=(fake,) + result.trades)

        with self.assertRaises(CutConsistencyError):
            assert_cut_consistency([_day()], CUTOFFS[0], leaky)


class TestGoldenDigest(unittest.TestCase):
    def test_golden_digest_matches_recorded_value(self):
        # 退行: replay の挙動が改修で変わったのにゴールデンが一致したままだと赤
        self.assertEqual(golden_digest(_run([_day()])), GOLDEN)

    def test_golden_digest_stable_under_input_shuffle(self):
        # 退行: 入力バー順の違いでダイジェストが変わると決定性が崩れ赤
        day = _day()
        shuffled = DayInput(
            trading_date=DAY,
            bars_by_code={code: list(reversed(bars))
                          for code, bars in day.bars_by_code.items()},
            prev_closes=day.prev_closes)
        self.assertEqual(golden_digest(_run([shuffled])), GOLDEN)


GOLDEN = "fbd55c20dfb439ea282f13671950ba8f14a9f69e725306af264d0b2fb0178e15"

if __name__ == "__main__":
    unittest.main()
