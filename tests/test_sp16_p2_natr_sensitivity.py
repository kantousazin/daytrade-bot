"""SP-16 P2: NATR14 候補の Stage2 ±20% 感度 (ORB 27変種 × θ_atr 3水準 = 81変種) のテスト。

対象は g1_runner の natr_theta_levels / natr_sensitivity_variants と、
evaluate_stage2_sensitivity のキーワード専用 theta_base 拡張。
合成の LayerMetrics だけを使い、実データ・台帳には触れない。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from itertools import product
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.g1_runner import (  # noqa: E402
    LayerMetrics, evaluate_stage2_sensitivity, natr_sensitivity_variants,
    natr_theta_levels, sensitivity_variants,
)
from daytrade_bot.natr_filter import THETA_ATR, sensitivity_thetas  # noqa: E402
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402

THETA = Decimal("0.010")
STAGE2_NAME = "stage2_parameter_sensitivity_pm20"


def metrics(**kw) -> LayerMetrics:
    # tests/test_g1_runner.py の metrics() と同じ合成値 (合格指標)。
    base = dict(round_trips=200, net_profit=Decimal("10000"),
                profit_factor=Decimal("1.5"), max_drawdown=Decimal("1000"),
                win_rate=Decimal("0.5"), ambiguous_ratio=Decimal("0.05"),
                trimmed_net_profit=Decimal("5000"),
                top_symbol_contribution=Decimal("0.2"),
                net_excluding_top3_days=Decimal("3000"))
    base.update(kw)
    return LayerMetrics(**base)


def natr_entries(base: OrbParams = OrbParams(), theta: Decimal = THETA):
    return [(k, metrics()) for k in natr_sensitivity_variants(base, theta)]


def judge(sens, *, base=OrbParams(), theta=THETA):
    return evaluate_stage2_sensitivity(sens, sensitivity_base=base,
                                       theta_base=theta)


class TestNatrThetaLevels(unittest.TestCase):
    def test_registered_theta_levels(self):
        # 退行: θ=0.010 の感度水準が 0.0080/0.010/0.0120 からずれる (量子化規約崩れ) と赤
        self.assertEqual(natr_theta_levels(THETA),
                         (Decimal("0.0080"), Decimal("0.010"), Decimal("0.0120")))

    def test_center_not_quantized(self):
        # 退行: 中心まで quantize して表記・同一性が変わると赤
        lo, center, hi = natr_theta_levels(THETA)
        self.assertIs(center, THETA)
        self.assertEqual(str(center), "0.010")
        self.assertEqual((str(lo), str(hi)), ("0.0080", "0.0120"))

    def test_matches_natr_filter_sensitivity_thetas(self):
        # 退行: g1_runner 側の θ 水準が natr_filter.sensitivity_thetas() と数値で食い違うと赤
        self.assertEqual(THETA_ATR, THETA)
        lo, center, hi = natr_theta_levels(THETA_ATR)
        f_lo, f_hi = sensitivity_thetas()
        self.assertEqual((lo, hi), (f_lo, f_hi))
        self.assertEqual(center, THETA_ATR)

    def test_degenerate_and_invalid_raise(self):
        # 退行: 量子化で 0 や中心に潰れる θ・0・負値・非Decimal・非有限を黙って受理すると赤
        bad = [
            Decimal("0.00001"),   # lo/hi が 0.0000 に潰れる
            Decimal("0.00004"),   # lo/hi が 0.0000 に潰れる
            Decimal("0.0001"),    # lo/hi が中心 0.0001 に潰れる
            Decimal("0.0002"),    # lo が中心 0.0002 に潰れる
            Decimal("0"), Decimal("-0.010"),
            Decimal("NaN"), Decimal("sNaN"), Decimal("Infinity"),
            Decimal("-Infinity"),
            0.010, "0.010", 1, True, None,
        ]
        for theta in bad:
            with self.subTest(theta=theta):
                with self.assertRaises(ValueError):
                    natr_theta_levels(theta)


class TestNatrSensitivityVariants(unittest.TestCase):
    def test_default_81_unique_with_center(self):
        # 退行: ORB 27 × θ 3 の直積が81件・重複なし・中心入りでなくなると赤
        vs = natr_sensitivity_variants(OrbParams(), THETA)
        self.assertEqual(len(vs), 81)
        self.assertEqual(len(set(vs)), 81)
        self.assertIn((OrbParams(), THETA), vs)

    def test_full_cartesian_product(self):
        # 退行: 組合せの一部 (θ の片側等) が欠ける・余分が混ざると赤
        vs = natr_sensitivity_variants(OrbParams(), THETA)
        expected = {(p, t) for p in sensitivity_variants(OrbParams())
                    for t in natr_theta_levels(THETA)}
        self.assertEqual(set(vs), expected)

    def test_order_param_outer_theta_inner(self):
        # 退行: 列挙順 (p 外側・θ 内側) が変わると赤
        vs = natr_sensitivity_variants(OrbParams(), THETA)
        ps = sensitivity_variants(OrbParams())
        thetas = natr_theta_levels(THETA)
        self.assertEqual(vs, [(p, t) for p in ps for t in thetas])
        self.assertEqual([t for _, t in vs[:3]], list(thetas))
        self.assertTrue(all(p == ps[0] for p, _ in vs[:3]))

    def test_degenerate_theta_raises(self):
        # 退行: 退化 θ で列挙が黙って縮むと赤
        with self.assertRaises(ValueError):
            natr_sensitivity_variants(OrbParams(), Decimal("0.0001"))

    def test_orb_center_boundary_values(self):
        # 退行: ORB 近傍の既存規約 (12/18・1.2000/1.8000・0.4000/0.6000) が崩れると赤
        base = OrbParams(range_minutes=15, volume_multiplier=Decimal("1.5"),
                         stop_fraction=Decimal("0.5"))
        vs = sensitivity_variants(base)
        expected = {OrbParams(range_minutes=rm, volume_multiplier=vm,
                              stop_fraction=sf)
                    for rm, vm, sf in product(
                        (12, 15, 18),
                        (Decimal("1.2000"), Decimal("1.5"), Decimal("1.8000")),
                        (Decimal("0.4000"), Decimal("0.5"), Decimal("0.6000")))}
        self.assertEqual(len(vs), 27)
        self.assertEqual(set(vs), expected)
        for corner in product((12, 18), (Decimal("1.2000"), Decimal("1.8000")),
                              (Decimal("0.4000"), Decimal("0.6000"))):
            with self.subTest(corner=corner):
                self.assertIn(OrbParams(*corner), vs)


class TestStage2NatrSensitivityJudgement(unittest.TestCase):
    def test_all_81_passing(self):
        # 退行: 81変種すべて合格でも theta_base 付き判定が通らない／名前・kind が変わると赤
        c = judge(natr_entries())
        self.assertIs(c.passed, True)
        self.assertEqual(c.name, STAGE2_NAME)
        self.assertEqual(c.kind, "gate")
        self.assertEqual(c.note, "")

    def test_single_low_pf_fails(self):
        # 退行: 1変種だけ PF<1.10 を見逃して合格にすると赤
        sens = natr_entries()
        key, _ = sens[5]
        sens[5] = (key, metrics(profit_factor=Decimal("1.09")))
        c = judge(sens)
        self.assertIs(c.passed, False)
        self.assertIn(f"theta={key[1]}", c.note)

    def test_single_nonpositive_net_fails(self):
        # 退行: 1変種だけ net<=0 を見逃して合格にすると赤
        sens = natr_entries()
        key, _ = sens[-1]
        sens[-1] = (key, metrics(net_profit=Decimal("0")))
        c = judge(sens)
        self.assertIs(c.passed, False)
        self.assertIn("failing:", c.note)
        self.assertIn(f"theta={key[1]}", c.note)

    def test_pf_none_fails(self):
        # 退行: PF 未定義 (None) の変種を合格扱いにすると赤
        sens = natr_entries()
        sens[0] = (sens[0][0], metrics(profit_factor=None))
        self.assertIs(judge(sens).passed, False)

    def test_missing_one_fails(self):
        # 退行: 81件から1件欠落しても網羅OKにすると赤
        sens = natr_entries()[:-1]
        c = judge(sens)
        self.assertIs(c.passed, False)
        self.assertIn("variant set mismatch", c.note)

    def test_duplicate_fails(self):
        # 退行: 重複エントリを件数照合せずに合格にすると赤
        sens = natr_entries()
        sens.append(sens[10])
        c = judge(sens)
        self.assertIs(c.passed, False)
        self.assertIn("variant set mismatch", c.note)

    def test_extra_variant_fails(self):
        # 退行: 期待集合外の余分な変種を許容すると赤
        sens = natr_entries()
        sens.append(((OrbParams(range_minutes=20), THETA), metrics()))
        self.assertIs(judge(sens).passed, False)

    def test_theta_mismatch_fails(self):
        # 退行: θ だけ違うキー (0.011) を同じ変種とみなすと赤
        sens = natr_entries()
        idx = next(i for i, ((_, t), _) in enumerate(sens)
                   if t == Decimal("0.0120"))
        p = sens[idx][0][0]
        sens[idx] = ((p, Decimal("0.011")), metrics())
        c = judge(sens)
        self.assertIs(c.passed, False)
        self.assertIn("variant set mismatch", c.note)

    def test_wrong_theta_base_vs_entries_fails(self):
        # 退行: 別の θ 中心で作った81件を、判定側の theta_base と照合せず通すと赤
        sens = natr_entries(theta=Decimal("0.020"))
        self.assertIs(judge(sens, theta=THETA).passed, False)

    def test_bare_orb_keys_fail_without_exception(self):
        # 退行: theta_base 付きに素の OrbParams キー27件を渡すと例外で落ちる／合格になると赤
        sens = [(p, metrics()) for p in sensitivity_variants(OrbParams())]
        c = judge(sens)
        self.assertIs(c.passed, False)
        self.assertEqual(c.name, STAGE2_NAME)
        self.assertIn("malformed entries: 27", c.note)

    def test_non_decimal_theta_key_fails_without_exception(self):
        # 退行: θ が Decimal でない・非有限のキーを例外で落とす／受理すると赤
        for bad_theta in (0.010, "0.010", Decimal("NaN"), Decimal("sNaN"),
                          Decimal("Infinity")):
            with self.subTest(theta=bad_theta):
                sens = natr_entries()
                sens[0] = ((sens[0][0][0], bad_theta), metrics())
                c = judge(sens)
                self.assertIs(c.passed, False)
                self.assertIn("malformed entries: 1", c.note)

    def test_malformed_entry_shapes_fail_without_exception(self):
        # 退行: 2要素でないエントリ・指標が LayerMetrics でないエントリで例外になる／受理すると赤
        for bad in ((OrbParams(), THETA, metrics()),
                    ((OrbParams(), THETA),),
                    ((OrbParams(), THETA), "not-metrics"),
                    ((OrbParams(), THETA, "x"), metrics()),
                    None):
            with self.subTest(bad=bad):
                sens = natr_entries()
                sens[0] = bad
                self.assertIs(judge(sens).passed, False)

    def test_base_none_fails(self):
        # 退行: sensitivity_base=None で網羅検証なしに合格を出すと赤
        c = judge(natr_entries(), base=None)
        self.assertIs(c.passed, False)
        self.assertIn("sensitivity_base is required", c.note)

    def test_none_or_empty_fails(self):
        # 退行: theta_base 付きで None／空を「全件合格」と誤認すると赤
        for sens in (None, []):
            with self.subTest(sens=sens):
                c = judge(sens)
                self.assertIs(c.passed, False)
                self.assertEqual(c.name, STAGE2_NAME)
                self.assertEqual(c.kind, "gate")

    def test_invalid_theta_base_raises_regardless_of_input(self):
        # 退行: 不正・退化 theta_base を sensitivity の内容次第で黙って判定すると赤
        good = natr_entries()
        bare = [(p, metrics()) for p in sensitivity_variants(OrbParams())]
        for theta in (Decimal("0.0001"), Decimal("0.00001"), Decimal("0"),
                      Decimal("-0.01"), Decimal("NaN"), 0.010, "0.010"):
            for sens in (None, [], good, bare):
                with self.subTest(theta=theta, n=None if sens is None else len(sens)):
                    with self.assertRaises(ValueError):
                        evaluate_stage2_sensitivity(
                            sens, sensitivity_base=OrbParams(),
                            theta_base=theta)
                    with self.assertRaises(ValueError):
                        evaluate_stage2_sensitivity(
                            sens, sensitivity_base=None, theta_base=theta)


class TestStage2BackwardCompat(unittest.TestCase):
    def test_theta_none_27_passing(self):
        # 退行: theta_base 未指定の従来判定 (27件全合格で True) が変わると赤
        sens = [(p, metrics()) for p in sensitivity_variants(OrbParams())]
        c = evaluate_stage2_sensitivity(sens, sensitivity_base=OrbParams())
        self.assertIs(c.passed, True)
        self.assertEqual(c.name, STAGE2_NAME)
        self.assertEqual(c.kind, "gate")
        explicit = evaluate_stage2_sensitivity(
            sens, sensitivity_base=OrbParams(), theta_base=None)
        self.assertEqual(explicit, c)

    def test_theta_none_missing_fails(self):
        # 退行: theta_base 未指定で欠落を見逃すようになると赤
        sens = [(p, metrics()) for p in sensitivity_variants(OrbParams())][:-1]
        c = evaluate_stage2_sensitivity(sens, sensitivity_base=OrbParams())
        self.assertIs(c.passed, False)
        self.assertIn("variant set mismatch", c.note)

    def test_theta_none_none_and_empty_fail(self):
        # 退行: theta_base 未指定の None／空が fail-closed でなくなると赤
        for sens in (None, []):
            with self.subTest(sens=sens):
                c = evaluate_stage2_sensitivity(sens,
                                                sensitivity_base=OrbParams())
                self.assertIs(c.passed, False)

    def test_theta_none_rejects_81_natr_entries(self):
        # 退行: theta_base 未指定なのに81件の (p, θ) キーを27件判定で合格にすると赤
        sens = natr_entries()
        c = evaluate_stage2_sensitivity(sens, sensitivity_base=OrbParams())
        self.assertIs(c.passed, False)


if __name__ == "__main__":
    unittest.main()
