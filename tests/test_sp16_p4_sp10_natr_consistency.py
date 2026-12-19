"""SP-16 P4: sp10 の NATR 拒否解除と属性・engine・登録の一致検査のテスト。

合成値・一時台帳のみを使う (data/ や実データは読まない)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
通しテストは futility 判定・ゲート・Stage 2・記録を差し替え、台帳は実物を
通す (test_sp10_stage2_gate の GateCase と同じ分担)。
"""
from __future__ import annotations

import dataclasses
import itertools
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import sp10_stage2_gate as sp10  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.natr_filter import binding_for  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, ReplayTrade,
)
from daytrade_bot.sp13_stage2_gate import Stage2GateResult  # noqa: E402
from daytrade_bot.sp6_futility import (  # noqa: E402
    DECISION_CONTINUE_TO_STAGE2, judge_futility,
)
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
MATH = G1MathConfig(capital_c2=CAP, loss_streak_k=6, min_subuniverse_size=1)
LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                            alpha_stop_p75=Decimal("0.02"),
                            p_max=Decimal("1250"))
PLAIN = EngineConfig(volume_participation_rate=None)

SPEC_E0, PARAMS_E0, THETA_E0 = binding_for("ORB-NATR14-E0")
SPEC_E4, PARAMS_E4, THETA_E4 = binding_for("ORB-NATR14-E4")
NATR_ENGINE = dataclasses.replace(
    PLAIN, apply_natr_filter=True, natr_theta=THETA_E0)
NATR_ATTRS = dict(strategy_family=SPEC_E0.entry_system,
                  candidate_id=SPEC_E0.candidate_id,
                  exit_variant=SPEC_E0.exit_variant)


def _validate(**over):
    kw = dict(exit_variant=SPEC_E0.exit_variant, orb_params=PARAMS_E0,
              engine_cfg=NATR_ENGINE, rule_spec_hash=SPEC_E0.rule_spec_hash())
    kw.update(over)
    return sp10.validate_natr_consistency(
        NATR_ATTRS["strategy_family"], NATR_ATTRS["candidate_id"], **kw)


class TestValidateDirect(unittest.TestCase):
    def test_consistent_natr_e0_and_e4_pass(self):
        # 退行: 登録と完全一致する NATR 試行 (E0／E4) まで一致検査が拒否すると赤
        self.assertIsNone(_validate())
        self.assertIsNone(sp10.validate_natr_consistency(
            SPEC_E4.entry_system, SPEC_E4.candidate_id,
            exit_variant=SPEC_E4.exit_variant, orb_params=PARAMS_E4,
            engine_cfg=dataclasses.replace(
                PLAIN, apply_natr_filter=True, natr_theta=THETA_E4),
            rule_spec_hash=SPEC_E4.rule_spec_hash()))

    def test_each_mismatch_rejected(self):
        # 退行: family／exit_variant／rule_spec_hash／θ／OrbParams のどれか1つの不一致を見逃すと赤
        cases = [
            dict(strategy_family="orb"),
            dict(exit_variant="E4"),
            dict(exit_variant=None),
            dict(rule_spec_hash="r1"),
            dict(engine_cfg=dataclasses.replace(
                PLAIN, apply_natr_filter=True, natr_theta=Decimal("0.012"))),
            dict(engine_cfg=type("E", (), {"apply_natr_filter": True,
                                           "natr_theta": None})()),
            dict(orb_params=OrbParams(range_minutes=20)),
            dict(orb_params=OrbParams(stop_fraction=Decimal("0.4"))),
        ]
        for over in cases:
            fam = over.pop("strategy_family", NATR_ATTRS["strategy_family"])
            with self.subTest(over=over):
                kw = dict(exit_variant=SPEC_E0.exit_variant,
                          orb_params=PARAMS_E0, engine_cfg=NATR_ENGINE,
                          rule_spec_hash=SPEC_E0.rule_spec_hash())
                kw.update(over)
                with self.assertRaisesRegex(ValueError, "NATR"):
                    sp10.validate_natr_consistency(
                        fam, NATR_ATTRS["candidate_id"], **kw)

    def test_flag_must_be_exactly_true(self):
        # 退行: apply_natr_filter が False／None／属性なしの engine で NATR 試行を通す (fail-closed でない) と赤
        for eng in (PLAIN,
                    dataclasses.replace(PLAIN, apply_natr_filter=None),
                    object()):
            with self.subTest(eng=type(eng).__name__):
                with self.assertRaisesRegex(ValueError, "NATR"):
                    _validate(engine_cfg=eng)

    def test_unknown_candidate_rejected(self):
        # 退行: family が ORB-NATR14 でも candidate_id が登録外・None なら通してしまうと赤
        for cid in (None, "ORB-NATR14-E9", "X-1"):
            with self.subTest(cid=cid):
                with self.assertRaisesRegex(ValueError, "NATR"):
                    sp10.validate_natr_consistency(
                        SPEC_E0.entry_system, cid,
                        exit_variant="E0", orb_params=PARAMS_E0,
                        engine_cfg=NATR_ENGINE, rule_spec_hash="r1")

    def test_non_natr_requires_flag_off(self):
        # 退行: 非 NATR 試行への NATR 有効 engine を通す、または通常 engine／ORB family＋NATR id (flag 無効) まで拒否すると赤
        with self.assertRaisesRegex(ValueError, "NATR"):
            sp10.validate_natr_consistency(
                "orb", "ORB-E0", exit_variant="E0", orb_params=OrbParams(),
                engine_cfg=NATR_ENGINE, rule_spec_hash="r1")
        self.assertIsNone(sp10.validate_natr_consistency(
            "orb", "ORB-E0", exit_variant="E0", orb_params=OrbParams(),
            engine_cfg=PLAIN, rule_spec_hash="r1"))
        self.assertIsNone(sp10.validate_natr_consistency(
            "orb", "ORB-NATR14-E0", exit_variant="E0",
            orb_params=OrbParams(), engine_cfg=PLAIN, rule_spec_hash="r1"))


