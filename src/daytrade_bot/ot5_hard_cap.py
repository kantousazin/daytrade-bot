"""OT-5: 暴走防止ハードキャップと乖離監視 (フェーズ1)。

確定仕様 (2026-12-08 執行方式レビュー・agy Carbon High 判定、OT-3 公式照合):
  - 指値の価格上限ガードは「SOR＋IOC指値による異常暴走防止ハードキャップ」
    に限り条件付き採用。OT-3 で kabu API の SOR (Exchange=9) ＋ IOC指値
    (FrontOrderType=27) 併用可・部分約定の残数量は失効、を確認済み。
  - ハードキャップは異常な板抜け時のサーキットブレーカーであり、スリッページ
    抑制目的のタイトなキャップではない。キャップ価格は事前登録した異常値
    ポリシーから呼び出し側が供給し、損益を見た最適化は禁止する。本モジュール
    はキャップ幅の調整・拡大APIを一切持たない。
  - バックテストは成行前提のまま (本モジュールは replay 等へ接続しない)。
    ガード未約定 (IOC失効) は評価母集団から除外せず全件記録し、ガード未約定率
    と Shadow Market PnL (成行で約定し E0/E4 で決済していた場合の仮想損益) を
    並行計測する。事前登録した微小異常枠 1% を超えた場合はガード幅を広げず
    「コストモデル破綻」として Stage2 へ差し戻す。
  - IOC部分約定時は残数量を再発注しない (同日再エントリー禁止・高値追撃防止)。
    約定済み数量のみが確定ポジションとなり、残数量は失効して板に残らない。

本モジュールは注文意図と台帳のみで、実口座・実発注・ネットワークに一切
接続しない。時刻は全て明示引数 (tz-aware必須)。現物ロングの買いエントリー
のみで、空売り・信用の概念を持たない。不正入力は ValueError で fail-closed。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal

SOR_EXCHANGE = 9
IOC_LIMIT_FRONT_ORDER_TYPE = 27
# 事前登録した微小異常枠 (2026-12-08 レビュー: 「例: 1%等、最適化せず事前固定」)。
ALLOWED_GUARD_MISS_RATE = Decimal("0.01")

FILLED = "filled"
PARTIAL_EXPIRED = "partial_expired"
GUARD_MISS = "guard_miss"


def _require_aware(ts: datetime, name: str = "ts") -> None:
    if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")


def _require_symbol(symbol: str) -> None:
    if not isinstance(symbol, str) or not symbol:
        raise ValueError("symbol must be a non-empty string")


def _require_price(value: Decimal, name: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError(f"{name} must be a positive finite Decimal")


def _require_qty(value: int, name: str = "qty") -> None:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int")


@dataclass(frozen=True)
class HardCapOrder:
    """SOR＋IOC指値の買いエントリー意図 (実発注ではない)。"""

    symbol: str
    qty: int
    reference_price: Decimal
    hard_cap_price: Decimal
    ts: datetime
    exchange: int = SOR_EXCHANGE
    front_order_type: int = IOC_LIMIT_FRONT_ORDER_TYPE
    side: str = "buy"

    def __post_init__(self) -> None:
        _require_symbol(self.symbol)
        _require_qty(self.qty)
        _require_price(self.reference_price, "reference_price")
        _require_price(self.hard_cap_price, "hard_cap_price")
        if self.hard_cap_price <= self.reference_price:
            raise ValueError("hard_cap_price must be > reference_price")
        _require_aware(self.ts)
        if self.exchange != SOR_EXCHANGE:
            raise ValueError("exchange is frozen to SOR (9)")
        if self.front_order_type != IOC_LIMIT_FRONT_ORDER_TYPE:
            raise ValueError("front_order_type is frozen to IOC limit (27)")
        if self.side != "buy":
            raise ValueError("cash-only long entries only: side must be 'buy'")


@dataclass(frozen=True)
class HardCapOutcome:
    symbol: str
    status: str  # FILLED / PARTIAL_EXPIRED / GUARD_MISS
    ordered_qty: int
    filled_qty: int
    expired_qty: int
    resting_qty: int  # IOC のため常に 0
    fill_price: Decimal | None
    shadow_market_pnl: Decimal | None  # ガード未約定のみ。未供給は None (捏造しない)
    ts: datetime


class HardCapLedger:
    """1営業日分のシグナル母集団と IOC 結果の台帳。

    同一銘柄の同日2件目のエントリーシグナルは ValueError で遮断する。これにより
    IOC失効・部分約定の残数量を同日に追撃発注する経路が構造的に存在しない。
    """

    def __init__(self, trading_date: date) -> None:
        if not isinstance(trading_date, date) or isinstance(trading_date, datetime):
            raise ValueError("trading_date must be a date")
        self.trading_date = trading_date
        self._orders: dict[str, HardCapOrder] = {}
        self._outcomes: dict[str, HardCapOutcome] = {}

    def register_signal(self, order: HardCapOrder) -> None:
        if not isinstance(order, HardCapOrder):
            raise ValueError("order must be a HardCapOrder")
        if order.ts.date() != self.trading_date:
            raise ValueError("order date does not match ledger trading_date")
        if order.symbol in self._orders:
            raise ValueError(
                f"same-day re-entry blocked for {order.symbol}: "
                "IOC residual must not be chased"
            )
        self._orders[order.symbol] = order

    def record_outcome(
        self,
        symbol: str,
        *,
        filled_qty: int,
        ts: datetime,
        fill_price: Decimal | None = None,
        shadow_entry_price: Decimal | None = None,
        shadow_exit_price: Decimal | None = None,
    ) -> HardCapOutcome:
        _require_symbol(symbol)
        _require_aware(ts)
        if symbol not in self._orders:
            raise ValueError(f"unregistered symbol: {symbol}")
        if symbol in self._outcomes:
            raise ValueError(f"outcome already recorded for {symbol}")
        order = self._orders[symbol]
        if isinstance(filled_qty, bool) or not isinstance(filled_qty, int):
            raise ValueError("filled_qty must be an int")
        if not 0 <= filled_qty <= order.qty:
            raise ValueError("filled_qty must be within [0, ordered qty]")
        if filled_qty > 0:
            if fill_price is None:
                raise ValueError("fill_price is required when filled_qty > 0")
            _require_price(fill_price, "fill_price")
            if fill_price > order.hard_cap_price:
                raise ValueError("fill_price above hard cap is impossible for IOC limit")
        elif fill_price is not None:
            raise ValueError("fill_price must be None when filled_qty == 0")
        if (shadow_entry_price is None) != (shadow_exit_price is None):
            raise ValueError("shadow entry/exit prices must be supplied together")
        shadow_pnl: Decimal | None = None
        if shadow_entry_price is not None:
            _require_price(shadow_entry_price, "shadow_entry_price")
            _require_price(shadow_exit_price, "shadow_exit_price")
            if filled_qty == 0:
                shadow_pnl = (shadow_exit_price - shadow_entry_price) * order.qty
        if filled_qty == order.qty:
            status = FILLED
        elif filled_qty == 0:
            status = GUARD_MISS
        else:
            status = PARTIAL_EXPIRED
        outcome = HardCapOutcome(
            symbol=symbol,
            status=status,
            ordered_qty=order.qty,
            filled_qty=filled_qty,
            expired_qty=order.qty - filled_qty,
            resting_qty=0,
            fill_price=fill_price,
            shadow_market_pnl=shadow_pnl,
            ts=ts,
        )
        self._outcomes[symbol] = outcome
        return outcome

    def daily_log(self) -> dict:
        """日次ログ。未約定を母集団から落とさず、値は捏造しない。

        Decimal は JSON 化できるよう文字列で出す。シグナル0件では率は
        not_evaluated (None) とし、Shadow PnL が1件も無ければ None。
        """
        total = len(self._orders)
        outcomes = list(self._outcomes.values())
        misses = [o for o in outcomes if o.status == GUARD_MISS]
        rate = (Decimal(len(misses)) / Decimal(total)) if total else None
        shadow_values = [o.shadow_market_pnl for o in misses if o.shadow_market_pnl is not None]
        records = []
        for symbol in sorted(self._orders):
            order = self._orders[symbol]
            o = self._outcomes.get(symbol)
            records.append({
                "symbol": symbol,
                "qty": order.qty,
                "reference_price": str(order.reference_price),
                "hard_cap_price": str(order.hard_cap_price),
                "status": o.status if o else "pending",
                "filled_qty": o.filled_qty if o else None,
                "expired_qty": o.expired_qty if o else None,
                "resting_qty": o.resting_qty if o else None,
                "fill_price": str(o.fill_price) if o and o.fill_price is not None else None,
                "shadow_market_pnl": (
                    str(o.shadow_market_pnl) if o and o.shadow_market_pnl is not None else None
                ),
            })
        return {
            "date": self.trading_date.isoformat(),
            "status": "evaluated" if total else "not_evaluated",
            "total_signals": total,
            "filled": sum(1 for o in outcomes if o.status == FILLED),
            "partial_expired": sum(1 for o in outcomes if o.status == PARTIAL_EXPIRED),
            "guard_misses": len(misses),
            "pending_outcomes": total - len(outcomes),
            "guard_miss_rate": str(rate) if rate is not None else None,
            "allowed_guard_miss_rate": str(ALLOWED_GUARD_MISS_RATE),
            "return_to_stage2": bool(rate is not None and rate > ALLOWED_GUARD_MISS_RATE),
            "shadow_market_pnl_total": str(sum(shadow_values)) if shadow_values else None,
            "shadow_pending_count": sum(1 for o in misses if o.shadow_market_pnl is None),
            "resting_qty_total": sum(o.resting_qty for o in outcomes),
            "expired_qty_total": sum(o.expired_qty for o in outcomes),
            "records": records,
        }
