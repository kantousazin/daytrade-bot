"""SP-4 対照超過診断の G1 レポート併記 (配線) のテスト。

合成データのみ (実データ・実OOS開封・試行計上なし、ダミー銘柄コードのみ)。
診断専用であり G1Report.passed / has_unevaluated に接続しないことを確認する。
各テストには「どの退行で赤になるか」を明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
import dataclasses
import json
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import sp4_control_excess as sp4  # noqa: E402
from daytrade_bot import v1_control  # noqa: E402
from daytrade_bot.ein4_digest_gate import EvaluationDigests  # noqa: E402
from daytrade_bot.g1_runner import (  # noqa: E402
    G1Report, LayerMetrics, evaluate_g1, sensitivity_variants,
)
from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade  # noqa: E402
from daytrade_bot.sp3_stationary_bootstrap import (  # noqa: E402
    DEFAULT_ITERATIONS as SP3_ITERATIONS, DEFAULT_SEED, MEAN_BLOCK_LENGTH,
    StationaryBootstrapReport,
)
from daytrade_bot.sp4_control_excess import (  # noqa: E402
    Sp4Diagnostic, compute_sp4_diagnostic,
)
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402
from daytrade_bot.v1_control import DEFAULT_ITERATIONS, ControlReport  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D, AUX, ROLLS = "a" * 64, "b" * 64, "c" * 64
DIGESTS = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS)
NOT_EVALUATED = {"status": "not_evaluated", "role": "diagnostic_only"}
BASE = datetime(2030, 1, 7, 9, 0, tzinfo=JST)


def digests() -> EvaluationDigests:
    return EvaluationDigests(D, AUX, ROLLS)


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


def sb_report() -> StationaryBootstrapReport:
    """件数200に合わせた evaluated の SP-3 診断 (test_sp3_g1_wiring と同形)。"""
    return StationaryBootstrapReport(
        status="evaluated", days=40, no_trade_days=0, trade_count=200,
        iterations=SP3_ITERATIONS, seed=DEFAULT_SEED,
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


def sp4_report(**over) -> Sp4Diagnostic:
    """件数200に合わせた直接構築の evaluated SP-4 診断 (算術整合済み)。"""
    base = dict(
        role="diagnostic_only", status="evaluated",
        actual_gross_mid_bps=Decimal("10"), control_mean_bps=Decimal("3"),
        control_median_bps=Decimal("4"), excess_vs_mean_bps=Decimal("7"),
        excess_vs_median_bps=Decimal("6"), percentile95_bps=Decimal("8"),
        p_hat=Decimal("0.01"), iterations_requested=DEFAULT_ITERATIONS,
        iterations_valid=DEFAULT_ITERATIONS, effective_round_trips=200,
        required_round_trips=150, max_positions=2,
        max_concurrent_positions=1, notes=())
    base.update(over)
    return Sp4Diagnostic(**base)


SP4_DERIVED = ("control_mean_bps", "control_median_bps", "excess_vs_mean_bps",
               "excess_vs_median_bps", "percentile95_bps", "p_hat")


def sp4_ne(**over) -> Sp4Diagnostic:
    """compute 規約どおりの not_evaluated (数値なし・iterations_valid=0)。"""
    base = dict(status="not_evaluated", actual_gross_mid_bps=None,
                iterations_valid=0, **{f: None for f in SP4_DERIVED})
    base.update(over)
    return sp4_report(**base)


def trade(code: str, start_min: int, end_min: int) -> ReplayTrade:
    entry = BASE + timedelta(minutes=start_min)
    exit_ = BASE + timedelta(minutes=end_min)
    return ReplayTrade(
        code=code, trading_date=entry.date(), qty=100,
        entry_time=entry, exit_time=exit_,
        entry_ref=Decimal("1000"), exit_ref=Decimal("1001"),
        entry_exec_price=Decimal("1000"), exit_exec_price=Decimal("1001"),
        net_pnl=Decimal("100"), exit_reason=ExitReason.STOP_LOSS,
        ambiguity=AmbiguityFlag.NONE)


def seq_trades(n: int):
    return tuple(trade(f"T{i % 9000 + 1:04d}", i * 10, i * 10 + 10)
                 for i in range(n))


def bad_real_sp4(n: int = 200) -> Sp4Diagnostic:
    """実計算の「悪い」SP-4 (実績が対照を下回り超過が負・p_hat 大)。"""
    control = ControlReport(
        status="evaluated", passed=False, actual_gross_mid_bps=Decimal("-5"),
        percentile95_bps=Decimal("35"), p_hat=Decimal("0.95"),
        iterations_requested=DEFAULT_ITERATIONS, iterations_valid=4,
        distribution=(Decimal("20"), Decimal("30"), Decimal("25"),
                      Decimal("35")),
        picks=())
    return compute_sp4_diagnostic(control, seq_trades(n), max_positions=2)


class TestDiagnosticOnly(unittest.TestCase):
    def test_bad_real_sp4_does_not_change_pass_and_is_reported(self):
        # 退行: 実計算の悪い SP-4 (超過負・p_hat 大) で passed／gate 項目が変わる、G1Check 化される、または to_dict に診断が出ないと赤
        diag = bad_real_sp4()
        self.assertEqual(diag.status, "evaluated")
        self.assertLess(diag.excess_vs_mean_bps, Decimal("0"))
        self.assertLess(diag.excess_vs_median_bps, Decimal("0"))
        self.assertGreater(diag.p_hat, Decimal("0.5"))
        plain = run()
        rep = run(sp4_control_excess=diag)
        self.assertTrue(plain.passed)
        self.assertTrue(rep.passed)
        self.assertFalse(rep.has_unevaluated)
        self.assertEqual(rep.checks, plain.checks)
        self.assertFalse(any("sp4" in c.name or "control" in c.name
                             for c in rep.checks))
        self.assertIs(rep.sp4_control_excess, diag)
        d = rep.to_dict()
        self.assertTrue(d["passed"])
        self.assertEqual(d["sp4_control_excess"], diag.to_dict())
        self.assertEqual(d["sp4_control_excess"]["excess_vs_mean_bps"], "-32.5")
        self.assertEqual(d["sp4_control_excess"]["p_hat"], "0.95")
        json.dumps(d)

    def test_below_150_round_trips_alone_does_not_change_pass(self):
        # 退行: SP-4 の effective_round_trips<150 が合否へ接続される (150往復ゲートの二重化・付け替え) と赤
        for n in (149, 150):
            with self.subTest(n=n):
                oos = metrics(round_trips=n)
                plain = run(oos=oos)
                rep = run(oos=oos, sp4_control_excess=sp4_report(
                    effective_round_trips=n))
                self.assertEqual(rep.passed, plain.passed)
                self.assertEqual(rep.has_unevaluated, plain.has_unevaluated)
                self.assertEqual(rep.checks, plain.checks)
                self.assertEqual(plain.passed, n >= 150)


class TestUnevaluatedVisibility(unittest.TestCase):
    def test_missing_sp4_keeps_pass_and_reports_not_evaluated(self):
        # 退行: SP-4 未添付で passed が変わる、欠落が has_unevaluated_diagnostics に出ない、または to_dict が数値を捏造／キーを省くと赤
        for sb in (None, sb_report()):
            with self.subTest(sp3=sb is not None):
                rep = run(stationary_bootstrap=sb)
                self.assertIsNone(rep.sp4_control_excess)
                self.assertTrue(rep.passed)
                self.assertFalse(rep.has_unevaluated)
                self.assertTrue(rep.has_unevaluated_diagnostics)
                d = rep.to_dict()
                self.assertEqual(d["sp4_control_excess"], NOT_EVALUATED)
                self.assertTrue(d["has_unevaluated_diagnostics"])

    def test_not_evaluated_sp4_marks_unevaluated(self):
        # 退行: control 未評価の SP-4 (status=not_evaluated) を評価済み扱いにする、または合否が変わると赤
        control = ControlReport("not_evaluated", None, None, None, None,
                                DEFAULT_ITERATIONS, 0, (), ())
        diag = compute_sp4_diagnostic(control, seq_trades(200), max_positions=2)
        self.assertEqual(diag.status, "not_evaluated")
        plain = run(stationary_bootstrap=sb_report())
        rep = run(stationary_bootstrap=sb_report(), sp4_control_excess=diag)
        self.assertTrue(rep.has_unevaluated_diagnostics)
        self.assertEqual(rep.passed, plain.passed)
        self.assertEqual(rep.checks, plain.checks)
        d = rep.to_dict()["sp4_control_excess"]
        self.assertEqual(d["status"], "not_evaluated")
        self.assertIsNone(d["excess_vs_mean_bps"])
        self.assertEqual(d["effective_round_trips"], 200)

    def test_all_diagnostics_evaluated_clears_flag(self):
        # 退行: 全 check 診断・SP-3・SP-4 が evaluated で揃っても has_unevaluated_diagnostics が True のまま、または SP-3 欠落を SP-4 が覆い隠すと赤
        rep = run(stationary_bootstrap=sb_report(),
                  sp4_control_excess=bad_real_sp4())
        self.assertFalse(any(c.passed is None for c in rep.checks))
        self.assertFalse(rep.has_unevaluated_diagnostics)
        self.assertFalse(rep.to_dict()["has_unevaluated_diagnostics"])
        self.assertTrue(run(sp4_control_excess=sp4_report())
                        .has_unevaluated_diagnostics)
        self.assertTrue(run(sensitivity=None, stationary_bootstrap=sb_report(),
                            sp4_control_excess=sp4_report())
                        .has_unevaluated_diagnostics)


class TestFailClosed(unittest.TestCase):
    def assert_rejected(self, diag, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            run(sp4_control_excess=diag)
        with self.assertRaisesRegex(ValueError, pattern):
            G1Report(checks=(), evaluation_digests=digests(),
                     sp4_control_excess=diag)

    def assert_accepted(self, diag):
        rep = run(oos=metrics(round_trips=diag.effective_round_trips),
                  sp4_control_excess=diag)
        self.assertIs(rep.sp4_control_excess, diag)
        G1Report(checks=(), evaluation_digests=digests(),
                 sp4_control_excess=diag)
        json.dumps(rep.to_dict())

    def test_wrong_type_rejected(self):
        # 退行: Sp4Diagnostic 以外 (辞書・文字列・数値) を evaluate_g1／直接構築で黙って添付できると赤
        for bad in (sp4_report().to_dict(), "sp4", 1):
            with self.subTest(bad=type(bad).__name__):
                self.assert_rejected(bad, "sp4_control_excess must be Sp4Diagnostic")

    def test_invalid_status_or_role_rejected(self):
        # 退行: 不正 status (合否風の値含む)・不正 role を受理すると赤
        cases = (("status", "passed"), ("status", "evaluated "), ("status", None),
                 ("role", "gate"), ("role", None))
        for name, value in cases:
            with self.subTest(field=name, value=value):
                self.assert_rejected(sp4_report(**{name: value}),
                                     f"sp4_control_excess.{name} must be")

    def test_required_round_trips_discipline(self):
        # 退行: required_round_trips が sp4 定数 150 と違う・bool/float/Decimal の報告を受理すると赤
        for value in (149, 151, 0, True, 150.0, Decimal(150), None):
            with self.subTest(value=value):
                self.assert_rejected(
                    sp4_report(required_round_trips=value),
                    "required_round_trips must equal the SP-4 constant 150")
                self.assert_rejected(
                    sp4_ne(required_round_trips=value),
                    "required_round_trips must equal the SP-4 constant 150")

    def test_iterations_m_discipline(self):
        # 退行: evaluated で M=1,000 (v1_control.DEFAULT_ITERATIONS) 以外・有効0件・valid>requested・bool 反復数を受理すると赤
        self.assert_rejected(
            sp4_report(iterations_requested=999, iterations_valid=999),
            r"requires iterations_requested == v1_control.DEFAULT_ITERATIONS \(1000\)")
        self.assert_rejected(
            sp4_report(iterations_requested=DEFAULT_ITERATIONS + 1),
            "requires iterations_requested == v1_control.DEFAULT_ITERATIONS")
        self.assert_rejected(sp4_report(iterations_valid=0),
                             "evaluated requires iterations_valid > 0")
        self.assert_rejected(sp4_report(iterations_valid=DEFAULT_ITERATIONS + 1),
                             "iterations_valid must not exceed iterations_requested")
        for name, value in (("iterations_requested", True),
                            ("iterations_requested", -1),
                            ("iterations_valid", 1.0),
                            ("iterations_valid", None)):
            with self.subTest(field=name, value=value):
                self.assert_rejected(sp4_report(**{name: value}),
                                     f"{name} must be a non-negative int")

    def test_structural_violations_rejected(self):
        # 退行: 往復数・M (max_positions)・同時保有の型／範囲不整合 (max_concurrent>M 等) を受理すると赤
        cases = (
            (dict(effective_round_trips=-1), "effective_round_trips must be a non-negative int"),
            (dict(effective_round_trips=True), "effective_round_trips must be a non-negative int"),
            (dict(effective_round_trips=200.0), "effective_round_trips must be a non-negative int"),
            (dict(max_positions=1, max_concurrent_positions=1), "max_positions must be an int >= 2"),
            (dict(max_positions=True), "max_positions must be an int >= 2"),
            (dict(max_positions=2.0), "max_positions must be an int >= 2"),
            (dict(max_concurrent_positions=3), "max_concurrent_positions must be an int in 0..max_positions"),
            (dict(max_concurrent_positions=-1), "max_concurrent_positions must be an int in 0..max_positions"),
            (dict(max_concurrent_positions=True), "max_concurrent_positions must be an int in 0..max_positions"),
        )
        for over, pattern in cases:
            with self.subTest(over=over):
                self.assert_rejected(sp4_report(**over), pattern)

    def test_evaluated_value_inconsistencies_rejected(self):
        # 退行: evaluated で超過の算術不整合・数値欠落・非有限／非 Decimal・p_hat 範囲外を受理すると赤
        finite = "must be a finite Decimal"
        cases = [
            (dict(excess_vs_mean_bps=Decimal("6")),
             "excess_vs_mean_bps must equal actual_gross_mid_bps - control_mean_bps"),
            (dict(excess_vs_median_bps=Decimal("7")),
             "excess_vs_median_bps must equal actual_gross_mid_bps - control_median_bps"),
            (dict(excess_vs_mean_bps=Decimal("-7")),
             "excess_vs_mean_bps must equal"),
            (dict(p_hat=Decimal("1.01")), r"p_hat must be in \[0, 1\]"),
            (dict(p_hat=Decimal("-0.01")), r"p_hat must be in \[0, 1\]"),
        ]
        for name in ("actual_gross_mid_bps",) + SP4_DERIVED:
            cases.append((dict(**{name: None}), f"{name} {finite}"))
            cases.append((dict(**{name: Decimal("NaN")}), f"{name} {finite}"))
            cases.append((dict(**{name: Decimal("Infinity")}), f"{name} {finite}"))
        cases.append((dict(control_mean_bps=3.0), f"control_mean_bps {finite}"))
        cases.append((dict(p_hat=0.01), f"p_hat {finite}"))
        for over, pattern in cases:
            with self.subTest(over=over):
                self.assert_rejected(sp4_report(**over), pattern)

    def test_legitimate_evaluated_boundaries_accepted(self):
        # 退行: p_hat 端点 0／1・負の超過・同時保有0・同時保有=往復数・往復0件の not_evaluated など正当な報告を過剰に拒否すると赤
        # (MINOR-1 で往復0件の evaluated は矛盾として拒否に変わったため、往復0件は not_evaluated で受理を固定する)
        for over in (dict(p_hat=Decimal("0")), dict(p_hat=Decimal("1")),
                     dict(actual_gross_mid_bps=Decimal("-5"),
                          excess_vs_mean_bps=Decimal("-8"),
                          excess_vs_median_bps=Decimal("-9")),
                     dict(max_concurrent_positions=0),
                     dict(effective_round_trips=2, max_concurrent_positions=2),
                     dict(max_positions=5, max_concurrent_positions=5),
                     dict(iterations_valid=1)):
            with self.subTest(over=sorted(over)):
                self.assert_accepted(sp4_report(**over))
        self.assert_accepted(sp4_ne(effective_round_trips=0,
                                    max_concurrent_positions=0))

    def test_not_evaluated_with_numbers_rejected(self):
        # 退行: not_evaluated に数値が入る・有効反復が残る・actual が非有限の報告を受理すると赤
        self.assert_rejected(sp4_ne(iterations_valid=1),
                             "not_evaluated requires iterations_valid == 0")
        for name in SP4_DERIVED:
            with self.subTest(field=name):
                self.assert_rejected(sp4_ne(**{name: Decimal("0")}),
                                     f"not_evaluated must have {name} None")
        self.assert_rejected(sp4_ne(actual_gross_mid_bps=Decimal("NaN")),
                             "actual_gross_mid_bps must be a finite Decimal")
        self.assert_rejected(sp4_ne(actual_gross_mid_bps=1.5),
                             "actual_gross_mid_bps must be a finite Decimal")
        # 規約どおりの not_evaluated (actual なし／有限 actual あり) は受理される
        self.assert_accepted(sp4_ne())
        self.assert_accepted(sp4_ne(actual_gross_mid_bps=Decimal("-3")))

    def test_orphan_sp4_without_oos_rejected(self):
        # 退行: oos=None なのに SP-4 だけ添付できる (孤立した OOS 診断) と赤
        for over in (dict(oos=None),
                     dict(oos=None, oos_cost2x=None, sensitivity=None,
                          oos_open_record=None)):
            with self.subTest(over=sorted(over)):
                with self.assertRaisesRegex(
                        ValueError, "sp4_control_excess requires oos metrics"):
                    run(sp4_control_excess=sp4_report(), **over)

    def test_effective_round_trips_mismatch_rejected(self):
        # 退行: 別実行の診断 (effective_round_trips と oos.round_trips の不一致) を取り違えて添付できると赤
        # n=0 は MINOR-1 の相互整合 (往復0件 evaluated／同時保有>往復数) に先に掛からないよう、
        # 規約どおりの not_evaluated (同時保有0) で件数不一致の拒否を確認する
        for n in (199, 201, 0):
            with self.subTest(n=n):
                diag = (sp4_report(effective_round_trips=n) if n else
                        sp4_ne(effective_round_trips=0, max_concurrent_positions=0))
                with self.assertRaisesRegex(
                        ValueError,
                        "effective_round_trips does not match oos.round_trips"):
                    run(oos=metrics(round_trips=200), sp4_control_excess=diag)

    def test_concurrency_exceeding_round_trips_rejected(self):
        # 退行: max_concurrent_positions > effective_round_trips の矛盾報告 (例: 往復0件で同時保有2) を evaluate_g1／直接構築で受理すると赤
        pattern = "max_concurrent_positions must not exceed effective_round_trips"
        for over in (dict(effective_round_trips=1, max_concurrent_positions=2),
                     dict(effective_round_trips=2, max_concurrent_positions=3,
                          max_positions=5)):
            with self.subTest(over=sorted(over)):
                self.assert_rejected(sp4_report(**over), pattern)
        self.assert_rejected(
            sp4_ne(effective_round_trips=0, max_concurrent_positions=2), pattern)

    def test_zero_round_trips_evaluated_rejected(self):
        # 退行: 往復0件なのに status="evaluated" の矛盾報告 (V-1 は0件で必ず not_evaluated) を evaluate_g1／直接構築で受理すると赤
        self.assert_rejected(
            sp4_report(effective_round_trips=0, max_concurrent_positions=0),
            "evaluated requires effective_round_trips > 0")

    def test_direct_construction_default_none_kw_only_and_frozen(self):
        # 退行: 新フィールド追加で G1Report の既定 None・evaluation_digests の必須 kw_only 性・frozen が崩れる、または replace で検証を迂回できると赤
        rep = G1Report(checks=(), evaluation_digests=digests())
        self.assertIsNone(rep.sp4_control_excess)
        self.assertEqual(rep.to_dict()["sp4_control_excess"], NOT_EVALUATED)
        with self.assertRaises(TypeError):
            G1Report(checks=(), sp4_control_excess=sp4_report())
        with self.assertRaises(dataclasses.FrozenInstanceError):
            rep.sp4_control_excess = sp4_report()  # type: ignore[misc]
        with self.assertRaisesRegex(ValueError, "sp4_control_excess.role must be"):
            replace(rep, sp4_control_excess=sp4_report(role="x"))
        with self.assertRaisesRegex(ValueError, "max_concurrent_positions"):
            replace(rep, sp4_control_excess=sp4_report(max_concurrent_positions=3))


class TestOpenDisciplineNotBypassed(unittest.TestCase):
    def test_sp4_without_open_record_fails_oos_open_recorded(self):
        # 退行: 開封記録なしで OOS 指標＋SP-4 を渡すと oos_open_recorded が合格／未評価になり、SP-4 添付が開封規律の抜け道になると赤
        rep = run(oos_open_record=None, sp4_control_excess=sp4_report())
        c = next(x for x in rep.checks if x.name == "oos_open_recorded")
        self.assertIs(c.passed, False)
        self.assertFalse(rep.passed)
        self.assertEqual(rep.to_dict()["sp4_control_excess"]["status"], "evaluated")


class TestImportScope(unittest.TestCase):
    def test_g1_runner_sp4_imports_are_report_and_constants_only(self):
        # 退行: g1_runner が実OOSランナー (open_and_run_oos_full_with_diagnostics) 以外で SP-4 の計算関数を呼ぶ、想定外の SP-4 名を import する、または規律定数を import せず数値を複写すると赤
        src = (ROOT / "src" / "daytrade_bot" / "g1_runner.py").read_text(encoding="utf-8")
        tree = ast.parse(src)
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and (
                    node.module or "").endswith("sp4_control_excess"):
                imported.extend(a.name for a in node.names)
            elif isinstance(node, ast.Import):
                self.assertFalse(any("sp4_control_excess" in a.name
                                     for a in node.names))
        self.assertEqual(sorted(imported),
                         ["MIN_MAX_POSITIONS", "REQUIRED_ROUND_TRIPS", "ROLE",
                          "Sp4Diagnostic", "compute_sp4_diagnostic"])
        # 計算関数の呼び出し元は実OOSランナー1関数だけ (検証経路は計算しない)
        callers = [fn.name for fn in ast.walk(tree)
                   if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef))
                   for node in ast.walk(fn)
                   if isinstance(node, ast.Call)
                   and isinstance(node.func, ast.Name)
                   and node.func.id == "compute_sp4_diagnostic"]
        self.assertEqual(callers, ["open_and_run_oos_full_with_diagnostics"])
        self.assertIs(g1_runner.SP4_REQUIRED_ROUND_TRIPS, sp4.REQUIRED_ROUND_TRIPS)
        self.assertIs(g1_runner.SP4_MIN_MAX_POSITIONS, sp4.MIN_MAX_POSITIONS)
        self.assertIs(g1_runner.SP4_ROLE, sp4.ROLE)
        self.assertIs(g1_runner.V1_DEFAULT_ITERATIONS, v1_control.DEFAULT_ITERATIONS)


if __name__ == "__main__":
    unittest.main()
