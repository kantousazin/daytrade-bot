"""EIN-5①: OOS金庫記録の試行キー (evaluator_hash／rule_spec_hash／candidate_id)
と evaluate_g1 の照合のテスト。

一時ファイルと合成指標だけを使う (実データ・実OOS開封・外部接続なし)。
各テストには「どの退行で赤になるか」を明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.g1_runner import (  # noqa: E402
    LayerMetrics, OosOpenLimitExceeded, OosVault, evaluate_g1,
    open_and_run_oos, open_and_run_oos_full,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, G1MathConfig, LockedSizingParams,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
D, AUX, ROLLS = "a" * 64, "b" * 64, "c" * 64
DIGESTS = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS)
RUN_KW = dict(
    math_cfg=G1MathConfig(capital_c2=Decimal(1000000), loss_streak_k=6),
    locked=LockedSizingParams(r_trade=Decimal(2500),
                              alpha_stop_p75=Decimal("0.02"),
                              p_max=Decimal(1250)))
METRICS = LayerMetrics(
    round_trips=200, net_profit=Decimal(10000), profit_factor=Decimal("1.5"),
    max_drawdown=Decimal(1000), win_rate=Decimal("0.5"),
    ambiguous_ratio=Decimal("0.05"), trimmed_net_profit=Decimal(5000),
    top_symbol_contribution=Decimal("0.2"),
    net_excluding_top3_days=Decimal(3000))
EVAL_KW = dict(capital_c2=Decimal(1000000), oos=METRICS, oos_cost2x=METRICS,
               sensitivity=None, **DIGESTS)


def flat_day() -> DayInput:
    d = date(2026, 7, 15)
    base = datetime.combine(d, time(9, 0), tzinfo=JST)
    bars = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal(1000),
                      high=Decimal(1010), low=Decimal(990),
                      close=Decimal(1000), volume=100) for i in range(15)]
    return DayInput(trading_date=d, bars_by_code={"11111": bars},
                    prev_closes={"11111": Decimal(1000)})


def open_record(**over) -> dict:
    rec = dict(kind="oos_unseal", strategy_family="orb", open_index_total=1,
               open_index_family=1, opened_at="2026-12-16T00:00:00+09:00",
               evaluator_hash="e", rule_spec_hash="r", candidate_id="cand-1",
               **DIGESTS)
    rec.update(over)
    return rec


def recorded_check(rep):
    return next(c for c in rep.checks if c.name == "oos_open_recorded")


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


class TestRunnerRecordsTrialIdentity(unittest.TestCase):
    def _ledger(self, b: Path, **attrs) -> TrialLedger:
        ledger = TrialLedger(b / "trial.jsonl")
        _seed_sp12_candidate(ledger, evaluator_hash="e", rule_spec_hash="r",
                             strategy_family="orb", **DIGESTS, **attrs)
        return ledger

    def test_runner_writes_identity_to_vault_file_and_return_on_both_paths(self):
        # 退行: 通常・fullのどちらかで _open_oos_record が試行キーを金庫へ
        # 渡さなくなる、または金庫JSON／戻り値から3欄のどれかが落ちると赤。
        # 実記録を evaluate_g1 へ渡し、一致で通り候補省略で拒否されることも見る
        for fn in (open_and_run_oos, open_and_run_oos_full):
            with self.subTest(fn=fn.__name__), tempfile.TemporaryDirectory() as td:
                b = Path(td)
                ledger = self._ledger(b, candidate_id="cand-1", exit_variant="E0")
                vault = OosVault(b / "oos.jsonl")
                out = fn(vault, D, "orb", [flat_day()], trial_ledger=ledger,
                         evaluator_hash="e", rule_spec_hash="r",
                         candidate_id="cand-1", exit_variant="E0",
                         aux_dataset_digest=AUX, rolls_digest=ROLLS, **RUN_KW)
                record = out[0]
                expected = {"evaluator_hash": "e", "rule_spec_hash": "r",
                            "candidate_id": "cand-1"}
                for k, v in expected.items():
                    self.assertEqual(record[k], v, k)
                rows = [json.loads(x) for x in
                        vault.ledger_path.read_text(encoding="utf-8").splitlines()]
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0], record)
                self.assertEqual(vault.open_count(D), 1)
                rep = evaluate_g1(**EVAL_KW, oos_open_record=rows[0],
                                  evaluator_hash="e", rule_spec_hash="r",
                                  candidate_id="cand-1")
                self.assertTrue(recorded_check(rep).passed)
                with self.assertRaisesRegex(
                        ValueError, "trial identity mismatch: candidate_id"):
                    evaluate_g1(**EVAL_KW, oos_open_record=rows[0],
                                evaluator_hash="e", rule_spec_hash="r")

    def test_runner_records_null_candidate_id_when_unattributed(self):
        # 退行: candidate_id=None の開封で欄ごと省略される (旧形式記録に戻る)、
        # または None 以外へ化けると赤
        with tempfile.TemporaryDirectory() as td:
            b = Path(td)
            ledger = self._ledger(b)
            vault = OosVault(b / "oos.jsonl")
            record, _ = open_and_run_oos(
                vault, D, "orb", [flat_day()], trial_ledger=ledger,
                evaluator_hash="e", rule_spec_hash="r",
                aux_dataset_digest=AUX, rolls_digest=ROLLS, **RUN_KW)
            self.assertIn("candidate_id", record)
            self.assertIsNone(record["candidate_id"])
            row = json.loads(vault.ledger_path.read_text(encoding="utf-8"))
            self.assertIn("candidate_id", row)
            self.assertIsNone(row["candidate_id"])
            rep = evaluate_g1(**EVAL_KW, oos_open_record=row,
                              evaluator_hash="e", rule_spec_hash="r")
            self.assertTrue(recorded_check(rep).passed)


class TestVaultOpenTrialIdentity(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = OosVault(Path(self.tmp.name) / "oos.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_identity_keywords_required_without_defaults(self):
        # 退行: 試行キーのどれかに既定値が付き、省略しても旧形式の
        # 開封記録 (試行特定不能) を作れるようになると赤
        full = dict(aux_dataset_digest=AUX, rolls_digest=ROLLS,
                    evaluator_hash="e", rule_spec_hash="r", candidate_id=None)
        for key in ("evaluator_hash", "rule_spec_hash", "candidate_id"):
            kw = {k: v for k, v in full.items() if k != key}
            with self.subTest(omitted=key), self.assertRaises(TypeError):
                self.vault._open(D, "orb", **kw)
        self.assertFalse(self.vault.ledger_path.exists())

    def test_invalid_identity_rejected_before_consuming_slot(self):
        # 退行: 空・前後空白・非文字列の試行キー (candidate_id は None 以外) で
        # 開封枠を消費する、または ValueError 以外で落ちると赤
        base = dict(aux_dataset_digest=AUX, rolls_digest=ROLLS,
                    evaluator_hash="e", rule_spec_hash="r", candidate_id=None)
        bad_cases = []
        for key in ("evaluator_hash", "rule_spec_hash", "candidate_id"):
            for bad in ("", " ", " x", "x ", 123):
                bad_cases.append({key: bad})
        bad_cases += [{"evaluator_hash": None}, {"rule_spec_hash": None}]
        for over in bad_cases:
            with self.subTest(over=over), self.assertRaises(ValueError):
                self.vault._open(D, "orb", **{**base, **over})
        self.assertFalse(self.vault.ledger_path.exists())

    def test_identity_not_part_of_counter_and_legacy_records_still_count(self):
        # 退行: 試行キーを上限カウンタのキーに入れると、評価器・規則・候補を
        # 変えるだけで系統2回／全体4回がリセットされて赤。旧形式 (試行キー
        # なし) の既存開封記録が件数から外れても赤
        legacy = {"kind": "oos_unseal", "dataset_digest": D,
                  "strategy_family": "orb", "open_index_total": 1,
                  "open_index_family": 1,
                  "opened_at": "2026-12-01T00:00:00+09:00"}
        self.vault.ledger_path.write_text(json.dumps(legacy) + "\n",
                                          encoding="utf-8")
        kw = dict(aux_dataset_digest=AUX, rolls_digest=ROLLS)
        rec = self.vault._open(D, "orb", evaluator_hash="e2",
                               rule_spec_hash="r2", candidate_id="c2", **kw)
        self.assertEqual((rec["open_index_total"], rec["open_index_family"]),
                         (2, 2))
        with self.assertRaises(OosOpenLimitExceeded):
            self.vault._open(D, "orb", evaluator_hash="e3",
                             rule_spec_hash="r3", candidate_id="c3", **kw)
        self.vault._open(D, "vwap", evaluator_hash="e4", rule_spec_hash="r4",
                         candidate_id=None, **kw)
        self.vault._open(D, "vwap", evaluator_hash="e5", rule_spec_hash="r5",
                         candidate_id=None, **kw)
        with self.assertRaises(OosOpenLimitExceeded):
            self.vault._open(D, "panic", evaluator_hash="e6",
                             rule_spec_hash="r6", candidate_id=None, **kw)
        self.assertEqual(self.vault.open_count(D), 4)


class TestEvaluateG1TrialIdentity(unittest.TestCase):
    def test_matching_identity_passes(self):
        # 退行: 3欄とも一致する正規の開封記録まで拒否・不合格にすると赤
        rep = evaluate_g1(**EVAL_KW, oos_open_record=open_record(),
                          evaluator_hash="e", rule_spec_hash="r",
                          candidate_id="cand-1")
        self.assertTrue(recorded_check(rep).passed)
        self.assertTrue(rep.passed)

    def test_none_candidate_matches_none_record(self):
        # 退行: candidate_id=None 同士を不一致扱いにすると赤
        rep = evaluate_g1(**EVAL_KW,
                          oos_open_record=open_record(candidate_id=None),
                          evaluator_hash="e", rule_spec_hash="r",
                          candidate_id=None)
        self.assertTrue(recorded_check(rep).passed)

    def test_each_identity_mismatch_rejected_with_field_specific_message(self):
        # 退行: 他候補の開封記録 (評価器違い／規則違い／候補違い／候補省略／
        # 記録None対文字列) を流用でき、またはどの欄の不一致か分からないと赤
        cases = [
            ("evaluator_hash",
             dict(evaluator_hash="e-other", rule_spec_hash="r",
                  candidate_id="cand-1"), open_record()),
            ("rule_spec_hash",
             dict(evaluator_hash="e", rule_spec_hash="r-other",
                  candidate_id="cand-1"), open_record()),
            ("candidate_id",
             dict(evaluator_hash="e", rule_spec_hash="r",
                  candidate_id="cand-2"), open_record()),
            ("candidate_id",  # 呼び出し側の候補省略 (記録は文字列)
             dict(evaluator_hash="e", rule_spec_hash="r"), open_record()),
            ("candidate_id",  # 記録 None 対 呼び出し側文字列
             dict(evaluator_hash="e", rule_spec_hash="r",
                  candidate_id="cand-1"), open_record(candidate_id=None)),
        ]
        for field, identity, rec in cases:
            with self.subTest(field=field, identity=identity):
                with self.assertRaisesRegex(
                        ValueError, f"trial identity mismatch: {field} "):
                    evaluate_g1(**EVAL_KW, oos_open_record=rec, **identity)

    def test_legacy_record_without_identity_rejected(self):
        # 退行: 試行キー欄の無い旧形式記録 (試行特定不能) を受け入れると赤
        for field in ("evaluator_hash", "rule_spec_hash", "candidate_id"):
            rec = open_record()
            del rec[field]
            with self.subTest(missing=field):
                with self.assertRaisesRegex(
                        ValueError, "legacy vault record format"):
                    evaluate_g1(**EVAL_KW, oos_open_record=rec,
                                evaluator_hash="e", rule_spec_hash="r",
                                candidate_id="cand-1")

    def test_identity_required_with_record(self):
        # 退行: 開封記録を渡しつつ評価対象の試行キーを省略／None にして
        # 照合を飛ばせると赤
        for identity in (dict(rule_spec_hash="r"), dict(evaluator_hash="e"),
                         dict(evaluator_hash=None, rule_spec_hash="r"),
                         dict(evaluator_hash="e", rule_spec_hash=None), {}):
            with self.subTest(identity=identity):
                with self.assertRaisesRegex(ValueError,
                                            "must be given explicitly"):
                    evaluate_g1(**EVAL_KW, oos_open_record=open_record(),
                                candidate_id="cand-1", **identity)

    def test_invalid_identity_strings_rejected_on_both_sides(self):
        # 退行: 呼び出し側／記録側の空・前後空白・非文字列の試行キーを
        # 黙って通す (空白違いで一致判定がずれる) と赤
        for key in ("evaluator_hash", "rule_spec_hash", "candidate_id"):
            for bad in ("", " e", "e ", 1):
                identity = dict(evaluator_hash="e", rule_spec_hash="r",
                                candidate_id="cand-1")
                identity[key] = bad
                with self.subTest(side="caller", key=key, bad=bad):
                    with self.assertRaisesRegex(ValueError,
                                                "must be a non-empty string"):
                        evaluate_g1(**EVAL_KW, oos_open_record=open_record(),
                                    **identity)
                with self.subTest(side="record", key=key, bad=bad):
                    with self.assertRaisesRegex(
                            ValueError, f"oos_open_record {key} must be"):
                        evaluate_g1(**EVAL_KW,
                                    oos_open_record=open_record(**{key: bad}),
                                    evaluator_hash="e", rule_spec_hash="r",
                                    candidate_id="cand-1")
        for key in ("evaluator_hash", "rule_spec_hash"):
            with self.subTest(side="record-none", key=key):
                with self.assertRaisesRegex(
                        ValueError, f"oos_open_record {key} is required"):
                    evaluate_g1(**EVAL_KW,
                                oos_open_record=open_record(**{key: None}),
                                evaluator_hash="e", rule_spec_hash="r",
                                candidate_id="cand-1")

    def test_no_record_behavior_unchanged_but_bad_types_rejected(self):
        # 退行: 記録なし時の既存挙動 (OOS指標ありは不合格・指標なしは未評価)
        # が試行キー追加で変わる、または記録なしで不正型の試行キーを黙って
        # 通すと赤
        rep = evaluate_g1(**EVAL_KW, evaluator_hash="e", rule_spec_hash="r")
        self.assertIs(recorded_check(rep).passed, False)
        self.assertFalse(rep.passed)
        rep = evaluate_g1(**EVAL_KW)
        self.assertIs(recorded_check(rep).passed, False)
        none_kw = dict(EVAL_KW, oos=None, oos_cost2x=None)
        rep = evaluate_g1(**none_kw)
        self.assertIsNone(recorded_check(rep).passed)
        for key in ("evaluator_hash", "rule_spec_hash", "candidate_id"):
            with self.subTest(key=key):
                with self.assertRaises(ValueError):
                    evaluate_g1(**none_kw, **{key: 123})


if __name__ == "__main__":
    unittest.main()
