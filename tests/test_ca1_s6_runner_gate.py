"""CA-1 S6: 正式ランナー (ci/ein3_official_runner) への S3 サイジング監査の
実行前ゲート配線の単体テスト (合成データのみ、data/ は読まない)。

ゲートは EngineConfig 検証の直後・入力列検証とファイルアクセスより前に
通るため、検証は「監査違反が inputs_seq の検証エラーより先に返ること」と
「load_day / replay が一切呼ばれないこと」で固定する。正しい3点では
ゲートを通過し、次の段階 (空 inputs_seq の検証) のエラーへ進む。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot.ca1_causal_audit import CausalAuditViolation  # noqa: E402
from daytrade_bot.evaluation_window import EvaluationWindow  # noqa: E402
from daytrade_bot.g1_runner import split_layers  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    EngineConfig,
    G1MathConfig,
    LockedSizingParams,
)
from daytrade_bot.sc1_alpha_stop import (  # noqa: E402
    StopRatioObservation,
    alpha_stop_stability_report,
)

_spec = importlib.util.spec_from_file_location(
    "ein3_official_runner", ROOT / "ci" / "ein3_official_runner.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

# 合成窓: 2024-01〜2025-08 の20暦月、各月15日のみ (S3 テストと同形)。
# split_layers では Train=2024-01〜12 / Validation=2025-01〜06 / OOS=2025-07〜08。
DAYS = tuple(date(2024 + (m - 1) // 12, (m - 1) % 12 + 1, 15)
             for m in range(1, 21))
CFG = G1MathConfig(capital_c2=Decimal("1000000"))


def _window() -> EvaluationWindow:
    return EvaluationWindow(
        start=DAYS[0], end=DAYS[-1], days=DAYS, codes=("72030",),
        dataset_digest="synthetic-digest", ruling_reference="synthetic",
        pair_count=len(DAYS), zero_bar_days=0)


def _layers():
    return {d: layer for layer, ds in split_layers(DAYS).items() for d in ds}


def _obs(day, ratio="0.01"):
    entry = Decimal("1000")
    return StopRatioObservation(day, entry, entry * (1 - Decimal(ratio)))


def _is_obs():
    # Train 低比率12件 + Validation 高比率1件 (層別 p75 の max と結合 p75 が食い違う形)
    return [_obs(DAYS[0], "0.01")] * 12 + [_obs(DAYS[12], "0.04")]


def _valid_triple():
    report = alpha_stop_stability_report(_is_obs(), _layers(), CFG)
    locked = LockedSizingParams(CFG.r_trade, report.alpha_lock, report.p_max)
    return report, _is_obs(), _layers(), locked


def _formal_cfg() -> EngineConfig:
    return EngineConfig(
        volume_participation_rate=None, apply_ev1_guards=True,
        apply_topix500_ticks=True, apply_imp1_filter=True,
        require_complete_day_inputs=True)


def _run_kwargs(locked, pmax):
    return dict(
        window=_window(), cache_dir="/nonexistent-ca1-s6", pmax=pmax,
        expected_digests=None, engine_cfg=_formal_cfg(), math_cfg=CFG,
        locked=locked)


class TestSizingAuditHelper(unittest.TestCase):
    def test_valid_triple_passes(self):
        # 退行: 正しい3点まで誤警報で止めると赤
        report, obs, layers, locked = _valid_triple()
        runner._validate_sizing_audit(
            window=_window(), pmax=locked.p_max, locked=locked, math_cfg=CFG,
            alpha_stop_report=report, alpha_stop_observations=obs,
            alpha_stop_layer_by_date=layers)

    def test_absent_triple_is_noop(self):
        # 退行: 未供給でも検証が走り従来挙動が変わると赤
        _report, _obs_, _layers_, locked = _valid_triple()
        runner._validate_sizing_audit(
            window=_window(), pmax=Decimal("1"), locked=locked, math_cfg=CFG,
            alpha_stop_report=None, alpha_stop_observations=None,
            alpha_stop_layer_by_date=None)

    def test_partial_triple_rejected(self):
        # 退行: 3点の一部だけの供給を素通しすると赤
        report, obs, layers, locked = _valid_triple()
        cases = [
            dict(alpha_stop_report=report),
            dict(alpha_stop_observations=obs),
            dict(alpha_stop_layer_by_date=layers),
            dict(alpha_stop_report=report, alpha_stop_observations=obs),
            dict(alpha_stop_report=report, alpha_stop_layer_by_date=layers),
            dict(alpha_stop_observations=obs, alpha_stop_layer_by_date=layers),
        ]
        for kw in cases:
            with self.subTest(kw=sorted(kw)):
                with self.assertRaisesRegex(ValueError, "requires all of"):
                    runner._validate_sizing_audit(
                        window=_window(), pmax=locked.p_max, locked=locked,
                        math_cfg=CFG,
                        alpha_stop_report=kw.get("alpha_stop_report"),
                        alpha_stop_observations=kw.get(
                            "alpha_stop_observations"),
                        alpha_stop_layer_by_date=kw.get(
                            "alpha_stop_layer_by_date"))


class TestRunnerGateOrdering(unittest.TestCase):
    def test_oos_relabeled_observation_blocked_before_any_io(self):
        # 退行: OOS 付け替え観測がゲートを通り入力検証・IO へ進むと赤
        report, obs, layers, locked = _valid_triple()
        oos_first = split_layers(DAYS)["locked_oos"][0]
        layers[oos_first] = "is_validation"
        obs = obs + [_obs(oos_first, "0.09")]
        with patch("daytrade_bot.evaluation_window.load_day",
                   side_effect=AssertionError("load_day called")), \
             patch.object(runner, "run_historical_replay",
                          side_effect=AssertionError("replay called")):
            with self.assertRaises(CausalAuditViolation):
                runner.run_official_replay(
                    [], alpha_stop_report=report,
                    alpha_stop_observations=obs,
                    alpha_stop_layer_by_date=layers,
                    **_run_kwargs(locked, locked.p_max))

    def test_tampered_locked_blocked_before_inputs_validation(self):
        # 退行: locked の p_max 1円改ざんが入力列検証エラーに化けると赤
        report, obs, layers, locked = _valid_triple()
        bad = LockedSizingParams(locked.r_trade, locked.alpha_stop_p75,
                                 locked.p_max + 1)
        with self.assertRaises(CausalAuditViolation):
            runner.run_official_replay(
                [], alpha_stop_report=report, alpha_stop_observations=obs,
                alpha_stop_layer_by_date=layers,
                **_run_kwargs(bad, bad.p_max))

    def test_pmax_mismatch_with_locked_blocked(self):
        # 退行: 引数 pmax と locked.p_max の不一致を通すと赤
        report, obs, layers, locked = _valid_triple()
        with self.assertRaisesRegex(ValueError, "pmax must equal locked.p_max"):
            runner.run_official_replay(
                [], alpha_stop_report=report, alpha_stop_observations=obs,
                alpha_stop_layer_by_date=layers,
                **_run_kwargs(locked, locked.p_max + 1))

    def test_valid_triple_proceeds_to_inputs_validation(self):
        # 退行: 正しい3点でもゲートで止まり次段階へ進めないと赤
        report, obs, layers, locked = _valid_triple()
        with self.assertRaisesRegex(ValueError, "inputs_seq is empty"):
            runner.run_official_replay(
                [], alpha_stop_report=report, alpha_stop_observations=obs,
                alpha_stop_layer_by_date=layers,
                **_run_kwargs(locked, locked.p_max))

    def test_no_audit_keeps_legacy_ordering(self):
        # 退行: 未供給時にゲートが割り込み従来の検証順序が変わると赤
        _report, _obs_, _layers_, locked = _valid_triple()
        with self.assertRaisesRegex(ValueError, "inputs_seq is empty"):
            runner.run_official_replay([], **_run_kwargs(locked, locked.p_max))


class TestSequentialGate(unittest.TestCase):
    def test_bad_triple_blocked_before_build_inputs(self):
        # 退行: 順次ランナーで監査違反が build_inputs 呼び出し後に回ると赤
        report, obs, layers, locked = _valid_triple()
        bad = LockedSizingParams(locked.r_trade, locked.alpha_stop_p75,
                                 locked.p_max + 1)
        calls = []

        def build_inputs(day, carryover):
            calls.append(day)
            raise AssertionError("build_inputs called")

        with self.assertRaises(CausalAuditViolation):
            runner.run_official_replay_sequential(
                build_inputs, [DAYS[0]], alpha_stop_report=report,
                alpha_stop_observations=obs, alpha_stop_layer_by_date=layers,
                **_run_kwargs(bad, bad.p_max))
        self.assertEqual(calls, [])

    def test_partial_triple_blocked_before_build_inputs(self):
        # 退行: 順次ランナーで一部供給を素通しすると赤
        report, _obs_, _layers_, locked = _valid_triple()
        with self.assertRaisesRegex(ValueError, "requires all of"):
            runner.run_official_replay_sequential(
                lambda d, c: None, [DAYS[0]], alpha_stop_report=report,
                **_run_kwargs(locked, locked.p_max))


if __name__ == "__main__":
    unittest.main()
