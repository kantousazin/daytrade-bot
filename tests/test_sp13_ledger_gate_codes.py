"""SP-13 L1: 試行台帳 stage2_detail の4キー形式 (gate_codes) のテスト。

合成値・一時ファイルのみを使う (data/ や実データ・台帳実物は読まない)。
実OOS開封はせず、OOS受入は一時台帳に対する合成照合・追記だけを使う。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import itertools
import json
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE2_DETAIL_KEYS,
    STAGE2_DETAIL_KEYS_WITH_GATE, STAGE2_GATE_CODES, STAGE2_GATE_FAILURE_CODES,
    STAGE2_GATE_OK, STAGE_1, STAGE_2, STAGE_FUTILITY, TrialLedger,
    validate_stage2_gate_codes,
)

D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
E = "eval-1"
MARK = "SECRET-12345"
SENS, V1F, V1N, M3F, M3N = STAGE2_GATE_FAILURE_CODES


def _sd3(codes=("validation_ok",)):
    return {"validation_codes": list(codes),
            "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1",
            "sharpe_observations": 20}


def _sd4(gate=(STAGE2_GATE_OK,), codes=("validation_ok",)):
    return dict(_sd3(codes), gate_codes=list(gate))


def _fd():
    return {"rule": "sp6-obf", "passed": True}


def _valid_failure_combos():
    # 正規順の非空部分集合のうち、同一ゲートの failed／not_evaluated 併記を除いたもの
    out = []
    for n in range(1, len(STAGE2_GATE_FAILURE_CODES) + 1):
        for combo in itertools.combinations(STAGE2_GATE_FAILURE_CODES, n):
            if (V1F in combo and V1N in combo) or (M3F in combo and M3N in combo):
                continue
            out.append(list(combo))
    return out


class Sp13Case(unittest.TestCase):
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
        self.rec(rule=rule)
        self.rec(rule=rule, stage=STAGE_FUTILITY, fd=_fd())

    def set_gate(self, rule):
        # SP-15 L1: 受入(e) の正規集合ゲート行
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from sp15_gate_helper import write_set_gate
        return write_set_gate(self.led, dataset_digest=D, evaluator_hash=E,
                              aux_dataset_digest=AUX, rolls_digest=ROLLS,
                              selected=[rule])

    def unseal(self, rule):
        return self.rec(kind="oos_unseal", rule=rule, stage=3, outcome=None)

    def check(self, rule):
        return self.led.check_oos_unseal_digests(
            dataset_digest=D, evaluator_hash=E, rule_spec_hash=rule,
            aux_dataset_digest=AUX, rolls_digest=ROLLS, strategy_family="orb")

    def text(self) -> str:
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""

    def lines(self) -> list[dict]:
        return [json.loads(x) for x in self.text().splitlines()]

    def write(self, lines):
        self.path.write_text("".join(json.dumps(x) + "\n" for x in lines),
                             encoding="utf-8")

    def state(self, rule):
        return [t for t in self.led.trial_states(D) if t["rule_spec_hash"] == rule][0]


class TestConstants(unittest.TestCase):
    def test_known_codes_and_canonical_order_fixed(self):
        # 退行: 既知コード・不合格の正規順・4キーのキー集合が裁定 (SP-13 論点4) からずれると赤
        self.assertEqual(STAGE2_GATE_OK, "stage2_gate_ok")
        self.assertEqual(STAGE2_GATE_FAILURE_CODES, (
            "stage2_sensitivity_pm20_failed",
            "stage2_v1_control_failed",
            "stage2_v1_control_not_evaluated",
            "stage2_m3_cost_gate_failed",
            "stage2_m3_cost_gate_not_evaluated"))
        self.assertEqual(STAGE2_GATE_CODES,
                         frozenset({STAGE2_GATE_OK, *STAGE2_GATE_FAILURE_CODES}))
        self.assertEqual(STAGE2_DETAIL_KEYS_WITH_GATE,
                         STAGE2_DETAIL_KEYS | {"gate_codes"})


class TestFourKeyAccepted(Sp13Case):
    def test_canonical_four_key_completed_and_rejected_accepted(self):
        # 退行: 4キー正規形 (両ok completed／不合格コード rejected) の記録・読み取りを拒否する、または detail が保存されないと赤
        self.ready("r_ok")
        r = self.rec(rule="r_ok", stage=STAGE_2, sharpe="1.2", sd=_sd4())
        self.assertFalse(r["counted"])
        self.assertEqual(self.state("r_ok")["stage2_detail"], _sd4())
        self.assertEqual(self.state("r_ok")["final_outcome"], OUTCOME_COMPLETED)
        combos = _valid_failure_combos()
        self.assertEqual(len(combos), 17)
        for i, combo in enumerate(combos):
            rule = f"r_g{i}"
            with self.subTest(gate=combo):
                self.ready(rule)
                self.rec(rule=rule, stage=STAGE_2, outcome=OUTCOME_REJECTED,
                         sd=_sd4(gate=combo))
                st = self.state(rule)
                self.assertEqual(st["stage2_detail"]["gate_codes"], combo)
                self.assertEqual(st["final_outcome"], OUTCOME_REJECTED)
        # validation 不合格＋gate ok、両方不合格も rejected で受ける
        self.ready("r_vf")
        self.rec(rule="r_vf", stage=STAGE_2, outcome=OUTCOME_REJECTED,
                 sd=_sd4(codes=("validation_net_nonpositive",)))
        self.ready("r_both")
        self.rec(rule="r_both", stage=STAGE_2, outcome=OUTCOME_REJECTED,
                 sd=_sd4(gate=(SENS, M3N), codes=("validation_net_nonpositive",)))
        self.assertEqual(self.led.summary(D)["n_is"], 2 + len(combos) + 1)

    def test_public_validator_accepts_valid_and_returns_copy(self):
        # 退行: L2 から再利用する公開検証関数が正規形を拒否する、または入力そのものを返して呼び出し側の変更が漏れると赤
        for codes in [[STAGE2_GATE_OK]] + _valid_failure_combos():
            with self.subTest(codes=codes):
                out = validate_stage2_gate_codes(codes)
                self.assertEqual(out, codes)
                self.assertIsNot(out, codes)

    def test_four_key_prerequisite_same_as_three_key(self):
        # 退行: 4キー Stage 2 を 1.5 未経由・1.5 rejected・detail無し1.5・先頭行から追記できる／拒否時に行が残ると赤
        self.rec(rule="r_s1")
        self.rec(rule="r_rej")
        self.rec(rule="r_rej", stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED, fd=_fd())
        self.rec(rule="r_nofd")
        self.rec(rule="r_nofd", stage=STAGE_FUTILITY)
        before = self.text()
        for rule in ("r_s1", "r_rej", "r_nofd", "r_first"):
            with self.subTest(rule=rule):
                with self.assertRaises(ValueError):
                    self.rec(rule=rule, stage=STAGE_2, sd=_sd4())
                self.assertEqual(self.text(), before)
        # 手書きの「Stage 1 → 4キー Stage 2」も読み取りで拒否する
        lines = self.lines()
        forged = dict(lines[0], seq=len(lines) + 1, counted=False, stage=STAGE_2,
                      stage2_detail=_sd4())
        self.write(lines + [forged])
        with self.assertRaisesRegex(ValueError, "requires a prior stage 1.5"):
            self.led.trial_states(D)


def _invalid_gate_details():
    base = _sd4()

    def g(value):
        return dict(base, gate_codes=value)

    extra = dict(base)
    extra[MARK] = 1
    missing = dict(base)
    del missing["sharpe_basis"]
    return {
        "empty": g([]),
        "str": g(STAGE2_GATE_OK),
        "tuple": g((STAGE2_GATE_OK,)),
        "none": g(None),
        "dict": g({STAGE2_GATE_OK: True}),
        "non_str_int": g([SENS, 1]),
        "non_str_none": g([None]),
        "non_str_nested": g([[STAGE2_GATE_OK]]),
        "dup_ok": g([STAGE2_GATE_OK, STAGE2_GATE_OK]),
        "dup_fail": g([SENS, SENS]),
        "unknown": g([MARK]),
        "unknown_mixed": g([SENS, MARK]),
        "unknown_case": g(["Stage2_gate_ok"]),
        "ok_with_fail": g([STAGE2_GATE_OK, SENS]),
        "fail_with_ok": g([SENS, STAGE2_GATE_OK]),
        "order_swapped": g([M3F, SENS]),
        "order_m3_before_v1": g([M3N, V1F]),
        "v1_failed_and_not_evaluated": g([V1F, V1N]),
        "m3_failed_and_not_evaluated": g([M3F, M3N]),
        "extra_key": extra,
        "missing_key": missing,
    }


class TestGateCodesInvalid(Sp13Case):
    def test_record_rejects_invalid_gate_codes_without_value_repr(self):
        # 退行: gate_codes の空・型不正・重複・未知・ok 併記・順序違い・同一ゲート矛盾・キー過不足を追記で通す、文言に値を出す、または拒否時に行が残ると赤
        self.ready()
        before = self.text()
        for name, detail in _invalid_gate_details().items():
            for outcome in (OUTCOME_COMPLETED, OUTCOME_REJECTED):
                with self.subTest(case=name, outcome=outcome):
                    with self.assertRaises(ValueError) as cm:
                        self.rec(stage=STAGE_2, outcome=outcome, sd=detail)
                    msg = str(cm.exception)
                    self.assertNotIn(MARK, msg)
                    self.assertNotIn("Stage2_gate_ok", msg)
                    if "gate_codes" in detail:
                        self.assertNotIn(repr(detail["gate_codes"]), msg)
                    self.assertEqual(self.text(), before)

    def test_public_validator_rejects_invalid_without_value_repr(self):
        # 退行: 公開検証関数 validate_stage2_gate_codes が不正コード列を通す、または文言に値を出すと赤
        for name, detail in _invalid_gate_details().items():
            if name in ("extra_key", "missing_key"):
                continue
            with self.subTest(case=name):
                with self.assertRaises(ValueError) as cm:
                    validate_stage2_gate_codes(detail["gate_codes"])
                self.assertNotIn(MARK, str(cm.exception))
                self.assertNotIn("Stage2_gate_ok", str(cm.exception))

    def test_read_rejects_handwritten_invalid_gate_codes(self):
        # 退行: 手書きで台帳へ書かれた不正 gate_codes／キー過不足の 4キー detail を読み取り・OOS照合が黙って通すと赤
        self.ready()
        self.rec(stage=STAGE_2, sd=_sd4())
        base = self.lines()
        for name, detail in _invalid_gate_details().items():
            if name in ("tuple",):
                continue  # JSON 上は list と区別できない (追記側で拒否済み)
            with self.subTest(case=name):
                lines = json.loads(json.dumps(base))
                lines[-1]["stage2_detail"] = json.loads(json.dumps(detail))
                self.write(lines)
                for call in (lambda: self.led.trial_states(D),
                             lambda: self.check("r1")):
                    with self.assertRaises(ValueError) as cm:
                        call()
                    self.assertNotIn(MARK, str(cm.exception))


class TestOutcomeConsistency(Sp13Case):
    CASES = {
        "both_ok_rejected": (_sd4(), OUTCOME_REJECTED),
        "gate_fail_completed": (_sd4(gate=(SENS,)), OUTCOME_COMPLETED),
        "gate_multi_fail_completed": (_sd4(gate=(V1N, M3F)), OUTCOME_COMPLETED),
        "validation_fail_completed": (_sd4(codes=(MARK,)), OUTCOME_COMPLETED),
        "both_fail_completed": (_sd4(gate=(M3N,), codes=(MARK,)), OUTCOME_COMPLETED),
        "both_ok_none": (_sd4(), None),
        "gate_fail_none": (_sd4(gate=(SENS,)), None),
    }

    def test_record_rejects_outcome_mismatch(self):
        # 退行: 4キー行で「両ok＋rejected」「どちらか不合格＋completed」「outcome無し」を追記で通す、文言に値を出す、または拒否時に行が残ると赤
        self.ready()
        before = self.text()
        for name, (detail, outcome) in self.CASES.items():
            with self.subTest(case=name):
                with self.assertRaises(ValueError) as cm:
                    self.rec(stage=STAGE_2, outcome=outcome, sd=detail)
                self.assertIn("outcome=completed if and only if", str(cm.exception))
                self.assertNotIn(MARK, str(cm.exception))
                self.assertEqual(self.text(), before)

    def test_read_rejects_handwritten_outcome_mismatch(self):
        # 退行: 手書き JSONL の 4キー行で outcome とコードが矛盾していても読み取り・OOS照合・同試行への追記が黙って通すと赤
        self.ready()
        self.rec(stage=STAGE_2, sd=_sd4())
        base = self.lines()
        for name, (detail, outcome) in self.CASES.items():
            with self.subTest(case=name):
                lines = json.loads(json.dumps(base))
                lines[-1]["stage2_detail"] = detail
                lines[-1]["outcome"] = outcome
                self.write(lines)
                tampered = self.text()
                for call in (lambda: self.led.trial_states(D),
                             lambda: self.led.summary(D),
                             lambda: self.check("r1"),
                             lambda: self.unseal("r1")):
                    with self.assertRaises(ValueError) as cm:
                        call()
                    self.assertNotIn(MARK, str(cm.exception))
                self.assertEqual(self.text(), tampered)

    def test_three_key_outcome_handling_unchanged(self):
        # 退行: 3キー形式へ outcome 整合検査を広げ、SP-12 で受入時遮断と決めた「失敗コード＋completed」「validation_ok＋rejected」の記録・読み取り互換を壊すと赤
        self.ready("r_fc")
        self.rec(rule="r_fc", stage=STAGE_2, sd=_sd3(codes=(MARK,)))
        self.ready("r_okrej")
        self.rec(rule="r_okrej", stage=STAGE_2, outcome=OUTCOME_REJECTED, sd=_sd3())
        self.assertEqual(self.state("r_fc")["final_outcome"], OUTCOME_COMPLETED)
        self.assertEqual(self.state("r_okrej")["final_outcome"], OUTCOME_REJECTED)


class TestFormatDuplicates(Sp13Case):
    def test_three_vs_four_key_duplicate_rejected_both_directions(self):
        # 退行: 同一試行の Stage 2 再記録で 3キー行と 4キー行が混ざる重複を追記で通す（後付けで受入可能にできる）、または拒否時に行が残ると赤
        self.ready("r3")
        self.rec(rule="r3", stage=STAGE_2, sharpe="1.2", sd=_sd3())
        self.ready("r4")
        self.rec(rule="r4", stage=STAGE_2, sharpe="1.2", sd=_sd4())
        before = self.text()
        with self.assertRaisesRegex(ValueError, "conflicting stage2_detail"):
            self.rec(rule="r3", stage=STAGE_2, sharpe="1.2", sd=_sd4())
        with self.assertRaisesRegex(ValueError, "conflicting stage2_detail"):
            self.rec(rule="r4", stage=STAGE_2, sharpe="1.2", sd=_sd3())
        self.assertEqual(self.text(), before)

    def test_three_vs_four_key_handwritten_duplicate_rejected_on_read(self):
        # 退行: 手書きで足した 3キー／4キー混在の Stage 2 重複を読み取りの fold が通し、OOS 受入まで進めると赤
        self.ready()
        self.rec(stage=STAGE_2, sharpe="1.2", sd=_sd3())
        lines = self.lines()
        forged = dict(lines[-1], seq=len(lines) + 1, stage2_detail=_sd4())
        self.write(lines + [forged])
        with self.assertRaisesRegex(ValueError, "conflicting stage2_detail"):
            self.led.trial_states(D)
        with self.assertRaises(ValueError):
            self.check("r1")

    def test_same_format_duplicate_rules_kept(self):
        # 退行: 3キー同士・4キー同士の完全一致重複を拒否する、または 4キー同士で gate_codes／is_sharpe が食い違う重複を通すと赤
        self.ready("r3")
        self.rec(rule="r3", stage=STAGE_2, sharpe="1.2", sd=_sd3())
        self.rec(rule="r3", stage=STAGE_2, sharpe="1.2", sd=_sd3())
        self.ready("r4")
        self.rec(rule="r4", stage=STAGE_2, sharpe="1.2", sd=_sd4())
        self.rec(rule="r4", stage=STAGE_2, sharpe="1.2", sd=_sd4())
        self.ready("r4f")
        self.rec(rule="r4f", stage=STAGE_2, outcome=OUTCOME_REJECTED, sharpe="1.2",
                 sd=_sd4(gate=(SENS,)))
        before = self.text()
        cases = {
            "gate_changed": dict(rule="r4f", outcome=OUTCOME_REJECTED, sharpe="1.2",
                                 sd=_sd4(gate=(SENS, M3F))),
            "sharpe_changed": dict(rule="r4", sharpe="1.3", sd=_sd4()),
            "detail_missing": dict(rule="r4", sharpe="1.2", sd=None),
        }
        for name, kw in cases.items():
            with self.subTest(case=name):
                with self.assertRaisesRegex(ValueError, "conflicting"):
                    self.rec(stage=STAGE_2, **kw)
        self.assertEqual(self.text(), before)
        self.assertEqual(self.led.summary(D)["n_is"], 3)


class TestOosAdmissionFourKey(Sp13Case):
    def test_four_key_ok_passes_check_and_record_once(self):
        # 退行: 4キー両ok completed の試行を OOS 照合・追記で拒否する、照合が台帳へ書く、または追記が1行でないと赤
        self.ready("r_ok")
        self.rec(rule="r_ok", stage=STAGE_2, sharpe="1.2", sd=_sd4())
        self.set_gate("r_ok")
        before = self.lines()
        self.assertIsNone(self.check("r_ok"))
        self.assertEqual(self.lines(), before)
        rec = self.unseal("r_ok")
        self.assertEqual(rec["kind"], "oos_unseal")
        self.assertTrue(rec["counted"])
        after = self.lines()
        self.assertEqual(len(after), len(before) + 1)
        self.assertEqual(after[:-1], before)
        self.assertEqual(self.led.summary(D)["k_oos"], 1)

    def test_three_key_failure_and_detailless_rejected_by_check_and_record(self):
        # 退行: 3キー validation_ok completed・4キー不合格 rejected・detail 無し Stage 2 のどれかで OOS 照合／追記が通る、文言に値を出す、または拒否時にファイルが変わると赤
        self.ready("r3")
        self.rec(rule="r3", stage=STAGE_2, sd=_sd3())
        self.ready("r4g")
        self.rec(rule="r4g", stage=STAGE_2, outcome=OUTCOME_REJECTED,
                 sd=_sd4(gate=(SENS, V1N, M3F)))
        self.ready("r4v")
        self.rec(rule="r4v", stage=STAGE_2, outcome=OUTCOME_REJECTED,
                 sd=_sd4(codes=(MARK,)))
        self.ready("r_none")
        self.rec(rule="r_none", stage=STAGE_2)
        self.rec(rule="r_12")
        self.rec(rule="r_12", stage=STAGE_2)
        expected = {
            "r3": "requires stage2_detail with gate_codes",
            "r4g": "non-completed",
            "r4v": "non-completed",
            "r_none": "requires stage2_detail on the stage 2 record",
            "r_12": "requires stage2_detail on the stage 2 record",
        }
        before = self.text()
        for rule, pattern in expected.items():
            with self.subTest(rule=rule):
                for call in (lambda: self.check(rule), lambda: self.unseal(rule)):
                    with self.assertRaises(ValueError) as cm:
                        call()
                    self.assertIn(pattern, str(cm.exception))
                    self.assertNotIn(MARK, str(cm.exception))
                    self.assertNotIn(SENS, str(cm.exception))
                    self.assertEqual(self.text(), before)
        self.assertEqual(self.led.summary(D)["k_oos"], 0)

    def test_handwritten_gate_not_ok_with_completed_cannot_reach_admission(self):
        # 退行: 手書きで gate 不合格コード＋completed にした 4キー行が outcome 整合検査をすり抜け、受入の gate_codes 条件だけに頼る状態になると赤
        self.ready()
        self.rec(stage=STAGE_2, sd=_sd4())
        lines = self.lines()
        lines[-1]["stage2_detail"] = _sd4(gate=(M3N,))
        self.write(lines)
        tampered = self.text()
        for call in (lambda: self.check("r1"), lambda: self.unseal("r1")):
            with self.assertRaisesRegex(ValueError, "if and only if"):
                call()
        self.assertEqual(self.text(), tampered)


class TestThreeKeyCompatibility(Sp13Case):
    def _build(self):
        self.ready("r_ok3")
        self.rec(rule="r_ok3", stage=STAGE_2, sharpe="1.0", sd=_sd3())
        self.ready("r_fail3")
        self.rec(rule="r_fail3", stage=STAGE_2, outcome=OUTCOME_REJECTED,
                 sharpe="2.0", sd=_sd3(codes=("validation_net_nonpositive",
                                              "validation_pf_below_1_25")))
        self.ready("r_mix4")
        self.rec(rule="r_mix4", stage=STAGE_2, sharpe="0.4", sd=_sd4())

    def test_three_key_rows_read_aggregate_and_count_unchanged(self):
        # 退行: 3キー行の読み取り・n_is／系統内訳／outcome 内訳／Sharpe 分散・DSR 計上が 4キー導入で変わる、または detail を落とすと赤
        self._build()
        self.assertEqual(self.state("r_ok3")["stage2_detail"], _sd3())
        self.assertEqual(self.state("r_fail3")["final_outcome"], OUTCOME_REJECTED)
        self.assertEqual(self.state("r_mix4")["stage2_detail"], _sd4())
        s = self.led.summary(D)
        self.assertEqual(s["n_is"], 3)
        self.assertEqual(s["n_f"], {"orb": 3})
        self.assertEqual(s["n_by_outcome"], {"completed": 2, "rejected": 1})
        self.assertEqual(s["sr_count"], 3)
        dsr_with_detail = self.led.dsr_summary(D)
        # 同じ台帳から stage2_detail 欄だけを消した旧形式と DSR 母数・値が一致する
        lines = self.lines()
        for x in lines:
            x["stage2_detail"] = None
        self.write(lines)
        self.assertEqual(self.led.summary(D), s)
        self.assertEqual(self.led.dsr_summary(D), dsr_with_detail)
        self.assertEqual(Decimal(s["var_sr_is"]),
                         sum((Decimal(x) - Decimal("3.4") / 3) ** 2
                             for x in ("1.0", "2.0", "0.4")) / 3)


if __name__ == "__main__":
    unittest.main()
