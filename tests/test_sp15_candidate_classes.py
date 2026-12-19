"""SP-15 凍結分類表 (sp15_candidate_classes) のテスト。合成・登録値のみ。
各テストは退行検知を1行で明記する。"""
from __future__ import annotations

import dataclasses
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import natr_filter, nonorb_preregistry, preregistry  # noqa: E402
from daytrade_bot import range_window_candidates as range_window  # noqa: E402
from daytrade_bot.sp15_candidate_classes import (  # noqa: E402
    candidate_class_table, classification_planned_trials, classify_trial,
    validate_class_table)
from daytrade_bot.trial_ledger import compute_rule_spec_hash  # noqa: E402


class TestClassTable(unittest.TestCase):
    def setUp(self):
        self.t = candidate_class_table()

    def test_covers_all_registries_exactly(self):
        # 退行: 台帳の候補が表から漏れる／表に未登録候補が混ざる
        expected = {c.candidate_id for c in (
            *preregistry.REGISTRY, *natr_filter.REGISTRY,
            *range_window.REGISTRY, *nonorb_preregistry.NONORB_REGISTRY)}
        self.assertEqual(set(self.t), expected)
        self.assertNotIn("IMP-1", self.t)

    def test_classifications_and_families(self):
        # 退行: CAND1 の E0/E4 が別系統になり K-2 系統枠が緩む
        self.assertEqual(self.t["ORB-E0"].classification, "baseline_orb")
        self.assertEqual(self.t["ORB-E0"].strategy_family, "ORB")
        self.assertEqual(self.t["ORB-NATR14-E4"].classification,
                         "filter_derived")
        self.assertEqual(self.t["ORB-NATR14-E4"].baseline_id, "ORB-E4")
        self.assertTrue(all(e.classification == "orb_range_variant"
                            and e.strategy_family == "ORB-RANGE-WINDOW"
                            for e in self.t.values()
                            if e.candidate_id.startswith("ORB-W")))
        self.assertEqual(self.t["CAND1-E0"].strategy_family,
                         self.t["CAND1-E4"].strategy_family)
        self.assertNotEqual(self.t["CAND1-E0"].strategy_family,
                            self.t["CAND3-E0"].strategy_family)
        self.assertEqual(self.t["CAND1-E4"].overlap_partner_id, "ORB-E4")
        self.assertIsNone(self.t["CAND3-E0"].overlap_partner_id)

    def test_hash_derivation(self):
        # 退行: ORB ハッシュが裁定の as_dict 導出からずれる
        spec = preregistry.REGISTRY[0]
        self.assertEqual(self.t[spec.candidate_id].rule_spec_hashes,
                         (compute_rule_spec_hash(spec.as_dict()),))
        natr = natr_filter.REGISTRY[0]
        self.assertEqual(self.t[natr.candidate_id].rule_spec_hashes,
                         (natr.rule_spec_hash(),))

    def test_cand1_grid_is_nine_distinct_trials(self):
        # 退行: CAND1 の 9 試行が単一ハッシュに潰れて計上が漏れる
        for cid in ("CAND1-E0", "CAND1-E4"):
            self.assertEqual(len(set(self.t[cid].rule_spec_hashes)), 9)
            self.assertEqual(self.t[cid].planned_trials, 9)
        self.assertEqual(self.t["CAND3-E0"].planned_trials, 1)
        all_hashes = [h for e in self.t.values() for h in e.rule_spec_hashes]
        self.assertEqual(len(all_hashes), len(set(all_hashes)))

    def test_planned_trials_by_classification(self):
        # 退行: RG-3(2) の k の母数が候補ID単位に縮む
        self.assertEqual(classification_planned_trials("filter_derived"), 2)
        self.assertEqual(classification_planned_trials("nonorb_independent"),
                         19)
        with self.assertRaises(ValueError):
            classification_planned_trials("unknown")

    def test_table_is_immutable_and_deterministic(self):
        # 退行: 呼び出し側が凍結表を書き換えられる／毎回ハッシュが変わる
        with self.assertRaises(TypeError):
            self.t["ORB-E0"] = self.t["ORB-E4"]
        self.assertEqual(dict(candidate_class_table()), dict(self.t))

    def test_validate_rejects_tampering(self):
        # 退行: 欠落・ハッシュ重複・参照切れの表が検証を通る
        missing = dict(self.t)
        del missing["ORB-E0"]
        with self.assertRaises(ValueError):
            validate_class_table(missing)
        dup = dict(self.t)
        dup["ORB-E4"] = dataclasses.replace(
            dup["ORB-E4"], rule_spec_hashes=self.t["ORB-E0"].rule_spec_hashes)
        with self.assertRaises(ValueError):
            validate_class_table(dup)
        bad_ref = dict(self.t)
        bad_ref["ORB-NATR14-E0"] = dataclasses.replace(
            bad_ref["ORB-NATR14-E0"], baseline_id="ORB-E4")
        with self.assertRaises(ValueError):
            validate_class_table(bad_ref)


class TestClassifyTrial(unittest.TestCase):
    def test_accepts_registered_trial(self):
        # 退行: グリッド試行の1件が表と照合できない
        e = candidate_class_table()["CAND1-E0"]
        got = classify_trial(candidate_id="CAND1-E0",
                             rule_spec_hash=e.rule_spec_hashes[4],
                             strategy_family=e.strategy_family,
                             exit_variant="E0")
        self.assertEqual(got, e)

    def test_rejects_unknown_and_mismatches(self):
        # 退行: 未登録ID・None・系統／変種／ハッシュ不一致が通る
        e = candidate_class_table()["ORB-E0"]
        base = dict(candidate_id="ORB-E0",
                    rule_spec_hash=e.rule_spec_hashes[0],
                    strategy_family="ORB", exit_variant="E0")
        for change in ({"candidate_id": None}, {"candidate_id": "IMP-1-E0"},
                       {"rule_spec_hash": "0" * 64},
                       {"strategy_family": "orb"}, {"exit_variant": "E4"},
                       {"exit_variant": None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                classify_trial(**{**base, **change})


if __name__ == "__main__":
    unittest.main()
