"""試行台帳 (trial_ledger.py, K-1) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import json
import math
import statistics
import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from statistics import NormalDist

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.g1_runner import LayerMetrics  # noqa: E402
from daytrade_bot.g1_runner import evaluate_g1 as _evaluate_g1_impl  # noqa: E402
from daytrade_bot.trial_ledger import (  # noqa: E402
    TrialLedger, assert_campaign_hashes, compute_evaluator_hash,
    compute_rule_spec_hash, g1_trial_summary,
)

CAP = Decimal("1000000")


def evaluate_g1(**kw):
    # EIN-4 必須三つ組を合成値で補う (必須化の検証は専用テスト側)。
    kw.setdefault("dataset_digest", "a" * 64)
    kw.setdefault("aux_dataset_digest", "b" * 64)
    kw.setdefault("rolls_digest", "c" * 64)
    # EIN-5①: 開封記録を渡す経路は試行キーの明示が必須 (合成値で補う)。
    if "oos_open_record" in kw or (
            "oos_open_index_total" in kw or "oos_open_index_family" in kw):
        kw.setdefault("evaluator_hash", "e")
        kw.setdefault("rule_spec_hash", "r")
    if "oos_open_record" not in kw and (
            "oos_open_index_total" in kw or "oos_open_index_family" in kw):
        kw["oos_open_record"] = {
            "kind": "oos_unseal", "strategy_family": "orb",
            "open_index_total": kw.get("oos_open_index_total"),
            "open_index_family": kw.get("oos_open_index_family"),
            "opened_at": "2026-12-16T00:00:00+09:00",
            "dataset_digest": kw["dataset_digest"],
            "aux_dataset_digest": kw["aux_dataset_digest"],
            "rolls_digest": kw["rolls_digest"],
            "evaluator_hash": kw["evaluator_hash"],
            "rule_spec_hash": kw["rule_spec_hash"],
            "candidate_id": kw.get("candidate_id"),
        }
    return _evaluate_g1_impl(**kw)
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
D2 = "d" * 64
E = "eval-1"


def metrics(**kw) -> LayerMetrics:
    base = dict(round_trips=200, net_profit=Decimal("10000"),
                profit_factor=Decimal("1.5"), max_drawdown=Decimal("1000"),
                win_rate=Decimal("0.5"), ambiguous_ratio=Decimal("0.05"),
                trimmed_net_profit=Decimal("5000"),
                top_symbol_contribution=Decimal("0.2"),
                net_excluding_top3_days=Decimal("3000"))
    base.update(kw)
    return LayerMetrics(**base)


def _sp12_detail():
    # SP-13 L1: OOS 受入には4キー正規形 (gate_codes=[stage2_gate_ok]) が要る
    return {"validation_codes": ["validation_ok"],
            "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1",
            "sharpe_observations": 20, "gate_codes": ["stage2_gate_ok"]}


class LedgerCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "sub" / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)

    def tearDown(self):
        self._td.cleanup()

    def rec(self, kind="candidate_eval", *, digest=D, ev=E, rule="r1", fam="orb",
            stage=1, sharpe=None, adopted=False, outcome=None, **kw):
        return self.led.record(kind, dataset_digest=digest, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=ev,
                               rule_spec_hash=rule, strategy_family=fam, stage=stage,
                               is_sharpe=sharpe, adopted_as_center=adopted,
                               outcome=outcome, **kw)

    def accepted(self, *, rule="r1", fam="orb", sharpe=None):
        # SP-12: OOS受入可能なISは 1 -> 1.5(detail付き) -> 2(validation_ok単独)
        self.rec(rule=rule, fam=fam, stage=1, outcome="completed")
        self.rec(rule=rule, fam=fam, stage=1.5, outcome="completed",
                 futility_detail={"passed": True})
        rec = self.rec(rule=rule, fam=fam, stage=2, outcome="completed",
                       sharpe=sharpe, stage2_detail=_sp12_detail())
        # SP-15 L1: 受入(e) の正規集合ゲート行
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from sp15_gate_helper import gate_after_seed
        gate_after_seed(self.led, dict(dataset_digest=D, evaluator_hash=E,
                                       aux_dataset_digest=AUX,
                                       rolls_digest=ROLLS,
                                       rule_spec_hash=rule))
        return rec

    def set_gate(self, rule):
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from sp15_gate_helper import write_set_gate
        return write_set_gate(self.led, dataset_digest=D, evaluator_hash=E,
                              aux_dataset_digest=AUX, rolls_digest=ROLLS,
                              selected=[rule])


class TestCountingRules(LedgerCase):
    def test_candidate_first_counted_rerun_not_counted(self):
        # 退行: 同一三つ組の再実行で N_IS が水増しされる／初回が非計上になると赤
        self.assertTrue(self.rec()["counted"])
        self.assertFalse(self.rec()["counted"])
        self.assertEqual(self.led.summary(D)["n_is"], 1)

    def test_any_triple_element_differs_is_counted(self):
        # 退行: 三つ組の一部 (digest/evaluator/rule) だけで重複判定すると赤
        self.rec()
        self.assertTrue(self.rec(rule="r2")["counted"])
        self.assertTrue(self.rec(ev="eval-2")["counted"])
        self.assertTrue(self.rec(digest=D2)["counted"])
        self.assertEqual(self.led.summary(D)["n_is"], 3)
        self.assertEqual(self.led.summary(D2)["n_is"], 1)

    def test_stress_not_counted_adopted_center_counted(self):
        # 退行: 感度・コスト2倍が計上される／近傍採用の+1強制計上が漏れると赤
        self.rec()
        r = self.rec("stress_sensitivity", rule="r1-plus20")
        self.assertFalse(r["counted"])
        self.assertEqual(self.led.summary(D)["n_is"], 1)
        r = self.rec("stress_sensitivity", rule="r1-plus20", adopted=True)
        self.assertTrue(r["counted"])
        self.assertEqual(r["kind"], "candidate_eval")
        self.assertEqual(r["requested_run_kind"], "stress_sensitivity")
        self.assertEqual(self.led.summary(D)["n_is"], 2)

    def test_adopted_center_dedups_against_candidate(self):
        # 退行: 近傍採用が既計上の同一三つ組を二重計上すると赤
        self.rec(rule="r9")
        self.assertFalse(self.rec("stress_sensitivity", rule="r9", adopted=True)["counted"])
        self.assertEqual(self.led.summary(D)["n_is"], 1)

    def test_control_repeat_not_counted_oos_counted(self):
        # 退行: V-1 対照が N_IS に入る／OOS開封が K_OOS に入らないと赤
        # (開封は昇格元候補の Stage 2 completed IS が前提のため n_is は1)
        self.assertFalse(self.rec("control_repeat")["counted"])
        self.assertFalse(self.rec("control_repeat")["counted"])
        self.accepted()
        r1 = self.rec("oos_unseal", stage=3)
        r2 = self.rec("oos_unseal", stage=3)
        self.assertTrue(r1["counted"] and r2["counted"])
        s = self.led.summary(D)
        self.assertEqual(s["n_is"], 1)
        self.assertEqual(s["k_oos"], 2)

    def test_append_only_and_all_runs_logged(self):
        # 退行: 非計上の実行が台帳に残らない／既存行が書き換わると赤
        self.rec()
        first = self.path.read_text(encoding="utf-8")
        self.rec()
        self.rec("control_repeat")
        text = self.path.read_text(encoding="utf-8")
        self.assertTrue(text.startswith(first))
        lines = [json.loads(x) for x in text.splitlines()]
        self.assertEqual([x["seq"] for x in lines], [1, 2, 3])
        self.assertEqual([x["counted"] for x in lines], [True, False, False])


class TestSummary(LedgerCase):
    def test_n_f_and_variance_match_hand_calc(self):
        # 退行: 系統別集計の取り違え・標本分散化・非計上分の混入で赤
        self.rec(rule="a", fam="orb", sharpe="1")
        self.rec(rule="b", fam="orb", sharpe=Decimal("2"))
        self.rec(rule="c", fam="vwap", sharpe=3)
        self.rec(rule="d", fam="vwap", sharpe=4.0)
        self.rec(rule="e", fam="vwap")                       # Sharpe 無し: n_is のみ
        self.rec(rule="a", fam="orb", sharpe="100")          # 重複: 除外
        self.rec("stress_sensitivity", rule="s", sharpe="50")  # 非計上
        self.rec("control_repeat", rule="c0", sharpe="-50")    # 非計上
        s = self.led.summary(D)
        self.assertEqual(s["n_is"], 5)
        self.assertEqual(s["n_f"], {"orb": 2, "vwap": 3})
        self.assertEqual(s["sr_count"], 4)
        # 手計算: mean=2.5, ((1.5^2+0.5^2)*2)/4 = 1.25
        self.assertEqual(Decimal(s["var_sr_is"]), Decimal("1.25"))
        self.assertEqual(Decimal(s["var_sr_is"]),
                         statistics.pvariance([Decimal(x) for x in "1234"]))

    def test_single_sample_variance_zero(self):
        # 退行: 標本1件で分散が "0" 以外 (例外・None) になると赤
        self.rec(sharpe="0.7")
        self.assertEqual(self.led.summary(D)["var_sr_is"], "0")
        self.assertEqual(TrialLedger(Path(self._td.name) / "none.jsonl")
                         .summary(D)["var_sr_is"], "0")

    def test_sharpe_stored_as_string(self):
        # 退行: Sharpe が float のまま保存され桁が揺れると赤
        r = self.rec(sharpe=0.1)
        self.assertEqual(r["is_sharpe"], "0.1")
        line = json.loads(self.path.read_text(encoding="utf-8").splitlines()[0])
        self.assertIsInstance(line["is_sharpe"], str)


class TestDsr(LedgerCase):
    def test_not_evaluated_when_insufficient(self):
        # 退行: 標本不足・分散0で黙って DSR 値を作ると赤
        self.assertEqual(self.led.dsr_summary(D)["status"], "not_evaluated")
        self.rec(rule="a", sharpe="1")
        d = self.led.dsr_summary(D)
        self.assertEqual(d["status"], "not_evaluated")
        self.assertIsNone(d["dsr"])
        self.rec(rule="b", sharpe="1")
        self.assertEqual(self.led.dsr_summary(D)["status"], "not_evaluated")

    def test_probability_with_enough_samples(self):
        # 退行: DSR が確率範囲外になる／期待最大Sharpe補正式が崩れると赤
        for i, sr in enumerate(["-1", "1"]):
            self.rec(rule=f"r{i}", sharpe=sr)
        d = self.led.dsr_summary(D)
        self.assertEqual(d["status"], "evaluated")
        for k in ("dsr", "n_is", "var_sr_is"):
            self.assertIn(k, d)
        p = float(d["dsr"])
        self.assertTrue(0.0 <= p <= 1.0)
        # 手計算 (N=2, V=1, SR*=1): SR0 = g*Z^-1(1-1/(2e))  ((1-g)*Z^-1(0.5)=0)
        g = 0.5772156649015329
        nd = NormalDist()
        sr0 = g * nd.inv_cdf(1 - 1 / (2 * math.e))
        self.assertAlmostEqual(p, nd.cdf(1 - sr0), places=12)
        self.assertAlmostEqual(float(d["expected_max_sr"]), sr0, places=12)

    def test_more_trials_deflate_more(self):
        # 退行: 試行回数 N が増えても補正が強まらない (N 未使用) と赤
        for i, sr in enumerate(["-1", "1"]):
            self.rec(rule=f"r{i}", sharpe=sr)
        p2 = float(self.led.dsr_summary(D, observed_sharpe="1")["dsr"])
        for i in range(20):
            self.rec(rule=f"x{i}")   # Sharpe 未記録でも N_IS は増える
        p22 = float(self.led.dsr_summary(D, observed_sharpe="1")["dsr"])
        self.assertLess(p22, p2)

    def test_with_observations_full_formula(self):
        # 退行: T 指定時の Bailey-LdP 分母 (歪度・尖度) が使われないと赤
        for i, sr in enumerate(["0.01", "0.03", "0.05"]):
            self.rec(rule=f"r{i}", sharpe=sr)
        d = self.led.dsr_summary(D, n_observations=500)
        self.assertEqual(d["method"], "bailey_lopez_de_prado")
        self.assertTrue(0.0 <= float(d["dsr"]) <= 1.0)
        v = statistics.pvariance([0.01, 0.03, 0.05])
        g = 0.5772156649015329
        nd = NormalDist()
        sr0 = math.sqrt(v) * ((1 - g) * nd.inv_cdf(1 - 1 / 3)
                              + g * nd.inv_cdf(1 - 1 / (3 * math.e)))
        sigma = math.sqrt((1 + (3 - 1) / 4 * 0.05 ** 2) / 499)
        self.assertAlmostEqual(float(d["dsr"]), nd.cdf((0.05 - sr0) / sigma), places=9)


class TestValidation(LedgerCase):
    def test_bad_run_kind(self):
        # 退行: 未知の run_kind を黙って記録すると赤
        for k in ("candidate", "", None, "CANDIDATE_EVAL"):
            with self.assertRaises(ValueError):
                self.rec(k)
        self.assertFalse(self.path.exists())

    def test_whitespace_and_non_string_keys(self):
        # 退行: 空白付き・非文字列キーで重複除外を回避できると赤
        with self.assertRaises(ValueError):
            self.rec(rule="r1 ")
        with self.assertRaises(ValueError):
            self.rec(digest=" digest-a")
        with self.assertRaises(ValueError):
            self.rec(fam="")
        with self.assertRaises(ValueError):
            self.rec(ev=123)
        with self.assertRaises(ValueError):
            self.led.summary(" digest-a")

    def test_bad_sharpe(self):
        # 退行: NaN/Inf/bool/変換不能な Sharpe が台帳を汚すと赤
        for bad in (float("nan"), float("inf"), Decimal("NaN"), "Infinity",
                    "abc", True, [1]):
            with self.assertRaises(ValueError):
                self.rec(sharpe=bad)
        self.assertFalse(self.path.exists())

    def test_bad_stage_and_adopted_flag(self):
        # 退行: stage 不正や stress 以外での adopted_as_center を受け入れると赤
        for st in (0, 4, "1", True):
            with self.assertRaises(ValueError):
                self.rec(stage=st)
        with self.assertRaises(ValueError):
            self.rec("candidate_eval", adopted=True)
        with self.assertRaises(ValueError):
            self.rec("stress_sensitivity", adopted=1)


class TestHashes(unittest.TestCase):
    def test_assert_campaign_hashes(self):
        # 退行: digest/evaluator_hash の片方だけの不一致を見逃すと赤
        ok = dict(expected_dataset_digest="d1", actual_dataset_digest="d1",
                  expected_evaluator_hash="e1", actual_evaluator_hash="e1")
        assert_campaign_hashes(**ok)
        with self.assertRaises(ValueError):
            assert_campaign_hashes(**{**ok, "actual_dataset_digest": "d2"})
        with self.assertRaises(ValueError):
            assert_campaign_hashes(**{**ok, "actual_evaluator_hash": "e2"})
        with self.assertRaises(ValueError):
            assert_campaign_hashes(**{**ok, "expected_dataset_digest": ""})
        with self.assertRaises(ValueError):
            assert_campaign_hashes(**{**ok, "actual_evaluator_hash": None})

    def test_one_byte_difference_stops(self):
        # 退行: 採点ロジック1バイト差を同一ハッシュ扱いにすると赤
        h1 = compute_evaluator_hash(["def f(): return 1\n", "x"])
        h2 = compute_evaluator_hash(["def f(): return 2\n", "x"])
        self.assertNotEqual(h1, h2)
        with self.assertRaises(ValueError):
            assert_campaign_hashes(expected_dataset_digest="d", actual_dataset_digest="d",
                                   expected_evaluator_hash=h1, actual_evaluator_hash=h2)

    def test_evaluator_hash_order_and_boundaries(self):
        # 退行: 入力順を無視する／連結境界の曖昧さで衝突すると赤
        self.assertEqual(compute_evaluator_hash(["a", "b"]), compute_evaluator_hash(["a", "b"]))
        self.assertNotEqual(compute_evaluator_hash(["a", "b"]), compute_evaluator_hash(["b", "a"]))
        self.assertNotEqual(compute_evaluator_hash(["ab", "c"]), compute_evaluator_hash(["a", "bc"]))
        for bad in ([], "abc", [1]):
            with self.assertRaises(ValueError):
                compute_evaluator_hash(bad)

    def test_rule_spec_hash_canonical(self):
        # 退行: キー順で揺れる／Decimal と文字列が衝突／NaN を通すと赤
        a = compute_rule_spec_hash({"x": 1, "y": {"b": 2, "a": Decimal("1.5")}})
        b = compute_rule_spec_hash({"y": {"a": Decimal("1.5"), "b": 2}, "x": 1})
        self.assertEqual(a, b)
        self.assertNotEqual(compute_rule_spec_hash({"a": Decimal("1.5")}),
                            compute_rule_spec_hash({"a": "1.5"}))
        for bad in ({"a": float("nan")}, {"a": Decimal("NaN")}, {"a": object()}, ["x"]):
            with self.assertRaises(ValueError):
                compute_rule_spec_hash(bad)


class TestG1Wiring(LedgerCase):
    def test_trial_summary_attached(self):
        # 退行: G1 出力に N_IS / n_f / K_OOS / DSR 状態が載らないと赤
        self.accepted(rule="a", sharpe="0.2")
        self.rec(rule="b", fam="vwap", sharpe="0.4")
        self.set_gate("a")  # SP-15: 新規試行で旧集合ゲートが失効するため再ゲート
        self.rec("oos_unseal", rule="a", stage=3)
        ts = g1_trial_summary(self.led, D)
        rep = evaluate_g1(capital_c2=CAP, oos=None, oos_cost2x=None, sensitivity=None,
                          trial_summary=ts)
        d = rep.to_dict()["trial_summary"]
        self.assertEqual(d["n_is"], 2)
        self.assertEqual(d["n_f"], {"orb": 1, "vwap": 1})
        self.assertEqual(d["k_oos"], 1)
        self.assertEqual(d["dsr_status"], "evaluated")
        self.assertTrue(0.0 <= float(d["dsr"]) <= 1.0)

    def test_none_keeps_legacy_output(self):
        # 退行: trial_summary=None で to_dict の形が変わる (後方互換破れ) と赤
        kw = dict(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(), sensitivity=None,
                  oos_open_index_total=1, oos_open_index_family=1)
        legacy = evaluate_g1(**kw).to_dict()
        self.assertNotIn("trial_summary", legacy)
        self.assertEqual(evaluate_g1(**kw, trial_summary=None).to_dict(), legacy)
        # SP-2 で診断未評価キー、EIN-4 で evaluation_digests、SP-3 で
        # stationary_bootstrap、SP-4 で sp4_control_excess (未添付は
        # not_evaluated) が常時出力に加わった
        self.assertEqual(set(legacy), {"passed", "has_unevaluated",
                                       "has_unevaluated_diagnostics",
                                       "oos_open_index_total",
                                       "oos_open_index_family", "checks",
                                       "evaluation_digests",
                                       "stationary_bootstrap",
                                       "sp4_control_excess"})

    def test_malformed_trial_summary_rejected(self):
        # 退行: 必須キー欠落の集計を黙って添付すると赤
        with self.assertRaises(ValueError):
            evaluate_g1(capital_c2=CAP, oos=None, oos_cost2x=None, sensitivity=None,
                        trial_summary={"n_is": 1, "n_f": {}, "k_oos": 0})
        with self.assertRaises(ValueError):
            evaluate_g1(capital_c2=CAP, oos=None, oos_cost2x=None, sensitivity=None,
                        trial_summary={"n_is": True, "n_f": {}, "k_oos": 0,
                                       "dsr_status": "x"})


if __name__ == "__main__":
    unittest.main()
from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_1, STAGE_2, STAGE_3,
    STAGE_FUTILITY,
)


class TestSp1FullCountingAndTransitions(LedgerCase):
    def test_all_routes_stage1_death_futility_and_full_completion_counted_in_k(self):
        # 退行: Stage1即死・Stage1.5 futility棄却・Stage2完走のいずれかが N_IS (K) から漏れると赤
        r1 = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="r_s1_dead", strategy_family="orb",
            candidate_id="CAND1-E0", exit_variant="E0",
            stage=STAGE_1, outcome=OUTCOME_REJECTED,
            is_sharpe="-0.8", return_series=["-0.02", "-0.01", "-0.03"],
        )
        self.assertTrue(r1["counted"])

        r2_s1 = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="r_futility_trans", strategy_family="orb",
            candidate_id="CAND1-E0", exit_variant="E0",
            stage=STAGE_1, outcome=OUTCOME_COMPLETED,
            is_sharpe="0.2", return_series=["0.01", "-0.005", "0.004"],
        )
        r2_s15 = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="r_futility_trans", strategy_family="orb",
            candidate_id="CAND1-E0", exit_variant="E0",
            stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED,
            is_sharpe="-0.2",
            return_series=["0.01", "-0.005", "0.004", "-0.02", "-0.015"],
        )
        self.assertTrue(r2_s1["counted"])
        self.assertFalse(r2_s15["counted"])

        r3 = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="r_futility_direct", strategy_family="orb",
            candidate_id="CAND1-E4", exit_variant="E4",
            stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED,
            is_sharpe="-0.4", return_series=["-0.01", "-0.02", "-0.005", "-0.01"],
        )
        self.assertTrue(r3["counted"])

        r4_s1 = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="r_full_complete", strategy_family="vwap",
            candidate_id="CAND3-E0", exit_variant="E0",
            stage=STAGE_1, outcome=OUTCOME_COMPLETED,
            return_series=["0.01", "0.015", "0.005"],
        )
        r4_s15 = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="r_full_complete", strategy_family="vwap",
            candidate_id="CAND3-E0", exit_variant="E0",
            stage=STAGE_FUTILITY, outcome=OUTCOME_COMPLETED,
            return_series=["0.01", "0.015", "0.005", "0.012", "0.008"],
        )
        r4_s2 = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="r_full_complete", strategy_family="vwap",
            candidate_id="CAND3-E0", exit_variant="E0",
            stage=STAGE_2, outcome=OUTCOME_COMPLETED,
            is_sharpe="1.4",
            return_series=["0.01", "0.015", "0.005", "0.012", "0.008", "0.02"],
        )
        self.assertTrue(r4_s1["counted"])
        self.assertFalse(r4_s15["counted"])
        self.assertFalse(r4_s2["counted"])

        s = self.led.summary(D)
        self.assertEqual(s["n_is"], 4)
        self.assertEqual(s["n_f"], {"orb": 3, "vwap": 1})
        self.assertEqual(s["n_by_outcome"], {"completed": 1, "rejected": 3})
        self.assertEqual(s["return_series_count"], 4)
        self.assertEqual(s["sr_count"], 4)
        d = self.led.dsr_summary(D)
        self.assertEqual(d["status"], "evaluated")
        self.assertEqual(d["n_is"], 4)

    def test_grid_9_hashes_per_candidate_variant_counts_18_and_19_with_cand3(self):
        # 退行: (candidate_id, exit_variant) に単一ハッシュを束縛してグリッド試行を拒否／非計上にすると赤
        idx = 0
        for cid, variant in (("CAND1-E0", "E0"), ("CAND1-E4", "E4")):
            for p_a in (10, 20, 30):
                for p_b in (Decimal("1.0"), Decimal("1.5"), Decimal("2.0")):
                    h = compute_rule_spec_hash({
                        "fixed_universe": "spot_core",
                        "fixed_filter": "no_blacklist",
                        "exit_variant": variant,
                        "grid_a": p_a,
                        "grid_b": p_b,
                    })
                    route = idx % 3
                    if route == 0:
                        self.led.record(
                            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                            rule_spec_hash=h, strategy_family="orb",
                            candidate_id=cid, exit_variant=variant,
                            stage=STAGE_1, outcome=OUTCOME_REJECTED,
                            return_series=["-0.01", "-0.02"],
                        )
                    elif route == 1:
                        self.led.record(
                            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                            rule_spec_hash=h, strategy_family="orb",
                            candidate_id=cid, exit_variant=variant,
                            stage=STAGE_1, outcome=OUTCOME_COMPLETED,
                            return_series=["0.01", "0.00"],
                        )
                        self.led.record(
                            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                            rule_spec_hash=h, strategy_family="orb",
                            candidate_id=cid, exit_variant=variant,
                            stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED,
                            return_series=["0.01", "0.00", "-0.02", "-0.01"],
                        )
                    else:
                        self.led.record(
                            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                            rule_spec_hash=h, strategy_family="orb",
                            candidate_id=cid, exit_variant=variant,
                            stage=STAGE_1, outcome=OUTCOME_COMPLETED,
                            return_series=["0.01", "0.01"],
                        )
                        self.led.record(
                            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                            rule_spec_hash=h, strategy_family="orb",
                            candidate_id=cid, exit_variant=variant,
                            stage=STAGE_2, outcome=OUTCOME_COMPLETED,
                            return_series=["0.01", "0.01", "0.02", "0.015"],
                        )
                    idx += 1

        s18 = self.led.summary(D)
        self.assertEqual(s18["n_is"], 18)
        self.assertEqual(s18["n_by_candidate"], {"CAND1-E0": 9, "CAND1-E4": 9})

        h_c3 = compute_rule_spec_hash({"family": "vwap", "exit_variant": "E0", "k": 1})
        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash=h_c3, strategy_family="vwap",
            candidate_id="CAND3-E0", exit_variant="E0",
            stage=STAGE_2, outcome=OUTCOME_COMPLETED,
            return_series=["0.005", "0.01", "0.008"],
        )
        s19 = self.led.summary(D)
        self.assertEqual(s19["n_is"], 19)
        self.assertEqual(
            s19["n_by_candidate"],
            {"CAND1-E0": 9, "CAND1-E4": 9, "CAND3-E0": 1},
        )

    def test_stage1_completed_then_futility_rejected_keeps_k_and_updates_final_outcome(self):
        # 退行: Stage1 completed 後の Stage1.5 futility 棄却を拒否／K 二重計上／最終結末が棄却にならないと赤
        r1 = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_s1_to_s15", strategy_family="orb",
            candidate_id="CAND1-E0", exit_variant="E0",
            stage=STAGE_1, outcome=OUTCOME_COMPLETED,
            is_sharpe="0.35",
            return_series=[Decimal("0.01"), Decimal("-0.005")],
        )
        self.assertTrue(r1["counted"])
        self.assertEqual(self.led.summary(D)["n_is"], 1)

        r2 = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_s1_to_s15", strategy_family="orb",
            candidate_id="CAND1-E0", exit_variant="E0",
            stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED,
            is_sharpe="-0.15",
            return_series=[Decimal("0.01"), Decimal("-0.005"),
                           Decimal("-0.02"), Decimal("-0.01")],
        )
        self.assertFalse(r2["counted"])
        s = self.led.summary(D)
        self.assertEqual(s["n_is"], 1)
        self.assertEqual(s["n_by_outcome"], {"rejected": 1})
        self.assertEqual(s["sr_count"], 1)

        states = self.led.trial_states(D)
        self.assertEqual(len(states), 1)
        st = states[0]
        self.assertEqual(st["final_stage"], STAGE_FUTILITY)
        self.assertEqual(st["final_outcome"], OUTCOME_REJECTED)
        self.assertEqual(st["stages_visited"], [STAGE_1, STAGE_FUTILITY])
        self.assertEqual(st["stage_outcomes"], {"1": "completed", "1.5": "rejected"})
        self.assertEqual(st["is_sharpe"], "-0.15")
        self.assertEqual(st["stage_return_series"]["1"], ["0.01", "-0.005"])
        self.assertEqual(
            st["stage_return_series"]["1.5"],
            ["0.01", "-0.005", "-0.02", "-0.01"],
        )
        self.assertEqual(
            st["latest_return_series"],
            ["0.01", "-0.005", "-0.02", "-0.01"],
        )

    def test_reversal_after_rejection_and_same_stage_conflict_rejected(self):
        # 退行: 棄却後の完走・段階逆行・同一段階の結末矛盾・早期合格OOS開封を通すと赤
        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_dead_s1", strategy_family="orb",
            candidate_id="CAND1-E0", exit_variant="E0",
            stage=STAGE_1, outcome=OUTCOME_REJECTED,
        )
        for bad_stage, bad_outcome in (
            (STAGE_1, OUTCOME_COMPLETED),
            (STAGE_FUTILITY, OUTCOME_REJECTED),
            (STAGE_2, OUTCOME_COMPLETED),
        ):
            with self.assertRaises(ValueError):
                self.led.record(
                    "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                    rule_spec_hash="h_dead_s1", strategy_family="orb",
                    candidate_id="CAND1-E0", exit_variant="E0",
                    stage=bad_stage, outcome=bad_outcome,
                )
        with self.assertRaises(ValueError):
            self.led.record(
                "oos_unseal", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                rule_spec_hash="h_dead_s1", strategy_family="orb", stage=STAGE_3,
                candidate_id="CAND1-E0", exit_variant="E0",
            )

        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_dead_s15", strategy_family="orb",
            candidate_id="CAND1-E4", exit_variant="E4",
            stage=STAGE_1, outcome=OUTCOME_COMPLETED,
        )
        # Stage 1 completed 時点で矛盾する Stage 1 rejected と、Stage 2 省略の早期合格 OOS 開封を拒否
        with self.assertRaises(ValueError):
            self.led.record(
                "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                rule_spec_hash="h_dead_s15", strategy_family="orb",
                candidate_id="CAND1-E4", exit_variant="E4",
                stage=STAGE_1, outcome=OUTCOME_REJECTED,
            )
        with self.assertRaises(ValueError):
            self.led.record(
                "oos_unseal", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                rule_spec_hash="h_dead_s15", strategy_family="orb", stage=STAGE_3,
                candidate_id="CAND1-E4", exit_variant="E4",
            )

        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_dead_s15", strategy_family="orb",
            candidate_id="CAND1-E4", exit_variant="E4",
            stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED,
        )
        for bad_stage, bad_outcome in (
            (STAGE_1, OUTCOME_COMPLETED),
            (STAGE_FUTILITY, OUTCOME_COMPLETED),
            (STAGE_2, OUTCOME_COMPLETED),
        ):
            with self.assertRaises(ValueError):
                self.led.record(
                    "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                    rule_spec_hash="h_dead_s15", strategy_family="orb",
                    candidate_id="CAND1-E4", exit_variant="E4",
                    stage=bad_stage, outcome=bad_outcome,
                )

        # Stage 1.5 completed 止まりでの OOS 開封も早期合格として拒否し、Stage 2 completed 後にのみ許可
        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_ok_s2", strategy_family="vwap",
            candidate_id="CAND3-E0", exit_variant="E0",
            stage=STAGE_1, outcome=OUTCOME_COMPLETED,
        )
        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_ok_s2", strategy_family="vwap",
            candidate_id="CAND3-E0", exit_variant="E0",
            stage=STAGE_FUTILITY, outcome=OUTCOME_COMPLETED,
            futility_detail={"passed": True},
        )
        with self.assertRaises(ValueError):
            self.led.record(
                "oos_unseal", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                rule_spec_hash="h_ok_s2", strategy_family="vwap", stage=STAGE_3,
                candidate_id="CAND3-E0", exit_variant="E0",
            )
        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_ok_s2", strategy_family="vwap",
            candidate_id="CAND3-E0", exit_variant="E0",
            stage=STAGE_2, outcome=OUTCOME_COMPLETED,
            stage2_detail=_sp12_detail(),
        )
        self.set_gate("h_ok_s2")  # SP-15 L1: 受入(e)
        unseal = self.led.record(
            "oos_unseal", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_ok_s2", strategy_family="vwap", stage=STAGE_3,
                candidate_id="CAND3-E0", exit_variant="E0",
        )
        self.assertTrue(unseal["counted"])
        self.assertEqual(self.led.summary(D)["n_is"], 3)
        self.assertEqual(self.led.summary(D)["k_oos"], 1)

    def test_return_series_saved_and_malformed_series_rejected(self):
        # 退行: 早期棄却のリターン系列が欠落・丸め劣化するか空系列・NaN・非数値系列を受け入れると赤
        for bad_series in (
            [],
            (),
            "0.01,0.02",
            b"0.01",
            {"0": "0.01"},
            {0.01, 0.02},
            0.01,
            True,
            [float("nan")],
            [0.01, float("inf")],
            [Decimal("-Infinity")],
            [True],
            ["0.01", "not-a-number"],
            [None],
        ):
            with self.assertRaises(ValueError):
                self.led.record(
                    "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                    rule_spec_hash="h_bad_rs", strategy_family="orb",
                    stage=STAGE_1, outcome=OUTCOME_REJECTED,
                    return_series=bad_series,
                )
        with self.assertRaises(ValueError):
            self.led.record(
                "config_snapshot", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                config_snapshot={"config_hash": "cfg1"},
                return_series=["0.01"],
            )
        self.assertFalse(self.path.exists())

        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_rs_early", strategy_family="orb",
            candidate_id="CAND1-E0", exit_variant="E0",
            stage=STAGE_1, outcome=OUTCOME_REJECTED,
            return_series=[Decimal("0.0125"), -0.005, "0", 1],
        )
        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_rs_full", strategy_family="orb",
            candidate_id="CAND1-E4", exit_variant="E4",
            stage=STAGE_2, outcome=OUTCOME_COMPLETED,
            return_series=("0.0100", "-0.0025", "0.0040", "0.0150", "0.0080"),
        )
        # 同一段階の再実行で異なる return_series を渡した場合は拒否
        with self.assertRaises(ValueError):
            self.led.record(
                "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                rule_spec_hash="h_rs_early", strategy_family="orb",
                candidate_id="CAND1-E0", exit_variant="E0",
                stage=STAGE_1, outcome=OUTCOME_REJECTED,
                return_series=["0.9999"],
            )

        states = self.led.trial_states(D)
        self.assertEqual(
            states[0]["latest_return_series"],
            ["0.0125", "-0.005", "0", "1"],
        )
        a = [Decimal(x) for x in states[0]["latest_return_series"]]
        b = [Decimal(x) for x in states[1]["latest_return_series"]][:len(a)]
        self.assertEqual(len(a), 4)
        self.assertGreater(statistics.pvariance(a), Decimal("0"))
        corr = statistics.correlation([float(x) for x in a], [float(x) for x in b])
        self.assertTrue(-1.0 <= corr <= 1.0)

    def test_legacy_records_without_new_fields_remain_compatible(self):
        # 退行: candidate_id/exit_variant/outcome/return_series を持たない旧レコードで集計・追記が壊れると赤
        self.path.parent.mkdir(parents=True, exist_ok=True)
        legacy_lines = [
            {
                "seq": 1, "kind": "config_snapshot",
                "requested_run_kind": "config_snapshot",
                "counted": False, "adopted_as_center": False,
                "dataset_digest": D, "evaluator_hash": E,
                "rule_spec_hash": None, "strategy_family": None,
                "stage": None, "is_sharpe": None,
                "config_snapshot": {"config_hash": "c1"},
                "recorded_at": "2026-11-11T09:00:00+09:00",
            },
            {
                "seq": 2, "kind": "candidate_eval",
                "requested_run_kind": "candidate_eval",
                "counted": True, "adopted_as_center": False,
                "dataset_digest": D, "evaluator_hash": E,
                "rule_spec_hash": "legacy_r1", "strategy_family": "orb",
                "stage": 1, "is_sharpe": "0.5", "config_snapshot": None,
                "recorded_at": "2026-11-11T09:01:00+09:00",
            },
            {
                "seq": 3, "kind": "oos_unseal",
                "requested_run_kind": "oos_unseal",
                "counted": True, "adopted_as_center": False,
                "dataset_digest": D, "evaluator_hash": E,
                "rule_spec_hash": "legacy_r1", "strategy_family": "orb",
                "stage": 3, "is_sharpe": None, "config_snapshot": None,
                "recorded_at": "2026-11-11T09:02:00+09:00",
            },
        ]
        self.path.write_text(
            "".join(json.dumps(x, sort_keys=True) + "\n" for x in legacy_lines),
            encoding="utf-8",
        )

        s_old = self.led.summary(D)
        self.assertEqual(s_old["n_is"], 1)
        self.assertEqual(s_old["n_f"], {"orb": 1})
        self.assertEqual(s_old["n_by_candidate"], {})
        self.assertEqual(s_old["n_by_outcome"], {})
        self.assertEqual(s_old["return_series_count"], 0)
        self.assertEqual(s_old["k_oos"], 1)
        self.assertEqual(self.led.oos_open_counts(D), 1)

        # EIN-4: 補助digestの無い旧IS試行へ三つ組を後付けする再実行は、
        # IS時点の補助入力を検証できないため fail-closed で拒否する
        # (旧行の読み取り・集計互換そのものは上で確認済み)。
        with self.assertRaisesRegex(ValueError, "cannot verify IS"):
            self.led.record(
                "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                rule_spec_hash="legacy_r1", strategy_family="orb", stage=1,
            )

        # 新フィールド付き SP-1 レコードを同一台帳へ混在追記して DSR 集計が成立する
        added = self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="sp1_r2", strategy_family="vwap",
            candidate_id="CAND1-E0", exit_variant="E0",
            stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED,
            is_sharpe="-0.5", return_series=["-0.01", "-0.02"],
        )
        self.assertTrue(added["counted"])

        s_mix = self.led.summary(D)
        self.assertEqual(s_mix["n_is"], 2)
        self.assertEqual(s_mix["n_f"], {"orb": 1, "vwap": 1})
        self.assertEqual(s_mix["n_by_candidate"], {"CAND1-E0": 1})
        self.assertEqual(s_mix["n_by_outcome"], {"rejected": 1})
        self.assertEqual(s_mix["return_series_count"], 1)
        self.assertEqual(Decimal(s_mix["var_sr_is"]), Decimal("0.25"))
        ts = g1_trial_summary(self.led, D)
        self.assertEqual(ts["n_is"], 2)
        self.assertEqual(ts["dsr_status"], "evaluated")
        states = self.led.trial_states(D)
        self.assertIsNone(states[0]["candidate_id"])
        self.assertIsNone(states[0]["final_outcome"])
        self.assertEqual(states[1]["candidate_id"], "CAND1-E0")
        self.assertEqual(states[1]["final_outcome"], OUTCOME_REJECTED)

    def test_same_triple_conflicting_attributes_rejected(self):
        # 退行: 同一tripleに後から矛盾する candidate_id・exit_variant・strategy_family が付いても通ると赤
        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_attr", strategy_family="orb",
            candidate_id="CAND1-E0", exit_variant="E0",
            stage=STAGE_1, outcome=OUTCOME_COMPLETED,
        )
        before_lines = len(self.path.read_text(encoding="utf-8").splitlines())

        for bad_kw in (
            dict(strategy_family="orb", candidate_id="CAND1-E4", exit_variant="E0"),
            dict(strategy_family="orb", candidate_id="CAND1-E0", exit_variant="E4"),
            dict(strategy_family="orb", candidate_id=None, exit_variant="E0"),
            dict(strategy_family="orb", candidate_id="CAND1-E0", exit_variant=None),
            dict(strategy_family="vwap", candidate_id="CAND1-E0", exit_variant="E0"),
        ):
            with self.assertRaises(ValueError):
                self.led.record(
                    "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                    rule_spec_hash="h_attr",
                    stage=STAGE_FUTILITY, outcome=OUTCOME_REJECTED,
                    **bad_kw,
                )
        with self.assertRaises(ValueError):
            self.led.record(
                "stress_sensitivity", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                rule_spec_hash="h_attr", strategy_family="orb",
                candidate_id="CAND2-E0", stage=STAGE_1,
            )

        # 属性なしで記録された triple に後から candidate_id / exit_variant を後付けする操作も拒否
        self.led.record(
            "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
            rule_spec_hash="h_unattr", strategy_family="orb", stage=STAGE_1,
        )
        for late_kw in (
            dict(candidate_id="CAND1-E0", exit_variant=None),
            dict(candidate_id=None, exit_variant="E0"),
        ):
            with self.assertRaises(ValueError):
                self.led.record(
                    "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                    rule_spec_hash="h_unattr", strategy_family="orb",
                    stage=STAGE_1, **late_kw,
                )

        after_lines = len(self.path.read_text(encoding="utf-8").splitlines())
        self.assertEqual(after_lines, before_lines + 1)
        self.assertEqual(self.led.summary(D)["n_is"], 2)

    def test_stage_and_attribute_validation_edges(self):
        # 退行: stage=1.0/1.5のoutcome欠落・不正outcome・空白付きcandidate_id/exit_variantを通すと赤
        for bad_stage in (1.0, 2.0, "1.5", Decimal("1.5")):
            with self.assertRaises(ValueError):
                self.led.record(
                    "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                    rule_spec_hash="h_st", strategy_family="orb",
                    stage=bad_stage, outcome=OUTCOME_REJECTED,
                )
        # Stage 1.5 は outcome 必須、candidate_eval の outcome 付きは IS stage (1/1.5/2) 限定
        with self.assertRaises(ValueError):
            self.led.record(
                "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                rule_spec_hash="h_st", strategy_family="orb",
                stage=STAGE_FUTILITY,
            )
        for bad_outcome in ("early_pass", "passed", "", True):
            with self.assertRaises(ValueError):
                self.led.record(
                    "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                    rule_spec_hash="h_st", strategy_family="orb",
                    stage=STAGE_1, outcome=bad_outcome,
                )
        with self.assertRaises(ValueError):
            self.led.record(
                "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                rule_spec_hash="h_st", strategy_family="orb",
                stage=STAGE_3, outcome=OUTCOME_COMPLETED,
            )
        for bad_attr in ("", "   ", " CAND1-E0", "CAND1-E0 ", 123):
            with self.assertRaises(ValueError):
                self.led.record(
                    "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                    rule_spec_hash="h_st", strategy_family="orb",
                    candidate_id=bad_attr, stage=STAGE_1,
                )
            with self.assertRaises(ValueError):
                self.led.record(
                    "candidate_eval", dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS, evaluator_hash=E,
                    rule_spec_hash="h_st", strategy_family="orb",
                    exit_variant=bad_attr, stage=STAGE_1,
                )
        self.assertFalse(self.path.exists())


class TestLedgerCorruptionFailClosed(LedgerCase):
    def _write(self, text):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(text, encoding="utf-8")

    def test_non_object_line_is_value_error_on_read_and_append(self):
        # 退行: null/[]/1 の台帳行が後段の AttributeError になる／追記を通すと赤
        for bad in ("null\n", "[]\n", "1\n"):
            with self.subTest(bad=bad):
                self._write(bad)
                with self.assertRaisesRegex(ValueError, "must be a JSON object"):
                    self.led.summary(D)
                with self.assertRaisesRegex(ValueError, "must be a JSON object"):
                    self.rec()
                self.assertEqual(self.path.read_text(encoding="utf-8"), bad)

    def test_append_refuses_missing_final_newline_without_mutating(self):
        # 退行: 改行無しの有効行／不完全末尾行へ連結追記して破損を広げると赤
        for bad in ('{"kind": "candidate_eval"}', '{"kind":'):
            with self.subTest(bad=bad):
                self._write(bad)
                with self.assertRaisesRegex(ValueError, "does not end with a newline"):
                    self.rec()
                self.assertEqual(self.path.read_text(encoding="utf-8"), bad)
