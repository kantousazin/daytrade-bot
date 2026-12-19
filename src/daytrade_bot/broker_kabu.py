"""broker_kabu — Windows側「薄いゲートウェイ」へのクライアント・インターフェースのみ。

アーキテクチャ分離 (2026-12-07 確定):
  - 売買コア / バックテスト / Paper / 監視は全て Linux (Muse VM) 側に置く。
  - Windows が必要なのは kabuステーション常駐と、その localhost API への中継だけ。
  - 想定配置: ユーザーの既存 Windows PC に kabuステーションを常駐させ、
    薄いゲートウェイ (localhost:18080/18081 への中継のみを行う小さなプログラム) を置き、
    VM からは Tailscale 経由でそのゲートウェイを叩く。
  - VM 内に Windows アプリを入れる前提にはしない。

このモジュールに実発注コードは書かない。フェーズ0では全実装が無効化されている。
実接続はフェーズ2 (マイクロ本番) のユーザー承認後に、ゲートウェイ側と合わせて実装する。

現物限定 (2026-12-07 ユーザー裁定・恒常ルール): このラッパーから送信できるのは
現物 (CashMargin=1、margin_trade_type=None) だけとする。信用新規・信用返済の定数は、
誤った区分を識別して拒否するためだけに残す。RiskGate と同じ多重防御である。

注意 (2026-12-10): KabuOrderRequest はまだ「そのまま送信できる完全な RequestSendOrder
ペイロード」ではない。公式 OpenAPI v1.5 の RequestSendOrder (株式) が要求する DelivType
(受渡区分)、実務上必須の FundType (資産区分。現物売りは "  ")、FrontOrderType=30 用の
ReverseLimitOrder (逆指値条件) をこの型は表現しない。現物買いの値は口座設定に依存し未決定のため、
値を推測して足すことはせず、実接続 (フェーズ2) の配線時に別途決める。
validate() は公式仕様の SOR×注文区分×Price の組み合わせ検証 (fail-closed) までを担う。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

# --- kabuステーションAPI 公式定義 (VERIFY.md ③で裏取り済み) ---
EXCHANGE_SOR = 9                 # 市場コード: SOR (手数料0円の条件。本プロジェクトでは現物のみ)
EXCHANGE_TSE = 1                 # 東証 (通常時に新規発注不可。返済のみ文脈依存)
EXCHANGE_NAGOYA = 3              # 名証
EXCHANGE_FUKUOKA = 5             # 福証
EXCHANGE_SAPPORO = 6             # 札証
EXCHANGE_TSE_PLUS = 27           # 東証+
# 公式OpenAPI v1.5 RequestSendOrder (株式) の Exchange 取り得る値。
# 本プロジェクトの規則で受け付けるのは SOR (9) のみ (EXCHANGE_ALLOWED)。
EXCHANGE_OFFICIAL_STOCK = frozenset({
    EXCHANGE_TSE, EXCHANGE_NAGOYA, EXCHANGE_FUKUOKA, EXCHANGE_SAPPORO,
    EXCHANGE_SOR, EXCHANGE_TSE_PLUS,
})
EXCHANGE_ALLOWED = frozenset({EXCHANGE_SOR})
SECURITY_TYPE_STOCK = 1
SIDE_SELL = "1"
SIDE_BUY = "2"
CASH_MARGIN_SPOT = 1             # 現物 (許可される唯一の区分)
CASH_MARGIN_NEW = 2              # 信用新規 (禁止。識別用)
CASH_MARGIN_REPAY = 3            # 信用返済 (禁止。識別用)
MARGIN_TRADE_SYSTEM = 1          # 制度信用 (禁止。識別用)
MARGIN_TRADE_GENERAL_LONG = 2    # 一般信用 (長期) (禁止。識別用)
MARGIN_TRADE_DAYTRADE = 3        # 一般信用 (デイトレ) (禁止。識別用)
ACCOUNT_TYPE_SPECIFIC = 4        # 特定口座
# --- 執行条件 FrontOrderType と Price の対応 (公式OpenAPI v1.5 RequestSendOrder 株式) ---
FRONT_ORDER_MARKET = 10                  # 成行            Price=0
FRONT_ORDER_OPEN_MARKET_AM = 13          # 寄成 (前場)     Price=0
FRONT_ORDER_OPEN_MARKET_PM = 14          # 寄成 (後場)     Price=0
FRONT_ORDER_CLOSE_MARKET_AM = 15         # 引成 (前場)     Price=0
FRONT_ORDER_CLOSE_MARKET_PM = 16         # 引成 (後場)     Price=0
FRONT_ORDER_IOC_MARKET = 17              # IOC成行         Price=0
FRONT_ORDER_LIMIT = 20                   # 指値            Price=発注金額
FRONT_ORDER_OPEN_LIMIT_AM = 21           # 寄指 (前場)     Price=発注金額
FRONT_ORDER_OPEN_LIMIT_PM = 22           # 寄指 (後場)     Price=発注金額
FRONT_ORDER_CLOSE_LIMIT_AM = 23          # 引指 (前場)     Price=発注金額
FRONT_ORDER_CLOSE_LIMIT_PM = 24          # 引指 (後場)     Price=発注金額
FRONT_ORDER_FUNARI_AM = 25               # 不成 (前場)     Price=発注金額
FRONT_ORDER_FUNARI_PM = 26               # 不成 (後場)     Price=発注金額
FRONT_ORDER_IOC_LIMIT = 27               # IOC指値         Price=発注金額
FRONT_ORDER_STOP = 30                    # 逆指値          Price 指定なし、ReverseLimitOrder 必須
# 公式表で Price=0 を要求する成行系。
FRONT_ORDER_MARKET_TYPES = frozenset({
    FRONT_ORDER_MARKET, FRONT_ORDER_OPEN_MARKET_AM, FRONT_ORDER_OPEN_MARKET_PM,
    FRONT_ORDER_CLOSE_MARKET_AM, FRONT_ORDER_CLOSE_MARKET_PM, FRONT_ORDER_IOC_MARKET,
})
# 公式表で Price=発注金額 (>0) を要求する指値系。
FRONT_ORDER_PRICED_TYPES = frozenset({
    FRONT_ORDER_LIMIT, FRONT_ORDER_OPEN_LIMIT_AM, FRONT_ORDER_OPEN_LIMIT_PM,
    FRONT_ORDER_CLOSE_LIMIT_AM, FRONT_ORDER_CLOSE_LIMIT_PM, FRONT_ORDER_FUNARI_AM,
    FRONT_ORDER_FUNARI_PM, FRONT_ORDER_IOC_LIMIT,
})
# 公式表の全コード (30 を含む)。
FRONT_ORDER_OFFICIAL_STOCK = (
    FRONT_ORDER_MARKET_TYPES | FRONT_ORDER_PRICED_TYPES | frozenset({FRONT_ORDER_STOP})
)
# 30 (逆指値) は公式には有効だが、ReverseLimitOrder をこの型が表現できないため受け付けない。
# OT-1 の執行設計も逆指値注文を使わない。
FRONT_ORDER_UNREPRESENTABLE = frozenset({FRONT_ORDER_STOP})
# validate() が受け付ける FrontOrderType (公式14コード = 公式表から 30 を除いたもの)。
FRONT_ORDER_ACCEPTED = FRONT_ORDER_MARKET_TYPES | FRONT_ORDER_PRICED_TYPES
PORT_PRODUCTION = 18080          # 本番用 localhost ポート
PORT_VALIDATION = 18081          # 検証用 localhost ポート
ORDER_RATE_LIMIT_PER_SEC = 10    # 公式の発注系流量制限。クライアント側は半分以下に抑える
CLIENT_RATE_LIMIT_PER_SEC = 5


@dataclass(frozen=True)
class KabuOrderRequest:
    """ゲートウェイへ渡す注文リクエストの型 (kabu API の RequestSendOrder に対応)。

    ここは型定義のみで、送信処理は持たない。
    許可されるのは cash_margin=1 (現物) かつ margin_trade_type=None の注文だけであり、
    validate() が信用区分を恒常的に拒否する。売りは保有現物の売却に限る運用であり、
    売り建てかどうかは発注前に RiskGate が判定する (このラッパーは区分の最終ガード)。

    この型は送信可能な完全な RequestSendOrder ペイロードではない (DelivType / FundType /
    ReverseLimitOrder を持たない。モジュール docstring 参照)。validate() は公式表に基づく
    SOR×現物×FrontOrderType×Price の組み合わせ検証だけを fail-closed で行う。
    """

    symbol: str
    side: str                                # SIDE_BUY / SIDE_SELL
    qty: int
    front_order_type: int = FRONT_ORDER_MARKET
    price: Decimal = Decimal("0")            # 成行時は 0
    exchange: int = EXCHANGE_SOR             # 既定は SOR 強制 (手数料0円条件)
    security_type: int = SECURITY_TYPE_STOCK
    cash_margin: int = CASH_MARGIN_SPOT
    margin_trade_type: int | None = None     # 現物限定のため常に None
    account_type: int = ACCOUNT_TYPE_SPECIFIC
    expire_day: int = 0                      # 0 = 本日

    def validate(self) -> None:
        # 現物以外の区分は、信用取引区分の有無にかかわらず送信前に恒常拒否する。
        # bool は int の派生型で True == 1 になるため、整数コードとしては通さない。
        _require_int_code("CashMargin", self.cash_margin)
        if self.cash_margin != CASH_MARGIN_SPOT:
            raise ValueError(
                "cash-only policy: CashMargin "
                f"{self.cash_margin} is prohibited; only spot (1) can be sent"
            )
        if self.margin_trade_type is not None:
            raise ValueError("cash-only policy: margin_trade_type must be None")
        if self.side not in (SIDE_BUY, SIDE_SELL):
            raise ValueError(f"unknown order side: {self.side}")
        _require_int_code("Exchange", self.exchange)
        if self.exchange not in EXCHANGE_ALLOWED:
            raise ValueError("spot orders must use SOR in this project")
        _require_int_code("SecurityType", self.security_type)
        if self.security_type != SECURITY_TYPE_STOCK:
            raise ValueError(
                f"SecurityType {self.security_type} is not supported; only stock (1)"
            )
        self._validate_front_order_and_price()

    def _validate_front_order_and_price(self) -> None:
        """公式OpenAPI v1.5 RequestSendOrder の FrontOrderType×Price 表に照らして検証する。"""
        _require_int_code("FrontOrderType", self.front_order_type)
        fot = self.front_order_type
        if fot in FRONT_ORDER_UNREPRESENTABLE:
            raise ValueError(
                f"FrontOrderType {fot} (reverse-limit) cannot be represented by "
                "KabuOrderRequest: ReverseLimitOrder is not modelled by this type"
            )
        if fot not in FRONT_ORDER_ACCEPTED:
            raise ValueError(f"unknown FrontOrderType: {fot}")
        if not isinstance(self.price, Decimal):
            raise ValueError(
                f"price must be a Decimal, got {type(self.price).__name__}"
            )
        if not self.price.is_finite():
            raise ValueError(f"price must be finite, got {self.price}")
        if fot in FRONT_ORDER_MARKET_TYPES:
            if self.price != 0:
                raise ValueError(
                    f"FrontOrderType {fot} is a market type and requires Price=0, "
                    f"got {self.price}"
                )
        elif self.price <= 0:
            raise ValueError(
                f"FrontOrderType {fot} is a priced type and requires Price>0, "
                f"got {self.price}"
            )


def _require_int_code(name: str, value: object) -> None:
    """整数コード項目の型検査。bool (True==1) と非 int を fail-closed で拒否する。"""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int code, got {value!r}")


class KabuGatewayClient(Protocol):
    """VM -> (Tailscale) -> Windows薄ゲートウェイ -> kabuステーション localhost API の境界。"""

    def get_token(self) -> str:
        """ゲートウェイ経由で API トークンを取得する (未実装)。"""
        ...

    def send_order(self, request: KabuOrderRequest) -> str:
        """注文を発注し注文IDを返す (未実装)。"""
        ...

    def cancel_order(self, order_id: str) -> None:
        ...

    def get_positions(self) -> list[dict]:
        ...

    def get_orders(self) -> list[dict]:
        ...


class DisabledKabuGatewayClient:
    """フェーズ0用の無効化実装。何を呼んでも即エラーにし、誤発注を構造的に不可能にする。"""

    def _disabled(self) -> None:
        raise RuntimeError(
            "kabu gateway is disabled in phase 0/1. "
            "Live connection requires phase-2 user approval and the Windows-side gateway."
        )

    def get_token(self) -> str:
        self._disabled()
        raise AssertionError("unreachable")

    def send_order(self, request: KabuOrderRequest) -> str:
        # 無効化チェックより前に現物限定ガードを通し、禁止区分を明示的に拒否する。
        request.validate()
        self._disabled()
        raise AssertionError("unreachable")

    def cancel_order(self, order_id: str) -> None:
        self._disabled()

    def get_positions(self) -> list[dict]:
        self._disabled()
        raise AssertionError("unreachable")

    def get_orders(self) -> list[dict]:
        self._disabled()
        raise AssertionError("unreachable")
