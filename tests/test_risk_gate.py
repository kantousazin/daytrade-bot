"""RiskGate のテスト。各テスト冒頭のコメントが「どの退行で赤になるか」。"""
import sys
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import Blacklist
from daytrade_bot.config import RiskConfig
from daytrade_bot.risk_gate import AccountState, OrderIntent, RiskGate

BL = Blacklist(codes=frozenset({"9984"}), source="test")
NOW = datetime(2026, 12, 7, 10, 0)


def gate(equity="500000"):
    return RiskGate(RiskConfig(equity=Decimal(equity)), blacklist=BL)


def intent(**kw):
    base = dict(symbol="7203", side="buy", qty=100,
                ref_price=Decimal("2000"), stop_price=Decimal("1975"))
    base.update(kw)
    return OrderIntent(**base)


class TestRiskGate(unittest.TestCase):
    def test_normal_entry_allowed(self):
        # 退行: 通常の範囲内エントリーまで弾くようになったら赤 (ゲートの過剰ブロック検知)
        d = gate().check(intent(), AccountState(exited_today=frozenset()), NOW)
        self.assertTrue(d.allowed, d.reasons)

    def test_margin_new_order_rejected(self):
        # 退行: 信用新規 (CashMargin=2) が現物限定ブロックをすり抜けたら赤
        d = gate().check(
            intent(cash_margin=2, margin_trade_type=3), AccountState(exited_today=frozenset()), NOW
        )
        self.assertFalse(d.allowed)
        self.assertIn("cash-only policy", d.reasons[0])

    def test_margin_repay_order_rejected_even_for_exit(self):
        # 退行: 信用返済 (CashMargin=3) が「決済なら可」の例外で通るようになったら赤
        d = gate().check(
            intent(side="sell", is_exit=True, stop_price=None,
                   cash_margin=3, margin_trade_type=3),
            AccountState(exited_today=frozenset()), NOW,
        )
        self.assertFalse(d.allowed)
        self.assertIn("cash-only policy", d.reasons[0])

    def test_margin_trade_type_rejected_even_with_spot_code(self):
        # 退行: CashMargin=1でも信用取引区分付き注文が通るようになったら赤
        d = gate().check(intent(margin_trade_type=3), AccountState(exited_today=frozenset()), NOW)
        self.assertFalse(d.allowed)
        self.assertIn("cash-only policy", d.reasons[0])

    def test_short_sale_entry_rejected(self):
        # 退行: 保有していない銘柄の売り建て (空売り) が新規注文として通ったら赤
        d = gate().check(
            intent(side="sell", stop_price=Decimal("2025")), AccountState(exited_today=frozenset()), NOW
        )
        self.assertFalse(d.allowed)
        self.assertIn("short selling is prohibited", d.reasons[0])

    def test_opens_short_flag_rejected_even_for_exit_claim(self):
        # 退行: opens_short の明示フラグが is_exit 主張で無効化されたら赤
        d = gate().check(
            intent(side="sell", is_exit=True, stop_price=None, opens_short=True),
            AccountState(exited_today=frozenset()), NOW,
        )
        self.assertFalse(d.allowed)
        self.assertIn("short selling is prohibited", d.reasons[0])

    def test_spot_sell_exit_allowed(self):
        # 退行: 保有現物の売却まで現物限定ブロックで塞がれたら赤
        d = gate().check(
            intent(side="sell", is_exit=True, stop_price=None), AccountState(exited_today=frozenset()), NOW
        )
        self.assertTrue(d.allowed, d.reasons)

    def test_cash_only_cannot_be_disabled_by_config(self):
        # 退行: RiskConfig(cash_only=False) で恒常ブロックを解除できるようになったら赤
        with self.assertRaises(ValueError):
            RiskConfig(cash_only=False)

    def test_blacklisted_symbol_rejected_even_for_exit(self):
        # 退行: ブラックリスト銘柄が (決済含め) 通るようになったら赤
        d = gate().check(intent(symbol="9984"), AccountState(exited_today=frozenset()), NOW)
        self.assertFalse(d.allowed)
        d2 = gate().check(intent(symbol="9984", is_exit=True), AccountState(exited_today=frozenset()), NOW)
        self.assertFalse(d2.allowed)

    def test_per_trade_risk_limit(self):
        # 退行: 1トレードリスク上限 (0.5% = 2500円) を超える注文が通ったら赤
        # qty100 × (2000-1900) = 10,000円 > 2,500円
        d = gate().check(intent(stop_price=Decimal("1900")), AccountState(exited_today=frozenset()), NOW)
        self.assertFalse(d.allowed)

    def test_entry_without_stop_rejected(self):
        # 退行: ストップなしエントリーが通るようになったら赤
        d = gate().check(intent(stop_price=None), AccountState(exited_today=frozenset()), NOW)
        self.assertFalse(d.allowed)

    def test_daily_loss_limit_engages_kill(self):
        # 退行: 日次損失上限 (1.5% = 7500円) 到達後も新規発注できたら赤
        state = AccountState(exited_today=frozenset(), day_pnl=Decimal("-7500"))
        d = gate().check(intent(), state, NOW)
        self.assertFalse(d.allowed)
        self.assertTrue(d.kill_switch_engaged)

    def test_exit_allowed_after_daily_loss_limit(self):
        # 退行: 損失上限到達で決済まで塞がれ、逃げられなくなったら赤
        state = AccountState(exited_today=frozenset(), day_pnl=Decimal("-9000"))
        d = gate().check(intent(is_exit=True, stop_price=None), state, NOW)
        self.assertTrue(d.allowed, d.reasons)

    def test_no_new_orders_after_1518(self):
        # 退行: 15:18以降の新規発注が通るようになったら赤
        late = datetime(2026, 12, 7, 15, 18)
        d = gate().check(intent(), AccountState(exited_today=frozenset()), late)
        self.assertFalse(d.allowed)

    def test_force_close_due_at_1520(self):
        # 退行: 15:20の強制決済タイマーが発火しなくなったら赤
        g = gate()
        self.assertFalse(g.force_close_due(datetime(2026, 12, 7, 15, 19)))
        self.assertTrue(g.force_close_due(datetime(2026, 12, 7, 15, 20)))

    def test_stp_crossing_opposite_limit_rejected(self):
        # 退行: 自己約定 (STP) チェックが外れ、交差する逆方向指値が通ったら赤
        state = AccountState(exited_today=frozenset(), open_orders={"7203": [("sell", Decimal("2000"))]})
        d = gate().check(intent(limit_price=Decimal("2010")), state, NOW)
        self.assertFalse(d.allowed)

    def test_gross_notional_limit(self):
        # 退行: 同時保有総額の上限 (資金の100%) を超える建て増しが通ったら赤
        state = AccountState(exited_today=frozenset(), gross_notional=Decimal("450000"))
        d = gate().check(intent(), state, NOW)  # +200,000 = 650,000 > 500,000
        self.assertFalse(d.allowed)


if __name__ == "__main__":
    unittest.main()
