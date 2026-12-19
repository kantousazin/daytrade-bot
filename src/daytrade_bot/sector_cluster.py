"""PH-3: 東証33業種クラスター上限 (件数・ヒート) の判定.

既存規約 (G1 Npos・R_trade・PH-1 の H_max) から一意に決まるリスク基盤の
不変条件であり、新規の戦略パラメータは持たない (DSR 計上なし)。

- 同一33業種の同時保有件数 (約定済建玉 + 未約定買い注文) ≦ max(1, floor(Npos / 2))
- 同一33業種のヒート (元本基準、HeatLeg 規約) ≦ max(1.0 × R_trade, 0.5 × H_max)
  H_max = min(Npos × R_trade, 2 × R_trade) (portfolio_heat.heat_limits と同一定義)
- 件数は「既存件数 ≧ 上限」で棄却、ヒートは「既存ヒート + 新規リスク > 上限」で
  棄却する (等しい場合は通過)。
- 業種キーは sector33.sector_for の規約に従う。未知銘柄は銘柄ごとの独立キー
  ``UNKNOWN:<code>`` となり、互いに同業種にならない。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from decimal import Decimal

from .portfolio_heat import HeatLeg, open_heat_capital_yen
from .sector33 import sector_for

_ZERO = Decimal("0")
_HALF = Decimal("0.5")
_TWO = Decimal("2")


def _require_npos(npos: object) -> int:
    if isinstance(npos, bool) or not isinstance(npos, int) or npos < 1:
        raise ValueError(f"npos must be an int >= 1: {npos!r}")
    return npos


def _require_r_trade(r_trade: object) -> Decimal:
    if not isinstance(r_trade, Decimal) or not r_trade.is_finite() or r_trade <= 0:
        raise ValueError(f"r_trade must be a positive finite Decimal: {r_trade!r}")
    return r_trade


def cluster_limits(*, npos: int, r_trade: Decimal) -> tuple[int, Decimal]:
    """(同一業種の件数上限, 同一業種のヒート上限) を返す。引数不正は ValueError。"""
    _require_npos(npos)
    _require_r_trade(r_trade)
    max_count = max(1, npos // 2)
    h_max = min(Decimal(npos) * r_trade, _TWO * r_trade)
    max_heat = max(r_trade, _HALF * h_max)
    return max_count, max_heat


def sector_key_for(sector_map: Mapping[str, str | None], local_code: str) -> str:
    """業種キー (sector33.sector_for の規約。未知銘柄は UNKNOWN:<code>)。"""
    return sector_for(sector_map, local_code)


def _require_new_risk(new_risk: object) -> Decimal:
    if not isinstance(new_risk, Decimal) or not new_risk.is_finite() or new_risk < 0:
        raise ValueError(f"new_risk must be a non-negative finite Decimal: {new_risk!r}")
    return new_risk


def allows_sector_entry_by_totals(*, open_count: int, open_heat: Decimal,
                                  new_risk: Decimal, npos: int, r_trade: Decimal) -> bool:
    """集計済みの対象業種の件数・ヒートで判定する (risk_gate 用)。不正値は ValueError。"""
    if isinstance(open_count, bool) or not isinstance(open_count, int) or open_count < 0:
        raise ValueError(f"open_count must be a non-negative int: {open_count!r}")
    if not isinstance(open_heat, Decimal) or not open_heat.is_finite() or open_heat < 0:
        raise ValueError(f"open_heat must be a non-negative finite Decimal: {open_heat!r}")
    _require_new_risk(new_risk)
    max_count, max_heat = cluster_limits(npos=npos, r_trade=r_trade)
    if open_count >= max_count:
        return False
    return open_heat + new_risk <= max_heat


def allows_sector_entry(*, sector: str,
                        open_legs_by_sector: Mapping[str, Sequence[HeatLeg]],
                        new_risk: Decimal, npos: int, r_trade: Decimal,
                        open_counts_by_sector: Mapping[str, int] | None = None) -> bool:
    """対象業種へ新規買いを1件追加してよいか。

    件数は既定で対象業種の legs の本数。同一銘柄の約定済分と未約定残を別 leg に
    分ける呼び出し側 (replay の部分約定) は、銘柄数ベースの件数を
    open_counts_by_sector で明示して二重計上を避ける。
    """
    legs = list(open_legs_by_sector.get(sector, ()))
    if open_counts_by_sector is not None:
        count = open_counts_by_sector.get(sector, 0)
    else:
        count = len(legs)
    return allows_sector_entry_by_totals(
        open_count=count, open_heat=open_heat_capital_yen(legs),
        new_risk=new_risk, npos=npos, r_trade=r_trade)
