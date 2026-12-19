"""P0-NONORB-01 非ORB候補の事前登録台帳 (nonorb_preregistry) のテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import json
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

from daytrade_bot.nonorb_preregistry import (
    ENTRY_SYSTEMS,
    MAX_PARAMS,
    NONORB_REGISTRY,
    NonOrbCandidateSpec,
    overlap_decision,
    registry_as_dicts,
    registry_document,
    stage1_order,
    total_dsr_planned_trials,
    validate_nonorb_registry,
)

ROOT = Path(__file__).resolve().parent.parent


def _by_id(cid: str) -> NonOrbCandidateSpec:
    return next(s for s in NONORB_REGISTRY if s.candidate_id == cid)


def _with(*extra: NonOrbCandidateSpec) -> tuple[NonOrbCandidateSpec, ...]:
    return NONORB_REGISTRY + tuple(extra)


def _swap(cid: str, new: NonOrbCandidateSpec) -> tuple[NonOrbCandidateSpec, ...]:
    return tuple(new if s.candidate_id == cid else s for s in NONORB_REGISTRY)


class TestRegistryContents(unittest.TestCase):
    def test_three_candidates_registered(self):
        # 退行: 採用3件 (CAND1-E0/E4, CAND3-E0) の欠落・余計な追加で赤
        self.assertEqual(sorted(s.candidate_id for s in NONORB_REGISTRY),
                         ["CAND1-E0", "CAND1-E4", "CAND3-E0"])
        validate_nonorb_registry()

    def test_stage1_order(self):
        # 退行: Stage1 優先順位 (1=CAND3-E0, 2=CAND1-E4, 3=CAND1-E0) が崩れると赤
        self.assertEqual(stage1_order(), ["CAND3-E0", "CAND1-E4", "CAND1-E0"])
        self.assertEqual(_by_id("CAND3-E0").stage1_priority, 1)
        self.assertEqual(_by_id("CAND1-E4").stage1_priority, 2)
        self.assertEqual(_by_id("CAND1-E0").stage1_priority, 3)

    def test_cand1_params_frozen(self):
        # 退行: 候補1の固定値 (L_rvol=20, N_warm=15) やグリッド値の改変で赤
        for cid in ("CAND1-E0", "CAND1-E4"):
            s = _by_id(cid)
            self.assertEqual(dict(s.fixed_params), {"L_rvol": "20", "N_warm": "15"})
            self.assertEqual(dict(s.grid_params),
                             {"theta_rvol": ("2.0", "3.0", "4.0"),
                              "m_stop": ("1.0", "1.5", "2.0")})
            self.assertEqual(s.entry_system, ENTRY_SYSTEMS["CAND1"])

    def test_cand3_params_frozen(self):
        # 退行: 候補3の固定4値の改変や、グリッドが追加されると赤
        s = _by_id("CAND3-E0")
        self.assertEqual(dict(s.fixed_params),
                         {"theta_min": "0.015", "theta_max": "0.060",
                          "W_PM": "30", "k_stop": "0.50"})
        self.assertEqual(s.grid_params, ())
        self.assertEqual(s.exit_variant, "E0")


class TestDsrCount(unittest.TestCase):
    def test_total_is_19(self):
        # 退行: 新規 DSR planned 合計が +19 からずれると赤
        self.assertEqual(total_dsr_planned_trials(), 19)

    def test_breakdown_18_plus_1(self):
        # 退行: 候補1 の全数計上 (2ID x 9=18) や候補3 の 1 が崩れると赤
        cand1 = sum(s.dsr_planned_trials for s in NONORB_REGISTRY
                    if s.candidate_id.startswith("CAND1-"))
        cand3 = sum(s.dsr_planned_trials for s in NONORB_REGISTRY
                    if s.candidate_id.startswith("CAND3-"))
        self.assertEqual((cand1, cand3), (18, 1))

    def test_grid_product_is_9(self):
        # 退行: 3x3 グリッドの値数変更や dsr_planned_trials との不一致で赤
        for cid in ("CAND1-E0", "CAND1-E4"):
            s = _by_id(cid)
            self.assertEqual(s.grid_size, 9)
            self.assertEqual(s.dsr_planned_trials, 9)
        self.assertEqual(_by_id("CAND3-E0").grid_size, 1)

    def test_dsr_mismatch_with_grid_rejected(self):
        # 退行: グリッド積と dsr_planned_trials の不一致 (過小計上) を通すと赤
        bad = replace(_by_id("CAND1-E0"), dsr_planned_trials=1)
        with self.assertRaises(ValueError):
            validate_nonorb_registry(_swap("CAND1-E0", bad))

    def test_total_mismatch_rejected(self):
        # 退行: 合計19の検証が外れ、余計な grid 拡張が台帳に入ると赤
        s = _by_id("CAND1-E4")
        grid4 = (("theta_rvol", ("2.0", "3.0", "4.0", "5.0")),
                 ("m_stop", ("1.0", "1.5", "2.0")))
        bad = replace(s, grid_params=grid4, dsr_planned_trials=12)
        with self.assertRaises(ValueError):
            validate_nonorb_registry(_swap("CAND1-E4", bad))


class TestParamRules(unittest.TestCase):
    def test_param_count_le_4(self):
        # 退行: 候補あたりパラメータ数 (固定+探索) が4を超えると赤
        for s in NONORB_REGISTRY:
            self.assertLessEqual(s.param_count, MAX_PARAMS)
        self.assertEqual(MAX_PARAMS, 4)

    def test_fifth_param_rejected(self):
        # 退行: 5個目のパラメータ追加を validate が拒否しなくなると赤
        s = _by_id("CAND3-E0")
        bad = replace(s, fixed_params=s.fixed_params + (("extra", "1"),))
        with self.assertRaises(ValueError):
            validate_nonorb_registry(_swap("CAND3-E0", bad))

    def test_grid_duplicate_value_rejected(self):
        # 退行: グリッド値の重複 ("2.0" と "2.00") を通すと赤
        s = _by_id("CAND1-E0")
        grid = (("theta_rvol", ("2.0", "2.00", "4.0")),
                ("m_stop", ("1.0", "1.5", "2.0")))
        with self.assertRaises(ValueError):
            validate_nonorb_registry(_swap("CAND1-E0", replace(s, grid_params=grid)))

    def test_grid_nonpositive_value_rejected(self):
        # 退行: グリッド値の非正数 (0 や負) を通すと赤
        s = _by_id("CAND1-E0")
        for v in ("0", "-1.0"):
            grid = (("theta_rvol", ("2.0", "3.0", v)),
                    ("m_stop", ("1.0", "1.5", "2.0")))
            with self.assertRaises(ValueError):
                validate_nonorb_registry(
                    _swap("CAND1-E0", replace(s, grid_params=grid)))


class TestFailClosed(unittest.TestCase):
    def test_cand2_rejected(self):
        # 退行: 不採用の候補2 (パニックリバーサル) が台帳に混入しても通ると赤
        bad = replace(_by_id("CAND1-E0"), candidate_id="CAND2-E0",
                      stage1_priority=9)
        with self.assertRaises(ValueError):
            validate_nonorb_registry(_with(bad))

    def test_cand4_rejected(self):
        # 退行: 不採用の候補4 (ギャップ後初押し) が台帳に混入しても通ると赤
        bad = replace(_by_id("CAND1-E0"), candidate_id="CAND4-E0",
                      stage1_priority=9)
        with self.assertRaises(ValueError):
            validate_nonorb_registry(_with(bad))

    def test_panic_or_gap_entry_system_rejected(self):
        # 退行: ID を偽装しても entry_system 名で候補2/4系統を検知できなくなると赤
        for name in ("PANIC_REVERSAL", "GAP_FIRST_PULLBACK"):
            bad = replace(_by_id("CAND1-E0"), entry_system=name)
            with self.assertRaises(ValueError):
                validate_nonorb_registry(_swap("CAND1-E0", bad))

    def test_cand3_e4_rejected(self):
        # 退行: 構造的不両立で除外した CAND3-E4 が混入しても通ると赤
        bad = replace(_by_id("CAND3-E0"), candidate_id="CAND3-E4",
                      exit_variant="E4", stage1_priority=9)
        with self.assertRaises(ValueError):
            validate_nonorb_registry(_with(bad))

    def test_unknown_exit_variant_rejected(self):
        # 退行: E0/E4 以外 (E1 固定R利確等) のエグジット変種を通すと赤
        bad = replace(_by_id("CAND1-E0"), candidate_id="CAND1-E1",
                      exit_variant="E1", stage1_priority=9)
        with self.assertRaises(ValueError):
            validate_nonorb_registry(_with(bad))

    def test_duplicate_id_rejected(self):
        # 退行: 同一 candidate_id の二重登録 (DSR 二重計上) を通すと赤
        dup = replace(_by_id("CAND1-E0"), stage1_priority=9)
        with self.assertRaises(ValueError):
            validate_nonorb_registry(_with(dup))

    def test_excluded_not_in_candidates(self):
        # 退行: 除外記録 (候補2/4/CAND3-E4) が candidates 側に紛れ込むと赤
        doc = registry_document()
        cand_ids = {c["candidate_id"] for c in doc["candidates"]}
        excl_ids = {e["id"] for e in doc["excluded_not_registered"]}
        self.assertEqual(excl_ids, {"CAND2", "CAND4", "CAND3-E4"})
        self.assertFalse(cand_ids & excl_ids)
        self.assertTrue(all(e["dsr_counted"] == 0
                            for e in doc["excluded_not_registered"]))


class TestOverlapDecision(unittest.TestCase):
    def test_exactly_half_not_skipped(self):
        # 退行: 閾値比較が >= になり 0.5 ちょうどで見送ると赤
        self.assertFalse(overlap_decision(Decimal("0.5"), Decimal("-100")))

    def test_above_half_and_nonpositive_pnl_skipped(self):
        # 退行: Overlap>0.5 かつ 非重複純損益<=0 で見送らなくなると赤 (0 境界含む)
        self.assertTrue(overlap_decision(Decimal("0.51"), Decimal("-1")))
        self.assertTrue(overlap_decision(Decimal("0.51"), Decimal("0")))

    def test_positive_pnl_not_skipped(self):
        # 退行: 非重複サブセットが黒字なのに見送ってしまうと赤
        self.assertFalse(overlap_decision(Decimal("0.51"), Decimal("0.01")))
        self.assertFalse(overlap_decision(Decimal("1"), Decimal("1")))

    def test_ratio_out_of_range_rejected(self):
        # 退行: [0,1] 外や非有限の ratio を黙って判定に使うと赤
        for r in (Decimal("-0.01"), Decimal("1.01"), Decimal("NaN"),
                  float("inf")):
            with self.assertRaises(ValueError):
                overlap_decision(r, Decimal("0"))

    def test_nonfinite_pnl_rejected(self):
        # 退行: 非有限の pnl (NaN/Inf) を黙って判定に使うと赤
        for p in (Decimal("NaN"), Decimal("Infinity"), float("-inf")):
            with self.assertRaises(ValueError):
                overlap_decision(Decimal("0.6"), p)


class TestJsonFile(unittest.TestCase):
    def test_json_file_matches_registry(self):
        # 退行: nonorb_candidate_registry.json とコード台帳がずれると赤
        doc = json.loads((ROOT / "nonorb_candidate_registry.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual(doc, registry_document())
        self.assertEqual(doc["candidates"], registry_as_dicts())
        self.assertEqual(doc["dsr_planned_total"], 19)
        self.assertEqual(doc["stage1_order"], ["CAND3-E0", "CAND1-E4", "CAND1-E0"])

    def test_json_serializable(self):
        # 退行: 台帳ドキュメントが JSON 化できない型を含むようになると赤
        json.dumps(registry_document(), ensure_ascii=False)


if __name__ == "__main__":
    unittest.main()
