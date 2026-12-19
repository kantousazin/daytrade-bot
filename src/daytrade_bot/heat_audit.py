"""PH-4: 二系統ヒート（元本基準／時価基準）分離記録と集中棄却監査.

リスク基盤の観測・監査専用であり、売買判定には一切接続しない
（新規パラメータ0個・DSR計上なし）。

- ゲート判定用 open_heat_capital_yen は portfolio_heat 側（約定単価基準）が正。
  本モジュールは監視用 open_heat_mtm_yen（現在値基準）を並列に提供する。
- 集中棄却集計は portfolio_heat_limit_reached /
  daily_risk_budget_insufficient / sector_cluster_limit_reached の3コードに限る。
- 同時保有33業種重複件数は PH-3 クラスター上限が守る不変条件の監査であり、
  通常は常時0件。0でない場合は基盤側の不整合として検出するための値。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable, Mapping

_ZERO = Decimal("0")

CONCENTRATION_REJECT_CODES = (
    "portfolio_heat_limit_reached",
    "daily_risk_budget_insufficient",
    "sector_cluster_limit_reached",
)


def _require_finite_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal: {value!r}")
    return value


@dataclass(frozen=True)
class MtmLeg:
    """時価基準ヒートの計算単位（1建玉または未約定買い残注文）。"""
    qty: int
    current_price: Decimal
    stop_price: Decimal

    def __post_init__(self) -> None:
        if isinstance(self.qty, bool) or not isinstance(self.qty, int) or self.qty <= 0:
            raise ValueError(f"qty must be a positive int: {self.qty!r}")
        _require_finite_decimal(self.current_price, "current_price")
        _require_finite_decimal(self.stop_price, "stop_price")
        if self.current_price <= 0:
            raise ValueError("current_price must be positive")
        if self.stop_price < 0:
            raise ValueError("stop_price must be non-negative")


def leg_risk_mtm(leg: MtmLeg) -> Decimal:
    return leg.qty * max(_ZERO, leg.current_price - leg.stop_price)


def open_heat_mtm_yen(legs: Iterable[MtmLeg]) -> Decimal:
    return sum((leg_risk_mtm(leg) for leg in legs), _ZERO)


@dataclass(frozen=True)
class HeatAuditRecord:
    """ヒート判定1回分の監査スナップショット（判定前の現在状態）。"""
    trading_date: date
    at: datetime
    candidate_code: str
    open_heat_capital_yen: Decimal
    open_heat_mtm_yen: Decimal
    sector_duplicate_count: int

    def __post_init__(self) -> None:
        _require_finite_decimal(self.open_heat_capital_yen, "open_heat_capital_yen")
        _require_finite_decimal(self.open_heat_mtm_yen, "open_heat_mtm_yen")
        if self.open_heat_capital_yen < 0 or self.open_heat_mtm_yen < 0:
            raise ValueError("heat values must be non-negative")
        if (isinstance(self.sector_duplicate_count, bool)
                or not isinstance(self.sector_duplicate_count, int)
                or self.sector_duplicate_count < 0):
            raise ValueError(
                f"sector_duplicate_count must be a non-negative int: "
                f"{self.sector_duplicate_count!r}")


def count_sector_duplicates(sectors: Iterable[str]) -> int:
    """同一既知業種の2件目以降の件数。UNKNOWN:<code> は銘柄ごとに独立で数えない。"""
    seen: set[str] = set()
    duplicates = 0
    for sector in sectors:
        if sector.startswith("UNKNOWN:"):
            continue
        if sector in seen:
            duplicates += 1
        else:
            seen.add(sector)
    return duplicates


def concentration_reject_summary(rejected_counts: Mapping[str, int]) -> dict[str, int]:
    """集中棄却3コードの集計（欠落は0で埋め、他のコードは含めない）。"""
    return {code: int(rejected_counts.get(code, 0))
            for code in CONCENTRATION_REJECT_CODES}
