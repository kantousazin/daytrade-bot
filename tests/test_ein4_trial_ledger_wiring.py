import json
import sys
import tempfile
import unittest
from pathlib import Path

from daytrade_bot.ein4_digest_gate import EvaluationDigests, oos_open_count
from daytrade_bot.g1_runner import OosVault
from daytrade_bot.trial_ledger import TrialLedger

D = "a" * 64
A = "b" * 64
R = "c" * 64


def _sp12_detail():
    # SP-13 L1: OOS 受入には4キー正規形 (gate_codes=[stage2_gate_ok]) が要る
    return {"validation_codes": ["validation_ok"],
            "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1",
            "sharpe_observations": 20, "gate_codes": ["stage2_gate_ok"]}


class TestEin4TrialLedgerWiring(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.ledger = TrialLedger(self.path)

    def tearDown(self):
        self._td.cleanup()

    def candidate(self, **kw):
        args = dict(
            dataset_digest=D, evaluator_hash="evaluator-1",
            rule_spec_hash="rule-1", strategy_family="orb", stage=2,
            candidate_id="cand-1", outcome="completed",
            aux_dataset_digest=A, rolls_digest=R)
        args.update(kw)
        return self.ledger.record("candidate_eval", **args)

    def accepted_candidate(self, **kw):
        # SP-12: OOS受入可能なISは 1 -> 1.5(detail付き) -> 2(validation_ok単独)
        self.candidate(stage=1, **kw)
        self.candidate(stage=1.5, futility_detail={"passed": True}, **kw)
        rec = self.candidate(stage=2, stage2_detail=_sp12_detail(), **kw)
        # SP-15 L1: 受入(e) の正規集合ゲート行
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from sp15_gate_helper import gate_after_seed
        full = dict(dataset_digest=D, evaluator_hash="evaluator-1",
                    rule_spec_hash="rule-1", aux_dataset_digest=A,
                    rolls_digest=R)
        full.update({k: v for k, v in kw.items() if k in full})
        gate_after_seed(self.ledger, full)
        return rec

    def unseal(self, **kw):
        args = dict(
            dataset_digest=D, evaluator_hash="evaluator-1",
            rule_spec_hash="rule-1", strategy_family="orb", stage=3,
            candidate_id="cand-1",
            aux_dataset_digest=A, rolls_digest=R)
        args.update(kw)
        return self.ledger.record("oos_unseal", **args)

    def check(self, **kw):
        args = dict(
            dataset_digest=D, evaluator_hash="evaluator-1",
            rule_spec_hash="rule-1", strategy_family="orb",
            candidate_id="cand-1",
            aux_dataset_digest=A, rolls_digest=R)
        args.update(kw)
        return self.ledger.check_oos_unseal_digests(**args)

    def snapshot(self, **kw):
        args = dict(
            dataset_digest=D, evaluator_hash="evaluator-1",
            rule_spec_hash="rule-1",
            aux_dataset_digest=A, rolls_digest=R,
            config_snapshot={"config_hash": "cfg-1"})
        args.update(kw)
        return self.ledger.record("config_snapshot", **args)

    def write_legacy_candidate(self):
        # 補助digest必須化より前の台帳行を、現行APIでは作れない旧形式
        # フィクスチャとして再現する。
        self.candidate()
        rec = self.records()[0]
        rec["aux_dataset_digest"] = None
        rec["rolls_digest"] = None
        self.path.write_text(json.dumps(rec) + "\n", encoding="utf-8")

    def records(self):
        if not self.path.exists():
            return []
        return [json.loads(line) for line in
                self.path.read_text(encoding="utf-8").splitlines() if line]

    def test_digests_are_persisted_and_exact_oos_match_is_accepted(self):
        # 退行: 三つ組を受けても台帳へ保存しない、または一致する昇格まで弾く。
        self.accepted_candidate()
        self.unseal()
        self.assertEqual(
            [(r["dataset_digest"], r["aux_dataset_digest"], r["rolls_digest"])
             for r in self.records()],
            [(D, A, R)] * 5)  # SP-15 集合ゲート行を含む
        self.assertEqual(self.ledger.oos_open_counts(D), 1)

    def test_aux_or_rolls_mismatch_is_refused_before_append(self):
        # 退行: 分足digestだけ照合するとISと違う補助入力・ロールでOOSが開く。
        self.candidate()
        for kw in ({"aux_dataset_digest": "d" * 64},
                   {"rolls_digest": "e" * 64}):
            with self.subTest(kw=kw), self.assertRaisesRegex(
                    ValueError, "evaluation digest mismatch"):
                self.unseal(**kw)
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.ledger.oos_open_counts(D), 0)

    def test_none_digests_are_refused_by_format_validation(self):
        # 退行: Noneを省略として受けると補助入力照合を回避できる。
        # これは正式記録の有無で分岐する照合ではなく、記録前・記録後とも
        # 同じsha256形式検証で拒否されることを同じ文言で固定する。
        pattern = ("aux_dataset_digest must be a lowercase "
                   "sha256 hex digest: None")
        with self.assertRaisesRegex(ValueError, pattern):
            self.unseal(aux_dataset_digest=None, rolls_digest=None)
        self.assertEqual(self.records(), [])
        self.candidate()
        with self.assertRaisesRegex(ValueError, pattern):
            self.unseal(aux_dataset_digest=None, rolls_digest=None)
        self.assertEqual(len(self.records()), 1)

    def test_partial_or_malformed_digests_are_refused(self):
        # 退行: 片方だけ、または短縮・非sha256のdigestを正式記録として保存する。
        for kw in ({"rolls_digest": None},
                   {"aux_dataset_digest": None},
                   {"aux_dataset_digest": A[:12]},
                   {"dataset_digest": "digestA"}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.candidate(**kw)
        self.assertEqual(self.records(), [])

    def test_legacy_is_record_cannot_be_formally_promoted(self):
        # 退行: 補助digestの無いIS記録へ後付け三つ組を認めると一致を偽装できる。
        self.write_legacy_candidate()
        with self.assertRaisesRegex(ValueError, "cannot verify IS"):
            self.unseal()
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.ledger.oos_open_counts(D), 0)

    def test_identified_snapshot_binds_subsequent_trial(self):
        # 退行: スナップショットを照合から外すと、設定確定時の三つ組と
        # 違う補助入力で後続のIS/OOSを記録できる。
        self.snapshot()
        # Noneはスナップショット照合ではなくsha256形式検証で拒否される。
        with self.assertRaisesRegex(
                ValueError, "must be a lowercase sha256 hex digest"):
            self.candidate(aux_dataset_digest=None, rolls_digest=None)
        with self.assertRaisesRegex(ValueError, "evaluation digest mismatch"):
            self.candidate(aux_dataset_digest="d" * 64)
        self.assertEqual(len(self.records()), 1)
        self.accepted_candidate()
        self.unseal()
        self.assertEqual(len(self.records()), 6)  # SP-15 集合ゲート行を含む

    def test_snapshot_mismatch_after_candidate_is_refused(self):
        # 退行: スナップショット追記時だけ照合しないと、台帳内に
        # 同一試行の食い違う三つ組が残る。
        self.candidate()
        with self.assertRaisesRegex(ValueError, "evaluation digest mismatch"):
            self.snapshot(rolls_digest="e" * 64)
        # Noneは台帳照合ではなくsha256形式検証で拒否される。
        with self.assertRaisesRegex(
                ValueError, "must be a lowercase sha256 hex digest"):
            self.snapshot(aux_dataset_digest=None, rolls_digest=None)
        self.assertEqual(len(self.records()), 1)

    def test_legacy_is_cannot_be_backfilled_by_snapshot(self):
        # 退行: 旧IS記録の後へ正式スナップショットを足せると、IS時点を
        # 検証できないまま三つ組付きOOS昇格の前提を作れる。
        self.write_legacy_candidate()
        with self.assertRaisesRegex(ValueError, "cannot verify IS"):
            self.snapshot()
        self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.ledger.oos_open_counts(D), 0)

    def test_pre_unseal_check_requires_valid_digest_pair(self):
        # 退行: 事前照合に省略可能な既定値が残ると、正式記録の無い
        # 試行では補助入力を照合しないまま金庫を開ける経路が残る。
        base = dict(dataset_digest=D, evaluator_hash="evaluator-1",
                    rule_spec_hash="rule-1", strategy_family="orb")
        for kw in ({}, {"aux_dataset_digest": A}, {"rolls_digest": R}):
            with self.subTest(kw=kw), self.assertRaises(TypeError):
                self.ledger.check_oos_unseal_digests(**base, **kw)
        for kw in ({"aux_dataset_digest": None, "rolls_digest": R},
                   {"aux_dataset_digest": A, "rolls_digest": None},
                   {"aux_dataset_digest": A[:12], "rolls_digest": R},
                   {"aux_dataset_digest": A, "rolls_digest": R.upper()}):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.ledger.check_oos_unseal_digests(**base, **kw)
        self.accepted_candidate()
        self.ledger.check_oos_unseal_digests(
            **base, aux_dataset_digest=A, rolls_digest=R,
            candidate_id="cand-1")
        with self.assertRaisesRegex(ValueError, "evaluation digest mismatch"):
            self.ledger.check_oos_unseal_digests(
                **base, aux_dataset_digest="d" * 64, rolls_digest=R)
        self.assertEqual(len(self.records()), 4)  # SP-15 集合ゲート行を含む

    def test_record_requires_digest_pair_for_every_kind(self):
        # 退行: record に省略可能な既定値が残ると、正式記録の無い試行や
        # 非計上種別から補助入力照合なしの台帳行を作れる。
        calls = {
            "candidate_eval": dict(rule_spec_hash="rule-1", strategy_family="orb", stage=1),
            "oos_unseal": dict(rule_spec_hash="rule-1", strategy_family="orb", stage=3),
            "stress_sensitivity": dict(rule_spec_hash="rule-1", strategy_family="orb", stage=2),
            "control_repeat": dict(rule_spec_hash="rule-1", strategy_family="orb", stage=2),
            "config_snapshot": dict(config_snapshot={"config_hash": "cfg-1"}),
        }
        for kind, extra in calls.items():
            base = dict(dataset_digest=D, evaluator_hash="evaluator-1", **extra)
            for kw in ({}, {"aux_dataset_digest": A}, {"rolls_digest": R}):
                with self.subTest(kind=kind, kw=kw), self.assertRaises(TypeError):
                    self.ledger.record(kind, **base, **kw)
            for kw in ({"aux_dataset_digest": None, "rolls_digest": R},
                       {"aux_dataset_digest": A, "rolls_digest": None},
                       {"aux_dataset_digest": A[:12], "rolls_digest": R},
                       {"aux_dataset_digest": A, "rolls_digest": R.upper()}):
                with self.subTest(kind=kind, kw=kw), self.assertRaises(ValueError):
                    self.ledger.record(kind, **base, **kw)
        self.assertEqual(self.records(), [])

    def test_conflicting_recorded_digests_are_refused_even_if_first_matches(self):
        # 退行: 先頭行との一致だけ見ると、手編集・破損で同一試行に
        # 食い違う三つ組が並んだ台帳を正常としてOOSへ昇格できる。
        self.candidate()
        conflicting = self.records()[0]
        conflicting["seq"] = 2
        conflicting["aux_dataset_digest"] = "d" * 64
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(conflicting) + "\n")
        with self.assertRaisesRegex(
                ValueError, "conflicting evaluation digests"):
            self.ledger.check_oos_unseal_digests(
                dataset_digest=D, evaluator_hash="evaluator-1",
                rule_spec_hash="rule-1",
                aux_dataset_digest=A, rolls_digest=R,
                strategy_family="orb")
        with self.assertRaisesRegex(
                ValueError, "conflicting evaluation digests"):
            self.unseal()
        self.assertEqual(len(self.records()), 2)

    def test_half_recorded_digest_pair_is_refused_as_corrupted(self):
        # 退行: aux／rolls片方だけの破損行を旧形式や記録済み三つ組と
        # 取り違えると、補助入力を検証できないまま追記・開封できる。
        for missing in ("aux_dataset_digest", "rolls_digest"):
            with self.subTest(missing=missing):
                if self.path.exists():
                    self.path.unlink()
                self.candidate()
                rec = self.records()[0]
                rec[missing] = None
                self.path.write_text(json.dumps(rec) + "\n", encoding="utf-8")
                with self.assertRaisesRegex(
                        ValueError, "corrupted evaluation digests"):
                    self.ledger.check_oos_unseal_digests(
                        dataset_digest=D, evaluator_hash="evaluator-1",
                        rule_spec_hash="rule-1",
                        aux_dataset_digest=A, rolls_digest=R,
                        strategy_family="orb")
                with self.assertRaisesRegex(
                        ValueError, "corrupted evaluation digests"):
                    self.unseal()
                self.assertEqual(len(self.records()), 1)

    def test_aux_change_in_another_trial_does_not_reset_oos_counter(self):
        # 退行: 複合digestをカウンタキーにすると補助入力変更で開封上限が復活する。
        self.accepted_candidate()
        self.unseal()
        other = dict(rule_spec_hash="rule-2", candidate_id="cand-2",
                     aux_dataset_digest="d" * 64)
        self.accepted_candidate(**other)
        self.unseal(**other)
        self.assertEqual(self.ledger.oos_open_counts(D), 2)
        self.assertEqual(self.ledger.oos_open_counts(D, "orb"), 2)

    def test_oos_admission_rejects_same_cases_in_check_and_record(self):
        # 退行: 事前照合とrecordで検証がずれると、IS不在・Stage1のみ・
        # outcome無し・属性食い違いのどれかが金庫枠を消費した後に
        # recordだけ拒否される／そのまま開封記録が通る。
        def both_reject(pattern, **kw):
            before = len(self.records())
            with self.assertRaisesRegex(ValueError, pattern):
                self.check(**kw)
            with self.assertRaisesRegex(ValueError, pattern):
                self.unseal(**kw)
            self.assertEqual(len(self.records()), before)

        # IS不在 (同じ試行キーの candidate_eval が無い)
        both_reject("refusing to unseal without IS")
        # Stage 1 completed のみ
        self.candidate(stage=1)
        both_reject("early pass prohibited")
        # outcome無し (Stage 2 でも拒否側)
        self.path.unlink()
        self.candidate(outcome=None)
        both_reject("non-completed trial")
        # Stage 2 rejected
        self.path.unlink()
        self.candidate(outcome="rejected")
        both_reject("non-completed trial")
        # 属性食い違い: 系統・candidate_id・exit_variant のどれでも拒否
        self.path.unlink()
        self.accepted_candidate(exit_variant="E0")
        both_reject("conflicting strategy_family",
                    strategy_family="momentum", exit_variant="E0")
        both_reject("conflicting candidate_id", candidate_id="cand-2",
                    exit_variant="E0")
        both_reject("conflicting exit_variant", exit_variant="E4")
        # 一致する昇格は事前照合・recordとも通る
        self.check(exit_variant="E0")
        self.unseal(exit_variant="E0")
        self.assertEqual(self.ledger.oos_open_counts(D), 1)
        self.assertEqual(self.ledger.oos_open_counts(D, "orb"), 1)

    def test_oos_admission_does_not_reuse_is_from_another_trial_key(self):
        # 退行: 受入条件の絞り込みを試行キー完全一致から緩めると、
        # evaluator/ruleが違う候補のStage 2 completed ISを流用して、
        # IS不在の試行や補助digestの違う試行でOOSが開く。
        self.candidate()
        cases = (
            {"evaluator_hash": "evaluator-2"},
            {"evaluator_hash": "evaluator-2",
             "aux_dataset_digest": "d" * 64},
            {"rule_spec_hash": "rule-2"},
        )
        for kw in cases:
            with self.subTest(kw=kw):
                with self.assertRaisesRegex(
                        ValueError, "refusing to unseal without IS"):
                    self.check(**kw)
                with self.assertRaisesRegex(
                        ValueError, "refusing to unseal without IS"):
                    self.unseal(**kw)
                self.assertEqual(len(self.records()), 1)
        self.assertEqual(self.ledger.oos_open_counts(D), 0)

    def test_oos_admission_requires_recorded_attributes(self):
        # 退行: ISがcandidate_id／exit_variantを持つ試行で省略(None)を
        # 許すと、属性照合を飛ばして無属性のoos_unsealが台帳に残る。
        self.accepted_candidate(exit_variant="E0")
        cases = (
            ("candidate_id is required",
             {"candidate_id": None, "exit_variant": "E0"}),
            ("exit_variant is required", {"exit_variant": None}),
            ("candidate_id is required",
             {"candidate_id": None, "exit_variant": None}),
        )
        for pattern, kw in cases:
            with self.subTest(kw=kw):
                with self.assertRaisesRegex(ValueError, pattern):
                    self.check(**kw)
                with self.assertRaisesRegex(ValueError, pattern):
                    self.unseal(**kw)
                self.assertEqual(len(self.records()), 4)  # SP-15 行を含む
        self.check(exit_variant="E0")
        self.unseal(exit_variant="E0")
        self.assertEqual(self.records()[-1]["candidate_id"], "cand-1")
        self.assertEqual(self.records()[-1]["exit_variant"], "E0")
        # 属性なしで記録されたISまで必須化で塞がない。
        self.path.unlink()
        self.accepted_candidate(candidate_id=None)
        self.check(candidate_id=None)
        self.unseal(candidate_id=None)
        self.assertEqual(self.ledger.oos_open_counts(D), 1)

    def test_oos_admission_stage_boundary_and_multi_row_is(self):
        # 退行: stage閾値を1.5へ緩めると futility completed でOOSが開き、
        # 先頭行だけで判定すると Stage 1 から昇格した正常な試行を
        # 誤って拒否する／末尾の rejected を見落とす。
        def both_reject(pattern):
            before = len(self.records())
            with self.assertRaisesRegex(ValueError, pattern):
                self.check()
            with self.assertRaisesRegex(ValueError, pattern):
                self.unseal()
            self.assertEqual(len(self.records()), before)

        # Stage 1.5 futility completed は Stage 2 完了ではない
        self.candidate(stage=1)
        self.candidate(stage=1.5)
        both_reject("early pass prohibited")
        # 正常な昇格経路 SP-12正規形 (1 -> 1.5 -> detail付き2) は通る
        self.path.unlink()
        self.accepted_candidate()
        self.check()
        self.unseal()
        self.assertEqual(self.ledger.oos_open_counts(D), 1)
        # Stage 1 completed -> Stage 2 rejected は末尾 outcome で拒否
        self.path.unlink()
        self.candidate(stage=1)
        self.candidate(stage=2, outcome="rejected")
        both_reject("non-completed trial")
        # detailまで同一の Stage 2 completed 重複行は受入を塞がない
        self.path.unlink()
        self.accepted_candidate()
        self.candidate(stage=2, stage2_detail=_sp12_detail())
        self.check()
        self.unseal()
        self.assertEqual(self.ledger.oos_open_counts(D), 1)

    def test_gate_ledger_and_summary_share_one_oos_count(self):
        # 退行: ゲート・台帳上限参照・summary・金庫のどれかだけが旧形式行や
        # 系統・種別の扱いを変えると、開封上限とDSR母数が食い違う。
        rows = [
            {"kind": "oos_unseal", "dataset_digest": D,
             "aux_dataset_digest": A, "rolls_digest": R,
             "strategy_family": "orb"},
            {"kind": "oos_unseal", "dataset_digest": D,
             "strategy_family": "orb"},  # 補助digest欠落の旧形式
            {"kind": "oos_unseal", "dataset_digest": D,
             "aux_dataset_digest": "d" * 64, "rolls_digest": "e" * 64,
             "strategy_family": "momentum"},
            {"kind": "oos_unseal", "dataset_digest": "9" * 64,
             "strategy_family": "orb"},
            {"kind": "control_repeat", "dataset_digest": D,
             "strategy_family": "orb"},
        ]
        self.path.write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        digests = EvaluationDigests(D, A, R)
        self.assertEqual(oos_open_count(rows, digests), 3)
        self.assertEqual(self.ledger.oos_open_counts(D), 3)
        self.assertEqual(self.ledger.summary(D)["k_oos"], 3)
        self.assertEqual(oos_open_count(rows, digests, "orb"), 2)
        self.assertEqual(self.ledger.oos_open_counts(D, "orb"), 2)
        # 同じ行を金庫ファイルにも書き、金庫集計も一致することを固定する
        vault_path = Path(self._td.name) / "oos_vault.jsonl"
        vault_path.write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        vault = OosVault(vault_path)
        self.assertEqual(vault.open_count(D), 3)
        self.assertEqual(vault.open_count(D, "orb"), 2)


if __name__ == "__main__":
    unittest.main()
