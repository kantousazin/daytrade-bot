"""SP-18 S6: sp10 の NATR 有効エンジン拒否＋sp6 の NATR 素通しのテスト。

合成データ・一時台帳のみを使う (data/ や実データは読まない)。
各テストには「どの退行で赤になるか」を1行で明記する。
裁定: ~/workspace/daytrade-bot-sp18-adjudication-20261218/response.md §4・§6 S6
(sp10 は NATR 有効 engine_cfg を手順1で拒否、sp6 は部品として素通し)。
"""
from __future__ import annotations

import dataclasses
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import sp10_stage2_gate as sp10  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.g1_runner import cost2x_config, filter_days, split_layers, LAYER_TRAIN  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.sp6_futility import (  # noqa: E402
    DECISION_REJECT, REASON_N_BELOW_MIN, judge_futility, record_futility_judgement,
    run_futility_from_days,
)
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
CODE = "11111"
THETA = Decimal("0.01")
MATH = G1MathConfig(capital_c2=CAP, loss_streak_k=6, min_subuniverse_size=1)
LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                            alpha_stop_p75=Decimal("0.02"),
                            p_max=Decimal("1250"))
NO_VOLCAP = EngineConfig(volume_participation_rate=None)
NATR_ENGINE = dataclasses.replace(
    NO_VOLCAP, apply_natr_filter=True, natr_theta=THETA)
ORB_ATTRS = dict(strategy_family="orb", candidate_id="ORB-E0", exit_variant="E0")


def _months(n, y=2024, m=12):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        out.append((y + dy, mm + 1))
    return out


def _lb_dates(n=20):
    return [date(y, m, 15) for y, m in _months(n)]


def _bar_day(d: date, natr_value) -> DayInput:
    # test_sp6_futility の _bar_day と同じ構成: 1日1往復が成立する
    base = datetime.combine(d, time(9, 0), tzinfo=JST)
    bars = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(15)]
    bars.append(MinuteBar(ts=base + timedelta(minutes=15), open=Decimal("1015"),
                          high=Decimal("1025"), low=Decimal("1012"),
                          close=Decimal("1020"), volume=200))
    bars.append(MinuteBar(ts=base + timedelta(minutes=16), open=Decimal("1030"),
                          high=Decimal("1035"), low=Decimal("1028"),
                          close=Decimal("1032"), volume=100))
    bars.append(MinuteBar(ts=datetime.combine(d, time(15, 20), tzinfo=JST),
                          open=Decimal("1040"), high=Decimal("1042"),
                          low=Decimal("1038"), close=Decimal("1040"), volume=100))
    return DayInput(trading_date=d, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")},
                    natr_by_code={CODE: natr_value})


def _must_not_run(*args, **kwargs):
    raise AssertionError("must not run before the SP-18 S6 rejection")


# ---------------------------------------------------------------- sp10 拒否

class TestRejectNatrEngineDirect(unittest.TestCase):
    def test_true_none_and_missing_attr_rejected(self):
        # 退行: apply_natr_filter が True／None／属性なしの engine を直接チェックが通す (fail-closed でない) と赤
        with self.assertRaisesRegex(ValueError, "NATR"):
            sp10.reject_natr_engine(NATR_ENGINE)
        with self.assertRaisesRegex(ValueError, "NATR"):
            sp10.reject_natr_engine(
                dataclasses.replace(NO_VOLCAP, apply_natr_filter=None))
        with self.assertRaisesRegex(ValueError, "NATR"):
            sp10.reject_natr_engine(object())

    def test_false_and_default_engine_pass(self):
        # 退行: apply_natr_filter=False／既定 EngineConfig まで拒否すると赤
        self.assertIsNone(sp10.reject_natr_engine(NO_VOLCAP))
        self.assertIsNone(sp10.reject_natr_engine(EngineConfig()))


