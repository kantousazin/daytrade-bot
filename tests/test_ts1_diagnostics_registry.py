"""TS-1 MFE/MAE 診断 (D1〜D6) 事前登録台帳と非ゲート統制スキーマのテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.ts1_diagnostics_registry import (
    COMMON_CONVENTIONS, MAX_PARAMS, REGISTRY, TIMESTOP_REJECTION,
    registry_as_dicts, registry_document, validate_gate_config,
    validate_registry,
)

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_FILE = ROOT / "ts1_diagnostics_registry.json"


class TestRegistry(unittest.TestCase):
    def test_six_diagnostics_in_order(self):
        # 退行検知: D1〜D6 の欠落・重複・順序崩れで台帳が黙って変わると赤になる
        self.assertEqual([s.diagnostic_id for s in REGISTRY],
                         ["D1", "D2", "D3", "D4", "D5", "D6"])
        validate_registry()

    def test_stage_assignment(self):
        # 退行検知: Stage2専用診断 (D4〜D6) が Stage1 に混入すると赤になる
        stages = {s.diagnostic_id: s.stage for s in REGISTRY}
        for did in ("D1", "D2", "D3"):
            self.assertEqual(stages[did], "stage1_and_stage2")
        for did in ("D4", "D5", "D6"):
            self.assertEqual(stages[did], "stage2_only")

    def test_no_gate_connection_no_thresholds(self):
        # 退行検知: 診断がゲート接続されたり閾値を持ったりすると赤になる
        for spec in REGISTRY:
            self.assertFalse(spec.gate_connected)
            self.assertFalse(spec.as_dict()["has_threshold"])
        bad = replace(REGISTRY[0], gate_connected=True)
        with self.assertRaises(ValueError):
            validate_registry((bad,) + REGISTRY[1:])

    def test_registry_file_matches_code(self):
        # 退行検知: 台帳 JSON とコード側凍結定義が乖離すると赤になる
        doc = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(doc, registry_document())
        self.assertEqual(doc["diagnostics"], registry_as_dicts())

    def test_common_conventions_frozen(self):
        # 退行検知: 昼休み除外・MFE_strict 主指標・IS分離出力の規約が外れると赤になる
        self.assertEqual(COMMON_CONVENTIONS["elapsed_minutes"],
                         "trading_minutes_excluding_lunch_1130_1230")
        self.assertEqual(COMMON_CONVENTIONS["mfe_primary_series"],
                         "mfe_strict_stop_first")
        self.assertTrue(
            COMMON_CONVENTIONS["split_outputs_physically_separate_files"])
        self.assertEqual(COMMON_CONVENTIONS["dsr_trials_added"], 0)
        self.assertEqual(COMMON_CONVENTIONS["new_trading_params_added"], 0)

    def test_d1_tau_and_two_cohorts(self):
        # 退行検知: D1 の tau 集合や2コホート並列が崩れると赤になる
        d1 = dict(REGISTRY[0].details)
        self.assertEqual(d1["tau_minutes"], "5,10,15,30,60")
        self.assertEqual(d1["cohorts"], "all_entries,still_holding")

    def test_d3_primary_secondary_distinction(self):
        # 退行検知: D3 で捕捉率 eta が主指標化 (ゼロ除算リスク) すると赤になる
        d3 = dict(REGISTRY[2].details)
        self.assertEqual(d3["primary_metric"], "giveback_amount_g")
        self.assertEqual(d3["secondary_metric"], "capture_ratio_eta")
        self.assertEqual(d3["eta_subset"], "mfe_total>=0.5R")

    def test_timestop_rejected_with_five_conditions(self):
        # 退行検知: タイムストップ不採用確定や再検討5条件が消えると赤になる
        self.assertEqual(TIMESTOP_REJECTION["fixed_time_stop"], "rejected")
        self.assertEqual(
            TIMESTOP_REJECTION["mfe_threshold_no_progress_exit"], "rejected")
        self.assertEqual(
            len(TIMESTOP_REJECTION["reconsideration_conditions"]), 5)


class TestGateConfigSchema(unittest.TestCase):
    def test_valid_gate_config_passes(self):
        # 退行検知: 通常のゲート設定まで誤って拒否するようになると赤になる
        validate_gate_config({
            "max_params": 4,
            "stage1": {"min_gross_bps": 10},
            "stage2": {"cost_multiplier": 2.0, "sensitivity_pct": 20},
        })
        validate_gate_config({})  # max_params 欠落は既定4として許容

    def test_max_params_must_be_four(self):
        # 退行検知: パラメータ上限バリデータが緩むと赤になる
        self.assertEqual(MAX_PARAMS, 4)
        for bad in (3, 5, "4", None):
            with self.assertRaises(ValueError):
                validate_gate_config({"max_params": bad})

    def test_diagnostic_threshold_keys_rejected(self):
        # 退行検知: mfe/mae/giveback/holding 系閾値がゲート設定へ混入すると赤になる
        for key in ("mfe_threshold", "MAE_LIMIT", "giveback_ratio",
                    "holding_minutes_cap", "time_stop_minutes"):
            with self.assertRaises(ValueError, msg=key):
                validate_gate_config({"stage2": {key: 1.0}})

    def test_nested_forbidden_key_rejected(self):
        # 退行検知: ネストした dict 内の混入を見逃すようになると赤になる
        with self.assertRaises(ValueError):
            validate_gate_config(
                {"stage1": {"nested": {"deep": {"mae_stop": 0.5}}}})

    def test_non_mapping_rejected(self):
        # 退行検知: 非 Mapping の設定が素通りすると赤になる
        with self.assertRaises(ValueError):
            validate_gate_config([("max_params", 4)])


if __name__ == "__main__":
    unittest.main()
