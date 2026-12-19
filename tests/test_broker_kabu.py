"""broker_kabu の現物限定ガードと公式 SOR×注文区分×Price 検証のテスト。
各テスト冒頭が「どの退行で赤になるか」。"""
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.broker_kabu import (
    CASH_MARGIN_NEW,
    CASH_MARGIN_REPAY,
    CASH_MARGIN_SPOT,
    EXCHANGE_ALLOWED,
    EXCHANGE_OFFICIAL_STOCK,
    EXCHANGE_SOR,
    FRONT_ORDER_ACCEPTED,
    FRONT_ORDER_LIMIT,
    FRONT_ORDER_MARKET,
    FRONT_ORDER_MARKET_TYPES,
    FRONT_ORDER_OFFICIAL_STOCK,
    FRONT_ORDER_PRICED_TYPES,
    FRONT_ORDER_STOP,
    MARGIN_TRADE_DAYTRADE,
    SIDE_BUY,
    SIDE_SELL,
    DisabledKabuGatewayClient,
    KabuOrderRequest,
)

# 公式OpenAPI v1.5 RequestSendOrder (株式) の FrontOrderType×Price 表 (テスト側の独立転記)。
OFFICIAL_MARKET_CODES = {10, 13, 14, 15, 16, 17}
OFFICIAL_PRICED_CODES = {20, 21, 22, 23, 24, 25, 26, 27}
OFFICIAL_NON_SOR_EXCHANGES = (1, 3, 5, 6, 27)


def request(**kw):
    # 既定は公式表どおりの成行 (FrontOrderType=10, Price=0)。
    base = dict(symbol="7203", side=SIDE_BUY, qty=100,
                front_order_type=FRONT_ORDER_MARKET, price=Decimal("0"))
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



def valid_price(code):
    return Decimal("0") if code in OFFICIAL_MARKET_CODES else Decimal("2000")