class TestSp10NatrEngineIntegration(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)
        record_futility_judgement(
            self.led, judge_futility(_lb_dates(12), [], [], CAP),
            dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
            evaluator_hash="seed-eval", rule_spec_hash="seed", **ORB_ATTRS)
        self.days = [DayInput(trading_date=d, bars_by_code={}, prev_closes={})
                     for d in _lb_dates(20)]
        self.eval_hash = sp10.compute_stage2_evaluator_hash()

    def tearDown(self):
        self._td.cleanup()

    def kw(self, **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS,
                  expected_evaluator_hash=self.eval_hash,
                  rule_spec_hash="r1", orb_params=OrbParams(),
                  cost_cfg=CostConfig(), math_cfg=MATH, locked=LOCKED,
                  engine_cfg=NATR_ENGINE, **ORB_ATTRS)
        kw.update(over)
        return kw

    def test_orb_trial_with_natr_engine_rejected_before_any_later_step(self):
        # 退行: 通常 ORB 試行＋NATR 有効エンジンが sp10 を素通りする、または拒否前に hash 計算・台帳確認・futility・記録・ゲート・Stage 2 のどれかが呼ばれ台帳が変わると赤
        before = self.path.read_bytes()
        names = ("compute_stage2_evaluator_hash", "_precheck_ledger",
                 "run_futility_from_days", "record_futility_judgement",
                 "evaluate_stage2_gates", "record_stage2_gate_runs",
                 "require_futility_gate", "run_stage2", "record_stage2_result")
        patches = [mock.patch.object(sp10, n, _must_not_run) for n in names]
        for p in patches:
            p.start()
        try:
            with self.assertRaisesRegex(ValueError, "NATR"):
                sp10.run_stage2_with_futility_gate(self.days, **self.kw())
        finally:
            for p in patches:
                p.stop()
        self.assertEqual(self.path.read_bytes(), before)

    def test_rejection_precedes_hash_check(self):
        # 退行: NATR エンジン拒否が手順1でなく evaluator_hash 照合の後に来る (順序が崩れる) と赤
        before = self.path.read_bytes()
        with self.assertRaisesRegex(ValueError, "NATR"):
            sp10.run_stage2_with_futility_gate(
                self.days, **self.kw(expected_evaluator_hash="wrong-hash"))
        self.assertEqual(self.path.read_bytes(), before)


class TestClosureUnchanged(unittest.TestCase):
    def test_closure_still_33_files_including_natr_filter(self):
        # 退行: S6 で sp10 の evaluator 閉包に新規 import が混入し件数・集合が変わると赤
        files = sp10.evaluator_source_files()
        self.assertEqual(len(files), 33)
        self.assertIn("daytrade_bot/natr_filter.py", files)
        self.assertIn("daytrade_bot/sp10_stage2_gate.py", files)


# ---------------------------------------------------------------- sp6 素通し

class TestSp6NatrPassthrough(unittest.TestCase):
    def _judge_via_sp6(self, natr_value, engine):
        days = [_bar_day(d, natr_value) for d in _lb_dates(20)]
        return run_futility_from_days(days, math_cfg=MATH, locked=LOCKED,
                                      engine_cfg=engine)

    def test_above_theta_matches_direct_replay_and_no_filter(self):
        # 退行: sp6 が engine_cfg／natr_by_code を片方のリプレイへ渡し忘れる・差し替えると、直接リプレイ＋judge_futility や NATR 無効判定と食い違って赤
        j = self._judge_via_sp6(Decimal("0.02"), NATR_ENGINE)
        days = [_bar_day(d, Decimal("0.02")) for d in _lb_dates(20)]
        layers = split_layers([d.trading_date for d in days])
        train = filter_days(days, layers[LAYER_TRAIN])
        train_dates = [d.trading_date for d in train]
        normal = run_historical_replay(train, math_cfg=MATH, locked=LOCKED,
                                       engine_cfg=NATR_ENGINE)
        cost2x = run_historical_replay(
            train, cost_cfg=cost2x_config(CostConfig()), math_cfg=MATH,
            locked=LOCKED, engine_cfg=NATR_ENGINE)
        direct = judge_futility(train_dates, normal.trades, cost2x.trades, CAP)
        self.assertEqual(j.round_trips, direct.round_trips)
        self.assertEqual(j.return_series, direct.return_series)
        self.assertEqual(j.decision, direct.decision)
        self.assertEqual(j.reasons, direct.reasons)
        self.assertGreater(j.round_trips, 0)
        j_off = self._judge_via_sp6(Decimal("0.02"), NO_VOLCAP)
        self.assertEqual(j.round_trips, j_off.round_trips)
        self.assertEqual(j.return_series, j_off.return_series)

    def test_below_theta_zero_round_trips_rejected(self):
        # 退行: sp6 経由で NATR フィルターが実際に効かず、θ未満でも往復が立ってしまうと赤
        j = self._judge_via_sp6(Decimal("0.005"), NATR_ENGINE)
        self.assertEqual(j.round_trips, 0)
        self.assertEqual(j.decision, DECISION_REJECT)
        self.assertIn(REASON_N_BELOW_MIN, j.reasons)
        # 対照: 同じ入力で NATR 無効なら往復が立つ
        j_off = self._judge_via_sp6(Decimal("0.005"), NO_VOLCAP)
        self.assertGreater(j_off.round_trips, 0)


if __name__ == "__main__":
    unittest.main()
