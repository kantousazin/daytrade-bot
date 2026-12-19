"""TAX-3 片側保守税拘束バッファの境界固定。実口座・実発注には触れない。"""
from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot.tax3_buying_power import (  # noqa: E402
    ConservativePendingTaxBuffer)

D = Decimal


class TestTax3BuyingPower(unittest.TestCase):
    def test_today_profit_immediately_binds_ceil_withholding(self):
        # 退行: 当日+10,000円への拘束を落とす／切り捨てて2,031円にすると赤
        buffer = ConservativePendingTaxBuffer()
        before = buffer.effective_buying_power(
            api_buying_power_yen=D("100000"),
            pessimistic_ledger_cash_yen=D("100000"))
        self.assertEqual(buffer.record_realized_pnl(D("10000")), D("2032"))
        after = buffer.effective_buying_power(
            api_buying_power_yen=D("100000"),
            pessimistic_ledger_cash_yen=D("100000"))
        self.assertEqual(before - after, D("2032"))

    def test_later_loss_does_not_release_buffer_until_confirmed(self):
        # 退行: 続く損失の還付見込で実反映前に余力を嵩上げすると赤
        buffer = ConservativePendingTaxBuffer()
        buffer.record_realized_pnl(D("10000"))
        self.assertEqual(buffer.record_realized_pnl(D("-10000")), D("2032"))
        self.assertEqual(buffer.record_realized_pnl(D("0")), D("2032"))
        self.assertEqual(buffer.confirm_tax_reflection(D("2032")), D("0"))

    def test_smaller_api_buying_power_always_wins(self):
        # 退行: API実余力より内部台帳側を優先して過大余力を返すと赤
        buffer = ConservativePendingTaxBuffer()
        buffer.record_realized_pnl(D("10000"))
        self.assertEqual(buffer.effective_buying_power(
            api_buying_power_yen=D("50000"),
            pessimistic_ledger_cash_yen=D("100000")), D("50000"))

    def test_profits_accumulate_and_partial_confirmation_only(self):
        # 退行: 利益ごとの切り上げを合算後1回にする／確認額超を解くと赤
        buffer = ConservativePendingTaxBuffer()
        buffer.record_realized_pnl(D("1"))
        buffer.record_realized_pnl(D("1"))
        self.assertEqual(buffer.buffer_yen, D("2"))
        self.assertEqual(buffer.confirm_tax_reflection(D("1")), D("1"))

    def test_bad_inputs_fail_closed(self):
        # 退行: 非有限値・負の余力・拘束額超の確認・不正税率を通すと赤
        with self.assertRaises(ValueError):
            ConservativePendingTaxBuffer(D("0"))
        with self.assertRaises(ValueError):
            ConservativePendingTaxBuffer(D("NaN"))
        buffer = ConservativePendingTaxBuffer()
        with self.assertRaises(ValueError):
            buffer.record_realized_pnl(D("Infinity"))
        with self.assertRaises(ValueError):
            buffer.confirm_tax_reflection(D("1"))
        with self.assertRaises(ValueError):
            buffer.effective_buying_power(
                api_buying_power_yen=D("-1"),
                pessimistic_ledger_cash_yen=D("100"))
        with self.assertRaises(ValueError):
            buffer.effective_buying_power(
                api_buying_power_yen=D("100"),
                pessimistic_ledger_cash_yen=100)


if __name__ == "__main__":
    unittest.main()
