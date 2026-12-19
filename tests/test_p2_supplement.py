"""P-2追補 (0除算NaN遮断＋条件付きExec_Drag内訳) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade  # noqa: E402
from daytrade_bot.stage_diagnostics import (  # noqa: E402
    INVALID_INSUFFICIENT_DATA, INVALID_ZERO_DIVISION, TradeExecutionMeta,
    compute_conditional_exec_drag, compute_stage_diagnostics,
    exclude_invalid_derived, safe_ratio, validate_feature_values,
)

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)


def trade(net: str, entry_ref: str = "1000", exit_ref: str = "1010") -> ReplayTrade:
    return ReplayTrade(
        code="11111", trading_date=DAY1, qty=100,
        entry_time=datetime.combine(DAY1, time(9, 16), tzinfo=JST),
        exit_time=datetime.combine(DAY1, time(15, 20), tzinfo=JST),
        entry_ref=Decimal(entry_ref), exit_ref=Decimal(exit_ref),
        entry_exec_price=Decimal(entry_ref) + 2, exit_exec_price=Decimal(exit_ref) - 2,
        net_pnl=Decimal(net), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


def meta(delay: int, rate: str) -> TradeExecutionMeta:
    return TradeExecutionMeta(entry_delay_bars=delay, participation_rate=Decimal(rate))


class TestSafeRatioFailClosed(unittest.TestCase):
    def test_zero_denominator_returns_none_not_nan_or_inf(self):
        # 退行: 分母0で ZeroDivision/Inf を返し集計へ漏らすと赤
        self.assertIsNone(safe_ratio(Decimal("10"), Decimal("0")))
        self.assertIsNone(safe_ratio(Decimal("0"), Decimal("0")))

    def test_nonfinite_inputs_return_none(self):
        # 退行: NaN/Inf 入力を有限比率として通すと赤
        self.assertIsNone(safe_ratio(Decimal("NaN"), Decimal("2")))
        self.assertIsNone(safe_ratio(Decimal("10"), Decimal("Infinity")))

    def test_normal_ratio_is_exact(self):
        # 退行: 正常な比率計算が壊れると赤
        self.assertEqual(safe_ratio(Decimal("1"), Decimal("4")), Decimal("0.25"))

    def test_non_numeric_input_raises(self):
        # 退行: 文字列等を黙って数値化して通すと赤
        with self.assertRaises(TypeError):
            safe_ratio("10", Decimal("2"))


class TestDerivedExclusion(unittest.TestCase):
    def test_nan_inf_and_zero_division_codes_are_excluded_before_ranking(self):
        # 退行: 0除算由来NaN銘柄がランキングへ残り順位を汚染すると赤
        values = {
            "11111": {"rvol": Decimal("2.5")},
            "22222": {"rvol": Decimal("NaN")},
            "33333": {"rvol": INVALID_ZERO_DIVISION},
            "44444": {"rvol": None},
        }
        kept, excluded = exclude_invalid_derived(
            ["11111", "22222", "33333", "44444"], values)
        self.assertEqual(kept, ("11111",))
        self.assertEqual(excluded["22222"]["rvol"], INVALID_INSUFFICIENT_DATA)
        self.assertEqual(excluded["33333"]["rvol"], INVALID_ZERO_DIVISION)
        self.assertEqual(excluded["44444"]["rvol"], INVALID_INSUFFICIENT_DATA)

    def test_missing_code_is_excluded(self):
        # 退行: 特徴量が欠けた銘柄を有効として通すと赤
        kept, excluded = exclude_invalid_derived(["99999"], {})
        self.assertEqual(kept, ())
        self.assertIn("99999", excluded)

    def test_validate_feature_values_keeps_valid_out(self):
        # 退行: 有効な特徴量まで無効化し候補を枯らすと赤
        self.assertEqual(validate_feature_values({"a": Decimal("1"), "b": 3}), {})


class TestConditionalExecDrag(unittest.TestCase):
    def setUp(self):
        self.trades = [trade("1000"), trade("-500"), trade("2000"), trade("0")]
        self.metas = [meta(1, "0.01"), meta(3, "0.05"), meta(1, "0.09"), meta(5, "0.10")]

    def test_rows_include_all_delay_and_quartile_groups(self):
        # 退行: 内訳行が欠け全体値だけになると赤
        rows = compute_conditional_exec_drag(self.trades, self.metas)
        groups = [r.group for r in rows]
        self.assertEqual(groups, ["all", "delay:next_bar", "delay:across_missing",
                                  "participation:Q1", "participation:Q2",
                                  "participation:Q3", "participation:Q4"])

    def test_all_row_matches_overall_diagnostics(self):
        # 退行: 全体行が全体診断と食い違うと赤
        rows = compute_conditional_exec_drag(self.trades, self.metas)
        self.assertEqual(rows[0].diagnostics, compute_stage_diagnostics(self.trades))

    def test_delay_split_counts_and_drag(self):
        # 退行: 遅延群の振り分けや Drag 算出がずれると赤
        rows = {r.group: r.diagnostics for r in compute_conditional_exec_drag(self.trades, self.metas)}
        self.assertEqual(rows["delay:next_bar"].round_trips, 2)
        self.assertEqual(rows["delay:across_missing"].round_trips, 2)
        self.assertEqual(rows["delay:next_bar"].net_profit, Decimal("3000"))
        self.assertEqual(rows["delay:across_missing"].net_profit, Decimal("-500"))

    def test_quartile_groups_partition_all_trades(self):
        # 退行: 分位分割でトレードが重複/脱落すると赤
        rows = {r.group: r.diagnostics for r in compute_conditional_exec_drag(self.trades, self.metas)}
        total = sum(rows[f"participation:Q{i}"].round_trips for i in range(1, 5))
        self.assertEqual(total, 4)

    def test_length_mismatch_and_bad_meta_rejected(self):
        # 退行: メタ対応付けのずれを黙って集計すると赤
        with self.assertRaises(ValueError):
            compute_conditional_exec_drag(self.trades, self.metas[:3])
        with self.assertRaises(ValueError):
            meta(0, "0.05")
        with self.assertRaises(ValueError):
            meta(1, "1.5")
        with self.assertRaises(ValueError):
            TradeExecutionMeta(entry_delay_bars=1, participation_rate=Decimal("NaN"))

    def test_empty_trades_yield_only_all_row_with_none_bps(self):
        # 退行: 0件で bps を捏造すると赤
        rows = compute_conditional_exec_drag([], [])
        self.assertEqual(len(rows), 1)
        self.assertIsNone(rows[0].diagnostics.exec_drag_bps)


if __name__ == "__main__":
    unittest.main()
