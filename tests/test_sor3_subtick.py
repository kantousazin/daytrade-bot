"""SOR-3: 非東証呼値刻み (サブティック) 約定の照合・型点検。

退行検知: サブティック約定価格を拒否・丸め・整数化する変更が入ると赤化する。
退行検知: 損益・スリッページ・加重平均が float 経由で誤差を持つと赤化する。
退行検知: 照合が価格差やサブティックを数量不一致と混同すると赤化する。
退行検知: 発注価格検証 (broker_kabu) へサブティック許容が漏れると赤化する。
"""
import unittest
from decimal import Decimal

from daytrade_bot.backtester import CostModel, TradeInput, evaluate_trades
from daytrade_bot.broker_kabu import FRONT_ORDER_LIMIT, KabuOrderRequest
from daytrade_bot.paper import LivePaperAdapter
from daytrade_bot.risk_gate import OrderIntent
from daytrade_bot.sor3_subtick_fill import (
    REASON_PRICE_DEVIATION,
    REASON_QTY_MISMATCH,
    REASON_SUBTICK,
    accept_fill,
    compute_slippage,
    is_subtick_price,
    parse_fill_price,
    reconcile_fills,
    round_trip_pnl,
    weighted_average_price,
)


class TestParseFillPrice(unittest.TestCase):
    def test_decimal_subtick_preserved_exactly(self):
        self.assertEqual(parse_fill_price(Decimal("704.5")), Decimal("704.5"))
        self.assertEqual(parse_fill_price("1001.25"), Decimal("1001.25"))
        self.assertEqual(parse_fill_price(704.5), Decimal("704.5"))
        self.assertEqual(parse_fill_price(1000), Decimal("1000"))

    def test_rejects_invalid(self):
        for bad in (True, None, "", "abc", 0, -100, Decimal("NaN"),
                    Decimal("Infinity"), float("nan"), float("inf")):
            with self.assertRaises(ValueError, msg=f"input={bad!r}"):
                parse_fill_price(bad)


class TestSubtickClassification(unittest.TestCase):
    def test_classification_is_diagnostic_only(self):
        # その他銘柄の呼値 1 円に対し 704.5 は倍数でない = サブティック
        self.assertTrue(is_subtick_price(Decimal("704.5")))
        self.assertFalse(is_subtick_price(Decimal("704")))
        # TOPIX500 呼値 0.1 円では 704.5 は倍数 (分類は参照呼値依存)
        self.assertFalse(is_subtick_price(Decimal("704.5"), is_topix500=True))
        self.assertTrue(is_subtick_price(Decimal("704.25"), is_topix500=False))

    def test_accept_fill_never_rejects_subtick(self):
        fill = accept_fill("72030", "buy", 100, Decimal("704.5"))
        self.assertEqual(fill.price, Decimal("704.5"))
        self.assertTrue(fill.is_subtick)
        self.assertEqual(fill.notional, Decimal("70450.0"))


class TestPnlAndSlippage(unittest.TestCase):
    def test_round_trip_pnl_subtick_exact(self):
        pnl = round_trip_pnl(entry_price=Decimal("704.5"),
                             exit_price=Decimal("710.25"), qty=100)
        self.assertEqual(pnl, Decimal("575.00"))

    def test_weighted_average_partial_fills(self):
        fills = [accept_fill("72030", "buy", 100, Decimal("1000.25")),
                 accept_fill("72030", "buy", 300, Decimal("1000.75"))]
        self.assertEqual(weighted_average_price(fills), Decimal("1000.625"))
        with self.assertRaises(ValueError):
            weighted_average_price([])

    def test_slippage_buy_subtick_adverse(self):
        r = compute_slippage(side="buy", ref_price=Decimal("1000"),
                             fill_price=Decimal("1000.5"), qty=100)
        self.assertEqual(r.per_share, Decimal("0.5"))
        self.assertEqual(r.yen, Decimal("50.0"))
        self.assertEqual(r.bps, Decimal("5.000"))
        self.assertTrue(r.adverse)

    def test_slippage_sell_subtick_adverse_and_favourable(self):
        adverse = compute_slippage(side="sell", ref_price=Decimal("1000"),
                                   fill_price=Decimal("999.75"), qty=100)
        self.assertTrue(adverse.adverse)
        self.assertEqual(adverse.per_share, Decimal("0.25"))
        favourable = compute_slippage(side="sell", ref_price=Decimal("1000"),
                                      fill_price=Decimal("1000.25"), qty=100)
        self.assertFalse(favourable.adverse)


