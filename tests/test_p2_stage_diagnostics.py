"""P-2 (stage_diagnostics) のテスト。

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

from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, ReplayTrade,
)
from daytrade_bot.stage_diagnostics import (  # noqa: E402
    INVALID_INSUFFICIENT_DATA, DuplicateResultError, FeatureRequirement,
    compute_stage_diagnostics, evaluate_features, filter_ranked_candidates,
    orb_feature_requirements, run_stage1_sweep, trade_series_fingerprint,
    validate_bars, validate_series,
)
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
CODE = "11111"


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def range_bars(day: date, n: int = 15) -> list[MinuteBar]:
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(n)]


def trade(net: str = "1000", entry_ref: str = "1000", exit_ref: str = "1010",
          qty: int = 100) -> ReplayTrade:
    return ReplayTrade(
        code=CODE, trading_date=DAY1, qty=qty,
        entry_time=datetime.combine(DAY1, time(9, 16), tzinfo=JST),
        exit_time=datetime.combine(DAY1, time(15, 20), tzinfo=JST),
        entry_ref=Decimal(entry_ref), exit_ref=Decimal(exit_ref),
        entry_exec_price=Decimal(entry_ref) + 2, exit_exec_price=Decimal(exit_ref) - 2,
        net_pnl=Decimal(net), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


class TestWarmupGuard(unittest.TestCase):
    def test_insufficient_bars_are_invalid_not_zero_filled(self):
        # 退行: 足本数不足を 0 埋め等で通し、根拠のないシグナルを出すと赤
        self.assertEqual(validate_series([Decimal("1")] * 5, 15), INVALID_INSUFFICIENT_DATA)
        self.assertIsNone(validate_series([Decimal("1")] * 15, 15))

    def test_nan_and_inf_and_missing_are_invalid(self):
        # 退行: NaN/Inf/欠損を有限値として通し指標が汚染されると赤
        self.assertEqual(validate_series([Decimal("1")] * 14 + [Decimal("NaN")], 15),
                         INVALID_INSUFFICIENT_DATA)
        self.assertEqual(validate_series([Decimal("1")] * 14 + [Decimal("Infinity")], 15),
                         INVALID_INSUFFICIENT_DATA)
        self.assertEqual(validate_series(None, 15), INVALID_INSUFFICIENT_DATA)
        self.assertEqual(validate_series([Decimal("1")] * 14 + [None], 15),
                         INVALID_INSUFFICIENT_DATA)

    def test_evaluate_features_blocks_entries_when_any_feature_invalid(self):
        # 退行: 1特徴量でも無効なのに全体を有効としてエントリーを許すと赤
        reqs = (FeatureRequirement("rvol", 20), FeatureRequirement("range", 15))
        ev = evaluate_features(reqs, {"rvol": [Decimal("1")] * 10,
                                      "range": [Decimal("1")] * 15})
        self.assertFalse(ev.valid)
        self.assertEqual(ev.entries_allowed, 0)
        self.assertEqual(ev.invalid, {"rvol": INVALID_INSUFFICIENT_DATA})

    def test_missing_series_is_invalid(self):
        # 退行: 宣言した特徴量の系列欠落を未宣言扱いで素通りさせると赤
        ev = evaluate_features((FeatureRequirement("rvol", 20),), {})
        self.assertFalse(ev.valid)

    def test_filter_ranked_candidates_excludes_before_ranking(self):
        # 退行: ウォームアップ不足銘柄がランキングに残り順位を占有すると赤
        bars = {"11111": range_bars(DAY1, 15), "22222": range_bars(DAY1, 5)}
        kept, excluded = filter_ranked_candidates(
            ["22222", "11111"], bars, orb_feature_requirements(OrbParams()))
        self.assertEqual(kept, ("11111",))
        self.assertEqual(excluded, {"22222": INVALID_INSUFFICIENT_DATA})

    def test_validate_bars_rejects_nan_bar(self):
        # 退行: NaN を含む分足を有効として ORB レンジ計算へ渡すと赤
        bad = range_bars(DAY1, 15)
        bad[3] = MinuteBar(ts=bad[3].ts, open=Decimal("NaN"), high=Decimal("1010"),
                           low=Decimal("990"), close=Decimal("1000"), volume=100)
        self.assertEqual(validate_bars(bad, 15), INVALID_INSUFFICIENT_DATA)

    def test_requirement_must_be_positive(self):
        # 退行: required_bars<=0 の宣言を許しガードが無力化されると赤
        with self.assertRaises(ValueError):
            FeatureRequirement("x", 0)


class TestDiagnostics(unittest.TestCase):
    def test_gross_mid_and_exec_drag_separation(self):
        # 退行: 仲値損益と執行損益を分離できず Gross_Mid/Exec_Drag が混ざると赤
        # 仲値: (1010-1000)*100=1000円 / 元本100000 -> 100bps。net=1000 -> drag=0 ではない:
        # net_pnl は手数料等控除後の値として trade() の net を直接使う
        d = compute_stage_diagnostics([trade(net="600")])
        self.assertEqual(d.gross_mid_bps, Decimal("100"))
        self.assertEqual(d.net_bps, Decimal("60"))
        self.assertEqual(d.exec_drag_bps, Decimal("40"))
        self.assertEqual(d.round_trips, 1)

    def test_empty_trades_give_none_not_fabricated_zero(self):
        # 退行: トレード0件で bps=0 を捏造し「摩擦なし」に見せると赤
        d = compute_stage_diagnostics([])
        self.assertIsNone(d.gross_mid_bps)
        self.assertIsNone(d.exec_drag_bps)
        self.assertEqual(d.round_trips, 0)


class TestDuplicateDetection(unittest.TestCase):
    def test_fingerprint_changes_with_trade_content(self):
        # 退行: フィンガープリントが損益や価格を無視し別系列を同一視すると赤
        self.assertNotEqual(trade_series_fingerprint([trade(net="600")]),
                            trade_series_fingerprint([trade(net="700")]))

    def _sweep_days(self):
        bars = range_bars(DAY1) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 200),
            bar(DAY1, 9, 16, 1030, 1035, 1028, 1032),
            bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
        return [DayInput(trading_date=DAY1, bars_by_code={CODE: bars},
                         prev_closes={CODE: Decimal("1000")})]

    def _sweep_kw(self):
        return dict(
            math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
            locked=LockedSizingParams(r_trade=Decimal("2500"),
                                      alpha_stop_p75=Decimal("0.02"),
                                      p_max=Decimal("1250")),
            engine_cfg=EngineConfig(volume_participation_rate=None))

    def test_dead_parameter_duplicate_stops_sweep(self):
        # 退行: 死にパラメータで同一結果が並んでもスイープが止まらないと赤
        # 出来高200/平均100=2.0倍。倍率1.2と1.5はどちらも発火し系列が完全一致する
        variants = {"m12": OrbParams(volume_multiplier=Decimal("1.2")),
                    "m15": OrbParams(volume_multiplier=Decimal("1.5"))}
        with self.assertRaises(DuplicateResultError):
            run_stage1_sweep(self._sweep_days(), variants, **self._sweep_kw())

    def test_distinct_results_pass_and_report_has_separation_columns(self):
        # 退行: 発火/不発火の別条件まで重複扱いで止める、または分離列が出ないと赤
        variants = {"fires": OrbParams(volume_multiplier=Decimal("1.5")),
                    "no_fire": OrbParams(volume_multiplier=Decimal("3.0"))}
        entries = run_stage1_sweep(self._sweep_days(), variants, **self._sweep_kw())
        by_key = {e.key: e for e in entries}
        self.assertEqual(by_key["fires"].diagnostics.round_trips, 1)
        self.assertIsNotNone(by_key["fires"].diagnostics.gross_mid_bps)
        self.assertIsNotNone(by_key["fires"].diagnostics.exec_drag_bps)
        d = by_key["fires"].to_dict()
        for col in ("gross_mid_bps", "net_bps", "exec_drag_bps", "net_profit"):
            self.assertIn(col, d)


if __name__ == "__main__":
    unittest.main()