class TestBrokerKabuOfficialOrderTable(unittest.TestCase):
    def test_constants_match_official_table(self):
        # 退行: 共有定数の公式表 (成行系6・指値系8・30) が転記ミスや欠落で崩れたら赤
        self.assertEqual(set(FRONT_ORDER_MARKET_TYPES), OFFICIAL_MARKET_CODES)
        self.assertEqual(set(FRONT_ORDER_PRICED_TYPES), OFFICIAL_PRICED_CODES)
        self.assertEqual(set(FRONT_ORDER_ACCEPTED),
                         OFFICIAL_MARKET_CODES | OFFICIAL_PRICED_CODES)
        self.assertEqual(set(FRONT_ORDER_OFFICIAL_STOCK),
                         OFFICIAL_MARKET_CODES | OFFICIAL_PRICED_CODES | {30})
        self.assertEqual(set(EXCHANGE_OFFICIAL_STOCK), {1, 3, 5, 6, 9, 27})
        self.assertEqual(set(EXCHANGE_ALLOWED), {EXCHANGE_SOR})

    def test_every_accepted_code_validates_sor_spot_buy_and_sell(self):
        # 退行: 公式14コードのいずれかが正しい Price 形式・SOR・現物でも弾かれるようになったら赤
        for code in sorted(OFFICIAL_MARKET_CODES | OFFICIAL_PRICED_CODES):
            for side in (SIDE_BUY, SIDE_SELL):
                with self.subTest(code=code, side=side):
                    request(side=side, front_order_type=code,
                            price=valid_price(code)).validate()

    def test_market_type_with_nonzero_price_rejected(self):
        # 退行: 成行系 (Price=0 必須) に非ゼロ価格を付けた注文が通るようになったら赤
        for code in sorted(OFFICIAL_MARKET_CODES):
            for price in (Decimal("2000"), Decimal("0.1"), Decimal("-1")):
                with self.subTest(code=code, price=price):
                    with self.assertRaises(ValueError):
                        request(front_order_type=code, price=price).validate()

    def test_priced_type_with_zero_or_negative_price_rejected(self):
        # 退行: 指値系 (Price=発注金額) に 0 や負の価格を付けた注文が通るようになったら赤
        for code in sorted(OFFICIAL_PRICED_CODES):
            for price in (Decimal("0"), Decimal("-0"), Decimal("-2000")):
                with self.subTest(code=code, price=price):
                    with self.assertRaises(ValueError):
                        request(front_order_type=code, price=price).validate()

    def test_unknown_front_order_type_rejected(self):
        # 退行: 公式表に無い FrontOrderType を未知コードとして拒否しなくなったら赤
        for code in (0, 1, 11, 12, 18, 19, 28, 29, 31, 99, -10):
            with self.subTest(code=code):
                with self.assertRaises(ValueError):
                    request(front_order_type=code, price=Decimal("2000")).validate()
                with self.assertRaises(ValueError):
                    request(front_order_type=code, price=Decimal("0")).validate()

    def test_reverse_limit_30_rejected_as_unrepresentable(self):
        # 退行: ReverseLimitOrder を持てない型で逆指値 (30) を通すようになったら赤
        for price in (Decimal("0"), Decimal("2000")):
            with self.subTest(price=price):
                with self.assertRaisesRegex(ValueError, "cannot be represented"):
                    request(front_order_type=FRONT_ORDER_STOP, price=price).validate()

    def test_non_sor_official_exchanges_rejected(self):
        # 退行: 公式には有効な SOR 以外の市場 (東証・名証・福証・札証・東証+) を通したら赤
        for exchange in OFFICIAL_NON_SOR_EXCHANGES:
            for code in (FRONT_ORDER_MARKET, FRONT_ORDER_LIMIT):
                with self.subTest(exchange=exchange, code=code):
                    with self.assertRaises(ValueError):
                        request(exchange=exchange, front_order_type=code,
                                price=valid_price(code)).validate()

    def test_non_stock_security_type_rejected(self):
        # 退行: SecurityType が株式 (1) 以外の注文が通るようになったら赤
        for st in (0, 2, 3, 101):
            with self.subTest(security_type=st):
                with self.assertRaises(ValueError):
                    request(security_type=st).validate()

    def test_bool_masquerading_as_int_code_rejected(self):
        # 退行: True==1 を利用して bool が SecurityType / CashMargin 等として通るようになったら赤
        for field in ("security_type", "cash_margin"):
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    request(**{field: True}).validate()

    def test_non_int_front_order_type_rejected(self):
        # 退行: 文字列・浮動小数・bool の FrontOrderType が整数コードとして通るようになったら赤
        for code in ("10", 10.0, True, False, None):
            with self.subTest(code=code):
                with self.assertRaises(ValueError):
                    request(front_order_type=code).validate()

    def test_non_finite_price_rejected(self):
        # 退行: NaN / Infinity の価格が比較をすり抜けて通るようになったら赤
        for code in (FRONT_ORDER_MARKET, FRONT_ORDER_LIMIT):
            for price in (Decimal("NaN"), Decimal("sNaN"),
                          Decimal("Infinity"), Decimal("-Infinity")):
                with self.subTest(code=code, price=price):
                    with self.assertRaises(ValueError):
                        request(front_order_type=code, price=price).validate()

    def test_non_decimal_price_rejected(self):
        # 退行: Decimal 以外 (int / float / str / None) の価格を受け付けるようになったら赤
        for code, price in ((FRONT_ORDER_MARKET, 0), (FRONT_ORDER_MARKET, 0.0),
                            (FRONT_ORDER_LIMIT, 2000), (FRONT_ORDER_LIMIT, 2000.0),
                            (FRONT_ORDER_LIMIT, "2000"), (FRONT_ORDER_MARKET, None)):
            with self.subTest(code=code, price=price):
                with self.assertRaises(ValueError):
                    request(front_order_type=code, price=price).validate()


if __name__ == "__main__":
    unittest.main()
