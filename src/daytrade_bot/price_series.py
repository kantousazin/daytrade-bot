"""名目価格の生値バインド (PLAN タスク P-1).

perkin の実務記録 (調整後株価の未来混入) への対策: Pmax サブユニバース選定・
単元株必要資金判定・呼値テーブル参照・売買代金計算といった「名目価格」を
入力とする判定には、調整前 (生値) 価格しか渡せないよう型で区別する。

- RawPrice: 調整前の生値。名目価格判定の入力はこれだけ。
- AdjustedPrice: 分割調整済み価格。特徴量計算等には使えるが、名目価格判定へ
  渡すと TypeError で即時例外になる (fail-closed。黙って通すと調整係数経由で
  未来情報が混入し、Pmax 判定や呼値が時点不整合になる)。

実行時アサーションは require_raw_price が担い、各判定関数は入口で必ず呼ぶ。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal

from .config import tick_size


def _validate_price(value: Decimal, kind: str) -> Decimal:
    v = value if isinstance(value, Decimal) else Decimal(str(value))
    if not v.is_finite() or v <= 0:
        raise ValueError(f"{kind} price must be positive finite: {value!r}")
    return v


@dataclass(frozen=True)
class RawPrice:
    """調整前 (生値) 価格。名目価格判定へ渡せる唯一の価格型。"""
    value: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _validate_price(self.value, "raw"))


@dataclass(frozen=True)
class AdjustedPrice:
    """分割調整済み価格。名目価格判定へ渡すと TypeError になる。"""
    value: Decimal

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", _validate_price(self.value, "adjusted"))


def require_raw_price(price: RawPrice, field: str = "price") -> RawPrice:
    """名目価格判定の入口ガード。AdjustedPrice / 素の数値は TypeError。"""
    if isinstance(price, AdjustedPrice):
        raise TypeError(
            f"{field}: adjusted price must not be used for nominal-price "
            f"decisions (split-adjustment leaks future information)")
    if not isinstance(price, RawPrice):
        raise TypeError(f"{field}: expected RawPrice, got {type(price).__name__}")
    return price


def pmax_allows(close: RawPrice, pmax: Decimal) -> bool:
    """Pmax 判定: asof / 前営業日の生値終値が pmax 以下なら許可 (境界は許可)。"""
    require_raw_price(close, "pmax close")
    if not (isinstance(pmax, Decimal) and pmax.is_finite() and pmax > 0):
        raise ValueError(f"pmax must be positive finite Decimal: {pmax!r}")
    return close.value <= pmax


def unit_share_capital(close: RawPrice, lot_size: int = 100) -> Decimal:
    """単元株の必要資金 = 生値 x 単元株数。"""
    require_raw_price(close, "unit capital close")
    if lot_size <= 0:
        raise ValueError(f"lot_size must be > 0: {lot_size!r}")
    return close.value * Decimal(lot_size)


def tick_size_for(close: RawPrice, *, is_topix500: bool = False,
                  on_date: date | None = None) -> Decimal:
    """呼値テーブル参照。価格帯は生値で引く (調整済み価格では帯がずれる)。"""
    require_raw_price(close, "tick close")
    return tick_size(close.value, is_topix500=is_topix500, on_date=on_date)


def turnover_value(close: RawPrice, volume: int) -> Decimal:
    """売買代金 = 生値終値 x 出来高。"""
    require_raw_price(close, "turnover close")
    if volume < 0:
        raise ValueError(f"volume must be >= 0: {volume!r}")
    return close.value * Decimal(volume)
