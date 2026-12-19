import unittest
from decimal import Decimal

from daytrade_bot.tax4_reconciliation import (
    EXPLAINABLE_TAX_VARIANCE, ExecutionSnapshot, reconcile_tax4)

D = Decimal
EXEC = ExecutionSnapshot("e1", "72030", 100, D("1000"))


def run(**over):
    kw = dict(
        expected_positions={}, actual_positions={},
        expected_executions=(EXEC,), actual_executions=(EXEC,),
        pretax_ledger_cash_yen=D("110000"), actual_cash_yen=D("110000"),
        year_to_date_net_pnl_yen=D("10000"),
        unsettled_taxable_profit_yen=D("10000"))
    kw.update(over)
    return reconcile_tax4(**kw)


class TestTax4(unittest.TestCase):
    def test_withholding_shortfall_is_explainable(self):
        # 退行: 源泉徴収相当差を不整合に数えると誤HALTになる
        for actual in ("107968", "107969"):
            r = run(actual_cash_yen=D(actual))
            self.assertFalse(r.halt)
            self.assertEqual(r.inconsistency_increment, 0)
            self.assertEqual(r.cash_classification, EXPLAINABLE_TAX_VARIANCE)
            self.assertEqual(r.tax_band_max_yen, D("2032"))

    def test_cash_decrease_without_ytd_profit_halts(self):
        # 退行: 年初来純益0以下でもバンドを開くと真の現金減少を黙殺する
        r = run(actual_cash_yen=D("109999"),
                year_to_date_net_pnl_yen=D("0"))
        self.assertTrue(r.halt)
        self.assertEqual(r.inconsistency_increment, 1)
        self.assertIsNone(r.cash_classification)

    def test_one_yen_over_band_and_cash_excess_halt(self):
        # 退行: バンド境界を緩める／現金超過を無視すると異常を吸収する
        self.assertTrue(run(actual_cash_yen=D("107967")).halt)
        self.assertTrue(run(actual_cash_yen=D("110001")).halt)

    def test_position_mismatch_halts_even_with_tax_variance(self):
        # 退行: 説明可能な現金差が建玉ずれまで免責してしまう
        r = run(actual_positions={"72030": 100},
                actual_cash_yen=D("107969"))
        self.assertTrue(r.halt)
        self.assertEqual(r.inconsistency_increment, 1)
        self.assertIn("position_mismatch", r.reasons)

    def test_nonzero_fee_and_execution_mismatch_halt(self):
        # 退行: SOR手数料発生や約定単価ずれを税差異として吸収する
        fee = ExecutionSnapshot("e1", "72030", 100, D("1000"), D("1"))
        r = run(actual_executions=(fee,))
        self.assertTrue(r.halt)
        self.assertIn("nonzero_fee", r.reasons)
        other = ExecutionSnapshot("e1", "72030", 100, D("1001"))
        self.assertIn("execution_mismatch",
                      run(actual_executions=(other,)).reasons)

    def test_invalid_inputs_rejected(self):
        # 退行: 非有限値・負の未精算利益・不正税率でバンドが壊れる
        for over in (dict(actual_cash_yen=D("NaN")),
                     dict(unsettled_taxable_profit_yen=D("-1")),
                     dict(tax_rate=D("0")),
                     dict(actual_positions={"72030": -100})):
            with self.assertRaises(ValueError):
                run(**over)


if __name__ == "__main__":
    unittest.main()