class TestReconcile(unittest.TestCase):
    def test_partial_fills_match_with_subtick_diagnostic(self):
        fills = [accept_fill("72030", "buy", 100, Decimal("704.5")),
                 accept_fill("72030", "buy", 100, Decimal("705.5"))]
        r = reconcile_fills(order_qty=200, fills=fills, reported_cum_qty=200)
        self.assertTrue(r.matched)
        self.assertEqual(r.cum_qty, 200)
        self.assertEqual(r.residual_qty, 0)
        self.assertEqual(r.avg_price, Decimal("705.0"))
        self.assertIn(REASON_SUBTICK, r.reasons)
        self.assertNotIn(REASON_QTY_MISMATCH, r.reasons)

    def test_residual_derived_and_price_deviation_is_diagnostic(self):
        fills = [accept_fill("72030", "buy", 100, Decimal("704.5"))]
        r = reconcile_fills(order_qty=300, fills=fills,
                            expected_price=Decimal("704"))
        self.assertTrue(r.matched)
        self.assertEqual(r.residual_qty, 200)
        self.assertIn(REASON_PRICE_DEVIATION, r.reasons)

    def test_qty_mismatch_and_overflow(self):
        fills = [accept_fill("72030", "buy", 100, Decimal("704.5"))]
        r = reconcile_fills(order_qty=200, fills=fills, reported_cum_qty=150)
        self.assertFalse(r.matched)
        self.assertIn(REASON_QTY_MISMATCH, r.reasons)
        with self.assertRaises(ValueError):
            reconcile_fills(order_qty=50, fills=fills)


class TestExistingPathsHandleSubtick(unittest.TestCase):
    def test_backtester_evaluate_trades_subtick_refs(self):
        result = evaluate_trades([TradeInput(
            side="buy", qty=100,
            entry_ref=Decimal("704.5"), exit_ref=Decimal("710.25"))])
        self.assertEqual(result.gross_pnl, Decimal("575.00"))
        # コストは呼値基準で別途計算され、サブティックでも落ちない
        cm = CostModel()
        self.assertGreater(cm.one_way_cost(Decimal("704.5")), Decimal("0"))

    def test_paper_adapter_subtick_ref_and_fill(self):
        adapter = LivePaperAdapter()
        adapter.submit(OrderIntent(symbol="72030", side="buy", qty=100,
                                   ref_price=Decimal("704.5"),
                                   stop_price=Decimal("700")))
        self.assertEqual(adapter.positions(), {"72030": 100})
        adapter.submit(OrderIntent(symbol="72030", side="sell", qty=100,
                                   ref_price=Decimal("710.25"),
                                   stop_price=None, is_exit=True))
        self.assertEqual(adapter.positions(), {})
        self.assertIsInstance(adapter.realized_pnl, Decimal)

    def test_order_price_validation_stays_separate(self):
        # 発注呼値検証は SOR-3 の対象外: 成行 Price=0 規則は従来どおり
        req = KabuOrderRequest(symbol="72030", side="2", qty=100,
                               front_order_type=FRONT_ORDER_LIMIT,
                               price=Decimal("704.5"))
        req.validate()  # 指値価格の小数自体は従来どおり受理される (変更なし)
        market_with_price = KabuOrderRequest(
            symbol="72030", side="2", qty=100, price=Decimal("704.5"))
        with self.assertRaises(ValueError):
            market_with_price.validate()


if __name__ == "__main__":
    unittest.main()
