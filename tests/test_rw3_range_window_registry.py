"""RW-3 離散レンジ窓候補 (ORB-W05 / ORB-W30) 事前登録台帳のテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import preregistry
from daytrade_bot.range_window_candidates import (
    REGISTRY, STRATEGY_FAMILY, planned_dsr_trials, registry_as_dicts,
    validate_registry,
)
from daytrade_bot.strategy_orb import OrbParams

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_FILE = ROOT / "range_window_candidate_registry.json"


def _with_params(spec, **overrides):
    d = dict(spec.continuous_params)
    d.update({k: str(v) for k, v in overrides.items()})
    return replace(spec, continuous_params=tuple(d.items()))


def _by_id(cid):
    return next(c for c in REGISTRY if c.candidate_id == cid)


class RegistryFileTests(unittest.TestCase):
    def test_registry_file_matches_code(self):
        # 赤になる退行: 台帳JSONとコード上の凍結台帳 (ハッシュ含む) の乖離
        data = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(data["strategy_family"], STRATEGY_FAMILY)
        self.assertEqual(data["strategy_family"], "ORB-RANGE-WINDOW")
        self.assertEqual(data["planned_dsr_trials"], 4)
        self.assertEqual(data["candidates"], registry_as_dicts())

    def test_planned_dsr_trials_is_four(self):
        # 赤になる退行: +2窓 x E0/E4 = +4試行の予定計上が崩れる
        self.assertEqual(planned_dsr_trials(), 4)

    def test_candidate_ids_and_range_minutes(self):
        # 赤になる退行: 候補IDの欠落・追加、または窓の分数取り違え
        got = {c.candidate_id: dict(c.continuous_params)["range_minutes"]
               for c in REGISTRY}
        self.assertEqual(got, {
            "ORB-W05-E0": "5", "ORB-W05-E4": "5",
            "ORB-W30-E0": "30", "ORB-W30-E4": "30",
        })
        for c in REGISTRY:
            self.assertEqual(c.param_count_including_identifier, 4)
            self.assertTrue(c.dsr_counted)

    def test_rule_spec_hash_unique_per_candidate(self):
        # 赤になる退行: rule_spec に窓・変種が入らずハッシュが衝突する
        hashes = [c.rule_spec_hash() for c in REGISTRY]
        self.assertEqual(len(set(hashes)), len(REGISTRY))


class BaselineSeparationTests(unittest.TestCase):
    def test_combined_dsr_breakdown_with_baseline(self):
        # 赤になる退行: 本台帳がベースライン台帳を変更・吸収し内訳 2+4 が崩れる
        validate_registry()
        preregistry.validate_registry()
        baseline = preregistry.dsr_trial_count(preregistry.entry_systems())
        self.assertEqual(baseline, 2)
        self.assertEqual(baseline + planned_dsr_trials(), 6)
        base_ids = {c.candidate_id for c in preregistry.REGISTRY}
        self.assertEqual(base_ids, {"ORB-E0", "ORB-E4"})
        self.assertTrue(base_ids.isdisjoint(c.candidate_id for c in REGISTRY))
        for c in preregistry.REGISTRY:
            self.assertEqual(dict(c.continuous_params)["range_minutes"], "15")
        base_file = json.loads(
            (ROOT / "candidate_registry.json").read_text(encoding="utf-8"))
        self.assertEqual(base_file["dsr_trial_count"], 2)
        self.assertEqual(base_file["candidates"],
                         preregistry.registry_as_dicts())

    def test_orb_params_constructible_with_window_minutes(self):
        # 赤になる退行: 候補が OrbParams へ写せない、または range_minutes 以外がベースラインと乖離
        base = OrbParams()
        for c in REGISTRY:
            p = c.orb_params()
            self.assertIsInstance(p, OrbParams)
            expected = 5 if c.entry_system == "ORB-W05" else 30
            self.assertEqual(p.range_minutes, expected)
            self.assertEqual(p.volume_multiplier, base.volume_multiplier)
            self.assertEqual(p.stop_fraction, base.stop_fraction)


class ValidateRegistryRejectsTests(unittest.TestCase):
    def test_rejects_baseline_15_minutes(self):
        # 赤になる退行: ベースライン W15 が離散窓台帳へ混入しても通る
        bad = tuple(_with_params(c, range_minutes=15)
                    if c.candidate_id == "ORB-W05-E0" else c for c in REGISTRY)
        with self.assertRaises(ValueError):
            validate_registry(bad)

    def test_rejects_g1_perturbation_minutes(self):
        # 赤になる退行: G1 感度水準 (12/18) を候補として登録できてしまう
        for m in (12, 18):
            bad = tuple(_with_params(c, range_minutes=m)
                        if c.candidate_id == "ORB-W30-E4" else c
                        for c in REGISTRY)
            with self.assertRaises(ValueError):
                validate_registry(bad)

    def test_rejects_missing_e4(self):
        # 赤になる退行: E0/E4 の片方欠落を検知できない
        bad = tuple(c for c in REGISTRY if c.candidate_id != "ORB-W30-E4")
        with self.assertRaises(ValueError):
            validate_registry(bad)

    def test_rejects_duplicate_id(self):
        # 赤になる退行: 同一IDの二重登録 (DSR 二重計上) を検知できない
        bad = REGISTRY + (_by_id("ORB-W05-E0"),)
        with self.assertRaises(ValueError):
            validate_registry(bad)

    def test_rejects_stop_fraction_change(self):
        # 赤になる退行: stop_fraction をベースラインから改変しても通る
        bad = tuple(_with_params(c, stop_fraction="0.4")
                    if c.candidate_id == "ORB-W05-E4" else c for c in REGISTRY)
        with self.assertRaises(ValueError):
            validate_registry(bad)

    def test_rejects_volume_multiplier_change(self):
        # 赤になる退行: volume_multiplier をベースラインから改変しても通る
        bad = tuple(_with_params(c, volume_multiplier="2.0")
                    if c.candidate_id == "ORB-W30-E0" else c for c in REGISTRY)
        with self.assertRaises(ValueError):
            validate_registry(bad)

    def test_rejects_unknown_variant(self):
        # 赤になる退行: 不採用の変種 (E1 等) を登録できてしまう
        bad = REGISTRY + (replace(_by_id("ORB-W05-E0"),
                                  candidate_id="ORB-W05-E1",
                                  exit_variant="E1"),)
        with self.assertRaises(ValueError):
            validate_registry(bad)

    def test_rejects_candidate_id_mismatch(self):
        # 赤になる退行: candidate_id が <entry_system>-<exit_variant> から外れても通る
        bad = tuple(replace(c, candidate_id="ORB-W05-X")
                    if c.candidate_id == "ORB-W05-E0" else c for c in REGISTRY)
        with self.assertRaises(ValueError):
            validate_registry(bad)

    def test_rejects_extra_param(self):
        # 赤になる退行: 識別子込み4個の上限を超えるパラメータ追加が通る
        c0 = _by_id("ORB-W05-E0")
        bad = tuple(replace(c, continuous_params=c.continuous_params
                            + (("theta_atr", "0.010"),))
                    if c is c0 else c for c in REGISTRY)
        with self.assertRaises(ValueError):
            validate_registry(bad)

    def test_rejects_non_dsr_counted(self):
        # 赤になる退行: DSR 非計上の候補を紛れ込ませて試行数を過少申告できる
        bad = tuple(replace(c, dsr_counted=False)
                    if c.candidate_id == "ORB-W30-E0" else c for c in REGISTRY)
        with self.assertRaises(ValueError):
            validate_registry(bad)


if __name__ == "__main__":
    unittest.main()
