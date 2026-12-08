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
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Protocol

# --- kabuステーションAPI 公式定義 (VERIFY.md ③で裏取り済み) ---
EXCHANGE_SOR = 9                 # 市場コード: SOR (手数料0円の条件。本プロジェクトでは現物のみ)
EXCHANGE_TSE = 1                 # 東証 (通常時に新規発注不可。返済のみ文脈依存)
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
FRONT_ORDER_MARKET = 10          # 成行
FRONT_ORDER_LIMIT = 20           # 指値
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
        if self.cash_margin != CASH_MARGIN_SPOT:
            raise ValueError(
                "cash-only policy: CashMargin "
                f"{self.cash_margin} is prohibited; only spot (1) can be sent"
            )
        if self.margin_trade_type is not None:
            raise ValueError("cash-only policy: margin_trade_type must be None")
        if self.side not in (SIDE_BUY, SIDE_SELL):
            raise ValueError(f"unknown order side: {self.side}")
        if self.exchange != EXCHANGE_SOR:
            raise ValueError("spot orders must use SOR in this project")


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
