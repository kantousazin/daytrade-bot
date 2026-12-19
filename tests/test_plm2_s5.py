"""PLM-2 S5 判定修正＋CA-1引き継ぎのテスト。各テストに退行検知を1行明記。

前提: prev_close=1000 の標準上下限は上限1300／下限700 (price_limit_guard)。
経路② (フラグ表が空) は従来式のみ、経路③ (当該銘柄だけ欠落) は下側のみ
累積安値の保守判定、フラグ有りは定数 P で判定する (S5裁定)。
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

from daytrade_bot.ca1_causal_audit import (  # noqa: E402
    CausalAuditViolation, assert_cut_consistency_causal, truncate_day_causal,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, ExitReason, G1MathConfig, LockedSizingParams,
    derive_execution_limit_prices, run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
DAY2 = date(2026, 12, 2)
CODE = "11111"
OTHER = "22222"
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


def day(day_, bars, prev="1000", flags=None, prices=None):
    return DayInput(trading_date=day_, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal(prev)},
                    limit_flags_by_code=flags or {},
                    limit_prices_by_code=prices or {})


def at(day_, hh, mm):
    return datetime.combine(day_, time(hh, mm), tzinfo=JST)


class TestPlm2S5Validation(unittest.TestCase):
    def test_string_flags_rejected_without_formal_mode(self):
        # 退行: 非正式モードで文字列フラグ ("1","1") を通すと赤 (MINOR-1常時検証)
        with self.assertRaises(ValueError):
            run([day(DAY1, range_bars(DAY1), flags={CODE: ("1", "1")})])

    def test_derive_execution_limit_prices(self):
        # 退行: UL=1で日内High以外/LL=1で日内Low以外を定数にすると赤
        bars = (range_bars(DAY1)
                + [bar(DAY1, 9, 16, 1250, 1250, 1250, 1250),
                   bar(DAY1, 9, 17, 1240, 1245, 1235, 1240)])
        d = day(DAY1, bars, flags={CODE: (1, 1)})
        self.assertEqual(derive_execution_limit_prices(d),
                         {CODE: (Decimal("1250"), Decimal("990"))})
        d0 = day(DAY1, bars, flags={CODE: (0, 0)})
        self.assertEqual(derive_execution_limit_prices(d0),
                         {CODE: (None, None)})

    def test_supplied_prices_validation(self):
        # 退行: フラグ0への定数設定/フラグ外キー/定数を上回るバーを通すと赤
        bars = range_bars(DAY1) + [bar(DAY1, 9, 16, 1250, 1250, 1250, 1250)]
        with self.assertRaises(ValueError):
            run([day(DAY1, bars, flags={CODE: (0, 0)},
                     prices={CODE: (Decimal("1250"), None)})])
        with self.assertRaises(ValueError):
            run([day(DAY1, bars, flags={CODE: (1, 0)},
                     prices={OTHER: (Decimal("1250"), None)})])
        with self.assertRaises(ValueError):
            run([day(DAY1, bars, flags={CODE: (1, 0)},
                     prices={CODE: (Decimal("1200"), None)})])


class TestPlm2S5DefaultRoute(unittest.TestCase):
    def test_default_route_matches_legacy_handcalc(self):
        # 退行: 経路②で標準下限でない単一価格バーを保守判定でスキップし手計算の従来式期待とずれると赤
        bars1 = (range_bars(DAY1) + [breakout(DAY1),
                                     bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                     bar(DAY1, 9, 20, 700, 700, 700, 700)])
        bars2 = [bar(DAY2, 9, 0, 900, 900, 900, 900),
                 bar(DAY2, 15, 20, 900, 900, 900, 900)]
        res = run([day(DAY1, bars1, flags={CODE: (0, 1)}),
                   day(DAY2, bars2, prev="1020")])
        # 従来式: DAY2 の 900 は標準下限 (prev 1020) でないためスキップされず
        # ストップ決済になる (保守判定があれば持ち越し決済になっていた)
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(res.trades[0].exit_time, at(DAY2, 9, 0))
        self.assertNotIn("missing_flag_conservative_skip",
                         res.limit_flag_diagnostics)


def _divergence_day():
    # 9:16 単一価格1250、10:00 に高値1300 (制限値段到達は cutoff より後)
    bars = (range_bars(DAY1) + [breakout(DAY1),
                                bar(DAY1, 9, 16, 1250, 1250, 1250, 1250),
                                bar(DAY1, 9, 17, 1240, 1245, 1235, 1240),
                                bar(DAY1, 9, 20, 1100, 1110, 900, 1000),
                                bar(DAY1, 10, 0, 1290, 1300, 1280, 1290),
                                bar(DAY1, 15, 20, 1240, 1242, 1238, 1240)])
    return day(DAY1, bars, flags={CODE: (1, 0)})


class TestPlm2S5CutConsistency(unittest.TestCase):
    def test_cut_consistency_base_divergence_data(self):
        # 退行: S2の基準値段乖離データで切断一致が崩れる (定数引き継ぎ漏れ等) と赤
        bars = (range_bars(DAY1) + [breakout(DAY1),
                                    bar(DAY1, 9, 16, 1250, 1250, 1250, 1250),
                                    bar(DAY1, 9, 17, 1240, 1245, 1235, 1240),
                                    bar(DAY1, 15, 20, 1240, 1242, 1238, 1240)])
        d = day(DAY1, bars, flags={CODE: (1, 0)})
        for hh, mm in ((9, 16), (9, 17), (9, 30)):
            with self.subTest(cutoff=f"{hh}:{mm}"):
                assert_cut_consistency_causal(
                    [d], at(DAY1, hh, mm), run,
                    rvol_available_at_by_day={DAY1: {}})

    def test_limit_reached_after_cutoff_not_locked_before(self):
        # 退行: cutoff後の制限値段到達を先読みし cutoff前の単一価格バーをロックすると赤
        d = _divergence_day()
        assert_cut_consistency_causal(
            [d], at(DAY1, 9, 30), run, rvol_available_at_by_day={DAY1: {}})
        res = run([d])
        self.assertEqual(res.trades[0].entry_time, at(DAY1, 9, 16))

    def test_negative_control_dropping_prices_detected(self):
        # 退行: 切断で定数を落とす旧仕様を再現しても監査が検知できないと赤
        def stripping_runner(days):
            stripped = []
            for d in days:
                if d.limit_prices_by_code and len(d.bars_by_code.get(CODE, ())) < 21:
                    d = replace(d, limit_prices_by_code={})
                stripped.append(d)
            return run(stripped)
        with self.assertRaises(CausalAuditViolation):
            assert_cut_consistency_causal(
                [_divergence_day()], at(DAY1, 9, 30), stripping_runner,
                rvol_available_at_by_day={DAY1: {}})

    def test_truncate_carries_prices_from_full_day(self):
        # 退行: 因果切断が定数を切断後のバーだけで再計算し将来の制限値段を落とすと赤
        cut = truncate_day_causal(_divergence_day(), at(DAY1, 9, 30),
                                  rvol_available_at={})
        self.assertEqual(cut.limit_prices_by_code,
                         {CODE: (Decimal("1300"), None)})
        self.assertEqual(cut.limit_flags_by_code, {CODE: (1, 0)})

    def test_route3_cut_consistency_uses_cumulative_low(self):
        # 退行: 経路③で日内Low (後続バーの安値) を使う先読み判定になると赤
        bars1 = (range_bars(DAY1) + [breakout(DAY1),
                                     bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                     bar(DAY1, 9, 20, 700, 700, 700, 700)])
        bars2 = [bar(DAY2, 10, 0, 900, 900, 900, 900),
                 bar(DAY2, 11, 0, 1000, 1010, 850, 1000)]
        days = [day(DAY1, bars1, flags={CODE: (0, 1)}),
                day(DAY2, bars2, prev="1020", flags={OTHER: (0, 0)})]
        # rvol_available_at は両日とも rvol_by_code (空) とキー一致が要る
        assert_cut_consistency_causal(
            days, at(DAY2, 10, 30), run,
            rvol_available_at_by_day={DAY1: {}, DAY2: {}})
        res = run(days)
        # 10:00 時点の累積安値は 900 で単一価格と一致しスキップされ、
        # 後続 11:00 の安値更新 (850) を先読みしないため決済は 10:00 でなく 11:00
        self.assertEqual(res.trades[0].exit_time, at(DAY2, 11, 0))
        self.assertGreaterEqual(
            res.limit_flag_diagnostics.get("missing_flag_conservative_skip", 0), 1)


if __name__ == "__main__":
    unittest.main()
