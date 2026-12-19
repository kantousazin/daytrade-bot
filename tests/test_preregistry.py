"""E-1 事前登録台帳 (preregistry) のテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import json
import unittest
from dataclasses import replace
from pathlib import Path

from daytrade_bot.preregistry import (
    EXIT_VARIANTS,
    REGISTRY,
    CandidateSpec,
    dsr_trial_count,
    entry_systems,
    registry_as_dicts,
    validate_registry,
)

ROOT = Path(__file__).resolve().parent.parent


class TestRegistryContents(unittest.TestCase):
    def test_orb_registered_as_e0_and_e4(self):
        # 退行: E4 だけ (または E0 だけ) 登録され DSR が過小計上されると赤
        self.assertEqual([c.candidate_id for c in REGISTRY],
                         ["ORB-E0", "ORB-E4"])
        self.assertEqual({c.exit_variant for c in REGISTRY},
                         set(EXIT_VARIANTS))

    def test_param_count_within_limit(self):
        # 退行: 連続パラメータが増えて識別子込み4個を超えると赤
        for c in REGISTRY:
            self.assertEqual(len(c.continuous_params), 3)
            self.assertEqual(c.param_count_including_identifier, 4)
            self.assertLessEqual(c.param_count_including_identifier, 4)

    def test_continuous_params_match_orb_defaults(self):
        # 退行: 台帳のパラメータが実装既定値とずれて別物を検証すると赤
        for c in REGISTRY:
            p = c.orb_params()
            self.assertEqual(p.range_minutes, 15)
            self.assertEqual(str(p.volume_multiplier), "1.5")
            self.assertEqual(str(p.stop_fraction), "0.5")

    def test_dsr_formula_is_two_times_systems(self):
        # 退行: E0/E4 を1試行として数え多重検定補正が甘くなると赤
        self.assertEqual(dsr_trial_count(1), 2)
        self.assertEqual(dsr_trial_count(3), 6)
        self.assertEqual(entry_systems(), 1)
        self.assertEqual(dsr_trial_count(entry_systems()), len(REGISTRY))

    def test_dsr_rejects_nonpositive(self):
        # 退行: 系統数0で N=0 が通り DSR 補正が無効化されると赤
        with self.assertRaises(ValueError):
            dsr_trial_count(0)


class TestValidateRegistry(unittest.TestCase):
    def test_duplicate_id_rejected(self):
        # 退行: 同一候補の二重登録で試行数が水増し/相殺されると赤
        with self.assertRaises(ValueError):
            validate_registry(REGISTRY + (REGISTRY[0],))

    def test_missing_variant_rejected(self):
        # 退行: 片方の変種が欠けた台帳が凍結済みに見えると赤
        with self.assertRaises(ValueError):
            validate_registry((REGISTRY[0],))

    def test_unknown_variant_rejected(self):
        # 退行: 不採用の E1 等が紛れ込んでも検証を素通りすると赤
        bad = replace(REGISTRY[0], candidate_id="ORB-E1",
                      exit_variant="E1")
        with self.assertRaises(ValueError):
            validate_registry((bad, REGISTRY[1]))

    def test_param_overflow_rejected(self):
        # 退行: 5個目のパラメータ追加が上限チェックなしに通ると赤
        extra = (("extra_param", "1"),)
        bad = replace(REGISTRY[0],
                      continuous_params=REGISTRY[0].continuous_params + extra)
        with self.assertRaises(ValueError):
            validate_registry((bad, REGISTRY[1]))

    def test_invalid_orb_param_rejected(self):
        # 退行: 範囲外パラメータ (stop_fraction>1) の候補が登録できると赤
        params = tuple(
            (k, "1.5" if k == "stop_fraction" else v)
            for k, v in REGISTRY[0].continuous_params)
        bad = replace(REGISTRY[0], continuous_params=params)
        with self.assertRaises(ValueError):
            validate_registry((bad, REGISTRY[1]))


class TestRegistryFile(unittest.TestCase):
    def test_json_file_matches_registry(self):
        # 退行: 台帳ファイルとコード側台帳が乖離し監査が食い違うと赤
        doc = json.loads((ROOT / "candidate_registry.json")
                         .read_text(encoding="utf-8"))
        self.assertEqual(doc["candidates"], registry_as_dicts())
        self.assertEqual(doc["dsr_formula"], "N = 2 * M")
        self.assertEqual(doc["entry_systems"], 1)
        self.assertEqual(doc["dsr_trial_count"], 2)


if __name__ == "__main__":
    unittest.main()
