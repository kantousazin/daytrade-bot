"""broker_kabu の現物限定ガードのテスト。各テスト冒頭が「どの退行で赤になるか」。"""
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.broker_kabu import (
    CASH_MARGIN_NEW,
    CASH_MARGIN_REPAY,
    CASH_MARGIN_SPOT,
    MARGIN_TRADE_DAYTRADE,
    SIDE_BUY,
    SIDE_SELL,
    DisabledKabuGatewayClient,
    KabuOrderRequest,
)


def request(**kw):
    base = dict(symbol="7203", side=SIDE_BUY, qty=100, price=Decimal("2000"))
    base.update(kw)
    return KabuOrderRequest(**base)


class TestBrokerKabuCashOnly(unittest.TestCase):
    def test_spot_buy_request_validates(self):
        # 退行: 通常の現物買いまでラッパーのガードで弾かれるようになったら赤
        request(cash_margin=CASH_MARGIN_SPOT).validate()

    def test_spot_sell_request_validates(self):
        # 退行: 保有現物を売るための現物売り区分まで弾かれるようになったら赤
        request(side=SIDE_SELL, cash_margin=CASH_MARGIN_SPOT).validate()

    def test_margin_new_request_rejected(self):
        # 退行: 信用新規 (CashMargin=2) をラッパーが送信可能な区分として通したら赤
        with self.assertRaises(ValueError):
            request(cash_margin=CASH_MARGIN_NEW,
                    margin_trade_type=MARGIN_TRADE_DAYTRADE).validate()

    def test_margin_repay_request_rejected(self):
        # 退行: 信用返済 (CashMargin=3) をラッパーが送信可能な区分として通したら赤
        with self.assertRaises(ValueError):
            request(side=SIDE_SELL, cash_margin=CASH_MARGIN_REPAY,
                    margin_trade_type=MARGIN_TRADE_DAYTRADE).validate()

    def test_margin_trade_type_rejected_even_with_spot_code(self):
        # 退行: CashMargin=1でも信用取引区分付きリクエストが通るようになったら赤
        with self.assertRaises(ValueError):
            request(cash_margin=CASH_MARGIN_SPOT,
                    margin_trade_type=MARGIN_TRADE_DAYTRADE).validate()

    def test_disabled_client_rejects_margin_before_disabled_error(self):
        # 退行: 無効化クライアント経由でも禁止区分が専用ガードで拒否されなくなったら赤
        client = DisabledKabuGatewayClient()
        with self.assertRaises(ValueError):
            client.send_order(request(cash_margin=CASH_MARGIN_NEW,
                                      margin_trade_type=MARGIN_TRADE_DAYTRADE))


if __name__ == "__main__":
    unittest.main()