# ---------------------------------------------------------------- 通し

_SEQ = itertools.count()


def _trade(d: date, net, qty=100):
    k = next(_SEQ)
    t0 = datetime(d.year, d.month, d.day, 9, 0, tzinfo=JST) + timedelta(microseconds=k)
    net = Decimal(str(net))
    exit_ = Decimal("1000") + Decimal(int(net / qty))
    return ReplayTrade(
        code="AAAA", trading_date=d, qty=qty, entry_time=t0,
        exit_time=t0 + timedelta(hours=6), entry_ref=Decimal("1000"),
        exit_ref=exit_, entry_exec_price=Decimal("1000"),
        exit_exec_price=exit_, net_pnl=net,
        exit_reason=ExitReason.FORCE_CLOSE_1520, ambiguity=AmbiguityFlag.NONE)


def _monthly(n=20, y=2025, m=1):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        d = date(y + dy, mm + 1, 1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


def _continue_judgement():
    days = _monthly(12)
    trades = [_trade(d, 100 + k) for k, d in enumerate(days) for _ in range(20)]
    cost2x = [_trade(d, 1) for d in days for _ in range(20)]
    j = judge_futility(days, trades, cost2x, CAP)
    assert j.decision == DECISION_CONTINUE_TO_STAGE2
    return j


def _must_not_run(*args, **kwargs):
    raise AssertionError("must not run before the SP-16 P4 consistency check")


class P4FlowCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)
        self.days = [DayInput(trading_date=d, bars_by_code={}, prev_closes={})
                     for d in _monthly(20)]
        self.eh = sp10.compute_stage2_evaluator_hash()

    def tearDown(self):
        self._td.cleanup()

    def kw(self, **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS, expected_evaluator_hash=self.eh,
                  rule_spec_hash=SPEC_E0.rule_spec_hash(),
                  orb_params=PARAMS_E0, cost_cfg=CostConfig(),
                  math_cfg=MATH, locked=LOCKED, engine_cfg=NATR_ENGINE,
                  **NATR_ATTRS)
        kw.update(over)
        return kw


class TestMismatchStopsBeforeLedger(P4FlowCase):
    def test_mismatch_rejected_before_hash_and_ledger(self):
        # 退行: 不一致の NATR 試行が手順1を素通りする、または拒否前に hash 計算・台帳確認・futility・記録・ゲート・Stage 2 のどれかが呼ばれると赤
        names = ("compute_stage2_evaluator_hash", "_precheck_ledger",
                 "run_futility_from_days", "record_futility_judgement",
                 "evaluate_stage2_gates", "record_stage2_gate_runs",
                 "require_futility_gate", "run_stage2", "record_stage2_result")
        for over in (dict(engine_cfg=PLAIN),
                     dict(rule_spec_hash="r1"),
                     dict(orb_params=OrbParams(range_minutes=20)),
                     dict(exit_variant="E4")):
            with self.subTest(over=over):
                patches = [mock.patch.object(sp10, n, _must_not_run)
                           for n in names]
                for p in patches:
                    p.start()
                try:
                    with self.assertRaisesRegex(ValueError, "NATR"):
                        sp10.run_stage2_with_futility_gate(
                            self.days, **self.kw(**over))
                finally:
                    for p in patches:
                        p.stop()
                self.assertFalse(self.path.exists())


class TestConsistentNatrFlowsThrough(P4FlowCase):
    def test_consistent_natr_reaches_stage2(self):
        # 退行: 登録と完全一致する NATR 試行が sp10 の通し (futility 記録→ゲート→Stage 2→記録) へ進めない、または engine／orb_params が差し替わって渡ると赤
        seen = {}

        def futility(days, **kw):
            seen["futility_kw"] = kw
            return _continue_judgement()

        def gates(days, **kw):
            seen["gates_kw"] = kw
            return Stage2GateResult(("stage2_gate_ok",))

        def stage2(days, **kw):
            seen["stage2_kw"] = kw
            return object()

        def record(ledger, report, days, **kw):
            seen["record_kw"] = kw
            return {"spy_stage2_record": True}

        with mock.patch.object(sp10, "run_futility_from_days", futility), \
                mock.patch.object(sp10, "evaluate_stage2_gates", gates), \
                mock.patch.object(sp10, "run_stage2", stage2), \
                mock.patch.object(sp10, "record_stage2_result", record):
            res = sp10.run_stage2_with_futility_gate(self.days, **self.kw())
        self.assertEqual(res.decision, DECISION_CONTINUE_TO_STAGE2)
        self.assertIsNotNone(res.stage2)
        self.assertEqual(res.stage2_record, {"spy_stage2_record": True})
        for name in ("futility_kw", "gates_kw", "stage2_kw"):
            self.assertIs(seen[name]["engine_cfg"], NATR_ENGINE)
            self.assertIs(seen[name]["orb_params"], PARAMS_E0)
        self.assertEqual(seen["record_kw"]["gate_result"].gate_codes,
                         ("stage2_gate_ok",))


class TestClosureUnchanged(unittest.TestCase):
    def test_closure_still_33_files(self):
        # 退行: P4 で sp10 の evaluator 閉包に新規モジュールが混入し件数が 33 からずれる (binding_for は収載済み natr_filter 内) と赤
        files = sp10.evaluator_source_files()
        self.assertEqual(len(files), 33)
        self.assertIn("daytrade_bot/natr_filter.py", files)


if __name__ == "__main__":
    unittest.main()
