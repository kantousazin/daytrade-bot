"""CCA-1 S2: Ein2 欄 ex_rt + build_day 配線の単体テスト (合成データのみ)。

data/・実データは読まない。各テストには「どの退行で赤になるか」を1行で明記する
(2026-11-11 ルール)。裁定は
~/workspace/daytrade-bot-cca1-adjudication-20261219/response.md の D2/D3/D4。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from daytrade_bot.ein2_evaluation_inputs import (  # noqa: E402
    CausalTimestamp,
)
from test_ein2_evaluation_inputs import (  # noqa: E402
    _build_synthetic_inventory,
    _make_bars,
    _make_builder,
    _make_window,
)

D_ISO = "2024-12-10"
A, B, C = "10010", "10020", "10030"


def _build(root, *, overrides=None, codes_roll1=(A, B, C), codes_roll2=None,
           day=D_ISO, carryover=()):
    manifest = _build_synthetic_inventory(
        root,
        codes_roll1=codes_roll1,
        codes_roll2=codes_roll2,
        daily_overrides=overrides or {},
    )
    builder = _make_builder(root, manifest)
    with patch(
        "daytrade_bot.evaluation_window.load_day",
        side_effect=lambda _c, _code, d: _make_bars(d),
    ):
        return builder.build_day(
            day,
            minute_cache_dir=root,
            pmax=Decimal("5000"),
            range_minutes=15,
            rvol_lookback_days=2,
            carryover_codes=carryover,
        )


class TestCca1S2Ein2ExRt(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_build_day_supplies_ex_rt_and_available_at(self):
        # 退行検知: build_day が ExRT 射影を Ein2 欄へ渡し忘れる、
        # または available_at=preopen(d) を付け忘れると赤になる
        out = _build(
            self.root,
            overrides={
                (D_ISO, A): {"ExRT": "1", "AdjFactor": 0.5},
                (D_ISO, B): {"ExRT": "2"},
                (D_ISO, C): {"ExRT": None},
            },
        )
        self.assertEqual(dict(out.ex_rt), {A: 1, B: 2, C: None})
        self.assertEqual(set(out.ex_rt), set(out.adj_factors))
        self.assertEqual(
            out.available_at["ex_rt"], CausalTimestamp.preopen(D_ISO)
        )
        self.assertEqual(
            out.available_at_for("ex_rt"), CausalTimestamp.preopen(D_ISO)
        )

    def test_adj_change_without_ex_rt_stops(self):
        # 退行検知: AdjFactor!=1 かつ ExRT=null を CA種別不明のまま通すと赤になる (D3)
        with self.assertRaisesRegex(ValueError, "ex_rt"):
            _build(
                self.root,
                overrides={(D_ISO, A): {"AdjFactor": 0.5}},
            )

    def test_invalid_ex_rt_value_stops_build(self):
        # 退行検知: "4" 等の未知 ExRT を黙って通す fail-open で赤になる
        with self.assertRaises(ValueError):
            _build(
                self.root,
                overrides={(D_ISO, A): {"ExRT": "4"}},
            )

    def test_carryover_outside_ranked_receives_ex_rt(self):
        # 退行検知: 45枠脱落の持ち越し (ranked外) へ adj/ex_rt が供給されないと赤になる
        out = _build(
            self.root,
            codes_roll2=(A, B),
            overrides={("2024-12-16", C): {"ExRT": "3", "AdjFactor": 0.5}},
            day="2024-12-16",
            carryover=(C,),
        )
        self.assertNotIn(C, out.ranked_codes)
        self.assertIn(C, out.adj_factors)
        self.assertEqual(out.ex_rt[C], 3)
        self.assertEqual(set(out.ex_rt), set(out.adj_factors))

    def test_post_init_partition_and_value_validation(self):
        # 退行検知: __post_init__ の被覆 (adjキー集合一致)・値域検証を落とすと赤になる
        out = _build(self.root)
        with self.assertRaises(ValueError):
            replace(out, ex_rt={A: None, B: None})  # C 欠落
        with self.assertRaises(ValueError):
            replace(out, ex_rt={A: None, B: None, C: None, "10040": 1})
        with self.assertRaises(ValueError):
            replace(out, ex_rt={A: 4, B: None, C: None})
        with self.assertRaises(ValueError):
            replace(out, ex_rt={A: True, B: None, C: None})

    def test_post_init_cross_check_via_replace(self):
        # 退行検知: 手作り DayInput 経路でも adj!=1+ex_rt=None を止めないと赤になる (D3)
        out = _build(self.root)
        adj = dict(out.adj_factors)
        adj[A] = Decimal("0.5")
        with self.assertRaisesRegex(ValueError, "ex_rt"):
            replace(out, adj_factors=adj)
        adj_ok = dict(adj)
        ex = dict(out.ex_rt)
        ex[A] = 1
        ok = replace(out, adj_factors=adj_ok, ex_rt=ex)
        self.assertEqual(ok.ex_rt[A], 1)


if __name__ == "__main__":
    unittest.main()
