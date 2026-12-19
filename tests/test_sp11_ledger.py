"""SP-11 Loop 1: 試行台帳の stage2_detail 欄のテスト。

合成値・一時ファイルのみを使う (data/ や実データは読まない)。
実OOS開封はせず、OOS受入は一時台帳に対する合成照合・追記だけを使う (SP-12含む)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_1, STAGE_2, STAGE_FUTILITY,
    TrialLedger,
)

D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
E = "eval-1"
MARK = "SECRET-12345"


def _sd():
    return {"validation_codes": ["validation_ok"],
            "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1", "sharpe_observations": 20}


def _sd4():
    # SP-13 L1: OOS 受入に必要な4キー正規形 (gate_codes 付き)
    return dict(_sd(), gate_codes=["stage2_gate_ok"])


def _fd():
    return {"rule": "sp6-obf", "passed": True}


class Sp11Case(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "sub" / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)

    def tearDown(self):
        self._td.cleanup()

    def rec(self, *, kind="candidate_eval", rule="r1", stage=STAGE_1,
            outcome=OUTCOME_COMPLETED, sharpe=None, fd=None, sd=None, **kw):
        return self.led.record(
            kind, dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
            evaluator_hash=E, rule_spec_hash=rule, strategy_family="orb",
            stage=stage, outcome=outcome, is_sharpe=sharpe,
            futility_detail=fd, stage2_detail=sd, **kw)

    def ready(self, rule="r1"):
        # Stage 1 completed → 1.5 completed (futility_detail 付き)
        self.rec(rule=rule)
        self.rec(rule=rule, stage=STAGE_FUTILITY, fd=_fd())

    def set_gate(self, rule):
        # SP-15 L1: 受入(e) の正規集合ゲート行
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from sp15_gate_helper import write_set_gate
        return write_set_gate(self.led, dataset_digest=D, evaluator_hash=E,
                              aux_dataset_digest=AUX, rolls_digest=ROLLS,
                              selected=[rule])

    def text(self) -> str:
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""

    def lines(self) -> list[dict]:
        return [json.loads(x) for x in self.text().splitlines()]

    def write(self, lines):
        self.path.write_text("".join(json.dumps(x) + "\n" for x in lines),
                             encoding="utf-8")

    def state(self, rule):
        return [t for t in self.led.trial_states(D) if t["rule_spec_hash"] == rule][0]


class TestStage2DetailShape(Sp11Case):
    def test_invalid_shapes_rejected_without_value_repr_and_valid_ones_accepted(self):
        # 退行: キー過不足・型違い・bool・観測数<2・codes 空/重複/非str・validation_ok 併記・往復で変わる入力を通す、または文言に値を出すと赤
        self.ready()
        before = self.text()

        def mod(**kw):
            d = _sd()
            d.update(kw)
            return d

        missing = _sd()
        del missing["sharpe_basis"]
        bad = {
            "non_mapping_list": [("validation_codes", ["validation_ok"])],
            "non_mapping_str": MARK,
            "empty": {},
            "missing_key": missing,
            "extra_key": mod(sharpe=MARK),
            "non_str_key": {**_sd(), 1: MARK},
            "codes_empty": mod(validation_codes=[]),
            "codes_dup": mod(validation_codes=[MARK, MARK]),
            "codes_non_str": mod(validation_codes=[MARK, 1]),
            "codes_str": mod(validation_codes="validation_ok"),
            "codes_tuple": mod(validation_codes=("validation_ok",)),
            "ok_combined": mod(validation_codes=["validation_ok", MARK]),
            "basis_empty": mod(sharpe_basis=""),
            "basis_non_str": mod(sharpe_basis=1),
            "basis_none": mod(sharpe_basis=None),
            "obs_one": mod(sharpe_observations=1),
            "obs_bool": mod(sharpe_observations=True),
            "obs_float": mod(sharpe_observations=2.0),
            "obs_nan": mod(sharpe_observations=float("nan")),
            "obs_str": mod(sharpe_observations="20"),
        }
        for name, d in bad.items():
            with self.subTest(case=name):
                with self.assertRaises(ValueError) as cm:
                    self.rec(stage=STAGE_2, sd=d)
                self.assertNotIn(MARK, str(cm.exception))
        self.assertEqual(self.text(), before)
        multi = mod(validation_codes=["insufficient_trades", "cost_stress_fail"],
                    sharpe_observations=2)
        r = self.rec(stage=STAGE_2, outcome=OUTCOME_REJECTED, sd=multi)
        self.assertEqual(r["stage2_detail"], multi)

    def test_detail_saved_as_deep_copy_isolated_from_caller(self):
        # 退行: detail を参照・浅いコピーで保持し、呼び出し側や戻り値の事後変更が台帳・集計に漏れると赤
        self.ready()
        detail = _sd()
        r = self.rec(stage=STAGE_2, sd=detail)
        detail["validation_codes"].append("tampered")
        detail["sharpe_basis"] = "tampered"
        self.assertEqual(r["stage2_detail"], _sd())
        self.assertEqual(self.lines()[-1]["stage2_detail"], _sd())
        r["stage2_detail"]["validation_codes"].append("tampered")
        self.assertEqual(self.state("r1")["stage2_detail"], _sd())


class TestStage2DetailPlacement(Sp11Case):
    def test_record_rejects_detail_outside_candidate_eval_int_stage2(self):
        # 退行: Stage 2 以外・candidate_eval 以外 (採用済み stress 含む)・stage=2.0/True に detail を付けて追記できると赤
        self.ready()
        self.rec(stage=STAGE_2, sd=_sd4())  # oos_unseal の受入条件を満たす IS (SP-12/SP-13 L1)
        self.rec(rule="r_x")
        before = self.text()
        placement = [
            dict(rule="r_x", stage=STAGE_1),
            dict(rule="r_x", stage=STAGE_FUTILITY, fd=_fd()),
            dict(kind="control_repeat", stage=STAGE_2, outcome=None),
            dict(kind="stress_sensitivity", rule="r_adopt", stage=STAGE_2,
                 adopted_as_center=True),
            dict(kind="oos_unseal", stage=3, outcome=None),
        ]
        for kw in placement:
            with self.subTest(kind=kw.get("kind", "candidate_eval"),
                              stage=kw["stage"]):
                with self.assertRaisesRegex(ValueError, "stage2_detail is only valid"):
                    self.rec(sd=_sd(), **kw)
        for bad_stage in (2.0, True):
            with self.subTest(stage=bad_stage):
                with self.assertRaises(ValueError):
                    self.rec(stage=bad_stage, sd=_sd())
        with self.assertRaisesRegex(ValueError, "stage2_detail is only valid"):
            self.led.record(
                "config_snapshot", dataset_digest=D, aux_dataset_digest=AUX,
                rolls_digest=ROLLS, evaluator_hash=E,
                config_snapshot={"config_hash": "c1"}, stage2_detail=_sd())
        self.assertEqual(self.text(), before)

    def test_read_rejects_handwritten_detail_on_non_stage2_rows(self):
        # 退行: 台帳行の改竄で Stage 1/1.5・stage 2.0・非 candidate_eval 要求・oos_unseal・config_snapshot 行に付いた detail を読み取りが黙って通すと赤
        self.ready()
        # SP-12/SP-13: oos_unseal 行を作るため Stage 2 は4キー正規形 (両 ok) の detail 付き
        self.rec(stage=STAGE_2, sd=_sd4())
        self.set_gate("r1")
        self.rec(kind="oos_unseal", stage=3, outcome=None)
        self.led.record("config_snapshot", dataset_digest=D, aux_dataset_digest=AUX,
                        rolls_digest=ROLLS, evaluator_hash=E,
                        config_snapshot={"config_hash": "c1"})
        base = self.lines()
        self.assertEqual(self.state("r1")["stage2_detail"], _sd4())
        tampers = {
            "stage1": (0, {}),
            "stage15": (1, {}),
            "stage2_float": (2, {"stage": 2.0}),
            "stage2_requested_stress": (2, {"requested_run_kind": "stress_sensitivity"}),
            "oos_unseal": (4, {}),
            "config_snapshot": (5, {}),
        }
        for name, (idx, extra) in tampers.items():
            with self.subTest(case=name):
                lines = json.loads(json.dumps(base))
                lines[idx].update(extra, stage2_detail=_sd())
                self.write(lines)
                with self.assertRaises(ValueError):
                    self.led.trial_states(D)

    def test_legacy_rows_without_field_read_as_none(self):
        # 退行: stage2_detail 欄の無い旧行の読み取りで KeyError／集計値が変わる／None 以外になると赤
        self.ready()
        self.rec(stage=STAGE_2, sharpe="1.1")
        s_before = self.led.summary(D)
        lines = self.lines()
        for x in lines:
            del x["stage2_detail"]
        self.write(lines)
        self.assertEqual(self.led.summary(D), s_before)
        st = self.state("r1")
        self.assertEqual(st["final_stage"], STAGE_2)
        self.assertIsNone(st["stage2_detail"])


class TestStage2Prerequisite(Sp11Case):
    def test_detail_stage2_without_completed_stage15_with_detail_rejected(self):
        # 退行: 1.5 未経由・1.5 rejected・detail の無い 1.5・先頭行から detail 付き Stage 2 を追記できる／拒否時に行が残ると赤
        self.rec(rule="r_s1")
        self.rec(rule="r_rej")
        self.rec(rule="r_rej", stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED, fd=_fd())
        self.rec(rule="r_nofd")
        self.rec(rule="r_nofd", stage=STAGE_FUTILITY)
        before = self.text()
        for rule in ("r_s1", "r_rej", "r_nofd", "r_first"):
            with self.subTest(rule=rule):
                with self.assertRaises(ValueError):
                    self.rec(rule=rule, stage=STAGE_2, sd=_sd())
                self.assertEqual(self.text(), before)
        with self.assertRaisesRegex(ValueError, "requires a prior stage 1.5"):
            self.rec(rule="r_s1", stage=STAGE_2, sd=_sd())
        with self.assertRaisesRegex(ValueError, "requires a prior stage 1.5"):
            self.rec(rule="r_nofd", stage=STAGE_2, sd=_sd())
        self.assertEqual(self.text(), before)

    def test_handwritten_detail_stage2_after_stage1_rejected_on_read(self):
        # 退行: 記録経路を経ずに書かれた「Stage 1 → detail 付き Stage 2」行を読み取りの fold が通すと赤
        self.rec()
        lines = self.lines()
        forged = dict(lines[0], seq=2, counted=False, stage=STAGE_2,
                      stage2_detail=_sd())
        self.write(lines + [forged])
        with self.assertRaisesRegex(ValueError, "requires a prior stage 1.5"):
            self.led.trial_states(D)

    def test_legacy_stage1_to_stage2_without_detail_still_accepted(self):
        # 退行: 1.5 前提を detail の無い旧形式の 1→2 遷移や Stage 2 直接記録へ広げて拒否すると赤
        self.rec(rule="r_12")
        self.rec(rule="r_12", stage=STAGE_2)
        self.rec(rule="r_2", stage=STAGE_2)
        for rule in ("r_12", "r_2"):
            st = self.state(rule)
            self.assertEqual(st["final_stage"], STAGE_2)
            self.assertEqual(st["final_outcome"], OUTCOME_COMPLETED)
            self.assertIsNone(st["stage2_detail"])

    def test_detail_stage2_not_counted_and_k_unchanged(self):
        # 退行: detail 付き Stage 2 行が計上され N_IS (K) が増える、または trial_states に detail が出ないと赤
        self.ready()
        self.assertEqual(self.led.summary(D)["n_is"], 1)
        r = self.rec(stage=STAGE_2, sharpe="1.2", sd=_sd())
        self.assertFalse(r["counted"])
        self.assertEqual(self.led.summary(D)["n_is"], 1)
        st = self.state("r1")
        self.assertEqual(st["stage2_detail"], _sd())
        self.assertEqual(st["futility_detail"], _fd())


class TestStage2Duplicates(Sp11Case):
    def setUp(self):
        super().setUp()
        self.ready()
        self.rec(stage=STAGE_2, sharpe="1.2", sd=_sd())

    def test_conflicting_duplicate_rejected_ledger_unchanged(self):
        # 退行: detail 付き Stage 2 の重複で detail (有無含む)・is_sharpe (有無含む)・outcome の食い違いを通すと赤
        before = self.text()
        other = _sd()
        other["sharpe_observations"] = 21
        cases = {
            "detail_changed": dict(sharpe="1.2", sd=other),
            "detail_missing": dict(sharpe="1.2", sd=None),
            "sharpe_changed": dict(sharpe="1.3", sd=_sd()),
            "sharpe_missing": dict(sharpe=None, sd=_sd()),
            "outcome_changed": dict(sharpe="1.2", sd=_sd(), outcome=OUTCOME_REJECTED),
        }
        for name, kw in cases.items():
            with self.subTest(case=name):
                with self.assertRaisesRegex(ValueError, "conflicting"):
                    self.rec(stage=STAGE_2, **kw)
        self.assertEqual(self.text(), before)

    def test_detail_cannot_be_attached_after_detailless_stage2(self):
        # 退行: detail なしで記録済みの Stage 2 へ後から detail を付け足し、1.5 前提の検査を迂回できると赤
        self.ready("r2")
        self.rec(rule="r2", stage=STAGE_2, sharpe="1.2")
        with self.assertRaisesRegex(ValueError, "conflicting stage2_detail"):
            self.rec(rule="r2", stage=STAGE_2, sharpe="1.2", sd=_sd())

    def test_identical_duplicate_accepted(self):
        # 退行: 完全に同じ Stage 2 重複行を衝突扱いする／計上して N_IS が増える／detail が変わると赤
        r = self.rec(stage=STAGE_2, sharpe="1.2", sd=_sd())
        self.assertFalse(r["counted"])
        self.assertEqual(self.led.summary(D)["n_is"], 1)
        self.assertEqual(self.state("r1")["stage2_detail"], _sd())

    def test_legacy_duplicates_without_detail_keep_sharpe_mismatch_tolerance(self):
        # 退行: is_sharpe 食い違いの新規拒否を detail の無い旧形式同士の Stage 2 重複へ広げると赤
        self.rec(rule="r_old")
        self.rec(rule="r_old", stage=STAGE_2, sharpe="1.0")
        self.rec(rule="r_old", stage=STAGE_2, sharpe="1.5")
        self.assertEqual(self.state("r_old")["final_stage"], STAGE_2)


class TestOosAdmissionWithStage2Detail(Sp11Case):
    def check(self, rule):
        return self.led.check_oos_unseal_digests(
            dataset_digest=D, evaluator_hash=E, rule_spec_hash=rule,
            aux_dataset_digest=AUX, rolls_digest=ROLLS, strategy_family="orb")

    def test_admission_rejects_rejected_and_accepts_completed_detail_stage2(self):
        # 退行: detail 付き Stage 2 rejected の試行で OOS 受入が通る、または completed の試行で受入が拒否される／照合が台帳へ書くと赤
        self.ready("r_rej")
        self.rec(rule="r_rej", stage=STAGE_2, outcome=OUTCOME_REJECTED, sd=_sd())
        self.ready("r_ok")
        # SP-13 L1: 受入が通る completed は4キー正規形 (3キーは受入拒否側)
        self.rec(rule="r_ok", stage=STAGE_2, sd=_sd4())
        self.set_gate("r_ok")
        before = self.text()
        with self.assertRaisesRegex(ValueError, "non-completed"):
            self.check("r_rej")
        self.assertIsNone(self.check("r_ok"))
        self.assertEqual(self.text(), before)

    def test_sp12_legacy_stage2_readable_but_rejected_by_check_and_record(self):
        # 退行: detail無し旧形式の読み取り・計上まで壊す、または1→2／直接2／1.5経由detail無しのどれかでOOS照合・追記が通る／拒否時に行が残ると赤
        self.rec(rule="r_12")
        self.rec(rule="r_12", stage=STAGE_2)
        self.rec(rule="r_direct", stage=STAGE_2)
        self.ready("r_15")
        self.rec(rule="r_15", stage=STAGE_2)
        for rule in ("r_12", "r_direct", "r_15"):
            self.assertEqual(self.state(rule)["final_stage"], STAGE_2)
            self.assertIsNone(self.state(rule)["stage2_detail"])
        self.assertEqual(self.led.summary(D)["n_is"], 3)
        before = self.text()
        for rule in ("r_12", "r_direct", "r_15"):
            with self.subTest(rule=rule):
                with self.assertRaisesRegex(ValueError, "requires stage2_detail"):
                    self.check(rule)
                with self.assertRaisesRegex(ValueError, "requires stage2_detail"):
                    self.rec(kind="oos_unseal", rule=rule, stage=3, outcome=None)
                self.assertEqual(self.text(), before)

    def test_sp12_failure_codes_with_completed_rejected_without_value_repr(self):
        # 退行: detailの有無だけ見てcompletedと矛盾する失敗コード単独・複数でOOSが開く、エラーにコード値が出る、または拒否時に行が残ると赤
        for rule, codes in (("r_one", [MARK]), ("r_many", [MARK, "other_fail"])):
            self.ready(rule)
            detail = _sd()
            detail["validation_codes"] = codes
            self.rec(rule=rule, stage=STAGE_2, sd=detail)
        before = self.text()
        for rule in ("r_one", "r_many"):
            with self.subTest(rule=rule):
                for call in (lambda: self.check(rule),
                             lambda: self.rec(kind="oos_unseal", rule=rule,
                                              stage=3, outcome=None)):
                    with self.assertRaises(ValueError) as cm:
                        call()
                    self.assertIn("exactly [validation_ok]", str(cm.exception))
                    self.assertNotIn(MARK, str(cm.exception))
                self.assertEqual(self.text(), before)

    def test_sp12_canonical_detail_accepted_by_check_and_record_once(self):
        # 退行: 正規形（1→1.5 detail付き→2 validation_ok単独＋SP-13 L1 の gate_codes=[stage2_gate_ok]）までOOS照合・追記で拒否する、または追記が1行でないと赤
        self.ready("r_ok")
        self.rec(rule="r_ok", stage=STAGE_2, sharpe="1.200000", sd=_sd4())
        self.set_gate("r_ok")
        before = self.lines()
        self.assertIsNone(self.check("r_ok"))
        self.assertEqual(self.lines(), before)
        rec = self.rec(kind="oos_unseal", rule="r_ok", stage=3, outcome=None)
        self.assertEqual(rec["kind"], "oos_unseal")
        self.assertEqual(len(self.lines()), len(before) + 1)
        self.assertEqual(self.lines()[-1]["kind"], "oos_unseal")


if __name__ == "__main__":
    unittest.main()
