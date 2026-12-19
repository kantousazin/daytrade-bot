import sys, unittest
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.phase3_steps import (
    Phase3StepState, evaluate_phase3_step, phase3_step_limits)

D = Decimal


def state(**kw):
    v = dict(c3_yen=D("2000000"), two_hundred_share_equiv_yen=D("300000"),
             g3_avg_round_trip_cost_yen=D("100"), g3_passed=True,
             current_step="step_3_1", business_days=20, round_trips=30,
             measured_avg_round_trip_cost_yen=D("130"),
             mean_net_expectancy_yen=D("1"), health_errors=0,
             fatal_fault=False, monthly_pnl_yen=D("0"),
             monthly_loss_limit_yen=D("50000"))
    v.update(kw); return Phase3StepState(**v)


def ev(**kw):
    return evaluate_phase3_step(state(**kw))


def limits(step, c3="2000000", eq="300000", g3=True):
    return phase3_step_limits(step, c3_yen=D(c3),
                              two_hundred_share_equiv_yen=D(eq), g3_passed=g3)


class TestPhase3Limits(unittest.TestCase):
    def test_step_3_1_frame_max_of_equiv_and_quarter(self):
        # 退行検知: max を min にする/C3/4 以外の割合/200株相当を無視すると赤
        self.assertEqual(limits("step_3_1", eq="600000").operating_frame_yen,
                         D("600000"))
        self.assertEqual(limits("step_3_1", eq="300000").operating_frame_yen,
                         D("500000"))

    def test_frames_and_risk_caps_exact(self):
        # 退行検知: 3-2 リスクを本則のままにする/3-1 に上限を捏造/3-3 割合ずれで赤
        l1, l2, l3 = (limits(s, c3="1000001")
                      for s in ("step_3_1", "step_3_2", "step_3_3"))
        self.assertIsNone(l1.per_trade_risk_cap_yen)
        self.assertIsNone(l1.principal_cap_1_5pct_yen)
        self.assertEqual(l2.operating_frame_yen, D("500000.5"))
        self.assertEqual(l2.per_trade_risk_cap_yen, D("2500.0025"))
        self.assertIsNone(l2.principal_cap_5pct_yen)
        self.assertEqual(l3.operating_frame_yen, D("1000001"))
        self.assertEqual((l3.per_trade_risk_cap_yen, l3.principal_cap_1_5pct_yen,
                          l3.principal_cap_5pct_yen),
                         (D("5000.005"), D("15000.015"), D("50000.05")))

    def test_limits_fail_closed(self):
        # 退行検知: G3 未合格で枠を出す/C3 非正や未知ステップを通すと赤
        for kw in (dict(g3=False), dict(c3="0"), dict(eq="-1")):
            with self.assertRaises(ValueError):
                limits("step_3_1", **kw)
        with self.assertRaises(ValueError):
            limits("step_4")
        with self.assertRaises(ValueError):
            phase3_step_limits("step_3_1", c3_yen=1000000,
                               two_hundred_share_equiv_yen=D("1"),
                               g3_passed=True)


