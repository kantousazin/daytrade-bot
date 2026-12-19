"""PH-1: 明示ポートフォリオヒート状態量と日次残余リスク予算ゲート.

既存規約 (G1 数理連立・G1 条件3) から一意に決まるリスク基盤の不変条件であり、
新規の戦略パラメータは持たない (DSR 計上なし)。

- 静的上限   H_max = min(Npos × R_trade, 2.0 × R_trade)
- 日次上限   D_max = min(daily_loss_rate × 資金, 3 × R_trade)   (G1 条件3、既定 1.5%)
- 実効上限   H_eff = min(H_max, max(0, D_max − 当日確定損失))
  当日確定損失 = max(0, −当日確定損益)。当日実現益で枠は拡大しない。
- 元本基準ヒート open_heat_capital_yen
  = Σ 数量 × max(0, 平均約定単価 (未約定残は予約参照価格) − 現行ストップ)
- 新規買いは open_heat + 新規リスク > H_eff で事前棄却 (等しい場合は通過)。

ヒートは保持せず、呼び出しごとに現在の建玉・残注文から再計算する設計とする。
これにより部分約定・実約定単価確定・ストップ切り上げのたびに自動で現在値へ追従する。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Iterable

_ZERO = Decimal("0")
_TWO = Decimal("2")
_THREE = Decimal("3")
G1_DAILY_LOSS_RATE = Decimal("0.015")


def _require_finite_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal: {value!r}")
    return value


@dataclass(frozen=True)
class HeatLeg:
    """1建玉 (または未約定買い残注文) のヒート計算単位。

    avg_price は約定済みなら平均約定単価、未約定残なら予約参照価格。
    stop_price は現行ストップ。切り下げは恒常禁止 (with_stop で例外)。
    """
    qty: int
    avg_price: Decimal
    stop_price: Decimal

    def __post_init__(self) -> None:
        if isinstance(self.qty, bool) or not isinstance(self.qty, int) or self.qty <= 0:
            raise ValueError(f"qty must be a positive int: {self.qty!r}")
        _require_finite_decimal(self.avg_price, "avg_price")
        _require_finite_decimal(self.stop_price, "stop_price")
        if self.avg_price <= 0:
            raise ValueError("avg_price must be positive")
        if self.stop_price < 0:
            raise ValueError("stop_price must be non-negative")

    def with_stop(self, new_stop: Decimal) -> "HeatLeg":
        """ストップを切り上げた新しい建玉を返す。切り下げは ValueError。"""
        _require_finite_decimal(new_stop, "new_stop")
        if new_stop < self.stop_price:
            raise ValueError(
                f"stop lowering is prohibited: {self.stop_price} -> {new_stop}")
        return HeatLeg(qty=self.qty, avg_price=self.avg_price, stop_price=new_stop)


def leg_risk(leg: HeatLeg) -> Decimal:
    return leg.qty * max(_ZERO, leg.avg_price - leg.stop_price)


def open_heat_capital_yen(legs: Iterable[HeatLeg]) -> Decimal:
    return sum((leg_risk(leg) for leg in legs), _ZERO)


@dataclass(frozen=True)
class HeatLimits:
    h_max: Decimal
    d_max: Decimal
    h_eff: Decimal


def heat_limits(*, r_trade: Decimal, npos: int, capital: Decimal,
                day_realized_pnl: Decimal,
                daily_loss_rate: Decimal = G1_DAILY_LOSS_RATE) -> HeatLimits:
    """静的上限・日次上限・実効上限を算出する (引数不正は fail-closed で ValueError)。

    daily_loss_rate は G1 条件3 の 1.5% が既定。risk_gate では RiskConfig の
    日次損失率 (上限 1.5%) をそのまま渡し、D_max = min(daily_loss_yen, 3R) とする。
    """
    _require_finite_decimal(r_trade, "r_trade")
    _require_finite_decimal(capital, "capital")
    _require_finite_decimal(day_realized_pnl, "day_realized_pnl")
    _require_finite_decimal(daily_loss_rate, "daily_loss_rate")
    if r_trade <= 0:
        raise ValueError("r_trade must be positive")
    if capital <= 0:
        raise ValueError("capital must be positive")
    if daily_loss_rate <= 0:
        raise ValueError("daily_loss_rate must be positive")
    if isinstance(npos, bool) or not isinstance(npos, int) or npos < 2:
        raise ValueError(f"npos must be an int >= 2: {npos!r}")
    h_max = min(Decimal(npos) * r_trade, _TWO * r_trade)
    d_max = min(daily_loss_rate * capital, _THREE * r_trade)
    realized_loss = max(_ZERO, -day_realized_pnl)   # 実現益は損失0扱い (枠拡大なし)
    h_eff = min(h_max, max(_ZERO, d_max - realized_loss))
    return HeatLimits(h_max=h_max, d_max=d_max, h_eff=h_eff)


def allows_new_buy(*, open_heat: Decimal, new_risk: Decimal, h_eff: Decimal) -> bool:
    return open_heat + new_risk <= h_eff
