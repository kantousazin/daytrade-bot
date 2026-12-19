"""SP-10 Loop 1: 試行台帳の futility_detail 欄と digest 読み取り照合のテスト。

合成値・一時ファイルのみを使う (data/ や実データは読まない)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_1, STAGE_2, STAGE_FUTILITY,
    TrialLedger,
)

D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
OTHER = "e" * 64
E = "eval-1"


def _detail():
    return {"rule": "sp6-obf", "boundary": {"z": 1.25, "looks": [1, 2]},
            "passed": False}


class Sp10Case(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "sub" / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)

    def tearDown(self):
        self._td.cleanup()

    def rec(self, led=None, *, kind="candidate_eval", rule="r1", stage=STAGE_1,
            outcome=OUTCOME_COMPLETED, sharpe=None, rs=None, detail=None, **kw):
        return (led or self.led).record(
            kind, dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
            evaluator_hash=E, rule_spec_hash=rule, strategy_family="orb",
            stage=stage, outcome=outcome, is_sharpe=sharpe, return_series=rs,
            futility_detail=detail, **kw)

    def text(self) -> str:
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""


class TestFutilityDetailStorage(Sp10Case):
    def test_detail_saved_as_deep_copy_isolated_from_caller(self):
        # 退行: detail を参照・浅いコピーで保持し、呼び出し側の事後変更が戻り値・集計に漏れると赤
        self.rec()
        detail = _detail()
        r = self.rec(stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED, detail=detail)
        detail["boundary"]["looks"].append(3)
        detail["rule"] = "tampered"
        self.assertEqual(r["futility_detail"], _detail())
        line = json.loads(self.text().splitlines()[-1])
        self.assertEqual(line["futility_detail"], _detail())
        r["futility_detail"]["boundary"]["z"] = 9.0
        self.assertEqual(self.led.trial_states(D)[0]["futility_detail"], _detail())

    def test_stage15_without_detail_still_accepted(self):
        # 退行: detail を台帳レベルで必須化し、従来の detail なし 1.5 記録が拒否されると赤
        self.rec()
        r = self.rec(stage=STAGE_FUTILITY, outcome=OUTCOME_COMPLETED)
        self.assertIsNone(r["futility_detail"])
        self.assertIsNone(self.led.trial_states(D)[0]["futility_detail"])


class TestFutilityDetailRejection(Sp10Case):
    def test_detail_rejected_outside_candidate_eval_stage15_ledger_unchanged(self):
        # 退行: 1.5 以外の段階・candidate_eval 以外の種別に detail が付いて追記されると赤
        self.rec(rule="r_s2", stage=STAGE_2)  # oos_unseal の受入条件を満たす IS
        before = self.text()
        cases = [
            dict(stage=STAGE_1),
            dict(rule="r_s2", stage=STAGE_2),
            dict(kind="control_repeat", stage=STAGE_1, outcome=None),
            dict(kind="oos_unseal", rule="r_s2", stage=3, outcome=None),
            dict(kind="stress_sensitivity", rule="r_adopt", stage=STAGE_FUTILITY,
                 outcome=OUTCOME_REJECTED, adopted_as_center=True),
        ]
        for kw in cases:
            with self.subTest(**{k: v for k, v in kw.items() if k != "kind"},
                              kind=kw.get("kind", "candidate_eval")):
                with self.assertRaisesRegex(ValueError, "futility_detail is only valid"):
                    self.rec(detail=_detail(), **kw)
        with self.assertRaisesRegex(ValueError, "futility_detail is only valid"):
            self.led.record(
                "config_snapshot", dataset_digest=D, aux_dataset_digest=AUX,
                rolls_digest=ROLLS, evaluator_hash=E,
                config_snapshot={"config_hash": "c1"}, futility_detail=_detail())
        self.assertEqual(self.text(), before)

    def test_invalid_detail_rejected_fail_closed_without_value_repr(self):
        # 退行: 空・非Mapping・非JSON値・NaN・往復で意味が変わる入力を黙って通す／変換すると赤
        circular: dict = {"a": 1}
        circular["self"] = circular
        bad = [
            {}, [], [("a", 1)], "detail", 1,
            {"x": Decimal("12345.678")},
            {"x": float("nan")}, {"x": float("inf")},
            {1: "a"}, {True: "a"}, {"a": 1, 2: "b"},
            {"x": (1, 2)}, {"x": {1: "a"}}, {"x": {"y"}},
            circular,
        ]
        for d in bad:
            with self.subTest(case=type(d).__name__):
                with self.assertRaises(ValueError) as cm:
                    self.rec(stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED, detail=d)
                self.assertNotIn("12345.678", str(cm.exception))
        self.assertFalse(self.path.exists())


class TestFutilityDetailFold(Sp10Case):
    def setUp(self):
        super().setUp()
        self.rec()
        self.rec(stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED, detail=_detail())

    def test_same_detail_rerecord_is_idempotent_duplicate(self):
        # 退行: 同一 detail の再記録が衝突扱いされる／計上されて N_IS が増えると赤
        r = self.rec(stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED, detail=_detail())
        self.assertFalse(r["counted"])
        self.assertEqual(self.led.summary(D)["n_is"], 1)
        self.assertEqual(self.led.trial_states(D)[0]["futility_detail"], _detail())

    def test_conflicting_or_missing_detail_at_stage15_rejected(self):
        # 退行: 同段階で detail が食い違う／欠ける再記録を黙って受け、既存 detail が上書き・不定になると赤
        before = self.text()
        changed = _detail()
        changed["boundary"]["z"] = 1.5
        int_vs_float = _detail()
        int_vs_float["boundary"]["looks"] = [1.0, 2]
        for d in (changed, int_vs_float, None):
            with self.subTest(detail=d):
                with self.assertRaisesRegex(ValueError, "conflicting futility_detail"):
                    self.rec(stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED, detail=d)
        self.assertEqual(self.text(), before)

    def test_detail_cannot_be_attached_after_detailless_stage15(self):
        # 退行: detail なしで記録済みの 1.5 へ後から detail を付け足せると赤
        self.rec(rule="r2")
        self.rec(rule="r2", stage=STAGE_FUTILITY, outcome=OUTCOME_COMPLETED)
        with self.assertRaisesRegex(ValueError, "conflicting futility_detail"):
            self.rec(rule="r2", stage=STAGE_FUTILITY, outcome=OUTCOME_COMPLETED,
                     detail=_detail())

    def test_detail_survives_advance_to_stage2(self):
        # 退行: Stage 2 へ進んだ後の fold で 1.5 の detail が脱落・誤衝突すると赤
        self.rec(rule="r3")
        self.rec(rule="r3", stage=STAGE_FUTILITY, outcome=OUTCOME_COMPLETED,
                 detail=_detail())
        self.rec(rule="r3", stage=STAGE_2)
        self.rec(rule="r3", stage=STAGE_2)
        st = [t for t in self.led.trial_states(D) if t["rule_spec_hash"] == "r3"][0]
        self.assertEqual(st["final_stage"], STAGE_2)
        self.assertEqual(st["futility_detail"], _detail())

    def test_tampered_detail_on_non_futility_row_fails_closed(self):
        # 退行: 台帳行の改竄で Stage 1 行に付いた detail を集計が黙って読み飛ばすと赤
        lines = [json.loads(x) for x in self.text().splitlines()]
        lines[0]["futility_detail"] = {"forged": True}
        self.path.write_text("".join(json.dumps(x) + "\n" for x in lines),
                             encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "only valid at stage 1.5"):
            self.led.summary(D)


class TestLegacyAndCountingInvariance(Sp10Case):
    def _populate(self, led, with_detail: bool):
        self.rec(led, rule="ra", sharpe="0.3", rs=["0.01", "0.02"])
        self.rec(led, rule="ra", stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED,
                 sharpe="-0.1", rs=["0.01", "-0.02"],
                 detail=_detail() if with_detail else None)
        self.rec(led, rule="rb", stage=STAGE_FUTILITY, outcome=OUTCOME_COMPLETED,
                 sharpe="0.8", rs=["0.03"],
                 detail={"rule": "x"} if with_detail else None)
        self.rec(led, rule="rb", stage=STAGE_2, sharpe="1.1")

    def test_legacy_rows_without_field_read_same_summary(self):
        # 退行: futility_detail 欄の無い旧行の読み取りで KeyError／集計値が変わると赤
        self._populate(self.led, with_detail=False)
        s_before = self.led.summary(D)
        d_before = self.led.dsr_summary(D)
        lines = [json.loads(x) for x in self.text().splitlines()]
        for x in lines:
            del x["futility_detail"]
        self.path.write_text("".join(json.dumps(x) + "\n" for x in lines),
                             encoding="utf-8")
        self.assertEqual(self.led.summary(D), s_before)
        self.assertEqual(self.led.dsr_summary(D), d_before)
        self.assertEqual([t["futility_detail"] for t in self.led.trial_states(D)],
                         [None, None])

    def test_detail_presence_does_not_change_summary_or_dsr(self):
        # 退行: detail の有無が N_IS・n_f・Var[SR_IS]・DSR 計上に影響すると赤
        other = TrialLedger(Path(self._td.name) / "other" / "trial_ledger.jsonl")
        self._populate(self.led, with_detail=True)
        self._populate(other, with_detail=False)
        self.assertEqual(self.led.summary(D), other.summary(D))
        self.assertEqual(self.led.dsr_summary(D), other.dsr_summary(D))
        self.assertEqual(self.led.summary(D)["n_is"], 2)


class TestCheckTrialEvaluationDigests(Sp10Case):
    def check(self, *, rule="r1", aux=AUX, rolls=ROLLS):
        return self.led.check_trial_evaluation_digests(
            dataset_digest=D, evaluator_hash=E, rule_spec_hash=rule,
            aux_dataset_digest=aux, rolls_digest=rolls)

    def test_match_passes_and_any_aux_or_rolls_mismatch_rejected_read_only(self):
        # 退行: aux／rolls の片方だけの不一致を通す、または照合で台帳へ書き込むと赤
        self.rec()
        before = self.text()
        self.assertIsNone(self.check())
        with self.assertRaisesRegex(ValueError, "evaluation digest mismatch"):
            self.check(aux=OTHER)
        with self.assertRaisesRegex(ValueError, "evaluation digest mismatch"):
            self.check(rolls=OTHER)
        self.assertEqual(self.text(), before)

    def test_no_record_rejected_and_file_not_created(self):
        # 退行: 記録の無い試行で照合が素通りする／照合が台帳ファイルを作ると赤
        with self.assertRaisesRegex(ValueError, "no evaluation digest record"):
            self.check()
        self.assertFalse(self.path.exists())
        self.rec()
        with self.assertRaisesRegex(ValueError, "no evaluation digest record"):
            self.check(rule="r-unrecorded")

    def test_legacy_trial_without_aux_digests_rejected(self):
        # 退行: 補助digest欄の無い旧 IS 記録しか無い試行を照合済みとして通すと赤
        self.path.parent.mkdir(parents=True, exist_ok=True)
        legacy = {"seq": 1, "kind": "candidate_eval",
                  "requested_run_kind": "candidate_eval", "counted": True,
                  "adopted_as_center": False, "dataset_digest": D,
                  "evaluator_hash": E, "rule_spec_hash": "r1",
                  "strategy_family": "orb", "stage": 1, "is_sharpe": None,
                  "config_snapshot": None,
                  "recorded_at": "2026-11-11T09:01:00+09:00"}
        self.path.write_text(json.dumps(legacy) + "\n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "cannot verify IS"):
            self.check()

    def test_all_arguments_are_required_keywords(self):
        # 退行: 補助digest等に既定値が付き、省略で照合を飛ばせると赤
        with self.assertRaises(TypeError):
            self.led.check_trial_evaluation_digests(
                dataset_digest=D, evaluator_hash=E, rule_spec_hash="r1",
                aux_dataset_digest=AUX)
        with self.assertRaises(TypeError):
            self.led.check_trial_evaluation_digests(D, E, "r1", AUX, ROLLS)
        with self.assertRaises(ValueError):
            self.check(aux=None)


if __name__ == "__main__":
    unittest.main()
