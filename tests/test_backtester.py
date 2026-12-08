"""Backtester の約定仮定・コストモデルのテスト。各テスト冒頭が「どの退行で赤になるか」。"""
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.backtester import Bar, CostModel, TradeInput, evaluate_trades
from daytrade_bot.config import CostConfig


def bar(low, high=None, close="1000"):
    return Bar(open=Decimal("1000"), high=Decimal(high or low), low=Decimal(low), close=Decimal(close))


class TestLimitFillAssumption(unittest.TestCase):
    def setUp(self):
        self.cm = CostModel(CostConfig(slippage_ticks=2))

    def test_limit_buy_not_filled_on_touch_only(self):
        # 退行: 指値に「触れただけ」で約定扱いになる楽観モデルに戻ったら赤
        # 1000円の買い指値、バーの安値がちょうど1000 (タッチのみ) -> 未約定
        self.assertFalse(self.cm.limit_filled("buy", Decimal("1000"), bar("1000", "1010")))

    def test_limit_buy_filled_only_after_penetration(self):
        # 退行: 1ティック下抜け (999以下) でも約定しなくなったら赤
        self.assertTrue(self.cm.limit_filled("buy", Decimal("1000"), bar("999", "1005")))

    def test_limit_sell_not_filled_on_touch_only(self):
        # 退行: 売り指値が同値タッチで約定扱いになったら赤
        self.assertFalse(self.cm.limit_filled("sell", Decimal("1000"), bar("990", "1000")))

    def test_limit_sell_filled_after_penetration(self):
        # 退行: 売り指値の1ティック上抜けで約定しなくなったら赤
        self.assertTrue(self.cm.limit_filled("sell", Decimal("1000"), bar("995", "1001")))


class TestCostModel(unittest.TestCase):
    def test_market_buy_pays_slippage(self):
        # 退行: 成行買いがスリッページなし (想定価格ちょうど) で約定計算されたら赤
        cm = CostModel(CostConfig(slippage_ticks=2))
        fill = cm.market_fill_price("buy", Decimal("1000"))  # ティック1円 ×2 = +2円
        self.assertEqual(fill, Decimal("1002"))

    def test_market_sell_receives_less(self):
        # 退行: 成行売りがスリッページを払わなくなったら赤
        cm = CostModel(CostConfig(slippage_ticks=2))
        fill = cm.market_fill_price("sell", Decimal("1000"))
        self.assertEqual(fill, Decimal("998"))

    def test_cost_multiplier_doubles_slippage(self):
        # 退行: G1用の2倍コスト負荷が効かなくなったら赤
        cm = CostModel(CostConfig(slippage_ticks=2, cost_multiplier=Decimal("2")))
        self.assertEqual(cm.market_fill_price("buy", Decimal("1000")), Decimal("1004"))

    def test_commission_configurable(self):
        # 退行: 手数料を設定しても0円固定で計算されたら赤 (SOR前提0円は既定値に過ぎない)
        cm = CostModel(CostConfig(commission_per_order_yen=Decimal("99")))
        result = evaluate_trades(
            [TradeInput(side="buy", qty=100, entry_ref=Decimal("900"), exit_ref=Decimal("910"))],
            cost=cm,
        )
        # 素の値幅益 1000円 - スリッページ往復 (2+2)×100=400円 - 手数料2回198円 = 402円
        self.assertEqual(result.net_pnl, Decimal("402"))


class TestEvaluateTrades(unittest.TestCase):
    def test_round_trip_costs_reduce_pnl(self):
        # 退行: コスト控除が消え、値幅どおりの利益で集計されたら赤
        result = evaluate_trades(
            [TradeInput(side="buy", qty=100, entry_ref=Decimal("900"), exit_ref=Decimal("910"))]
        )
        self.assertEqual(result.gross_pnl, Decimal("1000"))
        self.assertEqual(result.net_pnl, Decimal("600"))  # 往復スリッページ400円控除後
        self.assertGreater(result.total_cost, Decimal("0"))

    def test_profit_factor_and_drawdown(self):
        # 退行: PF / 最大ドローダウンの集計が壊れたら赤
        trades = [
            TradeInput(side="buy", qty=100, entry_ref=Decimal("900"), exit_ref=Decimal("920")),  # +1600
            TradeInput(side="buy", qty=100, entry_ref=Decimal("900"), exit_ref=Decimal("890")),   # -1400
        ]
        result = evaluate_trades(trades)
        self.assertEqual(result.n_trades, 2)
        self.assertAlmostEqual(float(result.profit_factor), 1600 / 1400, places=6)
        self.assertEqual(result.max_drawdown, Decimal("1400"))


if __name__ == "__main__":
    unittest.main()
