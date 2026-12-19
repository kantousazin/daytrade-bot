"""SC-1: alpha_stop 安定性レポートと Pmax 維持監査のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
前提: C2=1,000,000 / k=6 / Npos=2 → R_trade=min(5000, 2500)=2500, 資金上限=1e6/(100*2)=5000。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import G1MathConfig, lock_sizing_from_is  # noqa: E402
from daytrade_bot.sc1_alpha_stop import (  # noqa: E402
    ALPHA_STOP_DEFINITION, StopRatioObservation, alpha_stop_stability_report,
    audit_pmax_maintenance, effective_stop_ratio, percentile_nearest_rank,
    summarize_ratios,
)

D = Decimal
CFG = G1MathConfig(capital_c2=D("1000000"))
TRAIN_DAY = date(2025, 1, 6)
VAL_DAY = date(2025, 6, 2)
OOS_DAY = date(2026, 3, 2)


def obs(day, stop, entry="1000", mret=None):
    return StopRatioObservation(trading_date=day, entry_price=D(entry),
                                stop_price=D(str(stop)),
                                monthly_return=None if mret is None else D(str(mret)))


def layers(**extra):
    m = {TRAIN_DAY: "is_train", VAL_DAY: "is_validation"}
    m.update(extra)
    return m


class RatioTests(unittest.TestCase):
    def test_ratio_hand_calc(self):
        # 退行: 分子をストップ価格や entry+stop にする等、定義 (entry-stop)/entry が崩れると赤
        self.assertEqual(effective_stop_ratio(D("1000"), D("985")), D("0.015"))
        self.assertEqual(obs(TRAIN_DAY, 985).ratio, D("0.015"))
        self.assertIn("entry_price - stop_price", ALPHA_STOP_DEFINITION)

    def test_invalid_stop_at_or_above_entry_rejected(self):
        # 退行: 幅0/負のストップを通して alpha<=0 (Pmax 発散・符号反転) を許すと赤
        with self.assertRaises(ValueError):
            effective_stop_ratio(D("1000"), D("1000"))
        with self.assertRaises(ValueError):
            obs(TRAIN_DAY, 1001)
        with self.assertRaises(ValueError):
            obs(TRAIN_DAY, 0)

    def test_non_finite_and_float_and_datetime_rejected(self):
        # 退行: NaN/float/datetime を黙って受けて検証を素通りさせると赤
        with self.assertRaises(ValueError):
            effective_stop_ratio(D("NaN"), D("990"))
        with self.assertRaises(TypeError):
            effective_stop_ratio(1000.0, D("990"))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            StopRatioObservation(trading_date=datetime(2025, 1, 6), entry_price=D("1000"),
                                 stop_price=D("990"))
        with self.assertRaises(ValueError):
            obs(TRAIN_DAY, 990, mret="Infinity")

    def test_regime_classification(self):
        # 退行: 月次リターンの符号→レジーム対応 (0=flat, None=unknown) が崩れると赤
        self.assertEqual(obs(TRAIN_DAY, 990, mret="0.01").regime, "up")
        self.assertEqual(obs(TRAIN_DAY, 990, mret="-0.01").regime, "down")
        self.assertEqual(obs(TRAIN_DAY, 990, mret="0").regime, "flat")
        self.assertEqual(obs(TRAIN_DAY, 990).regime, "unknown")


class PercentileTests(unittest.TestCase):
    def test_p75_matches_lock_sizing_from_is(self):
        # 退行: nearest-rank の丸め (ceil) が replay の p75 規約とずれると赤
        for n in range(1, 13):
            series = [D(i) / D(1000) for i in range(n, 0, -1)]  # 未ソートで渡す
            self.assertEqual(percentile_nearest_rank(series, D("0.75")),
                             lock_sizing_from_is(series, CFG).alpha_stop_p75, f"n={n}")

    def test_percentile_empty_and_bad_q_rejected(self):
        # 退行: 空系列に値を捏造する / q 範囲外を受けると赤
        with self.assertRaises(ValueError):
            percentile_nearest_rank([], D("0.75"))
        with self.assertRaises(ValueError):
            percentile_nearest_rank([D("1")], D("0"))
        with self.assertRaises(ValueError):
            percentile_nearest_rank([D("1")], D("1.1"))

    def test_summarize_empty_is_none(self):
        # 退行: n=0 の要約で 0 等の値を捏造すると赤
        s = summarize_ratios([])
        self.assertEqual((s.n, s.p50, s.p75, s.p90), (0, None, None, None))


class ReportTests(unittest.TestCase):
    def test_oos_date_rejected(self):
        # 退行: locked_oos の日付を IS 集計に混ぜて Locked OOS を参照すると赤
        o = [obs(TRAIN_DAY, 990), obs(VAL_DAY, 990), obs(OOS_DAY, 990)]
        with self.assertRaises(ValueError):
            alpha_stop_stability_report(o, layers(**{}) | {OOS_DAY: "locked_oos"}, CFG)
        with self.assertRaises(ValueError):
            alpha_stop_stability_report(o, layers() | {OOS_DAY: "something_else"}, CFG)

    def test_missing_layer_rejected(self):
        # 退行: 層未定義の日付を黙って捨てる/既定層に入れると赤
        o = [obs(TRAIN_DAY, 990), obs(VAL_DAY, 990), obs(date(2025, 2, 3), 990)]
        with self.assertRaises(ValueError):
            alpha_stop_stability_report(o, layers(), CFG)

    def test_lock_is_max_of_layer_p75s(self):
        # 退行: alpha_lock を結合系列の p75 や min にすると赤 (結合 p75=0.04, 正解=0.06)
        train = [obs(TRAIN_DAY, s) for s in (990, 980, 970, 960)]  # .01..04 → p75=.03
        val = [obs(VAL_DAY, s) for s in (950, 940)]                # .05,.06 → p75=.06
        r = alpha_stop_stability_report(train + val, layers(), CFG)
        self.assertEqual(r.status, "locked")
        self.assertIsNone(r.reason)
        self.assertEqual(r.train.p75, D("0.03"))
        self.assertEqual(r.validation.p75, D("0.06"))
        self.assertEqual(r.alpha_lock, D("0.06"))
        self.assertEqual(r.overall.n, 6)
        self.assertEqual(r.overall.p75, D("0.05"))
        self.assertNotEqual(r.alpha_lock, r.overall.p75)
        self.assertEqual(r.p_max, D("2500") / (D("100") * D("0.06")))
        self.assertEqual(r.by_layer_regime["train:unknown"].n, 4)
        self.assertEqual(r.by_layer_regime["validation:up"].n, 0)

    def test_pmax_formula_hand_calc(self):
        # 退行: Pmax 式 min(R/(100a), C2/(100Npos)) の項/係数が崩れると赤
        r = alpha_stop_stability_report([obs(TRAIN_DAY, 990), obs(VAL_DAY, 990)], layers(), CFG)
        self.assertEqual(r.alpha_lock, D("0.01"))
        self.assertEqual(r.p_max, D("2500"))           # 2500/(100*0.01)=2500 < 5000
        r2 = alpha_stop_stability_report([obs(TRAIN_DAY, 996), obs(VAL_DAY, 996)], layers(), CFG)
        self.assertEqual(r2.p_max, D("5000"))          # 2500/0.4=6250 → 資金上限 5000 が効く

    def test_stress_uses_down_regime_only(self):
        # 退行: ストレス alpha に up/flat/unknown の観測を混ぜると赤
        o = [obs(TRAIN_DAY, 990, mret="0.02"), obs(TRAIN_DAY, 900, mret="0.02"),
             obs(TRAIN_DAY, 980, mret="-0.03"), obs(VAL_DAY, 960, mret="-0.01"),
             obs(VAL_DAY, 800), obs(VAL_DAY, 850, mret="0")]
        r = alpha_stop_stability_report(o, layers(), CFG)
        self.assertEqual(r.by_regime["down"].n, 2)
        self.assertEqual(r.stress_alpha, D("0.04"))    # down={.02,.04} → rank ceil(1.5)=2
        self.assertEqual(r.stress_p_max, D("2500") / (D("100") * D("0.04")))
        self.assertEqual(r.by_regime["up"].n, 2)
        self.assertEqual(r.by_regime["flat"].n, 1)
        self.assertEqual(r.by_regime["unknown"].n, 1)

    def test_no_down_regime_gives_none_stress(self):
        # 退行: down 観測0件で stress 値を捏造すると赤
        r = alpha_stop_stability_report([obs(TRAIN_DAY, 990, mret="0.01"), obs(VAL_DAY, 990)],
                                        layers(), CFG)
        self.assertIsNone(r.stress_alpha)
        self.assertIsNone(r.stress_p_max)

    def test_empty_validation_not_evaluated(self):
        # 退行: 片層が空なのに train だけで alpha/Pmax をロックすると赤
        r = alpha_stop_stability_report([obs(TRAIN_DAY, 990)], layers(), CFG)
        self.assertEqual(r.status, "not_evaluated")
        self.assertIsNone(r.alpha_lock)
        self.assertIsNone(r.p_max)
        self.assertIn("is_validation", r.reason)
        self.assertEqual(r.validation.n, 0)
        self.assertIsNone(r.validation.p75)


class AuditTests(unittest.TestCase):
    def test_counts_and_boundary_at_20(self):
        # 退行: <= Pmax の境界 (等号) や min_count=20 ちょうどの合否が崩れると赤
        at_20 = [D("1000")] * 19 + [D("2500")] + [D("2501")] * 5   # <=2500 が 20
        at_19 = [D("1000")] * 19 + [D("2501")] * 5                 # <=2500 が 19
        a = audit_pmax_maintenance({"2025-02": at_20, "2025-01": at_20}, D("2500"))
        self.assertEqual(a.status, "evaluated")
        self.assertEqual([m.month for m in a.per_month], ["2025-01", "2025-02"])
        self.assertEqual((a.per_month[0].total, a.per_month[0].count_pmax), (25, 20))
        self.assertEqual(a.min_count_pmax, 20)
        self.assertTrue(a.passes)
        self.assertIsNone(a.stress_passes)
        self.assertIsNone(a.per_month[0].count_stress)
        b = audit_pmax_maintenance({"2025-01": at_20, "2025-02": at_19}, D("2500"))
        self.assertEqual(b.min_count_pmax, 19)
        self.assertFalse(b.passes)

    def test_stress_counts(self):
        # 退行: stress_p_max の件数を p_max で数える/合否を混同すると赤
        prices = [D("500")] * 20 + [D("2000")] * 10
        a = audit_pmax_maintenance({"2025-01": prices}, D("2500"), stress_p_max=D("600"))
        self.assertEqual(a.per_month[0].count_pmax, 30)
        self.assertEqual(a.per_month[0].count_stress, 20)
        self.assertTrue(a.stress_passes)
        b = audit_pmax_maintenance({"2025-01": prices}, D("2500"), stress_p_max=D("400"))
        self.assertTrue(b.passes)
        self.assertFalse(b.stress_passes)

    def test_empty_audit_not_evaluated(self):
        # 退行: 監査対象0か月で passes=True を捏造すると赤
        a = audit_pmax_maintenance({}, D("2500"), stress_p_max=D("1000"))
        self.assertEqual(a.status, "not_evaluated")
        self.assertIsNone(a.passes)
        self.assertIsNone(a.stress_passes)
        self.assertIsNone(a.min_count_pmax)
        self.assertEqual(a.per_month, ())

    def test_float_price_and_bad_month_rejected(self):
        # 退行: float 価格や 'YYYY-MM' 以外のキー/非有限価格を黙って受けると赤
        with self.assertRaises(TypeError):
            audit_pmax_maintenance({"2025-01": [1000.0]}, D("2500"))  # type: ignore[list-item]
        with self.assertRaises(ValueError):
            audit_pmax_maintenance({"2025-1": [D("1000")]}, D("2500"))
        with self.assertRaises(ValueError):
            audit_pmax_maintenance({"2025-13": [D("1000")]}, D("2500"))
        with self.assertRaises(ValueError):
            audit_pmax_maintenance({"2025-01": [D("NaN")]}, D("2500"))
        a = audit_pmax_maintenance({"2025-01": [1000] * 20}, D("2500"))  # int は許容
        self.assertTrue(a.passes)


if __name__ == "__main__":
    unittest.main()
