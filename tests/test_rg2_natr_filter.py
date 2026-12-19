"""RG-2 NATR14 下限フィルターのテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.natr_filter import (
    ATR_PERIOD, REGISTRY, THETA_ATR, DailyBar, allows_entry, natr14,
    planned_dsr_trials, registry_as_dicts, sensitivity_thetas,
    true_ranges, validate_registry,
)
from daytrade_bot.natr_filter import binding_for
from daytrade_bot.strategy_orb import OrbParams

ROOT = Path(__file__).resolve().parent.parent
TRADE = date(2026, 1, 20)


def _bars(n=20, *, close="1000", width="20", start=date(2025, 12, 20)):
    # 営業日間隔は問わない (日足列として連続扱い)。TR は width で一定にする。
    w = Decimal(width)
    c = Decimal(close)
    return [DailyBar(day=start + timedelta(days=i), high=c + w / 2,
                     low=c - w / 2, close=c) for i in range(n)]


class TestNatrComputation(unittest.TestCase):
    def test_hand_computed_value(self):
        # 退行: TR/ATR の定義がずれると手計算値と一致せず赤
        # TR=20 が14本 -> ATR=20, NATR=20/1000=0.02
        self.assertEqual(natr14(_bars(), TRADE), Decimal("0.02"))

    def test_true_range_uses_prev_close_gap(self):
        # 退行: ギャップ成分を落とすと TR が過小になり赤
        bars = _bars(2)
        bars[1] = replace(bars[1], high=Decimal("1100"), low=Decimal("1090"),
                          close=Decimal("1095"))
        self.assertEqual(true_ranges(bars), [Decimal("100")])

    def test_insufficient_history_is_none_and_blocked(self):
        # 退行: 本数不足を 0 埋め等で通すと fail-closed が崩れて赤
        self.assertIsNone(natr14(_bars(ATR_PERIOD), TRADE))  # TR は13本
        self.assertFalse(allows_entry(_bars(ATR_PERIOD), TRADE))

    def test_threshold_boundary(self):
        # 退行: 境界 (>=) を > に変えると同値ケースが落ちて赤
        bars = _bars(width="10")  # NATR = 0.010 = THETA
        self.assertEqual(natr14(bars, TRADE), THETA_ATR)
        self.assertTrue(allows_entry(bars, TRADE))
        self.assertFalse(allows_entry(_bars(width="9"), TRADE))


class TestLookaheadPrevention(unittest.TestCase):
    def test_trade_day_and_future_bars_are_ignored(self):
        # 退行: 当日/未来バーを参照すると毒入れで結果が変わって赤
        base = _bars()
        poisoned = base + [DailyBar(day=TRADE, high=Decimal("99999"),
                                    low=Decimal("1"), close=Decimal("50000")),
                           DailyBar(day=TRADE + timedelta(days=1),
                                    high=Decimal("88888"), low=Decimal("2"),
                                    close=Decimal("40000"))]
        self.assertEqual(natr14(base, TRADE), natr14(poisoned, TRADE))
        self.assertEqual(allows_entry(base, TRADE), allows_entry(poisoned, TRADE))

    def test_input_order_does_not_matter(self):
        # 退行: 入力順依存になると再現性が崩れて赤
        bars = _bars()
        self.assertEqual(natr14(bars, TRADE), natr14(list(reversed(bars)), TRADE))

    def test_duplicate_date_rejected(self):
        # 退行: 重複日足を無言で上書きすると時点整合が崩れて赤
        bars = _bars()
        with self.assertRaises(ValueError):
            natr14(bars + [bars[0]], TRADE)

    def test_invalid_bar_rejected(self):
        # 退行: OHLC 不整合や NaN が素通りすると赤
        with self.assertRaises(ValueError):
            DailyBar(day=TRADE, high=Decimal("900"), low=Decimal("1000"),
                     close=Decimal("950"))
        with self.assertRaises(ValueError):
            DailyBar(day=TRADE, high=Decimal("NaN"), low=Decimal("1"),
                     close=Decimal("1"))


class TestRegistry(unittest.TestCase):
    def test_both_variants_registered_and_param_limit(self):
        # 退行: 片変種欠落やパラメータ上限超過で赤
        self.assertEqual([c.candidate_id for c in REGISTRY],
                         ["ORB-NATR14-E0", "ORB-NATR14-E4"])
        for c in REGISTRY:
            self.assertEqual(c.param_count_including_identifier, 4)
        self.assertEqual(planned_dsr_trials(), 2)

    def test_registry_file_matches_code(self):
        # 退行: 凍結ファイルとコード台帳がずれると赤
        data = json.loads((ROOT / "natr_candidate_registry.json").read_text())
        self.assertEqual(data["candidates"], registry_as_dicts())
        self.assertEqual(data["planned_dsr_trials"], 2)
        self.assertEqual(data["strategy_family"], "ORB-NATR14")

    def test_theta_tampering_rejected(self):
        # 退行: 閾値の事後変更が検証を素通りすると赤
        bad = replace(REGISTRY[0],
                      continuous_params=(("range_minutes", "15"),
                                         ("stop_fraction", "0.5"),
                                         ("theta_atr", "0.005")))
        with self.assertRaises(ValueError):
            validate_registry((bad, REGISTRY[1]))

    def test_sensitivity_levels_are_plus_minus_20pct(self):
        # 退行: 感度水準が ±20% からずれると赤
        lo, hi = sensitivity_thetas()
        self.assertEqual((str(lo), str(hi)), ("0.0080", "0.0120"))


class TestBinding(unittest.TestCase):
    """SP-18 S2: 登録仕様から OrbParams と θ を導く結び付け。"""

    EXPECTED_ORB = OrbParams(range_minutes=15,
                             volume_multiplier=Decimal("1.5"),
                             stop_fraction=Decimal("0.5"))

    def _tampered_theta(self):
        return replace(REGISTRY[0],
                       continuous_params=(("range_minutes", "15"),
                                          ("stop_fraction", "0.5"),
                                          ("theta_atr", "0.012")))

    def _tampered_volume(self):
        return replace(REGISTRY[0],
                       fixed_constants=(("volume_multiplier", "2.0"),
                                        ("atr_period", str(ATR_PERIOD))))

    def test_binding_returns_registered_values_for_both_variants(self):
        # 退行: 導出元のキー取り違えや固定定数の読み落としで登録値と食い違うと赤
        for cid in ("ORB-NATR14-E0", "ORB-NATR14-E4"):
            spec, orb, theta = binding_for(cid)
            self.assertEqual(spec.candidate_id, cid)
            self.assertEqual(orb, self.EXPECTED_ORB)
            self.assertIsInstance(orb.range_minutes, int)
            self.assertEqual(theta, Decimal("0.010"))
            self.assertIsInstance(theta, Decimal)

    def test_binding_keeps_rule_spec_hash_of_frozen_file(self):
        # 退行: 結び付けで rule_spec が変わり凍結台帳のハッシュとずれると赤
        data = json.loads((ROOT / "natr_candidate_registry.json").read_text())
        frozen = {c["candidate_id"]: c["rule_spec_hash"]
                  for c in data["candidates"]}
        for cid in ("ORB-NATR14-E0", "ORB-NATR14-E4"):
            spec, _, _ = binding_for(cid)
            self.assertEqual(spec.rule_spec_hash(), frozen[cid])

    def test_unknown_or_non_str_candidate_id_rejected(self):
        # 退行: 未知 id を既定候補へ落とす等で素通りさせると赤
        with self.assertRaises(ValueError):
            binding_for("ORB-NATR14-E9")
        with self.assertRaises(ValueError):
            binding_for("ORB-E0")
        with self.assertRaises(ValueError):
            binding_for(None)

    def test_tampered_theta_spec_rejected(self):
        # 退行: θ 改ざん spec から検証なしでパラメータを導くと赤 (fail-closed)
        bad = self._tampered_theta()
        with self.assertRaises(ValueError):
            bad.theta()
        with self.assertRaises(ValueError):
            bad.orb_params()
        with self.assertRaises(ValueError):
            binding_for("ORB-NATR14-E0", (bad, REGISTRY[1]))

    def test_tampered_volume_multiplier_spec_rejected(self):
        # 退行: 固定定数 volume_multiplier の改ざんが導出を素通りすると赤
        bad = self._tampered_volume()
        with self.assertRaises(ValueError):
            bad.orb_params()
        with self.assertRaises(ValueError):
            bad.theta()
        with self.assertRaises(ValueError):
            binding_for("ORB-NATR14-E0", (bad, REGISTRY[1]))

    def test_derived_theta_feeds_sensitivity_levels(self):
        # 退行: 導出 θ と感度水準の接続がずれる (中心差し替え等) と赤
        _, _, theta = binding_for("ORB-NATR14-E0")
        self.assertEqual(sensitivity_thetas(theta),
                         (Decimal("0.008"), Decimal("0.012")))


if __name__ == "__main__":
    unittest.main()