class TestPhase3Evaluate(unittest.TestCase):
    def test_exact_boundary_advances_both_steps(self):
        # 退行検知: 20/30・1.3x/1.5x ちょうどを不合格にすると赤
        v = ev()
        self.assertEqual((v.action, v.target_step), ("advance", "step_3_2"))
        v = ev(current_step="step_3_2", measured_avg_round_trip_cost_yen=D("150"))
        self.assertEqual((v.action, v.target_step), ("advance", "step_3_3"))

    def test_sample_short_stays(self):
        # 退行検知: 19日/29往復で前進すると赤
        v = ev(business_days=19, round_trips=29)
        self.assertEqual(v.action, "stay")
        self.assertEqual(v.reasons, ("business_days_below_20",
                                     "round_trips_below_30"))

    def test_mean_zero_and_health_error_stay(self):
        # 退行検知: 期待値0で前進/健全性エラーで HALT・ロールバックすると赤
        self.assertEqual(ev(mean_net_expectancy_yen=D("0")).reasons,
                         ("mean_net_expectancy_not_positive",))
        v = ev(health_errors=1)
        self.assertEqual((v.action, v.reasons), ("stay", ("health_errors_present",)))

    def test_missing_evidence_stays_with_reasons(self):
        # 退行検知: 証拠欠落を合格扱い、または理由を落とすと赤
        v = ev(measured_avg_round_trip_cost_yen=None, mean_net_expectancy_yen=None)
        self.assertEqual(v.action, "stay")
        self.assertEqual(v.reasons, ("measured_cost_missing",
                                     "mean_net_expectancy_missing"))

    def test_cost_over_multiple_rolls_back_even_before_sample(self):
        # 退行検知: 超過を見逃す/サンプル未達でロールバックしない/先が誤ると赤
        v = ev(business_days=3, round_trips=5,
               measured_avg_round_trip_cost_yen=D("130.01"))
        self.assertEqual((v.action, v.target_step), ("rollback", "pre_step_3_1"))
        v = ev(current_step="step_3_2", measured_avg_round_trip_cost_yen=D("150.01"))
        self.assertEqual((v.action, v.target_step), ("rollback", "step_3_1"))
        # 3-1 の 1.3x 超でも 3-2 では 1.5x 以内なので前進（倍率取り違えで赤）
        self.assertEqual(ev(current_step="step_3_2",
                            measured_avg_round_trip_cost_yen=D("140")).action,
                         "advance")

    def test_halt_fatal_and_monthly_boundary(self):
        # 退行検知: 致命障害を見逃す/上限ちょうどで HALT/超過で HALT しないと赤
        self.assertEqual(ev(fatal_fault=True).reasons, ("fatal_fault",))
        self.assertTrue(ev(monthly_pnl_yen=D("-50000.01")).halted)
        self.assertEqual(ev(monthly_pnl_yen=D("-50000")).action, "advance")

    def test_halt_precedes_rollback_and_advance(self):
        # 退行検知: HALT よりロールバック/前進を優先すると赤
        v = ev(fatal_fault=True, monthly_pnl_yen=D("-60000"),
               measured_avg_round_trip_cost_yen=D("999"))
        self.assertEqual((v.action, v.target_step), ("halt", None))
        self.assertEqual(v.reasons, ("fatal_fault", "monthly_loss_limit_exceeded"))

    def test_g3_not_passed_blocked(self):
        # 退行検知: G3 未合格で前進・ロールバック・stay を返すと赤
        v = ev(g3_passed=False, fatal_fault=True)
        self.assertEqual((v.action, v.target_step, v.reasons),
                         ("blocked", None, ("g3_not_passed",)))

    def test_g3_avg_cost_zero(self):
        # 退行検知: G3 平均0で正コストを以内扱い、または0を超過扱いすると赤
        self.assertEqual(ev(g3_avg_round_trip_cost_yen=D("0"),
                            measured_avg_round_trip_cost_yen=D("0.01")).action,
                         "rollback")
        self.assertEqual(ev(g3_avg_round_trip_cost_yen=D("0"),
                            measured_avg_round_trip_cost_yen=D("0")).action,
                         "advance")

    def test_invalid_inputs_fail_closed(self):
        # 退行検知: bool/負の件数・非正C3・未知/3-3ステップ・0往復で証拠ありを通すと赤
        bad = (dict(round_trips=True), dict(health_errors=-1),
               dict(business_days=False), dict(c3_yen=D("0")),
               dict(c3_yen=D("NaN")), dict(monthly_loss_limit_yen=D("0")),
               dict(current_step="step_3_3"), dict(current_step="x"),
               dict(fatal_fault=0), dict(round_trips=0),
               dict(round_trips=0, measured_avg_round_trip_cost_yen=None),
               dict(monthly_pnl_yen=0.0))
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                state(**kw)
        with self.assertRaises(ValueError):
            evaluate_phase3_step(object())


if __name__ == "__main__":
    unittest.main()
