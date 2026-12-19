"""TAX-4: Reconciler 2層分離の独立した照合部品。

PLAN.md TAX-4 と改善記録（2026-12-13-tax-drag.md 論点E）の確定範囲のうち、
実口座へ接続せずに固定できる照合だけを実装する。

- Layer 1（建玉・約定・SOR手数料0円）: 税の影響を受けないため完全一致を
  要求し、不一致は即 HALT＋不整合計上とする。
- Layer 2（現金）: 税引前台帳現金に対する実現金の減少が、理論源泉徴収
  有界バンド [0, ceil(未精算課税利益×税率)] 内のときだけ
  EXPLAINABLE_TAX_VARIANCE として分離し、不整合に数えない。年初来純益が
  0以下ならバンドは0円であり、現金減少は説明可能にしない。バンド超過・
  台帳より実現金が多い場合も即 HALT とする（実残高で台帳を上書きしない）。

API税額明細の項目・受渡実務・丸め細部は口座開設後の観測対象で未確認の
ため、本部品では推測して実装しない（明細照合と観測ハーネスは残件）。
税率は制度定数で戦略パラメータではない。本部品は取引日を持たないため、
税率が変わる期間へ接続する側は適用税率を明示しなければならない。
実口座・ネットワーク・壁時計・実発注には触れず、現物限定・
ブラックリストは変更しない。合否の優位性基準・DSRにも接続しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_CEILING
from typing import Mapping, Sequence

DEFAULT_TAX_RATE = Decimal("0.20315")
EXPLAINABLE_TAX_VARIANCE = "EXPLAINABLE_TAX_VARIANCE"


def _decimal(name, value, *, non_negative=False):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _positions(name, value):
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a mapping")
    out = {}
    for code, qty in value.items():
        if not isinstance(code, str) or not code:
            raise ValueError(f"{name} codes must be non-empty strings")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 0:
            raise ValueError(f"{name} quantities must be non-negative ints")
        if qty:
            out[code] = qty
    return out


@dataclass(frozen=True)
class ExecutionSnapshot:
    """約定1件の照合用スナップショット（手数料は実側の値を持つ）。"""

    execution_id: str
    code: str
    quantity: int
    price_yen: Decimal
    fee_yen: Decimal = Decimal("0")

    def __post_init__(self):
        if not isinstance(self.execution_id, str) or not self.execution_id:
            raise ValueError("execution_id must be a non-empty string")
        if not isinstance(self.code, str) or not self.code:
            raise ValueError("code must be a non-empty string")
        if (isinstance(self.quantity, bool)
                or not isinstance(self.quantity, int) or self.quantity <= 0):
            raise ValueError("quantity must be a positive int")
        _decimal("price_yen", self.price_yen, non_negative=True)
        _decimal("fee_yen", self.fee_yen, non_negative=True)


@dataclass(frozen=True)
class Tax4Reconciliation:
    halt: bool
    inconsistency_increment: int
    reasons: tuple
    cash_classification: str | None
    cash_shortfall_yen: Decimal
    tax_band_max_yen: Decimal


def _executions(name, value):
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise ValueError(f"{name} must be a sequence")
    items = tuple(value)
    if any(not isinstance(x, ExecutionSnapshot) for x in items):
        raise ValueError(f"{name} must contain ExecutionSnapshot items")
    ids = [x.execution_id for x in items]
    if len(ids) != len(set(ids)):
        raise ValueError(f"{name} execution_id values must be unique")
    return items


def reconcile_tax4(*, expected_positions, actual_positions,
                   expected_executions, actual_executions,
                   pretax_ledger_cash_yen: Decimal,
                   actual_cash_yen: Decimal,
                   year_to_date_net_pnl_yen: Decimal,
                   unsettled_taxable_profit_yen: Decimal,
                   tax_rate: Decimal = DEFAULT_TAX_RATE
                   ) -> Tax4Reconciliation:
    """2層照合を行い、HALT要否と不整合計上分（0または1）を返す。"""
    _decimal("pretax_ledger_cash_yen", pretax_ledger_cash_yen)
    _decimal("actual_cash_yen", actual_cash_yen)
    _decimal("year_to_date_net_pnl_yen", year_to_date_net_pnl_yen)
    _decimal("unsettled_taxable_profit_yen",
             unsettled_taxable_profit_yen, non_negative=True)
    _decimal("tax_rate", tax_rate)
    if not Decimal("0") < tax_rate <= Decimal("1"):
        raise ValueError("tax_rate must be in (0, 1]")

    reasons = []
    if (_positions("expected_positions", expected_positions)
            != _positions("actual_positions", actual_positions)):
        reasons.append("position_mismatch")
    expected = _executions("expected_executions", expected_executions)
    actual = _executions("actual_executions", actual_executions)
    # 手数料は下で別理由にするため、約定同一性は手数料以外で比べる。
    def identity(items):
        return sorted((x.execution_id, x.code, x.quantity, x.price_yen)
                      for x in items)
    if identity(expected) != identity(actual):
        reasons.append("execution_mismatch")
    if any(x.fee_yen > 0 for x in actual):
        reasons.append("nonzero_fee")

    band_max = Decimal("0")
    if year_to_date_net_pnl_yen > 0:
        band_max = (unsettled_taxable_profit_yen * tax_rate
                    ).to_integral_value(rounding=ROUND_CEILING)
    shortfall = pretax_ledger_cash_yen - actual_cash_yen
    classification = None
    if Decimal("0") < shortfall <= band_max:
        classification = EXPLAINABLE_TAX_VARIANCE
    elif shortfall != 0:
        reasons.append("cash_outside_tax_band")

    halt = bool(reasons)
    return Tax4Reconciliation(
        halt=halt,
        inconsistency_increment=1 if halt else 0,
        reasons=tuple(reasons),
        cash_classification=classification,
        cash_shortfall_yen=shortfall,
        tax_band_max_yen=band_max)
