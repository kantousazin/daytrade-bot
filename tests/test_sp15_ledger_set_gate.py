"""SP-15 L1: 集合ゲート行・fingerprint・OOS受入条件(e) のテスト。

各テストは「どの退行で赤になるか」を名前と本文で示す。合成データのみ。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from daytrade_bot.trial_ledger import TrialLedger, validate_stage2_set_codes  # noqa: E402
from sp15_gate_helper import write_set_gate  # noqa: E402

D = "a" * 64
KW = dict(dataset_digest=D, evaluator_hash="e1",
          aux_dataset_digest="b" * 64, rolls_digest="c" * 64)
DETAIL = {"validation_codes": ["validation_ok"],
          "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1",
          "sharpe_observations": 20, "gate_codes": ["stage2_gate_ok"]}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "trial.jsonl"
        self.ledger = TrialLedger(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def seed(self, rule="r1", cid="ORB-E0", fam="orb", **over):
        kw = {**KW, "rule_spec_hash": rule, "strategy_family": fam,
              "candidate_id": cid, **over}
        self.ledger.record("candidate_eval", stage=1, outcome="completed", **kw)
        self.ledger.record("candidate_eval", stage=1.5, outcome="completed",
                           futility_detail={"passed": True}, **kw)
        self.ledger.record("candidate_eval", stage=2, outcome="completed",
                           is_sharpe="0.5", stage2_detail=DETAIL, **kw)
        return kw

    def unseal(self, rule="r1", cid="ORB-E0", fam="orb"):
        return self.ledger.record(
            "oos_unseal", stage=3, rule_spec_hash=rule, strategy_family=fam,
            candidate_id=cid, **KW)

    def gate(self, selected=("r1",)):
        return write_set_gate(self.ledger, selected=list(selected), **KW)

    def payload(self, **over):
        p = {"set_fingerprint": self.ledger.stage2_set_fingerprint(D),
             "members": [{"rule_spec_hash": "r1", "candidate_id": "ORB-E0",
                          "codes": ["sp15_selected"]}],
             "selected": ["r1"], "set_gate_source_hash": "0" * 64}
        p.update(over)
        return p

    def record_gate(self, payload):
        return self.ledger.record("stage2_set_gate", stage2_set_gate=payload, **KW)


class TestCodes(unittest.TestCase):
    def test_unknown_dup_order_empty_rejected(self):
        for bad in ([], ["nope"], ["sp15_selected", "sp15_selected"],
                    ["sp15_diag_rank_inversion", "sp15_selected"], "x", [1]):
            with self.assertRaises(ValueError):
                validate_stage2_set_codes(bad)

    def test_ineligible_alone_diag_not_alone_selected_exclusive(self):
        for bad in (["sp15_ineligible_stage2", "sp15_diag_rank_inversion"],
                    ["sp15_diag_rank_inversion"],
                    ["sp15_selected", "sp15_rg3_dsr_failed"],
                    ["sp15_selected", "sp15_k2_capacity_blocked"]):
            with self.assertRaises(ValueError):
                validate_stage2_set_codes(bad)
        self.assertEqual(
            validate_stage2_set_codes(
                ["sp15_selected", "sp15_diag_rank_inversion"]),
            ["sp15_selected", "sp15_diag_rank_inversion"])


class TestSchema(Base):
    def test_numeric_and_bool_and_unknown_keys_rejected_file_unchanged(self):
        self.seed()
        before = self.path.read_bytes()
        for bad in (self.payload(pf="1.2"), self.payload(selected=[1]),
                    self.payload(members=[{"rule_spec_hash": "r1",
                                           "candidate_id": "ORB-E0",
                                           "codes": ["sp15_selected"],
                                           "pf": 1.2}]),
                    {**self.payload(), "set_gate_source_hash": True},
                    {k: v for k, v in self.payload().items() if k != "selected"}):
            with self.assertRaises(ValueError):
                self.record_gate(bad)
        self.assertEqual(self.path.read_bytes(), before)

    def test_selected_limits_and_code_mismatch(self):
        self.seed()
        for bad in (self.payload(selected=["r1", "r1"]),
                    self.payload(selected=["rx"]),
                    self.payload(selected=[]),
                    self.payload(members=[{"rule_spec_hash": "r1",
                                           "candidate_id": "ORB-E0",
                                           "codes": ["sp15_selected"]}] * 2)):
            with self.assertRaises(ValueError):
                self.record_gate(bad)

    def test_payload_only_on_set_gate_and_required(self):
        self.seed()
        with self.assertRaises(ValueError):
            self.ledger.record("stage2_set_gate", **KW)
        with self.assertRaises(ValueError):
            self.ledger.record("candidate_eval", stage=1, rule_spec_hash="r9",
                               strategy_family="orb",
                               stage2_set_gate=self.payload(), **KW)
        with self.assertRaises(ValueError):
            self.ledger.record("stage2_set_gate", stage=2,
                               stage2_set_gate=self.payload(), **KW)

    def test_stale_fingerprint_and_incomplete_members_rejected(self):
        self.seed()
        with self.assertRaises(ValueError):
            self.record_gate(self.payload(set_fingerprint="f" * 64))
        self.seed("r2", "ORB-E4")
        with self.assertRaises(ValueError):  # members が r1 のみ
            self.record_gate(self.payload())

    def test_corrupted_row_rejected_on_read(self):
        self.seed()
        self.gate()
        lines = self.path.read_text().splitlines()
        row = json.loads(lines[-1])
        row["stage2_set_gate"]["members"][0]["codes"] = ["sp15_selected", "x"]
        lines[-1] = json.dumps(row)
        self.path.write_text("\n".join(lines) + "\n")
        with self.assertRaises(ValueError):
            self.ledger.summary(D)


class TestFingerprint(Base):
    def test_plus0_and_unseal_invariant_new_trial_changes(self):
        kw = self.seed()
        fp = self.ledger.stage2_set_fingerprint(D)
        self.ledger.record("stress_sensitivity", stage=2,
                           rule_spec_hash="r1", strategy_family="orb",
                           candidate_id="ORB-E0", **KW)
        self.gate()
        self.assertEqual(self.ledger.stage2_set_fingerprint(D), fp)
        self.unseal()
        self.assertEqual(self.ledger.stage2_set_fingerprint(D), fp)
        self.ledger.record("candidate_eval", stage=1, outcome="rejected",
                           rule_spec_hash="r9", strategy_family="orb",
                           candidate_id="X", **KW)
        self.assertNotEqual(self.ledger.stage2_set_fingerprint(D), fp)
        self.assertEqual(kw["rule_spec_hash"], "r1")

    def test_state_change_and_other_dataset(self):
        self.ledger.record("candidate_eval", stage=1, outcome="completed",
                           rule_spec_hash="r1", strategy_family="orb",
                           candidate_id="ORB-E0", **KW)
        fp = self.ledger.stage2_set_fingerprint(D)
        self.ledger.record("candidate_eval", stage=1.5, outcome="rejected",
                           rule_spec_hash="r1", strategy_family="orb",
                           candidate_id="ORB-E0", **KW)
        self.assertNotEqual(self.ledger.stage2_set_fingerprint(D), fp)
        fp2 = self.ledger.stage2_set_fingerprint(D)
        self.ledger.record("candidate_eval", stage=1, outcome="rejected",
                           rule_spec_hash="rz", strategy_family="orb",
                           **{**KW, "dataset_digest": "d" * 64})
        self.assertEqual(self.ledger.stage2_set_fingerprint(D), fp2)


class TestAdmission(Base):
    def test_no_gate_and_not_selected_rejected_file_unchanged(self):
        self.seed()
        self.seed("r2", "ORB-E4")
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.unseal()
        self.assertEqual(self.path.read_bytes(), before)
        self.gate(("r2",))
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            self.unseal()
        self.assertEqual(self.path.read_bytes(), before)

    def test_two_selected_both_open_and_summary_unchanged_by_gate(self):
        self.seed()
        self.seed("r2", "ORB-E4")
        before = self.ledger.summary(D)
        self.gate(("r1", "r2"))
        self.assertEqual(self.ledger.summary(D), before)
        self.unseal()
        self.unseal("r2", "ORB-E4")
        self.assertEqual(self.ledger.summary(D)["k_oos"], 2)
        self.assertEqual(self.ledger.summary(D)["n_is"], 2)

    def test_new_trial_invalidates_and_latest_row_wins(self):
        self.seed()
        self.gate()
        self.seed("r2", "ORB-E4")
        with self.assertRaises(ValueError):  # fingerprint 失効
            self.unseal()
        self.gate(("r2",))
        with self.assertRaises(ValueError):  # 古い選抜では開けない
            self.unseal()
        self.unseal("r2", "ORB-E4")


if __name__ == "__main__":
    unittest.main()
