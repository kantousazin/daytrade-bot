"""EIN-4 試行台帳の取引区間テスト。各テストに退行条件を明記。"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from daytrade_bot.g1_runner import (
    OosVault, open_and_run_oos, open_and_run_oos_full)
from daytrade_bot.replay import DayInput, G1MathConfig, LockedSizingParams
from daytrade_bot.strategy_orb import MinuteBar
from daytrade_bot.trial_ledger import TrialLedger

D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
JST = ZoneInfo("Asia/Tokyo")


def _seed_sp12_candidate(ledger, **kw):
    # SP-12/SP-13 L1: OOS受入可能なISは 1 -> 1.5(detail付き) -> 2(validation_ok単独＋gate_codes=[stage2_gate_ok])
    ledger.record("candidate_eval", stage=1, outcome="completed", **kw)
    ledger.record("candidate_eval", stage=1.5, outcome="completed",
                  futility_detail={"passed": True}, **kw)
    rec = ledger.record(
        "candidate_eval", stage=2, outcome="completed",
        stage2_detail={"validation_codes": ["validation_ok"],
                       "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1",
                       "sharpe_observations": 20,
                       "gate_codes": ["stage2_gate_ok"]}, **kw)
    # SP-15 L1: OOS受入(e) のため正規の集合ゲート行も書く (迂回口なし)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from sp15_gate_helper import gate_after_seed
    gate_after_seed(ledger, kw)
    return rec


class TestEin4LedgerTransaction(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.path = self.base / "trial.jsonl"
        self.ledger = TrialLedger(self.path)
        self.candidate(self.ledger)

    def tearDown(self):
        self.tmp.cleanup()

    @staticmethod
    def candidate(ledger, rule="rule-1"):
        return _seed_sp12_candidate(
            ledger, dataset_digest=D, evaluator_hash="e",
            rule_spec_hash=rule, aux_dataset_digest=AUX, rolls_digest=ROLLS,
            strategy_family="orb")

    def check(self):
        return self.ledger.check_oos_unseal_digests(
            dataset_digest=D, evaluator_hash="e", rule_spec_hash="rule-1",
            aux_dataset_digest=AUX, rolls_digest=ROLLS, strategy_family="orb")

    def unseal(self):
        return self.ledger.record(
            "oos_unseal", dataset_digest=D, evaluator_hash="e",
            rule_spec_hash="rule-1", aux_dataset_digest=AUX,
            rolls_digest=ROLLS, strategy_family="orb", stage=3)

    def rows(self):
        return [json.loads(x) for x in self.path.read_text().splitlines()]

    def test_check_count_and_record_reenter_held_lock(self):
        # 退行: 区間内が別記述子で flock を取り直すと自己停止して赤
        with self.ledger.transaction():
            self.check()
            self.assertEqual(self.ledger.oos_open_counts(D), 0)
            rec = self.unseal()
            self.assertEqual(self.ledger.oos_open_counts(D), 1)
        self.assertEqual(rec["seq"], 5)
        self.assertEqual([r["kind"] for r in self.rows()],
                         ["candidate_eval"] * 3 + ["stage2_set_gate", "oos_unseal"])

    def test_other_instance_waits_until_transaction_ends(self):
        # 退行: 区間が排他ロックを保持しないと照合後に別追記が入って赤
        started = threading.Event()
        done = threading.Event()
        errors = []

        def compete():
            started.set()
            try:
                self.candidate(TrialLedger(self.path), rule="rule-2")
            except BaseException as exc:  # テスト側へ失敗を持ち帰る
                errors.append(exc)
            finally:
                done.set()

        with self.ledger.transaction():
            self.check()
            thread = threading.Thread(target=compete)
            thread.start()
            self.assertTrue(started.wait(2))
            self.assertFalse(done.wait(0.25))
            self.unseal()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual([r["rule_spec_hash"] for r in self.rows()],
                         ["rule-1"] * 3 + [None, "rule-1"]
                         + ["rule-2"] * 3 + [None])

    def test_nested_transaction_is_refused_without_releasing_outer(self):
        # 退行: 内側終了で外側まで解放される入れ子を許すと赤
        with self.ledger.transaction():
            with self.assertRaises(RuntimeError):
                with self.ledger.transaction():
                    pass
            self.check()
            self.unseal()
        self.assertEqual(len(self.rows()), 5)  # SP-15 集合ゲート行を含む

    def test_exception_releases_lock_but_does_not_roll_back_append(self):
        # 退行: 例外でロックが残る、または append-only 記録が消えると赤
        with self.assertRaisesRegex(ValueError, "probe"):
            with self.ledger.transaction():
                self.unseal()
                raise ValueError("probe")
        self.candidate(TrialLedger(self.path), rule="rule-2")
        self.assertEqual([r["kind"] for r in self.rows()],
                         ["candidate_eval"] * 3 + ["stage2_set_gate", "oos_unseal"]
                         + ["candidate_eval"] * 3 + ["stage2_set_gate"])

    def test_oos_runner_holds_ledger_during_vault_open_and_rejects_same_file(self):
        # 退行: 金庫開封が区間外へ戻る、または同一ファイルで止まると赤
        outer = self

        class ProbingVault(OosVault):
            def _open(self, *args, **kwargs):
                self.done = threading.Event()
                self.errors = []

                def compete():
                    try:
                        outer.candidate(TrialLedger(outer.path), rule="rule-2")
                    except BaseException as exc:
                        self.errors.append(exc)
                    finally:
                        self.done.set()

                self.thread = threading.Thread(target=compete)
                self.thread.start()
                self.blocked_during_open = not self.done.wait(0.25)
                return super()._open(*args, **kwargs)

        d = date(2026, 7, 15)
        base = datetime.combine(d, time(9, 0), tzinfo=JST)
        bars = [MinuteBar(
            ts=base + timedelta(minutes=i), open=Decimal(1000),
            high=Decimal(1010), low=Decimal(990), close=Decimal(1000),
            volume=100) for i in range(15)]
        day = DayInput(trading_date=d, bars_by_code={"11111": bars},
                       prev_closes={"11111": Decimal(1000)})
        kw = dict(
            math_cfg=G1MathConfig(capital_c2=Decimal(1000000), loss_streak_k=6),
            locked=LockedSizingParams(
                r_trade=Decimal(2500), alpha_stop_p75=Decimal("0.02"),
                p_max=Decimal(1250)),
            trial_ledger=self.ledger, evaluator_hash="e",
            rule_spec_hash="rule-1", aux_dataset_digest=AUX,
            rolls_digest=ROLLS)
        vault = ProbingVault(self.base / "oos.jsonl")
        open_and_run_oos(vault, D, "orb", [day], **kw)
        vault.thread.join(2)
        self.assertTrue(vault.blocked_during_open)
        self.assertFalse(vault.thread.is_alive())
        self.assertEqual(vault.errors, [])
        self.assertEqual([r["kind"] for r in self.rows()],
                         ["candidate_eval"] * 3 + ["stage2_set_gate", "oos_unseal"]
                         + ["candidate_eval"] * 3 + ["stage2_set_gate"])

        same = OosVault(self.path)
        with self.assertRaisesRegex(ValueError, "different files"):
            open_and_run_oos(same, D, "orb", [day], **kw)
        self.assertEqual(len(self.rows()), 9)  # SP-15 集合ゲート行2本を含む

    def test_concurrent_different_vaults_sharing_ledger_cannot_both_open(self):
        # 退行: 試行台帳の取引区間が金庫開封を覆わないと、別金庫を使う
        # 並行経路が同じ事前件数を読んで両方とも枠を消費し赤
        d = date(2026, 7, 15)
        base_dt = datetime.combine(d, time(9, 0), tzinfo=JST)
        bars = [MinuteBar(
            ts=base_dt + timedelta(minutes=i), open=Decimal(1000),
            high=Decimal(1010), low=Decimal(990), close=Decimal(1000),
            volume=100) for i in range(15)]
        day = DayInput(trading_date=d, bars_by_code={"11111": bars},
                       prev_closes={"11111": Decimal(1000)})
        common = dict(
            math_cfg=G1MathConfig(capital_c2=Decimal(1000000), loss_streak_k=6),
            locked=LockedSizingParams(
                r_trade=Decimal(2500), alpha_stop_p75=Decimal("0.02"),
                p_max=Decimal(1250)),
            evaluator_hash="e", rule_spec_hash="rule-1",
            aux_dataset_digest=AUX, rolls_digest=ROLLS)

        for fn in (open_and_run_oos, open_and_run_oos_full):
            with self.subTest(fn=fn.__name__):
                base = self.base / fn.__name__
                base.mkdir()
                ledger_path = base / "trial.jsonl"
                ledger = TrialLedger(ledger_path)
                self.candidate(ledger)
                second_vault = OosVault(base / "oos-second.jsonl")
                started = threading.Event()
                done = threading.Event()
                errors = []

                def compete():
                    started.set()
                    try:
                        fn(second_vault, D, "orb", [day],
                           trial_ledger=TrialLedger(ledger_path), **common)
                    except BaseException as exc:  # テスト側へ結果を持ち帰る
                        errors.append(exc)
                    finally:
                        done.set()

                class ProbingVault(OosVault):
                    def _open(self, *args, **kwargs):
                        self.thread = threading.Thread(target=compete)
                        self.thread.start()
                        self.competitor_started = started.wait(2)
                        self.blocked_during_open = not done.wait(0.25)
                        return super()._open(*args, **kwargs)

                first_vault = ProbingVault(base / "oos-first.jsonl")
                fn(first_vault, D, "orb", [day],
                   trial_ledger=ledger, **common)
                first_vault.thread.join(2)

                self.assertTrue(first_vault.competitor_started)
                self.assertTrue(first_vault.blocked_during_open)
                self.assertFalse(first_vault.thread.is_alive())
                self.assertEqual(len(errors), 1)
                self.assertIsInstance(errors[0], ValueError)
                self.assertIn(
                    "vault total=0 family=0, trial ledger total=1 family=1",
                    str(errors[0]))
                self.assertEqual(first_vault.open_count(D), 1)
                self.assertEqual(second_vault.open_count(D), 0)
                self.assertEqual(ledger.oos_open_counts(D), 1)
                rows = [json.loads(x)
                        for x in ledger_path.read_text().splitlines()]
                self.assertEqual([r["kind"] for r in rows],
                                 ["candidate_eval"] * 3 + ["stage2_set_gate", "oos_unseal"])


if __name__ == "__main__":
    unittest.main()
