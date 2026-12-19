"""SP-3 定常ブートストラップ診断の G1 レポート併記 (配線) のテスト。

合成データのみ (実データ・実OOS開封・試行計上なし)。診断専用であり
G1Report.passed / has_unevaluated に接続しないことを確認する。
各テストには「どの退行で赤になるか」を明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
import json
import re
import sys
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import sp3_stationary_bootstrap as sp3  # noqa: E402
from daytrade_bot.ein4_digest_gate import EvaluationDigests  # noqa: E402
from daytrade_bot.g1_runner import (  # noqa: E402
    G1Report, LayerMetrics, evaluate_g1, sensitivity_variants,
)
from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade  # noqa: E402
from daytrade_bot.sp3_stationary_bootstrap import (  # noqa: E402
    DEFAULT_ITERATIONS, DEFAULT_SEED, MEAN_BLOCK_LENGTH,
    StationaryBootstrapReport, compute_stationary_bootstrap,
)
from daytrade_bot.sp4_control_excess import Sp4Diagnostic  # noqa: E402
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402
from daytrade_bot.v1_control import (  # noqa: E402
    DEFAULT_ITERATIONS as V1_DEFAULT_ITERATIONS,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D, AUX, ROLLS = "a" * 64, "b" * 64, "c" * 64
DIGESTS = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS)
NOT_EVALUATED = {"status": "not_evaluated", "role": "diagnostic_only"}


def metrics(**kw) -> LayerMetrics:
    base = dict(round_trips=200, net_profit=Decimal("10000"),
                profit_factor=Decimal("1.5"), max_drawdown=Decimal("1000"),
                win_rate=Decimal("0.5"), ambiguous_ratio=Decimal("0.05"),
                trimmed_net_profit=Decimal("5000"),
                top_symbol_contribution=Decimal("0.2"),
                net_excluding_top3_days=Decimal("3000"))
    base.update(kw)
    return LayerMetrics(**base)


def passing_sens():
    # test_g1_runner の _passing_sens と同じ作り方 (全27近傍が net>0・PF>=1.10)
    return [(p, metrics(net_profit=Decimal("100"), profit_factor=Decimal("1.10")))
            for p in sensitivity_variants(OrbParams())]


def open_record(**over) -> dict:
    rec = dict(kind="oos_unseal", strategy_family="orb", open_index_total=1,
               open_index_family=1, opened_at="2026-12-16T00:00:00+09:00",
               evaluator_hash="e", rule_spec_hash="r", candidate_id=None,
               **DIGESTS)
    rec.update(over)
    return rec


def run(**over):
    """全 gate 合格・全 check 診断評価済みの合成 OOS で evaluate_g1 を呼ぶ。"""
    kw = dict(capital_c2=CAP, oos=metrics(),
              oos_cost2x=metrics(net_profit=Decimal("5000"),
                                 profit_factor=Decimal("1.10")),
              sensitivity=passing_sens(), sensitivity_base=OrbParams(),
              oos_open_record=open_record(), evaluator_hash="e",
              rule_spec_hash="r", candidate_id=None, **DIGESTS)
    kw.update(over)
    return evaluate_g1(**kw)


def sb_report(**over) -> StationaryBootstrapReport:
    """件数を合わせた直接構築の「悪い」SP-3 診断 (CI 負側・DEFF 大)。"""
    base = dict(
        status="evaluated", days=40, no_trade_days=0, trade_count=200,
        iterations=DEFAULT_ITERATIONS, seed=DEFAULT_SEED,
        mean_block_length=MEAN_BLOCK_LENGTH,
        expectancy_bps=Decimal("-60.000000"),
        expectancy_ci95_low_bps=Decimal("-95.000000"),
        expectancy_ci95_high_bps=Decimal("-25.000000"),
        expectancy_undefined_resamples=0,
        expectancy_block_se_bps=Decimal("17.000000"),
        expectancy_iid_se_bps=Decimal("2.800000"),
        empirical_deff=Decimal("36.000000"),
        profit_factor=Decimal("0.250000"),
        profit_factor_ci95_low=Decimal("0.100000"),
        profit_factor_ci95_high=Decimal("0.500000"),
        profit_factor_undefined_resamples=0,
        profit_factor_infinite_resamples=0,
        max_drawdown_ratio_observed=Decimal("0.300000"),
        max_drawdown_ratio_p50=Decimal("0.250000"),
        max_drawdown_ratio_p90=Decimal("0.350000"),
        max_drawdown_ratio_p95=Decimal("0.400000"),
        role="diagnostic_only")
    base.update(over)
    return StationaryBootstrapReport(**base)


# not_evaluated で None でなければならない数値・未定義件数フィールド
# (g1_runner 側の一覧の退行を拾うため、テスト側で独立に列挙する)
SB_VALUE_FIELDS = (
    "expectancy_bps", "expectancy_ci95_low_bps", "expectancy_ci95_high_bps",
    "expectancy_undefined_resamples", "expectancy_block_se_bps",
    "expectancy_iid_se_bps", "empirical_deff", "profit_factor",
    "profit_factor_ci95_low", "profit_factor_ci95_high",
    "profit_factor_undefined_resamples", "profit_factor_infinite_resamples",
    "max_drawdown_ratio_observed",
    "max_drawdown_ratio_p50", "max_drawdown_ratio_p90",
    "max_drawdown_ratio_p95")


def ne_report(**over) -> StationaryBootstrapReport:
    """compute 規約どおりの not_evaluated (トレード0件・全日ノートレード)。"""
    base = dict(status="not_evaluated", days=40, no_trade_days=40,
                trade_count=0, **{f: None for f in SB_VALUE_FIELDS})
    base.update(over)
    return sb_report(**base)


def sp4_evaluated(round_trips: int) -> Sp4Diagnostic:
    """SP-4 配線後の has_unevaluated_diagnostics 追随用の evaluated 診断。"""
    return Sp4Diagnostic(
        role="diagnostic_only", status="evaluated",
        actual_gross_mid_bps=Decimal("10"), control_mean_bps=Decimal("3"),
        control_median_bps=Decimal("3"), excess_vs_mean_bps=Decimal("7"),
        excess_vs_median_bps=Decimal("7"), percentile95_bps=Decimal("8"),
        p_hat=Decimal("0.01"), iterations_requested=V1_DEFAULT_ITERATIONS,
        iterations_valid=V1_DEFAULT_ITERATIONS,
        effective_round_trips=round_trips, required_round_trips=150,
        max_positions=2, max_concurrent_positions=1, notes=())


def _days(n, start=date(2025, 1, 6)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def _trade(d: date, net: int, entry=1000, qty=100) -> ReplayTrade:
    exit_ = entry + net // qty
    return ReplayTrade(
        code="AAAA", trading_date=d, qty=qty,
        entry_time=datetime(d.year, d.month, d.day, 9, 20, tzinfo=JST),
        exit_time=datetime(d.year, d.month, d.day, 15, 20, tzinfo=JST),
        entry_ref=Decimal(entry), exit_ref=Decimal(exit_),
        entry_exec_price=Decimal(entry), exit_exec_price=Decimal(exit_),
        net_pnl=Decimal(net), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


# 40営業日のうち勝ち日は8日だけ (残り32日は負け)。各日20件が同符号
# (±100bps) なので、期待値は約 -60bps・日内完全相関で DEFF は大きい。
_PLUS_DAYS = {2, 7, 13, 18, 24, 29, 33, 38}


def bad_real_sb() -> tuple[StationaryBootstrapReport, int]:
    days = _days(40)
    trades = []
    for i, d in enumerate(days):
        net = 1000 if i in _PLUS_DAYS else -1000
        trades.extend(_trade(d, net) for _ in range(20))
    # 正式 G1 添付は規律定数の既定値のみ受理されるため既定値で計算する
    sb = compute_stationary_bootstrap(days, trades, CAP)
    return sb, len(trades)


class TestDiagnosticOnly(unittest.TestCase):
    def test_bad_real_sp3_does_not_change_pass_and_numbers_kept(self):
        # 退行: 実計算の悪い SP-3 診断 (CI 負側・DEFF 大) で passed／gate 項目が
        # 変わる、または to_dict に診断数値が残らないと赤
        sb, n = bad_real_sb()
        self.assertEqual(sb.status, "evaluated")
        self.assertLess(sb.expectancy_ci95_high_bps, Decimal("0"))
        self.assertGreater(sb.empirical_deff, Decimal("5"))
        oos = metrics(round_trips=n)
        plain = run(oos=oos)
        rep = run(oos=oos, stationary_bootstrap=sb)
        self.assertTrue(plain.passed)
        self.assertTrue(rep.passed)
        self.assertFalse(rep.has_unevaluated)
        self.assertEqual(rep.checks, plain.checks)
        self.assertIs(rep.stationary_bootstrap, sb)
        d = rep.to_dict()
        self.assertTrue(d["passed"])
        self.assertEqual(d["stationary_bootstrap"], sb.to_dict())
        self.assertEqual(d["stationary_bootstrap"]["expectancy_ci95_high_bps"],
                         str(sb.expectancy_ci95_high_bps))
        self.assertEqual(d["stationary_bootstrap"]["empirical_deff"],
                         str(sb.empirical_deff))
        json.dumps(d)  # JSON 化できること

    def test_bad_direct_sp3_does_not_change_pass_or_create_check(self):
        # 退行: SP-3 が G1Check 化 (閾値・合否付与) されるか passed を落とすと赤
        rep = run(stationary_bootstrap=sb_report())
        self.assertTrue(rep.passed)
        self.assertFalse(rep.has_unevaluated)
        self.assertFalse(any("bootstrap" in c.name or "sp3" in c.name
                             for c in rep.checks))
        sbd = rep.to_dict()["stationary_bootstrap"]
        self.assertEqual(sbd["role"], "diagnostic_only")
        self.assertEqual(sbd["expectancy_ci95_high_bps"], "-25.000000")
        self.assertEqual(sbd["empirical_deff"], "36.000000")


class TestUnevaluatedVisibility(unittest.TestCase):
    def test_missing_sp3_keeps_pass_but_marks_unevaluated_diagnostics(self):
        # 退行: SP-3 未添付で passed が変わる、欠落が has_unevaluated_diagnostics に
        # 出ない、または to_dict が数値を捏造／キーを省くと赤
        rep = run()
        self.assertIsNone(rep.stationary_bootstrap)
        self.assertTrue(rep.passed)
        self.assertFalse(rep.has_unevaluated)
        self.assertTrue(rep.has_unevaluated_diagnostics)
        d = rep.to_dict()
        self.assertEqual(d["stationary_bootstrap"], NOT_EVALUATED)
        self.assertTrue(d["has_unevaluated_diagnostics"])

    def test_all_diagnostics_and_sp3_evaluated_clears_flag(self):
        # 退行: 全 check 診断 (感度含む) と SP-3 evaluated が揃っても
        # has_unevaluated_diagnostics が True のままだと赤
        # (SP-4 配線後は SP-4 evaluated も揃えたときに False。SP-4 未添付は True)
        self.assertTrue(run(stationary_bootstrap=sb_report())
                        .has_unevaluated_diagnostics)
        rep = run(stationary_bootstrap=sb_report(),
                  sp4_control_excess=sp4_evaluated(200))
        self.assertFalse(any(c.passed is None for c in rep.checks))
        self.assertFalse(rep.has_unevaluated_diagnostics)
        self.assertFalse(rep.to_dict()["has_unevaluated_diagnostics"])

    def test_not_evaluated_sp3_marks_unevaluated(self):
        # 退行: トレード0件の SP-3 (status=not_evaluated) を評価済み扱いにすると赤
        sb = compute_stationary_bootstrap(_days(5), [], CAP)
        self.assertEqual(sb.status, "not_evaluated")
        rep = run(oos=metrics(round_trips=0), stationary_bootstrap=sb)
        self.assertTrue(rep.has_unevaluated_diagnostics)
        sbd = rep.to_dict()["stationary_bootstrap"]
        self.assertEqual(sbd["status"], "not_evaluated")
        self.assertIsNone(sbd["expectancy_bps"])

    def test_sp3_unevaluated_and_check_unevaluated_both_flag(self):
        # 退行: SP-3 evaluated を添付すると感度未評価 (既存 check 診断) の
        # 可視化が消えると赤
        rep = run(sensitivity=None, stationary_bootstrap=sb_report())
        self.assertTrue(rep.has_unevaluated_diagnostics)
        self.assertTrue(rep.passed)


class TestFailClosed(unittest.TestCase):
    def test_wrong_type_rejected(self):
        # 退行: StationaryBootstrapReport 以外 (辞書・文字列) を黙って添付できると赤
        for bad in (sb_report().to_dict(), "sp3", 1):
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaisesRegex(
                        ValueError, "must be StationaryBootstrapReport"):
                    run(stationary_bootstrap=bad)

    def test_orphan_sp3_without_oos_rejected(self):
        # 退行: oos=None なのに OOS 診断だけ添付できる (孤立診断) と赤
        for over in (dict(oos=None),
                     dict(oos=None, oos_cost2x=None, sensitivity=None,
                          oos_open_record=None)):
            with self.subTest(over=sorted(over)):
                with self.assertRaisesRegex(
                        ValueError, "requires oos metrics"):
                    run(stationary_bootstrap=sb_report(), **over)

    def test_trade_count_mismatch_rejected(self):
        # 退行: 別実行の診断 (件数不一致・bool 件数) を取り違えて添付できると赤
        cases = ((sb_report(trade_count=199), metrics(round_trips=200)),
                 (sb_report(trade_count=201), metrics(round_trips=200)))
        for sb, oos in cases:
            with self.subTest(tc=sb.trade_count):
                with self.assertRaisesRegex(
                        ValueError, "trade_count does not match oos.round_trips"):
                    run(oos=oos, stationary_bootstrap=sb)
        # bool 件数は共通検証 (構造整合) が件数照合より先に拒否する
        with self.assertRaisesRegex(
                ValueError, "trade_count must be a non-negative int"):
            run(oos=metrics(round_trips=1),
                stationary_bootstrap=sb_report(trade_count=True))

    def test_invalid_status_or_role_rejected_in_evaluate_and_direct(self):
        # 退行: 不正 status (合否風の値を含む)・不正 role を evaluate_g1 または
        # G1Report 直接構築で受け入れると赤
        digests = EvaluationDigests(D, AUX, ROLLS)
        cases = (("status", sb_report(status="passed")),
                 ("status", sb_report(status="evaluated ")),
                 ("status", sb_report(status=None)),
                 ("role", sb_report(role="gate")),
                 ("role", sb_report(role=None)))
        for field_name, sb in cases:
            with self.subTest(field=field_name, value=getattr(sb, field_name)):
                with self.assertRaisesRegex(
                        ValueError, f"stationary_bootstrap.{field_name} must be"):
                    run(stationary_bootstrap=sb)
                with self.assertRaisesRegex(
                        ValueError, f"stationary_bootstrap.{field_name} must be"):
                    G1Report(checks=(), evaluation_digests=digests,
                             stationary_bootstrap=sb)
        with self.assertRaisesRegex(ValueError,
                                    "must be StationaryBootstrapReport"):
            G1Report(checks=(), evaluation_digests=digests,
                     stationary_bootstrap={"status": "evaluated"})

    def test_direct_construction_default_none_and_kw_only_digests_intact(self):
        # 退行: 新フィールド追加で G1Report の既定 None・evaluation_digests の
        # 必須 kw_only 性が崩れると赤
        rep = G1Report(checks=(), evaluation_digests=EvaluationDigests(D, AUX, ROLLS))
        self.assertIsNone(rep.stationary_bootstrap)
        self.assertEqual(rep.to_dict()["stationary_bootstrap"], NOT_EVALUATED)
        with self.assertRaises(TypeError):
            G1Report(checks=(), stationary_bootstrap=sb_report())
        # frozen のまま (後から差し替えて検証を迂回できない)
        with self.assertRaises(Exception):
            rep.stationary_bootstrap = sb_report()  # type: ignore[misc]
        with self.assertRaisesRegex(ValueError, "role must be"):
            replace(rep, stationary_bootstrap=sb_report(role="x"))


class TestReportValidation(unittest.TestCase):
    """MAJOR-1: 規律定数・内部整合の共通検証 (evaluate_g1 と直接構築)。"""

    def assert_rejected(self, sb, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            run(oos=metrics(round_trips=200), stationary_bootstrap=sb)
        with self.assertRaisesRegex(ValueError, pattern):
            G1Report(checks=(), evaluation_digests=EvaluationDigests(D, AUX, ROLLS),
                     stationary_bootstrap=sb)

    def assert_accepted(self, sb):
        rep = run(oos=metrics(round_trips=sb.trade_count),
                  stationary_bootstrap=sb)
        self.assertTrue(rep.passed)
        self.assertIs(rep.stationary_bootstrap, sb)
        G1Report(checks=(), evaluation_digests=EvaluationDigests(D, AUX, ROLLS),
                 stationary_bootstrap=sb)
        json.dumps(rep.to_dict())

    def test_discipline_constant_mismatch_rejected(self):
        # 退行: テスト用上書き (iterations=300 等) で計算した報告を正式 G1 に
        # evaluate_g1／直接構築のどちらかで添付できると赤
        cases = (("iterations", 300), ("iterations", 10), ("iterations", 1),
                 ("iterations", DEFAULT_ITERATIONS + 1),
                 ("mean_block_length", 1), ("mean_block_length", 10),
                 ("mean_block_length", MEAN_BLOCK_LENGTH + 1),
                 ("seed", 1), ("seed", DEFAULT_SEED + 1))
        for name, value in cases:
            with self.subTest(field=name, value=value):
                self.assert_rejected(
                    sb_report(**{name: value}),
                    f"stationary_bootstrap.{name} must equal the SP-3 "
                    "discipline constant")

    def test_discipline_non_int_or_bool_rejected(self):
        # 退行: 規律定数欄の bool・float・文字列・None を受理する
        # (True==1 等の緩い比較で通す) と赤
        cases = (("iterations", True), ("iterations", float(DEFAULT_ITERATIONS)),
                 ("iterations", str(DEFAULT_ITERATIONS)), ("iterations", None),
                 ("mean_block_length", True),
                 ("mean_block_length", float(MEAN_BLOCK_LENGTH)),
                 ("seed", True), ("seed", Decimal(DEFAULT_SEED)), ("seed", None))
        for name, value in cases:
            with self.subTest(field=name, value=value):
                self.assert_rejected(
                    sb_report(**{name: value}),
                    f"stationary_bootstrap.{name} must be an int")

    def test_discipline_enforced_for_not_evaluated(self):
        # 退行: status=not_evaluated なら規律定数を見ずに通すと赤
        self.assert_rejected(ne_report(iterations=10),
                             "iterations must equal the SP-3 discipline")
        self.assert_rejected(ne_report(mean_block_length=1),
                             "mean_block_length must equal the SP-3 discipline")
        self.assert_rejected(ne_report(seed=DEFAULT_SEED + 1),
                             "seed must equal the SP-3 discipline")
        self.assert_rejected(ne_report(iterations=True),
                             "iterations must be an int")

    def test_structural_violations_rejected(self):
        # 退行: days／no_trade_days／trade_count の型・符号・大小関係の不整合を
        # 受理すると赤
        cases = ((dict(days=0), "days must be a positive int"),
                 (dict(days=-1), "days must be a positive int"),
                 (dict(days=True), "days must be a positive int"),
                 (dict(days=40.0), "days must be a positive int"),
                 (dict(no_trade_days=-1), "no_trade_days must be a non-negative int"),
                 (dict(no_trade_days=False), "no_trade_days must be a non-negative int"),
                 (dict(trade_count=-1), "trade_count must be a non-negative int"),
                 (dict(trade_count=200.0), "trade_count must be a non-negative int"),
                 (dict(no_trade_days=41), "no_trade_days must not exceed days"))
        for over, pattern in cases:
            with self.subTest(over=over):
                self.assert_rejected(sb_report(**over), pattern)

    def test_evaluated_inconsistencies_rejected(self):
        # 退行: evaluated で必須数値 None・非有限／非 Decimal・負の DD・CI 逆転・
        # 未定義件数の範囲外／CI 有無との不整合・DD 順序違反・トレード0件を
        # 受理すると赤
        finite = "must be a finite Decimal"
        nonneg = "must be non-negative"
        undef = "must be an int in 0..iterations"
        cases = (
            (dict(expectancy_bps=None), "expectancy_bps " + finite),
            (dict(expectancy_bps=Decimal("NaN")), "expectancy_bps " + finite),
            (dict(expectancy_bps=Decimal("-Infinity")), "expectancy_bps " + finite),
            (dict(expectancy_bps=-60.0), "expectancy_bps " + finite),
            (dict(expectancy_bps=-60), "expectancy_bps " + finite),
            (dict(max_drawdown_ratio_observed=None),
             "max_drawdown_ratio_observed " + finite),
            (dict(max_drawdown_ratio_p50=None), "max_drawdown_ratio_p50 " + finite),
            (dict(max_drawdown_ratio_p95=Decimal("Infinity")),
             "max_drawdown_ratio_p95 " + finite),
            (dict(max_drawdown_ratio_observed=Decimal("-0.1")),
             "max_drawdown_ratio_observed " + nonneg),
            (dict(max_drawdown_ratio_p90=Decimal("0.200000")),
             "p50 <= p90 <= p95"),
            (dict(max_drawdown_ratio_p95=Decimal("0.300000")),
             "p50 <= p90 <= p95"),
            (dict(expectancy_ci95_low_bps=Decimal("-20.000000")),
             "expectancy CI is inverted"),
            (dict(expectancy_ci95_high_bps=None),
             "expectancy_ci95_high_bps " + finite),
            (dict(expectancy_ci95_low_bps=Decimal("NaN")),
             "expectancy_ci95_low_bps " + finite),
            (dict(profit_factor_ci95_low=Decimal("0.600000")),
             "profit_factor CI is inverted"),
            (dict(profit_factor_ci95_low=Decimal("-0.100000")),
             "profit_factor_ci95_low " + nonneg),
            (dict(profit_factor_ci95_high=None),
             "profit_factor_ci95_high " + finite),
            (dict(expectancy_undefined_resamples=-1),
             "expectancy_undefined_resamples " + undef),
            (dict(expectancy_undefined_resamples=DEFAULT_ITERATIONS + 1),
             "expectancy_undefined_resamples " + undef),
            (dict(expectancy_undefined_resamples=False),
             "expectancy_undefined_resamples " + undef),
            (dict(expectancy_undefined_resamples=None),
             "expectancy_undefined_resamples " + undef),
            (dict(profit_factor_undefined_resamples=0.0),
             "profit_factor_undefined_resamples " + undef),
            (dict(expectancy_undefined_resamples=DEFAULT_ITERATIONS),
             "expectancy CI must be None when"),
            (dict(profit_factor_undefined_resamples=DEFAULT_ITERATIONS),
             "profit_factor CI must be None when"),
            (dict(empirical_deff=Decimal("-1")), "empirical_deff " + nonneg),
            (dict(profit_factor=Decimal("NaN")),
             r"profit_factor must be a finite non-negative Decimal, "
             r"Decimal\('Infinity'\) or None"),
            (dict(empirical_deff=Decimal("Infinity")), "empirical_deff " + finite),
            (dict(expectancy_block_se_bps=Decimal("Infinity")),
             "expectancy_block_se_bps " + finite),
            (dict(expectancy_iid_se_bps=2.8), "expectancy_iid_se_bps " + finite),
            (dict(expectancy_block_se_bps=Decimal("-17")),
             "expectancy_block_se_bps " + nonneg),
            (dict(trade_count=0), "evaluated requires trade_count > 0"),
            (dict(no_trade_days=40), "evaluated requires no_trade_days < days"),
        )
        for over, pattern in cases:
            with self.subTest(over=over):
                self.assert_rejected(sb_report(**over), pattern)

    def test_evaluated_with_all_numbers_none_rejected(self):
        # 退行: 数値が全て None の evaluated (計算結果のない「評価済み」) を
        # 受理すると赤
        self.assert_rejected(
            sb_report(**{f: None for f in SB_VALUE_FIELDS}),
            "must be a finite Decimal|must be an int in 0..iterations")

    def test_legitimately_none_optional_fields_accepted(self):
        # 退行: compute が正当に None を返す任意項目 (PF 点推定・SE・DEFF) や
        # 未定義件数=iterations に整合した CI None を誤って拒否すると赤
        accepted = (
            # 全トレード損益0 (真の 0/0): PF 点推定・PF CI が未定義
            dict(profit_factor=None, profit_factor_ci95_low=None,
                 profit_factor_ci95_high=None,
                 profit_factor_undefined_resamples=DEFAULT_ITERATIONS),
            # 全勝＋ノートレード日: 点推定 +∞、未定義と +∞ だけ (有限0件) で
            # 両端 Infinity
            dict(profit_factor=Decimal("Infinity"),
                 profit_factor_ci95_low=Decimal("Infinity"),
                 profit_factor_ci95_high=Decimal("Infinity"),
                 profit_factor_undefined_resamples=500,
                 profit_factor_infinite_resamples=DEFAULT_ITERATIONS - 500,
                 expectancy_undefined_resamples=500, no_trade_days=30),
            # +∞ 51件: m=2000、有限1949 < high rank 1950 -> 上端だけ Infinity
            dict(profit_factor_ci95_high=Decimal("Infinity"),
                 profit_factor_infinite_resamples=51),
            # +∞ 50件: 有限1950 = high rank 1950 -> 上端は有限のまま
            dict(profit_factor_infinite_resamples=50),
            # 未定義100件で m=1900: high rank=ceil(1852.5)=1853、+∞ 47件で
            # 有限1853 -> 有限、+∞ 48件で有限1852 -> Infinity (母数から未定義を除く)
            dict(profit_factor_undefined_resamples=100,
                 profit_factor_infinite_resamples=47),
            dict(profit_factor_undefined_resamples=100,
                 profit_factor_infinite_resamples=48,
                 profit_factor_ci95_high=Decimal("Infinity")),
            # N<2 等で SE・DEFF が未定義
            dict(expectancy_block_se_bps=None, expectancy_iid_se_bps=None,
                 empirical_deff=None),
            # 全リサンプルがトレード0件で期待値 CI も未定義
            dict(expectancy_ci95_low_bps=None, expectancy_ci95_high_bps=None,
                 expectancy_undefined_resamples=DEFAULT_ITERATIONS,
                 expectancy_block_se_bps=None, empirical_deff=None,
                 profit_factor_ci95_low=None, profit_factor_ci95_high=None,
                 profit_factor_undefined_resamples=DEFAULT_ITERATIONS),
            # DD 全0 (同値は順序違反ではない)・CI 端点一致・一部日ノートレード
            dict(max_drawdown_ratio_observed=Decimal("0"),
                 max_drawdown_ratio_p50=Decimal("0"),
                 max_drawdown_ratio_p90=Decimal("0"),
                 max_drawdown_ratio_p95=Decimal("0"),
                 expectancy_ci95_low_bps=Decimal("-25.000000"),
                 no_trade_days=39),
        )
        for over in accepted:
            with self.subTest(over=sorted(over)):
                self.assert_accepted(sb_report(**over))

    def test_real_compute_all_win_pf_infinity_accepted(self):
        # 退行: 既定値で実計算した全勝系列 (PF・PF CI 両端 Infinity) を共通検証が拒否する、または添付で合否・gate 項目が変わると赤
        days = _days(10)
        # 150件 (oos_sample_size の下限) にして合否が全 gate 合格のまま比較できる形
        trades = [_trade(d, 1000) for d in days for _ in range(15)]
        sb = compute_stationary_bootstrap(days, trades, CAP)
        self.assertEqual(sb.status, "evaluated")
        inf = Decimal("Infinity")
        self.assertEqual(sb.profit_factor, inf)
        self.assertEqual(sb.profit_factor_ci95_low, inf)
        self.assertEqual(sb.profit_factor_ci95_high, inf)
        self.assertEqual(sb.profit_factor_infinite_resamples, DEFAULT_ITERATIONS)
        self.assertEqual(sb.profit_factor_undefined_resamples, 0)
        self.assert_accepted(sb)
        oos = metrics(round_trips=len(trades))
        plain = run(oos=oos)
        rep = run(oos=oos, stationary_bootstrap=sb)
        self.assertEqual(rep.passed, plain.passed)
        self.assertEqual(rep.checks, plain.checks)
        sbd = rep.to_dict()["stationary_bootstrap"]
        self.assertEqual(sbd["profit_factor"], "Infinity")
        self.assertEqual(sbd["profit_factor_ci95_high"], "Infinity")
        json.dumps(rep.to_dict())

    def test_real_compute_all_win_with_no_trade_days_accepted(self):
        # 退行: 全勝でもノートレード日が多いと出る未定義リサンプル (+∞ と併存) を過剰に拒否すると赤
        days = _days(40)
        trades = [_trade(days[0], 1000) for _ in range(150)]
        sb = compute_stationary_bootstrap(days, trades, CAP)
        self.assertEqual(sb.status, "evaluated")
        self.assertGreater(sb.profit_factor_undefined_resamples, 0)
        self.assertGreater(sb.profit_factor_infinite_resamples, 0)
        self.assertEqual(sb.profit_factor_undefined_resamples
                         + sb.profit_factor_infinite_resamples,
                         DEFAULT_ITERATIONS)
        self.assertEqual(sb.profit_factor, Decimal("Infinity"))
        self.assert_accepted(sb)

    def test_pf_infinity_rank_violations_rejected(self):
        # 退行: PF の +∞ 件数・順位規約・非有限値の検証を緩める (件数和超過、順位と端の有限/Infinity 不一致、-Infinity/NaN 混入) と赤
        def fin(name, rank, finite):
            return re.escape(f"stationary_bootstrap.{name} must be a finite "
                             f"Decimal (nearest rank {rank} <= finite "
                             f"resamples {finite})")

        def inf(name, rank, finite):
            return re.escape(f"stationary_bootstrap.{name} must be "
                             f"Decimal('Infinity') (nearest rank {rank} > "
                             f"finite resamples {finite})")

        point = re.escape("stationary_bootstrap.profit_factor must be a finite "
                          "non-negative Decimal, Decimal('Infinity') or None")
        count = "profit_factor_infinite_resamples must be an int in 0..iterations"
        hi, lo = "profit_factor_ci95_high", "profit_factor_ci95_low"
        cases = (
            # 未定義 + +∞ > iterations
            (dict(profit_factor_undefined_resamples=1500,
                  profit_factor_infinite_resamples=501),
             "profit_factor_undefined_resamples \\+ profit_factor_infinite_"
             "resamples must not exceed iterations"),
            # 順位が有限側なのに端が Infinity
            (dict(profit_factor_infinite_resamples=50,
                  profit_factor_ci95_high=Decimal("Infinity")),
             fin(hi, 1950, 1950)),
            (dict(profit_factor_ci95_low=Decimal("Infinity"),
                  profit_factor_ci95_high=Decimal("Infinity")),
             fin(lo, 50, 2000)),
            (dict(profit_factor_undefined_resamples=100,
                  profit_factor_infinite_resamples=47,
                  profit_factor_ci95_high=Decimal("Infinity")),
             fin(hi, 1853, 1853)),
            # 順位が +∞ 側なのに端が有限
            (dict(profit_factor_infinite_resamples=51), inf(hi, 1950, 1949)),
            (dict(profit_factor_undefined_resamples=100,
                  profit_factor_infinite_resamples=48), inf(hi, 1853, 1852)),
            (dict(profit_factor_infinite_resamples=DEFAULT_ITERATIONS,
                  profit_factor_ci95_high=Decimal("Infinity")),
             inf(lo, 50, 0)),
            # -Infinity / NaN / 非 Decimal の PF
            (dict(profit_factor=Decimal("-Infinity")), point),
            (dict(profit_factor=Decimal("NaN")), point),
            (dict(profit_factor=float("inf")), point),
            (dict(profit_factor=Decimal("-0.5")), point),
            (dict(profit_factor_infinite_resamples=51,
                  profit_factor_ci95_high=Decimal("-Infinity")),
             inf(hi, 1950, 1949)),
            (dict(profit_factor_infinite_resamples=51,
                  profit_factor_ci95_high=Decimal("NaN")),
             inf(hi, 1950, 1949)),
            (dict(profit_factor_infinite_resamples=51,
                  profit_factor_ci95_high=float("inf")),
             inf(hi, 1950, 1949)),
            (dict(profit_factor_ci95_high=Decimal("NaN")), fin(hi, 1950, 2000)),
            (dict(profit_factor_ci95_low=Decimal("-Infinity")),
             fin(lo, 50, 2000)),
            # +∞ 件数の型・範囲
            (dict(profit_factor_infinite_resamples=None), count),
            (dict(profit_factor_infinite_resamples=True), count),
            (dict(profit_factor_infinite_resamples=-1), count),
            (dict(profit_factor_infinite_resamples=DEFAULT_ITERATIONS + 1), count),
        )
        for over, pattern in cases:
            with self.subTest(over=over):
                self.assert_rejected(sb_report(**over), pattern)
        # not_evaluated で +∞ 件数が非 None
        self.assert_rejected(
            ne_report(profit_factor_infinite_resamples=0),
            "not_evaluated must have profit_factor_infinite_resamples None")

    def test_not_evaluated_with_numbers_or_trades_rejected(self):
        # 退行: not_evaluated に数値・未定義件数が入る、trade_count>0、または
        # no_trade_days!=days の報告を受理すると赤
        self.assert_rejected(ne_report(trade_count=5),
                             "not_evaluated requires trade_count == 0")
        self.assert_rejected(ne_report(no_trade_days=39),
                             "not_evaluated requires no_trade_days == days")
        for name in SB_VALUE_FIELDS:
            value = 0 if name.endswith("_resamples") else Decimal("0")
            with self.subTest(field=name):
                self.assert_rejected(
                    ne_report(**{name: value}),
                    f"not_evaluated must have {name} None")
        # 規約どおりの not_evaluated は直接構築でも受理される
        G1Report(checks=(), evaluation_digests=EvaluationDigests(D, AUX, ROLLS),
                 stationary_bootstrap=ne_report())


class TestOpenDisciplineNotBypassed(unittest.TestCase):
    def test_sp3_without_open_record_fails_oos_open_recorded(self):
        # 退行: 開封記録なしで OOS 指標＋SP-3 を渡すと oos_open_recorded が
        # 合格／未評価になり、SP-3 添付が開封規律の抜け道になると赤
        rep = run(oos_open_record=None, stationary_bootstrap=sb_report())
        c = next(x for x in rep.checks if x.name == "oos_open_recorded")
        self.assertIs(c.passed, False)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.to_dict()["stationary_bootstrap"]["status"],
                         "evaluated")


class TestImportScope(unittest.TestCase):
    def test_g1_runner_sp3_imports_are_exactly_report_constants_and_compute(self):
        # 退行: g1_runner の SP-3 import が結果型・規律定数3つ・CI 分位点2つ・
        # 計算関数以外へ広がる、または規律定数・CI 分位点を import せず数値を
        # 複写すると赤。計算関数の呼び出し元が実OOSランナー
        # open_and_run_oos_full_with_sp3 / open_and_run_oos_full_with_diagnostics
        # だけであることは tests/test_sp3_oos_runner.py が固定する
        tree = ast.parse((ROOT / "src" / "daytrade_bot" / "g1_runner.py")
                         .read_text(encoding="utf-8"))
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (
                    node.module or "").endswith("sp3_stationary_bootstrap"):
                imported.extend(a.name for a in node.names)
            elif isinstance(node, ast.Import):
                self.assertFalse(any("sp3_stationary_bootstrap" in a.name
                                     for a in node.names))
        self.assertEqual(sorted(imported),
                         ["CI95_Q_HIGH", "CI95_Q_LOW", "DEFAULT_ITERATIONS",
                          "DEFAULT_SEED", "MEAN_BLOCK_LENGTH",
                          "StationaryBootstrapReport",
                          "compute_stationary_bootstrap"])
        for name in ("DEFAULT_ITERATIONS", "DEFAULT_SEED", "MEAN_BLOCK_LENGTH",
                     "CI95_Q_LOW", "CI95_Q_HIGH"):
            self.assertIs(getattr(g1_runner, name), getattr(sp3, name))

    def test_g1_rank_formula_matches_sp3(self):
        # 退行: g1_runner に複写した最近順位式が sp3 の _rank とずれる (境界で正当な PF CI を拒否／不正を通す) と赤
        for q in (sp3.CI95_Q_LOW, sp3.CI95_Q_HIGH):
            for m in list(range(1, 202)) + [1900, 1999, 2000]:
                self.assertEqual(g1_runner._sp3_nearest_rank(q, m),
                                 sp3._rank(q, m), (q, m))

    def test_only_g1_runner_imports_sp3_among_src(self):
        # 退行: g1_runner と sp6_futility 以外の src (合否ゲート・候補選択等) が SP-3 を import すると赤
        importers = set()
        for path in (ROOT / "src" / "daytrade_bot").glob("*.py"):
            if path.name == "sp3_stationary_bootstrap.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [a.name for a in node.names]
                if any("sp3_stationary_bootstrap" in name for name in names):
                    importers.add(path.name)
        self.assertEqual(importers, {"g1_runner.py", "sp6_futility.py"})


if __name__ == "__main__":
    unittest.main()
