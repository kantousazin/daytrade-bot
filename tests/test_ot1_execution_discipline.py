"""OT-1 執行バリアント直積禁止・DSR計上境界 (P-2準拠4要件) のテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import ast
import copy
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.ot1_execution_discipline import (
    CATEGORY_EXECUTION_VARIANT,
    CATEGORY_SAFETY_DEVICE,
    DEFAULT_EXECUTION_METHOD_ID,
    REQUIREMENT_IDS,
    classify_execution_change,
    dsr_trials_for_execution_change,
    oos_consumption_for_execution_change,
    registry_as_dict,
    validate_registry,
    validate_stage_execution_plan,
)

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_FILE = ROOT / "ot1_execution_discipline_registry.json"
SRC = ROOT / "src" / "daytrade_bot" / "ot1_execution_discipline.py"


def _exempt_kwargs(**overrides):
    kw = dict(backtest_invariant=True, derived_without_pnl_tuning=True,
              tail_only_activation=True, ab_compared=False)
    kw.update(overrides)
    return kw


class RegistryTests(unittest.TestCase):
    def test_registry_file_matches_code(self):
        # 赤になる退行: 台帳JSONとコード上の凍結規約の乖離
        data = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(data, registry_as_dict())
        self.assertEqual(validate_registry(data), registry_as_dict())

    def test_registry_rejects_tampered_values(self):
        # 赤になる退行: 凍結値 (M=1・4要件・OOS枠) の改変が素通りする
        base = registry_as_dict()
        for mutate in (
            lambda d: d["stage12_rule"].update(execution_method_count=2),
            lambda d: d["stage12_rule"].update(cartesian_product_forbidden=False),
            lambda d: d["safety_device_exemption"].update(
                requirements=REQUIREMENT_IDS[:3]),
            lambda d: d["safety_device_exemption"].update(dsr_trials_added=1),
            lambda d: d["execution_change_accounting"].update(oos_open_max_total=99),
            lambda d: d["execution_change_accounting"].update(
                oos_evaluation_consumes_open_quota=False),
            lambda d: d.update(extra_rule={}),
            lambda d: d["default_execution_method"].update(method_id="limit_entry"),
        ):
            data = copy.deepcopy(base)
            mutate(data)
            with self.assertRaises(ValueError):
                validate_registry(data)

    def test_registry_rejects_non_mapping(self):
        # 赤になる退行: 非dict台帳が検証を素通りする
        with self.assertRaises(ValueError):
            validate_registry([("stage12_rule", {})])


class ClassificationTests(unittest.TestCase):
    def test_all_four_requirements_met_is_exempt(self):
        # 赤になる退行: 4要件を全て満たす安全装置がDSR計上対象に誤分類される
        c = classify_execution_change(**_exempt_kwargs())
        self.assertEqual(c.category, CATEGORY_SAFETY_DEVICE)
        self.assertTrue(c.dsr_exempt)
        self.assertEqual(c.missing_requirements, ())

    def test_each_missing_requirement_forces_counted(self):
        # 赤になる退行: 要件が1つ欠けた変更がDSR非計上で通る (P-2違反の抜け穴)
        cases = [
            (dict(backtest_invariant=False), "backtest_invariance"),
            (dict(derived_without_pnl_tuning=False), "no_pnl_tuning"),
            (dict(tail_only_activation=False), "tail_only_activation"),
            (dict(ab_compared=True), "no_ab_comparison"),
        ]
        for overrides, missing in cases:
            c = classify_execution_change(**_exempt_kwargs(**overrides))
            self.assertEqual(c.category, CATEGORY_EXECUTION_VARIANT)
            self.assertFalse(c.dsr_exempt)
            self.assertEqual(c.missing_requirements, (missing,))

    def test_ab_comparison_alone_forces_counted(self):
        # 赤になる退行: 損益のA/B比較で選んだ方式が「安全装置」と自称できる
        c = classify_execution_change(**_exempt_kwargs(ab_compared=True))
        self.assertEqual(c.category, CATEGORY_EXECUTION_VARIANT)

    def test_non_bool_inputs_rejected(self):
        # 赤になる退行: 真偽値以外の申告 (1/None等) で分類が誤作動する
        with self.assertRaises(TypeError):
            classify_execution_change(**_exempt_kwargs(backtest_invariant=1))
        with self.assertRaises(TypeError):
            classify_execution_change(**_exempt_kwargs(ab_compared=None))


class StagePlanTests(unittest.TestCase):
    def test_default_single_method_passes(self):
        # 赤になる退行: 既定方式1種の正規計画が拒否される
        self.assertEqual(
            validate_stage_execution_plan([DEFAULT_EXECUTION_METHOD_ID]),
            DEFAULT_EXECUTION_METHOD_ID)

    def test_cartesian_product_plan_rejected(self):
        # 赤になる退行: Stage1/2で執行方式2種の直積探索計画が通る
        with self.assertRaises(ValueError):
            validate_stage_execution_plan(
                [DEFAULT_EXECUTION_METHOD_ID, "limit_entry_ioc"])

    def test_method_substitution_rejected_in_stage12(self):
        # 赤になる退行: Stage1/2の途中で既定方式を別方式へ差し替えられる
        with self.assertRaises(ValueError):
            validate_stage_execution_plan(["limit_entry_ioc"])
        with self.assertRaises(ValueError):
            validate_stage_execution_plan([])

    def test_string_input_rejected(self):
        # 赤になる退行: 文字列1本が「方式1種の列」と誤認される
        with self.assertRaises(TypeError):
            validate_stage_execution_plan(DEFAULT_EXECUTION_METHOD_ID)


class ChangeAccountingTests(unittest.TestCase):
    def test_dsr_addition_equals_evaluated_count(self):
        # 赤になる退行: 評価した代替方式の実数とDSR加算数がずれる
        self.assertEqual(dsr_trials_for_execution_change(1), 1)
        self.assertEqual(dsr_trials_for_execution_change(2), 2)

    def test_zero_counting_evaluated_change_rejected(self):
        # 赤になる退行: 評価済み変更をDSR試行数+0と申告できる (P-2違反)
        with self.assertRaises(ValueError):
            dsr_trials_for_execution_change(0)
        with self.assertRaises(TypeError):
            dsr_trials_for_execution_change(True)
        with self.assertRaises(TypeError):
            dsr_trials_for_execution_change(1.5)

    def test_oos_evaluation_consumes_quota(self):
        # 赤になる退行: OOSで執行変更を評価しても開封枠を消費しない扱いになる
        used = oos_consumption_for_execution_change(evaluates_on_oos=True)
        self.assertTrue(used["consumes_oos_open"])
        self.assertEqual((used["max_total"], used["max_per_family"]), (4, 2))
        unused = oos_consumption_for_execution_change(evaluates_on_oos=False)
        self.assertFalse(unused["consumes_oos_open"])


class IsolationTests(unittest.TestCase):
    def test_module_does_not_import_execution_stack(self):
        # 赤になる退行: 規約モジュールが執行系へ接続し分類が執行に影響する
        tree = ast.parse(SRC.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        for forbidden in ("replay", "risk_gate", "paper", "broker_kabu",
                          "strategy_orb", "trial_ledger", "g1_runner"):
            self.assertNotIn(forbidden, imported)
            self.assertNotIn(f"daytrade_bot.{forbidden}", imported)


if __name__ == "__main__":
    unittest.main()
