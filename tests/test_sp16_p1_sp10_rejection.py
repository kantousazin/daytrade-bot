"""SP-16 P1: sp10 の手順1での NATR 属性拒否と IMP-1 フラグ拒否のテスト。

合成値・一時台帳のみを使う (data/ や実データは読まない)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
フィクスチャは test_sp19_n5_gate_passthrough の sp10 拒否パターンに揃える。
"""
from __future__ import annotations

import dataclasses
import sys
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import sp10_stage2_gate as sp10  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.natr_filter import REGISTRY as NATR_REGISTRY  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
)
from daytrade_bot.sp6_futility import (  # noqa: E402
    judge_futility, record_futility_judgement,
)
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402

CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
NATR_FAMILY = "ORB-NATR14"
ORB_ATTRS = dict(strategy_family="orb", candidate_id="CAND1-E0", exit_variant="E0")
MATH = G1MathConfig(capital_c2=CAP, loss_streak_k=6, min_subuniverse_size=1)
LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                            alpha_stop_p75=Decimal("0.02"),
                            p_max=Decimal("1250"))
NO_VOLCAP = EngineConfig(volume_participation_rate=None)
IMP1_ENGINE = dataclasses.replace(NO_VOLCAP, apply_imp1_filter=True)


def _monthly(n=20, y=2025, m=1):
    # test_sp10_stage2_gate と同じ: 各月の最初の平日
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        d = date(y + dy, mm + 1, 1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


def _must_not_run(*args, **kwargs):
    raise AssertionError("must not run before the SP-16 P1 rejection")


class P1Case(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)
        # 既存の ORB futility 行を1本置き、台帳のバイト列が変わらないことを見る
        record_futility_judgement(
            self.led, judge_futility(_monthly(12), [], [], CAP),
            dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
            evaluator_hash="seed-eval", rule_spec_hash="seed", **ORB_ATTRS)
        self.days = [DayInput(trading_date=d, bars_by_code={}, prev_closes={})
                     for d in _monthly(20)]

    def tearDown(self):
        self._td.cleanup()

    def bytes_(self):
        return self.path.read_bytes()

    def kw(self, **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS,
                  expected_evaluator_hash=sp10.compute_stage2_evaluator_hash(),
                  rule_spec_hash="r1", strategy_family=NATR_FAMILY,
                  candidate_id="ORB-NATR14-E0", exit_variant="E0",
                  orb_params=OrbParams(), cost_cfg=CostConfig(),
                  math_cfg=MATH, locked=LOCKED, engine_cfg=NO_VOLCAP)
        kw.update(over)
        return kw

    def call_guarded(self, **over):
        # 拒否より後の処理 (hash 計算・台帳確認・futility・記録・ゲート・Stage 2) は全て呼ばれたら赤
        kw = self.kw(**over)
        names = ("compute_stage2_evaluator_hash", "_precheck_ledger",
                 "run_futility_from_days", "record_futility_judgement",
                 "evaluate_stage2_gates", "record_stage2_gate_runs",
                 "require_futility_gate", "run_stage2", "record_stage2_result")
        patches = [mock.patch.object(sp10, n, _must_not_run) for n in names]
        for p in patches:
            p.start()
        try:
            return sp10.run_stage2_with_futility_gate(self.days, **kw)
        finally:
            for p in patches:
                p.stop()


# ---------------------------------------------------------------- NATR 拒否

class TestSp10NatrRejection(P1Case):
    def test_registry_attrs_rejected_without_ledger_write(self):
        # 退行: NATR 正規属性 (ORB-NATR14-E0/E4 と family ORB-NATR14) の試行を受け入れて NATR フィルターなしの ORB リプレイ結果を NATR 試行として記録する、または拒否前に台帳を読み書き・hash 計算・futility を行うと赤
        cases = [(s.candidate_id, s.entry_system, s.exit_variant)
                 for s in NATR_REGISTRY]
        self.assertIn(("ORB-NATR14-E0", NATR_FAMILY, "E0"), cases)
        self.assertIn(("ORB-NATR14-E4", NATR_FAMILY, "E4"), cases)
        before = self.bytes_()
        for cid, fam, ev in cases:
            with self.subTest(cid):
                with self.assertRaisesRegex(ValueError, "NATR"):
                    self.call_guarded(candidate_id=cid, strategy_family=fam,
                                      exit_variant=ev)
                self.assertEqual(self.bytes_(), before)

    def test_family_rejected_regardless_of_candidate_id(self):
        # 退行: strategy_family が ORB-NATR14 でも candidate_id が台帳外・None なら通してしまうと赤
        before = self.bytes_()
        for cid in (None, "X-1", "ORB-E0"):
            with self.subTest(cid=cid):
                with self.assertRaisesRegex(ValueError, "NATR"):
                    self.call_guarded(candidate_id=cid)
                self.assertEqual(self.bytes_(), before)

    def test_rejection_precedes_hash_check_and_ledger_type_check(self):
        # 退行: NATR 拒否が手順1でなく、evaluator_hash 照合・ledger 型確認・days 検証の後に来る (順序が崩れる) と赤
        before = self.bytes_()
        with self.assertRaisesRegex(ValueError, "NATR"):
            sp10.run_stage2_with_futility_gate(
                self.days, **self.kw(expected_evaluator_hash="wrong-hash"))
        with self.assertRaisesRegex(ValueError, "NATR"):
            sp10.run_stage2_with_futility_gate(
                self.days, **self.kw(ledger=None))
        with self.assertRaisesRegex(ValueError, "NATR"):
            sp10.run_stage2_with_futility_gate([], **self.kw())
        self.assertEqual(self.bytes_(), before)

    def test_orb_family_with_natr_id_not_rejected(self):
        # 退行: candidate_id だけで NATR と判定し、ORB の strategy_family (orb／ORB) まで拒否すると赤
        self.assertIsNone(sp10.reject_natr_trial("orb", "ORB-NATR14-E0"))
        self.assertIsNone(sp10.reject_natr_trial("ORB", "ORB-NATR14-E4"))
        self.assertIsNone(sp10.reject_natr_trial("orb", None))


# ---------------------------------------------------------------- IMP-1 拒否

class TestSp10Imp1Rejection(P1Case):
    def test_imp1_engine_rejected_without_ledger_write(self):
        # 退行: apply_imp1_filter=True の engine_cfg を受け入れて現行感度経路を回し、RVOL 閾値が動かないまま誤って通過しうる状態を残す、または拒否前に台帳を読み書きすると赤
        before = self.bytes_()
        with self.assertRaisesRegex(ValueError, "IMP-1"):
            self.call_guarded(strategy_family="orb", candidate_id="ORB-E0",
                              engine_cfg=IMP1_ENGINE)
        self.assertEqual(self.bytes_(), before)

    def test_imp1_rejection_precedes_hash_check(self):
        # 退行: IMP-1 拒否が手順1でなく evaluator_hash 照合の後に来る (順序が崩れる) と赤
        before = self.bytes_()
        with self.assertRaisesRegex(ValueError, "IMP-1"):
            sp10.run_stage2_with_futility_gate(
                self.days, **self.kw(strategy_family="orb",
                                     candidate_id="ORB-E0",
                                     expected_evaluator_hash="wrong-hash",
                                     engine_cfg=IMP1_ENGINE))
        self.assertEqual(self.bytes_(), before)

    def test_reject_imp1_engine_direct(self):
        # 退行: apply_imp1_filter が True／None／属性なしの engine を直接チェックが通す (fail-closed でない)、または False／既定 EngineConfig まで拒否すると赤
        with self.assertRaisesRegex(ValueError, "IMP-1"):
            sp10.reject_imp1_engine(IMP1_ENGINE)
        with self.assertRaisesRegex(ValueError, "IMP-1"):
            sp10.reject_imp1_engine(
                dataclasses.replace(NO_VOLCAP, apply_imp1_filter=None))
        with self.assertRaisesRegex(ValueError, "IMP-1"):
            sp10.reject_imp1_engine(object())
        self.assertIsNone(sp10.reject_imp1_engine(NO_VOLCAP))
        self.assertIsNone(sp10.reject_imp1_engine(EngineConfig()))


# ---------------------------------------------------------------- evaluator 閉包

class TestClosureIncludesNatrFilter(unittest.TestCase):
    def test_closure_includes_natr_filter(self):
        # 退行: sp10 が NATR 台帳 (natr_filter) を import しない (拒否の真実源が閉包外になる)、閉包件数が 33 からずれる、余計なファイルが混入すると赤
        files = sp10.evaluator_source_files()
        self.assertEqual(len(files), 33)
        self.assertIn("daytrade_bot/natr_filter.py", files)


if __name__ == "__main__":
    unittest.main()
