import sys, unittest
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.g3_early_withdrawal import (
    G3EarlyWithdrawalState, evaluate_g3_early_withdrawal)

D = Decimal

def state(**kw):
    v = dict(operating_days=1, round_trips=1, realized_pnl_yen=D("0"),
             unrealized_pnl_yen=D("0"),
             measured_avg_round_trip_cost_yen=D("100"),
             assumed_avg_round_trip_cost_yen=D("100"),
             profit_factor=D("1.0"), daily_pnl_yen=D("0"),
             daily_loss_limit_yen=D("3000"), monthly_pnl_yen=D("0"),
             monthly_loss_limit_yen=D("10000"))
    v.update(kw); return G3EarlyWithdrawalState(**v)

class TestG3EarlyWithdrawal(unittest.TestCase):
    def test_hard_stop_includes_unrealized_boundary(self):
        # 退行検知: 評価損を除く/15,000円ちょうどを通すと赤
        v = evaluate_g3_early_withdrawal(state(
            realized_pnl_yen=D("-14000"), unrealized_pnl_yen=D("-1000")))
        self.assertTrue(v.phase2_terminated)
        self.assertIn("cumulative_loss_reached_15000_yen", v.reasons)
        self.assertTrue(evaluate_g3_early_withdrawal(
            state(realized_pnl_yen=D("-14999"))).new_entries_allowed)

    def test_checkpoint_cost_strictly_above_2x(self):
        # 退行検知: 2.0倍ちょうどで停止、または超過を通すと赤
        ok = evaluate_g3_early_withdrawal(state(
            round_trips=50, measured_avg_round_trip_cost_yen=D("200")))
        self.assertTrue(ok.checkpoint_evaluated); self.assertTrue(ok.new_entries_allowed)
        bad = evaluate_g3_early_withdrawal(state(
            operating_days=20, measured_avg_round_trip_cost_yen=D("200.01")))
        self.assertTrue(bad.phase2_terminated)

    def test_checkpoint_loss_requires_pf_below_085(self):
        # 退行検知: -7,500円/PF0.85境界や片条件だけで停止すると赤
        self.assertTrue(evaluate_g3_early_withdrawal(state(
            round_trips=50, realized_pnl_yen=D("-7500"),
            profit_factor=D("0.85"))).new_entries_allowed)
        self.assertTrue(evaluate_g3_early_withdrawal(state(
            round_trips=50, realized_pnl_yen=D("-7500"),
            profit_factor=D("0.849"))).phase2_terminated)
        self.assertTrue(evaluate_g3_early_withdrawal(state(
            round_trips=50, realized_pnl_yen=D("-7499"),
            profit_factor=D("0"))).new_entries_allowed)

    def test_passed_checkpoint_not_reapplied_but_hard_stop_is(self):
        # 退行検知: 通過済み中間判定の再適用、またはハードストップ免除で赤
        v = evaluate_g3_early_withdrawal(state(
            operating_days=40, round_trips=100, checkpoint_already_passed=True,
            measured_avg_round_trip_cost_yen=D("999")))
        self.assertFalse(v.checkpoint_evaluated); self.assertTrue(v.new_entries_allowed)
        self.assertTrue(evaluate_g3_early_withdrawal(state(
            checkpoint_already_passed=True,
            realized_pnl_yen=D("-15000"))).phase2_terminated)

    def test_daily_monthly_limits_and_precedence(self):
        # 退行検知: 上限ちょうどを通す/月次停止を日次に落とすと赤
        self.assertEqual(evaluate_g3_early_withdrawal(
            state(daily_pnl_yen=D("-3000"))).action, "stop_new_entries_day")
        v = evaluate_g3_early_withdrawal(state(
            daily_pnl_yen=D("-3000"), monthly_pnl_yen=D("-10000")))
        self.assertEqual(v.action, "stop_new_entries_month")
        self.assertEqual(len(v.reasons), 2)

    def test_missing_evidence_fail_closed_only_when_needed(self):
        # 退行検知: 必要証拠の欠落を合格扱い、または無取引に捏造要求で赤
        with self.assertRaises(ValueError):
            evaluate_g3_early_withdrawal(state(
                round_trips=50, measured_avg_round_trip_cost_yen=None))
        with self.assertRaises(ValueError):
            evaluate_g3_early_withdrawal(state(
                round_trips=50, realized_pnl_yen=D("-7500"), profit_factor=None))
        self.assertTrue(evaluate_g3_early_withdrawal(state(
            operating_days=20, round_trips=0,
            measured_avg_round_trip_cost_yen=None,
            profit_factor=None)).new_entries_allowed)

    def test_checkpoint_all_wins_infinity_profit_factor(self):
        # 退行検知: 全勝PF=+Infinityを拒否、または-Infinity/NaNまで通すと赤
        v = evaluate_g3_early_withdrawal(state(
            round_trips=50, realized_pnl_yen=D("500"),
            unrealized_pnl_yen=D("-8000"), profit_factor=D("Infinity")))
        self.assertEqual(v.action, "continue")
        for bad in (D("-Infinity"), D("NaN")):
            with self.assertRaises(ValueError):
                state(profit_factor=bad)

    def test_invalid_inputs(self):
        # 退行検知: bool件数・非有限・非正上限を受けると赤
        for kw in (dict(round_trips=True), dict(realized_pnl_yen=D("NaN")),
                   dict(daily_loss_limit_yen=D("0")),
                   dict(assumed_avg_round_trip_cost_yen=D("0"))):
            with self.assertRaises(ValueError): state(**kw)

if __name__ == "__main__":
    unittest.main()
