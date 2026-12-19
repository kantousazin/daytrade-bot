"""SP-16 P3: g1_runner.run_stage2_sensitivity (Stage2専用感度実行) のテスト。

合成の LayerMetrics と run_layer の差し替えだけを使い、実データ・台帳には
触れない。各テストには「どの退行で赤になるか」を1行で明記する
(2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot.g1_runner import (  # noqa: E402
    LayerMetrics, natr_sensitivity_variants, run_stage2_sensitivity,
    sensitivity_variants,
)
from daytrade_bot.replay import EngineConfig  # noqa: E402
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import G1MathConfig, LockedSizingParams  # noqa: E402

MATH = G1MathConfig(capital_c2=Decimal("1000000"))
LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                            alpha_stop_p75=Decimal("0.01"),
                            p_max=Decimal("2500"))
THETA = Decimal("0.010")


def _lm():
    return LayerMetrics(round_trips=3, net_profit=Decimal("100"),
                        profit_factor=Decimal("1.5"),
                        max_drawdown=Decimal("0"), win_rate=None,
                        ambiguous_ratio=Decimal("0"),
                        trimmed_net_profit=Decimal("0"),
                        top_symbol_contribution=None,
                        net_excluding_top3_days=Decimal("0"))


class _RunLayerSpy:
    def __init__(self):
        self.calls = []

    def __call__(self, days, *, orb_params, cost_cfg, math_cfg, locked,
                 engine_cfg=None):
        self.calls.append(dict(orb_params=orb_params, engine_cfg=engine_cfg))
        return _lm()


def _run(spy, **over):
    kw = dict(cost_cfg=CostConfig(), math_cfg=MATH, locked=LOCKED)
    kw.update(over)
    with mock.patch.object(g1_runner, "run_layer", spy):
        return run_stage2_sensitivity([], OrbParams(), **kw)


class RunStage2SensitivityTest(unittest.TestCase):
    def test_plain_delegates_to_27_variants_with_same_engine(self):
        # 退行: 通常候補で engine を差し替える／変種数が27から変わると赤
        spy = _RunLayerSpy()
        engine = EngineConfig()
        out = _run(spy, engine_cfg=engine)
        self.assertEqual([p for p, _ in out], sensitivity_variants(OrbParams()))
        self.assertEqual(len(spy.calls), 27)
        self.assertTrue(all(c["engine_cfg"] is engine for c in spy.calls))

    def test_none_engine_passes_none_through(self):
        # 退行: engine_cfg=None を既定オブジェクトへ差し替えて渡すと赤
        spy = _RunLayerSpy()
        out = _run(spy, engine_cfg=None)
        self.assertEqual(len(out), 27)
        self.assertTrue(all(c["engine_cfg"] is None for c in spy.calls))

    def test_natr_runs_81_with_theta_replaced_engines(self):
        # 退行: NATR で81変種にならない／θ だけ違う engine で回さない／元の engine を書き換えると赤
        spy = _RunLayerSpy()
        engine = EngineConfig(apply_natr_filter=True, natr_theta=THETA)
        out = _run(spy, engine_cfg=engine)
        want = natr_sensitivity_variants(OrbParams(), THETA)
        self.assertEqual([k for k, _ in out], want)
        self.assertEqual(len(spy.calls), 81)
        for call, (p, theta) in zip(spy.calls, want):
            self.assertEqual(call["orb_params"], p)
            ec = call["engine_cfg"]
            self.assertIsNot(ec, engine)
            self.assertTrue(ec.apply_natr_filter)
            self.assertEqual(ec.natr_theta, theta)
        self.assertEqual(engine.natr_theta, THETA)

    def test_natr_theta_actually_changes_trades_in_real_replay(self):
        # 退行: θ の差し替えが実リプレイの約定集合に効かない (配線だけ) と赤
        # 実リプレイでの差し替えの効きは sp13 側の合成テスト
        # (test_sp13_stage2_gate.Sp16P3GateTest) と SP-18 S4 の
        # allows_entry 等価性テストで固定済み。ここではキー集合だけを見る。
        spy = _RunLayerSpy()
        engine = EngineConfig(apply_natr_filter=True, natr_theta=THETA)
        out = _run(spy, engine_cfg=engine)
        self.assertEqual({theta for _, theta in (k for k, _ in out)},
                         {Decimal("0.0080"), Decimal("0.010"),
                          Decimal("0.0120")})

    def test_imp1_rejected_before_any_replay(self):
        # 退行: IMP-1 有効を感度未定義のまま実行すると赤
        spy = _RunLayerSpy()
        with self.assertRaises(ValueError):
            _run(spy, engine_cfg=EngineConfig(apply_imp1_filter=True))
        self.assertEqual(spy.calls, [])

    def test_non_engine_cfg_rejected(self):
        # 退行: EngineConfig でない engine_cfg を黙って素通しすると赤
        spy = _RunLayerSpy()
        with self.assertRaises(ValueError):
            _run(spy, engine_cfg=object())
        self.assertEqual(spy.calls, [])


if __name__ == "__main__":
    unittest.main()
