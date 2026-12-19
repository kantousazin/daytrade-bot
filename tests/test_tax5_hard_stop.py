"""TAX-5 二重ガードのテスト。各テストは対応する退行で赤になる。"""
import unittest
from decimal import Decimal

from daytrade_bot.tax5_hard_stop import evaluate_tax5_hard_stop

D = Decimal


def _evaluate(**overrides):
    values = dict(
        pretax_realized_pnl_yen=D("0"),
        pretax_unrealized_pnl_yen=D("0"),
        actual_cash_yen=D("300000"),
        unsettled_settlement_yen=D("0"),
        holdings_market_value_yen=D("0"),
        initial_capital_yen=D("300000"),
    )
    values.update(overrides)
    return evaluate_tax5_hard_stop(**values)


class Tax5HardStopTest(unittest.TestCase):
    def test_year_crossing_actual_loss_triggers(self):
        # 退行: 税引前だけ見ると、前年+20,000円(税4,063円確定)->翌年
        # -31,000円の税引前-11,000円で未達のまま実資金-15,063円を通す。
        verdict = _evaluate(pretax_realized_pnl_yen=D("-11000"),
                            actual_cash_yen=D("284937"))
        self.assertEqual(verdict.actual_net_asset_change_yen, D("-15063"))
        self.assertEqual(verdict.guarded_value_yen, D("-15063"))
        self.assertTrue(verdict.hard_stop_triggered)
        self.assertEqual(
            verdict.reasons,
            ("actual_net_asset_loss_reached_15000_yen",))

    def test_refund_cushion_does_not_delay_pretax_stop(self):
        # 退行: 実純資産だけ見ると、還付クッションで実減-13,000円の
        # あいだ税引前-15,000円到達を見逃す。
        verdict = _evaluate(pretax_realized_pnl_yen=D("-14000"),
                            pretax_unrealized_pnl_yen=D("-1000"),
                            actual_cash_yen=D("287000"))
        self.assertEqual(verdict.pretax_cumulative_pnl_yen, D("-15000"))
        self.assertTrue(verdict.hard_stop_triggered)
        self.assertEqual(
            verdict.reasons,
            ("pretax_cumulative_loss_reached_15000_yen",))

    def test_boundaries_are_inclusive_and_not_early(self):
        # 退行: <= が < へ、または閾値が1円でもずれると赤になる。
        just_above_hard = _evaluate(pretax_realized_pnl_yen=D("-14999"),
                                    actual_cash_yen=D("285001"))
        self.assertFalse(just_above_hard.hard_stop_triggered)
        self.assertTrue(just_above_hard.checkpoint_loss_reached)

        just_above_checkpoint = _evaluate(
            pretax_realized_pnl_yen=D("-7499"), actual_cash_yen=D("292501"))
        self.assertFalse(just_above_checkpoint.checkpoint_loss_reached)
        self.assertEqual(just_above_checkpoint.reasons, ())

        at_checkpoint = _evaluate(pretax_realized_pnl_yen=D("-7500"))
        self.assertTrue(at_checkpoint.checkpoint_loss_reached)
        self.assertFalse(at_checkpoint.hard_stop_triggered)

    def test_actual_net_assets_include_unsettled_and_market_value(self):
        # 退行: 未受渡精算見込(符号付き)か保有評価額を落とすと、
        # 200,000-50,000+142,500-300,000=-7,500円の境界がずれる。
        verdict = _evaluate(actual_cash_yen=D("200000"),
                            unsettled_settlement_yen=D("-50000"),
                            holdings_market_value_yen=D("142500"))
        self.assertEqual(verdict.actual_net_asset_change_yen, D("-7500"))
        self.assertTrue(verdict.checkpoint_loss_reached)
        self.assertEqual(
            verdict.reasons,
            ("actual_net_asset_checkpoint_loss_reached_7500_yen",))

    def test_invalid_inputs_are_rejected(self):
        # 退行: 非有限値・型違い・負の現金/評価額・非正C2を無言で
        # 受けると、min が壊れて停止判定が fail-open になりうる。
        bad = [
            dict(pretax_realized_pnl_yen=D("NaN")),
            dict(pretax_unrealized_pnl_yen=D("Infinity")),
            dict(actual_cash_yen=D("-1")),
            dict(unsettled_settlement_yen=0),
            dict(holdings_market_value_yen=D("-1")),
            dict(initial_capital_yen=D("0")),
            dict(initial_capital_yen=D("-300000")),
        ]
        for overrides in bad:
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    _evaluate(**overrides)


if __name__ == "__main__":
    unittest.main()
