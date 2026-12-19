"""RG-3 フィルター派生候補 Stage2 通過ゲートのテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.rg3_gate import (
    MIN_PREDICTED_OOS_ROUND_TRIPS, REASON_DSR_NOT_ABOVE,
    REASON_DSR_NOT_EVALUATED, REASON_PREDICTED_TRIPS,
    dsr_after_trial_addition, evaluate_filter_candidate,
    predicted_oos_round_trips,
)
from daytrade_bot.trial_ledger import TrialLedger

DIGEST = "a" * 64


def _gate(**over):
    kw = dict(candidate_id="ORB-NATR14-E0", is_round_trips=400,
              is_period_days=360, oos_period_days=180,
              candidate_dsr_after_addition=Decimal("0.97"),
              baseline_dsr=Decimal("0.90"))
    kw.update(over)
    return evaluate_filter_candidate(**kw)


def _ledger(path: Path) -> TrialLedger:
    ledger = TrialLedger(path)
    for i, sr in enumerate(("0.5", "1.0", "1.5")):
        ledger.record("candidate_eval", dataset_digest=DIGEST, aux_dataset_digest="b" * 64, rolls_digest="c" * 64,
                      evaluator_hash="eval-hash", rule_spec_hash=f"spec-{i}",
                      strategy_family="ORB", stage=1, is_sharpe=Decimal(sr))
    return ledger


class TestPredictedRoundTrips(unittest.TestCase):
    def test_exact_proration(self):
        # 退行: 按分式がずれると境界の手計算値と一致せず赤
        self.assertEqual(predicted_oos_round_trips(360, 360, 180), 180)
        self.assertEqual(predicted_oos_round_trips(400, 360, 180), 200)

    def test_proration_floors_conservatively(self):
        # 退行: 端数を切り上げると往復数不足の候補が素通りして赤
        self.assertEqual(predicted_oos_round_trips(359, 360, 180), 179)
        self.assertEqual(predicted_oos_round_trips(1, 3, 1), 0)

    def test_invalid_periods_rejected(self):
        # 退行: 期間 0 や負数を許すと按分が捏造・例外なく通って赤
        with self.assertRaises(ValueError):
            predicted_oos_round_trips(100, 0, 180)
        with self.assertRaises(ValueError):
            predicted_oos_round_trips(100, 360, -1)
        with self.assertRaises(ValueError):
            predicted_oos_round_trips(-1, 360, 180)


class TestGate(unittest.TestCase):
    def test_passes_when_both_conditions_met(self):
        # 退行: 合格条件が緩むと reasons が空でなくなる/逆に落ちて赤
        r = _gate()
        self.assertTrue(r.passed)
        self.assertTrue(r.eligible_for_stage3)
        self.assertEqual(r.predicted_round_trips, 200)
        self.assertEqual(r.min_predicted_round_trips, 180)
        self.assertEqual(MIN_PREDICTED_OOS_ROUND_TRIPS, 180)

    def test_below_180_trips_rejected(self):
        # 退行: 予想往復数180未満が Stage3 進出候補になると赤 (完了条件)
        r = _gate(is_round_trips=359)
        self.assertFalse(r.passed)
        self.assertFalse(r.eligible_for_stage3)
        self.assertIn(REASON_PREDICTED_TRIPS, r.reasons)

    def test_dsr_equal_to_baseline_rejected(self):
        # 退行: DSR がベースラインと同値でも進出を許すと赤 (「上回る」が条件)
        r = _gate(candidate_dsr_after_addition=Decimal("0.90"))
        self.assertFalse(r.passed)
        self.assertIn(REASON_DSR_NOT_ABOVE, r.reasons)

    def test_dsr_below_baseline_rejected(self):
        # 退行: DSR がベースライン未満の候補が Stage3 進出候補になると赤 (完了条件)
        r = _gate(candidate_dsr_after_addition=Decimal("0.50"))
        self.assertFalse(r.passed)
        self.assertIn(REASON_DSR_NOT_ABOVE, r.reasons)

    def test_unevaluated_dsr_fails_closed(self):
        # 退行: DSR 未評価を合格扱いすると捏造判定になり赤
        for cand, base in ((None, Decimal("0.9")), (Decimal("0.97"), None), (None, None)):
            r = _gate(candidate_dsr_after_addition=cand, baseline_dsr=base)
            self.assertFalse(r.passed)
            self.assertIn(REASON_DSR_NOT_EVALUATED, r.reasons)

    def test_candidate_id_aggregation_rejected(self):
        # 退行: 複数 ID の合算で母数を稼ぐ入力を受け付けると赤
        with self.assertRaises(TypeError):
            _gate(candidate_id=["ORB-NATR14-E0", "ORB-NATR14-E4"])
        with self.assertRaises(ValueError):
            _gate(candidate_id="  ")

    def test_out_of_range_dsr_rejected(self):
        # 退行: 確率範囲外や NaN の DSR を受け付けると比較が壊れて赤
        with self.assertRaises(ValueError):
            _gate(candidate_dsr_after_addition=Decimal("1.5"))
        with self.assertRaises(ValueError):
            _gate(baseline_dsr=Decimal("NaN"))


class TestDsrAfterTrialAddition(unittest.TestCase):
    def test_zero_addition_matches_dsr_summary(self):
        # 退行: 加算 0 件で dsr_summary と食い違うと式の複製がずれて赤
        with tempfile.TemporaryDirectory() as td:
            ledger = _ledger(Path(td) / "ledger.jsonl")
            added = dsr_after_trial_addition(ledger, DIGEST, additional_trials=0)
            plain = ledger.dsr_summary(DIGEST)
            self.assertEqual(added["status"], "evaluated")
            self.assertEqual(added["dsr"], plain["dsr"])
            self.assertEqual(added["n_is_after_addition"], plain["n_is"])

    def test_more_trials_lower_dsr(self):
        # 退行: 試行回数加算で SR0 が上がらず DSR が下がらないと赤
        with tempfile.TemporaryDirectory() as td:
            ledger = _ledger(Path(td) / "ledger.jsonl")
            base = dsr_after_trial_addition(ledger, DIGEST, additional_trials=0)
            more = dsr_after_trial_addition(ledger, DIGEST, additional_trials=10)
            self.assertLess(float(more["dsr"]), float(base["dsr"]))
            self.assertGreater(float(more["expected_max_sr"]),
                               float(base["expected_max_sr"]))

    def test_addition_does_not_write_ledger(self):
        # 退行: 予測計算が台帳へ実記録してしまうと未実行試行で汚染され赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "ledger.jsonl"
            ledger = _ledger(path)
            before = path.read_bytes()
            dsr_after_trial_addition(ledger, DIGEST, additional_trials=5)
            self.assertEqual(path.read_bytes(), before)
            self.assertEqual(ledger.summary(DIGEST)["n_is"], 3)


if __name__ == "__main__":
    unittest.main()
