import unittest
from datetime import date, timedelta
from decimal import Decimal

from daytrade_bot.g3_section_b import (
    G3BacktestReference, G3MeasuredRoundTrip, evaluate_g3_section_b)

D = Decimal
BASE = date(2027, 1, 4)


def trips(pnls=None, cost="100", invested="100000"):
    pnls = pnls if pnls is not None else [600] * 15 + [-400] * 5
    return [G3MeasuredRoundTrip(
        BASE + timedelta(days=i), D(p), D(cost), D(invested),
        D("0.6") if p > 0 else D("-0.4")) for i, p in enumerate(pnls)]


def curve(ts, extra=()):
    out, total = list(extra), D("0")
    for t in ts:
        total += t.net_pnl_yen
        out.append(total)
    return out


def ref(**kw):
    values = dict(oos_win_rate=D("0.60"), oos_mean_r=D("0.30"),
                  assumed_mean_round_trip_cost_yen=D("100"),
                  revalidation_net_profit_yen=D("1000"),
                  revalidation_profit_factor=D("1.20"))
    values.update(kw)
    return G3BacktestReference(**values)


def run(ts=None, observations=None, c2="500000", reference=None):
    ts = trips() if ts is None else ts
    return evaluate_g3_section_b(
        ts, curve(ts) if observations is None else observations,
        D(c2), ref() if reference is None else reference)


class TestG3SectionB(unittest.TestCase):
    def test_passing_baseline(self):
        # 退行検知: 全条件を満たす実測を誤って落とす
        v = run()
        self.assertTrue(v.passed, v.reasons)
        self.assertEqual(v.expectancy_floor_yen, D("150"))

    def test_expectancy_must_strictly_exceed_cost_floor(self):
        # 退行検知: コスト1.5倍ちょうど（上回っていない）を合格にする
        ts = trips(cost="200")  # floor 300 < mean 350 は合格側
        self.assertTrue(run(ts, reference=ref(
            assumed_mean_round_trip_cost_yen=D("200"))).passed)
        ts = trips([400] * 15 + [-100] * 5, cost="200")  # mean 275 <= 300
        v = run(ts, reference=ref(assumed_mean_round_trip_cost_yen=D("200")))
        self.assertIn("mean_net_expectancy_not_above_floor", v.reasons)

    def test_five_bps_absolute_floor_when_cost_tiny(self):
        # 退行検知: 手数料0でコスト極小のとき5bpsフロアを忘れる
        ts = trips([60] * 15 + [-20] * 5, cost="0", invested="100000")
        v = run(ts, reference=ref(assumed_mean_round_trip_cost_yen=D("0")))
        self.assertEqual(v.expectancy_floor_yen, D("50.0000"))
        self.assertIn("mean_net_expectancy_not_above_floor", v.reasons)

    def test_trim_and_profit_factor(self):
        # 退行検知: 上位5%の1件に依存した成績／PF<1.15を通す
        ts = trips([100000] + [100] * 10 + [-500] * 9)
        self.assertIn("trimmed_mean_not_positive", run(ts).reasons)
        ts = trips([500] * 10 + [-500] * 10)
        self.assertIn("profit_factor_below_1_15", run(ts).reasons)

    def test_drawdown_uses_unrealized_observations_and_strict_8pct(self):
        # 退行検知: 評価損の谷を無視する／DD=C2の8%ちょうどを通す
        ts = trips()
        obs = [D("-40000")] + curve(ts)
        v = run(ts, observations=obs)  # DD 40000 = 500000の8%
        self.assertIn("max_drawdown_not_below_8_percent_of_c2", v.reasons)
        self.assertIn("max_cumulative_loss_above_15000_yen", v.reasons)
        v = run(ts, observations=[D("-15000")] + curve(ts), c2="1000000")
        self.assertNotIn("max_cumulative_loss_above_15000_yen", v.reasons)

    def test_prediction_divergence_three_conditions(self):
        # 退行検知: 勝率-8pt／R-0.15／コスト1.5倍のいずれかを見落とす
        v = run(reference=ref(oos_win_rate=D("0.90")))
        self.assertIn("win_rate_more_than_8pt_below_oos", v.reasons)
        v = run(reference=ref(oos_mean_r=D("0.60")))
        self.assertIn("mean_r_more_than_0_15_below_oos", v.reasons)
        v = run(reference=ref(assumed_mean_round_trip_cost_yen=D("50")))
        self.assertIn("mean_cost_above_1_5x_assumed", v.reasons)

    def test_revalidation_missing_or_failed_never_passes(self):
        # 退行検知: 再検証未実施を合格扱いにする
        v = run(reference=ref(revalidation_net_profit_yen=None,
                              revalidation_profit_factor=None))
        self.assertIn("backtester_revalidation_evidence_missing", v.reasons)
        v = run(reference=ref(revalidation_profit_factor=D("1.14")))
        self.assertIn("backtester_revalidation_failed", v.reasons)

    def test_fail_closed_inputs(self):
        # 退行検知: 観測末尾と往復合計の不一致・時系列逆転を黙って判定する
        ts = trips()
        with self.assertRaises(ValueError):
            run(ts, observations=curve(ts)[:-1] + [D("1")])
        with self.assertRaises(ValueError):
            run(list(reversed(ts)))
        with self.assertRaises(ValueError):
            run(c2="0")


if __name__ == "__main__":
    unittest.main()
