"""TAX-1: 税務規律の導入で G1/G3 の税引前閾値が動いていないことの境界固定。

定数を定数で比較せず、判定関数の境界挙動で固定する。合否は税引前が正
(VERIFY.md ⑬)。実口座・実発注・実データには触れない。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.g1_runner import LayerMetrics, evaluate_g1  # noqa: E402
from daytrade_bot.g3_early_withdrawal import (  # noqa: E402
    G3EarlyWithdrawalState, evaluate_g3_early_withdrawal)
from daytrade_bot.g3_section_a import (  # noqa: E402
    G3DayRecord, G3RoundTrip, evaluate_g3_section_a)
from daytrade_bot.g3_section_b import (  # noqa: E402
    G3BacktestReference, G3MeasuredRoundTrip, evaluate_g3_section_b)

D = Decimal
C2 = D("1000000")


def metrics(**kw):
    v = dict(round_trips=150, net_profit=D("1"), profit_factor=D("1.25"),
             max_drawdown=D("79999"), win_rate=D("0.5"),
             ambiguous_ratio=D("0.15"), trimmed_net_profit=D("1"),
             top_symbol_contribution=D("0.2"),
             net_excluding_top3_days=D("1"))
    v.update(kw)
    return LayerMetrics(**v)


def g1(oos=None, cost2x=None):
    return evaluate_g1(
        capital_c2=C2, oos=metrics() if oos is None else oos,
        oos_cost2x=(metrics(profit_factor=D("1.10"))
                    if cost2x is None else cost2x),
        sensitivity=None,
        oos_open_record={
            "kind": "oos_unseal", "strategy_family": "orb",
            "open_index_total": 1, "open_index_family": 1,
            "opened_at": "2026-12-16T00:00:00+09:00",
            "dataset_digest": "a" * 64, "aux_dataset_digest": "b" * 64,
            "rolls_digest": "c" * 64,
            # EIN-5①: 試行キー3欄は記録の必須欄
            "evaluator_hash": "e", "rule_spec_hash": "r",
            "candidate_id": None},
        evaluator_hash="e", rule_spec_hash="r",
        dataset_digest="a" * 64, aux_dataset_digest="b" * 64,
        rolls_digest="c" * 64)


def check(report, name):
    return next(c for c in report.checks if c.name == name)


class TestG1ThresholdFreeze(unittest.TestCase):
    def test_exact_boundaries_pass(self):
        # 退行: 150往復/PF1.25/DD8%未満/曖昧15%/コスト2倍PF1.10 の境界を
        # 税引後化等で厳しくしたら赤
        self.assertTrue(g1().passed)

    def test_each_gate_just_beyond_boundary_fails(self):
        # 退行: G1定量6項目のいずれかの閾値を緩めたら赤
        cases = [
            ("oos_sample_size", metrics(round_trips=149), None),
            ("oos_profitability", metrics(profit_factor=D("1.249")), None),
            ("oos_drawdown", metrics(max_drawdown=D("80000")), None),
            ("oos_ex_top3_days", metrics(net_excluding_top3_days=D("0")), None),
            ("oos_ambiguous_ratio", metrics(ambiguous_ratio=D("0.1501")), None),
            ("oos_cost2x_resistance", None, metrics(profit_factor=D("1.099"))),
            ("oos_profitability", metrics(net_profit=D("0")), None),
            ("oos_cost2x_resistance", None,
             metrics(profit_factor=D("1.10"), net_profit=D("0"))),
        ]
        for name, oos, cost2x in cases:
            with self.subTest(name=name):
                r = g1(oos=oos, cost2x=cost2x)
                self.assertIs(check(r, name).passed, False)
                self.assertFalse(r.passed)


def early_state(**kw):
    v = dict(operating_days=1, round_trips=1, realized_pnl_yen=D("0"),
             unrealized_pnl_yen=D("0"),
             measured_avg_round_trip_cost_yen=D("100"),
             assumed_avg_round_trip_cost_yen=D("100"),
             profit_factor=D("1.0"), daily_pnl_yen=D("0"),
             daily_loss_limit_yen=D("3000"), monthly_pnl_yen=D("0"),
             monthly_loss_limit_yen=D("10000"))
    v.update(kw)
    return G3EarlyWithdrawalState(**v)


def trips(win):
    pnls = [D(win)] * 10 + [D("-1000")] * 10
    return [G3MeasuredRoundTrip(
        date(2027, 1, 4) + timedelta(days=i), p, D("0"), D("100000"),
        D("0.6") if p > 0 else D("-0.4")) for i, p in enumerate(pnls)]


def section_b(ts, prefix=(), c2="500000"):
    total, curve = D("0"), list(prefix)
    for t in ts:
        total += t.net_pnl_yen
        curve.append(total)
    return evaluate_g3_section_b(ts, curve, D(c2), G3BacktestReference(
        oos_win_rate=D("0.50"), oos_mean_r=D("0.10"),
        assumed_mean_round_trip_cost_yen=D("0"),
        revalidation_net_profit_yen=D("1000"),
        revalidation_profit_factor=D("1.20")))


class TestG3ThresholdFreeze(unittest.TestCase):
    def test_hard_stop_and_checkpoint_boundaries(self):
        # 退行: 15,000円ハードストップや -7,500円/PF0.85 中間判定を動かしたら赤
        self.assertTrue(evaluate_g3_early_withdrawal(
            early_state(realized_pnl_yen=D("-14999"))).new_entries_allowed)
        self.assertTrue(evaluate_g3_early_withdrawal(
            early_state(realized_pnl_yen=D("-15000"))).phase2_terminated)
        self.assertTrue(evaluate_g3_early_withdrawal(early_state(
            round_trips=50, realized_pnl_yen=D("-7500"),
            profit_factor=D("0.85"))).new_entries_allowed)
        self.assertTrue(evaluate_g3_early_withdrawal(early_state(
            round_trips=50, realized_pnl_yen=D("-7499"),
            profit_factor=D("0.849"))).new_entries_allowed)
        stopped = evaluate_g3_early_withdrawal(early_state(
            round_trips=50, realized_pnl_yen=D("-7500"),
            profit_factor=D("0.849")))
        self.assertTrue(stopped.phase2_terminated)
        self.assertEqual(stopped.reasons,
                         ("checkpoint_loss_and_profit_factor",))

    def test_section_b_pf_dd_and_cumulative_boundaries(self):
        # 退行: G3 PF1.15/DD8%未満/累積損失15,000円超 の向きや値を変えたら赤
        # コスト0で期待値フロア(50円)を満たし、対象閾値単独で passed が反転する
        ok = section_b(trips("1150"))
        self.assertTrue(ok.passed, ok.reasons)
        bad_pf = section_b(trips("1149"))
        self.assertFalse(bad_pf.passed)
        self.assertEqual(bad_pf.reasons, ("profit_factor_below_1_15",))
        ts = trips("1150")
        bad_dd = section_b(ts, prefix=(D("40000"), D("0")))
        self.assertFalse(bad_dd.passed)
        self.assertEqual(bad_dd.reasons,
                         ("max_drawdown_not_below_8_percent_of_c2",))
        self.assertTrue(section_b(ts, prefix=(D("39999"), D("0"))).passed)
        self.assertTrue(section_b(ts, prefix=(D("-15000"),),
                                  c2="1000000").passed)
        bad_cum = section_b(ts, prefix=(D("-15001"),), c2="1000000")
        self.assertFalse(bad_cum.passed)
        self.assertEqual(bad_cum.reasons,
                         ("max_cumulative_loss_above_15000_yen",))

def _a_days(n=40):
    return tuple(date(2026, 1, 1) + timedelta(days=i) for i in range(n))


def _a_records(ds, down=12):
    return [G3DayRecord(d, True, i < down) for i, d in enumerate(ds)]


def _b_run(pnls=None, cost="100", invested="100000", **ref_kw):
    vals = [D(p) for p in ([600] * 15 + [-400] * 5 if pnls is None else pnls)]
    ts = [G3MeasuredRoundTrip(
        date(2027, 1, 4) + timedelta(days=i), p, D(cost), D(invested),
        D("0.6") if p > 0 else D("-0.4")) for i, p in enumerate(vals)]
    total, curve = D("0"), []
    for t in ts:
        total += t.net_pnl_yen
        curve.append(total)
    ref_defaults = dict(
        oos_win_rate=D("0.60"), oos_mean_r=D("0.30"),
        assumed_mean_round_trip_cost_yen=D("100"),
        revalidation_net_profit_yen=D("1000"),
        revalidation_profit_factor=D("1.20"))
    ref_defaults.update(ref_kw)
    return evaluate_g3_section_b(
        ts, curve, D("500000"), G3BacktestReference(**ref_defaults))


class TestG3RemainingThresholdFreeze(unittest.TestCase):
    def test_early_withdrawal_checkpoint_trigger_counts(self):
        # 退行: 中間判定の発動閾値（50往復または20営業日）やOR向きが動いたら赤
        below = evaluate_g3_early_withdrawal(early_state(
            operating_days=19, round_trips=49,
            measured_avg_round_trip_cost_yen=D("201")))
        self.assertFalse(below.checkpoint_evaluated)
        self.assertEqual(below.action, "continue")
        self.assertEqual(below.reasons, ())

        at_trips = evaluate_g3_early_withdrawal(early_state(
            operating_days=19, round_trips=50,
            measured_avg_round_trip_cost_yen=D("201")))
        self.assertTrue(at_trips.checkpoint_evaluated)
        self.assertEqual(at_trips.action, "stop_phase2")
        self.assertEqual(at_trips.reasons, ("checkpoint_cost_above_2x_assumed",))

        at_days = evaluate_g3_early_withdrawal(early_state(
            operating_days=20, round_trips=49,
            measured_avg_round_trip_cost_yen=D("201")))
        self.assertTrue(at_days.checkpoint_evaluated)
        self.assertEqual(at_days.action, "stop_phase2")
        self.assertEqual(at_days.reasons, ("checkpoint_cost_above_2x_assumed",))

    def test_early_withdrawal_daily_and_monthly_limit_boundaries(self):
        # 退行: 呼び出し側明示の日次/月次損失上限が税引後縮小されるか等号向きが変わったら赤
        self.assertEqual(evaluate_g3_early_withdrawal(
            early_state(daily_pnl_yen=D("-2999"))).action, "continue")
        d_stop = evaluate_g3_early_withdrawal(
            early_state(daily_pnl_yen=D("-3000")))
        self.assertEqual(d_stop.action, "stop_new_entries_day")
        self.assertEqual(d_stop.reasons, ("daily_loss_limit_reached",))
        self.assertEqual(evaluate_g3_early_withdrawal(
            early_state(monthly_pnl_yen=D("-9999"))).action, "continue")
        m_stop = evaluate_g3_early_withdrawal(
            early_state(monthly_pnl_yen=D("-10000")))
        self.assertEqual(m_stop.action, "stop_new_entries_month")
        self.assertEqual(m_stop.reasons, ("monthly_loss_limit_reached",))

    def test_section_a_isolated_days_39_and_round_trips_99(self):
        # 退行: G3 Aの40営業日以上・100往復以上の閾値緩和または単独不合格の欠落で赤
        ds39 = _a_days(39)
        trips100 = [G3RoundTrip(ds39[i % 39], f"C{i % 10}", D("100"))
                    for i in range(100)]
        v_days = evaluate_g3_section_a(ds39, _a_records(ds39, down=12), trips100)
        self.assertFalse(v_days.passed)
        self.assertEqual(v_days.reasons, ("operating_days_below_40",))

        ds40 = _a_days(40)
        trips99 = [G3RoundTrip(ds40[i % 40], f"C{i % 10}", D("100"))
                   for i in range(99)]
        v_trips = evaluate_g3_section_a(ds40, _a_records(ds40, down=12), trips99)
        self.assertFalse(v_trips.passed)
        self.assertEqual(v_trips.reasons, ("round_trips_below_100",))

    def test_section_a_without_top_symbol_strict_positive_boundary(self):
        # 退行: 最上位1銘柄除外後の累積純益>0が>=0（0許容）へ緩んだら赤
        ds = _a_days(40)
        base = [G3RoundTrip(ds[i % 40], "A", D("100")) for i in range(99)]
        at_zero = evaluate_g3_section_a(
            ds, _a_records(ds), base + [G3RoundTrip(ds[0], "B", D("0"))])
        self.assertIn("net_profit_without_top_symbol_not_positive",
                      at_zero.reasons)
        at_one = evaluate_g3_section_a(
            ds, _a_records(ds), base + [G3RoundTrip(ds[0], "B", D("1"))])
        self.assertNotIn("net_profit_without_top_symbol_not_positive",
                         at_one.reasons)

    def test_section_a_top_3_days_count_and_strict_positive_boundary(self):
        # 退行: 上位3営業日除外の除外日数（3日）または残り純益>0の等号向きが変わったら赤
        ds = _a_days(40)
        top3 = [G3RoundTrip(ds[d], f"C{c}", D("100"))
                for d in range(3) for c in range(10)]  # 上位3日 各+1000円
        zeros = [G3RoundTrip(ds[4 + i % 36], f"C{i % 10}", D("0"))
                 for i in range(69)]

        v_zero = evaluate_g3_section_a(
            ds, _a_records(ds),
            top3 + zeros + [G3RoundTrip(ds[3], "C0", D("0"))])
        self.assertFalse(v_zero.passed)
        self.assertEqual(v_zero.reasons,
                         ("net_profit_without_top_3_days_not_positive",))

        v_one = evaluate_g3_section_a(
            ds, _a_records(ds),
            top3 + zeros + [G3RoundTrip(ds[3], "C0", D("1"))])
        self.assertTrue(v_one.passed, v_one.reasons)
        self.assertEqual(v_one.reasons, ())

    def test_section_b_expectancy_cost_and_5bps_exact_floors(self):
        # 退行: 平均純期待値のコスト1.5倍フロア・5bps絶対下限フロアの倍率または厳密超（>）が緩んだら赤
        at_cost_floor = _b_run(
            [500] * 15 + [-300] * 5, cost="200",
            assumed_mean_round_trip_cost_yen=D("200"))  # mean=300 == floor=300
        self.assertFalse(at_cost_floor.passed)
        self.assertEqual(at_cost_floor.reasons,
                         ("mean_net_expectancy_not_above_floor",))

        above_cost_floor = _b_run(
            [501] + [500] * 14 + [-300] * 5, cost="200",
            assumed_mean_round_trip_cost_yen=D("200"))  # mean=300.05 > 300
        self.assertTrue(above_cost_floor.passed, above_cost_floor.reasons)

        at_bps_floor = _b_run(
            [100] * 15 + [-100] * 5, cost="0",
            assumed_mean_round_trip_cost_yen=D("0"))  # mean=50 == 100000*0.0005
        self.assertFalse(at_bps_floor.passed)
        self.assertEqual(at_bps_floor.reasons,
                         ("mean_net_expectancy_not_above_floor",))

        above_bps_floor = _b_run(
            [101] + [100] * 14 + [-100] * 5, cost="0",
            assumed_mean_round_trip_cost_yen=D("0"))  # mean=50.05 > 50
        self.assertTrue(above_bps_floor.passed, above_bps_floor.reasons)

    def test_section_b_trimmed_mean_zero_and_ceil_5pct_count(self):
        # 退行: 上位ceil(5%)除外の比率・切り上げ向き（n=20で1件/n=21で2件）またはトリム平均>0が変わったら赤
        trim_zero_n20 = _b_run([5000] + [250] * 14 + [-700] * 5)  # 残り19件合計=0
        self.assertFalse(trim_zero_n20.passed)
        self.assertEqual(trim_zero_n20.reasons, ("trimmed_mean_not_positive",))

        trim_pos_n20 = _b_run([5000, 251] + [250] * 13 + [-700] * 5)  # 1件除外で合計+1
        self.assertTrue(trim_pos_n20.passed, trim_pos_n20.reasons)

        trim_ceil_n21 = _b_run([3000, 3000] + [250] * 14 + [-700] * 5)  # ceil(1.05)=2件除外で合計0
        self.assertFalse(trim_ceil_n21.passed)
        self.assertEqual(trim_ceil_n21.reasons, ("trimmed_mean_not_positive",))

    def test_section_b_oos_divergence_exact_boundaries(self):
        # 退行: OOS乖離3閾値（勝率-8.0%pt/平均損益-0.15R/平均往復コスト1.5倍）の数値または等号向きが動いたら赤
        self.assertTrue(_b_run(oos_win_rate=D("0.83")).passed)  # 実測0.75 == 0.83-0.08
        w_bad = _b_run(oos_win_rate=D("0.8301"))
        self.assertFalse(w_bad.passed)
        self.assertEqual(w_bad.reasons, ("win_rate_more_than_8pt_below_oos",))

        self.assertTrue(_b_run(oos_mean_r=D("0.50")).passed)  # 実測0.35 == 0.50-0.15
        r_bad = _b_run(oos_mean_r=D("0.5001"))
        self.assertFalse(r_bad.passed)
        self.assertEqual(r_bad.reasons, ("mean_r_more_than_0_15_below_oos",))

        self.assertTrue(_b_run(
            cost="150", assumed_mean_round_trip_cost_yen=D("100")).passed)  # 150 == 100*1.5
        c_bad = _b_run(cost="150.01", assumed_mean_round_trip_cost_yen=D("100"))
        self.assertFalse(c_bad.passed)
        self.assertEqual(c_bad.reasons, ("mean_cost_above_1_5x_assumed",))

    def test_section_b_revalidation_profit_and_pf_exact_boundaries(self):
        # 退行: 再検証OOSの純益>0またはPF>=1.15の片条件欠落・数値変更・等号向き変更で赤
        self.assertTrue(_b_run(
            revalidation_net_profit_yen=D("1"),
            revalidation_profit_factor=D("1.15")).passed)

        zero_profit = _b_run(
            revalidation_net_profit_yen=D("0"),
            revalidation_profit_factor=D("1.15"))
        self.assertFalse(zero_profit.passed)
        self.assertEqual(zero_profit.reasons, ("backtester_revalidation_failed",))

        low_pf = _b_run(
            revalidation_net_profit_yen=D("1"),
            revalidation_profit_factor=D("1.149"))
        self.assertFalse(low_pf.passed)
        self.assertEqual(low_pf.reasons, ("backtester_revalidation_failed",))

if __name__ == "__main__":
    unittest.main()
