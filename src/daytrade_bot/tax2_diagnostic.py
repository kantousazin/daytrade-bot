"""TAX-2: 税引後・データ費用控除後損益の非接続診断レポーター。

PLAN.md「税引後損益（tax drag）の扱い」の確定範囲だけを実装する。
主指標は暦年単位 ``max(年間純損益, 0) * 税率``、補助表示は区画を
互いに独立とみなした参考近似（実税額ではない）、最終手取りは主指標から
データ費用を控除した値である。約定日基準の近似で、損失繰越・他口座通算は
0固定とする。2024〜2026年の税率は確認済み20.315%、2027年以降は同じ値を
暫定使用して未確認警告を必ず付け、2024年未満は未確認のため拒否する。

合否・候補選抜・DSRには接続しない。データ費用の対象月数は、取引の無い月を
推測で落とさないよう呼び出し側が明示する。注入データのみで実口座・
ネットワーク・壁時計・実発注には触れない。現物限定・ブラックリストは
変更しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable, Tuple

CONFIRMED_TAX_RATES = {
    2024: Decimal("0.20315"),
    2025: Decimal("0.20315"),
    2026: Decimal("0.20315"),
}
PROVISIONAL_TAX_RATE = Decimal("0.20315")
UNCONFIRMED_RATE_WARNING = (
    "2027年以降の合計実効税率は未確認のため20.315%を暫定使用")
SEGMENT_APPROXIMATION_NOTE = "区画独立参考近似は実税額ではない"
BASIS_NOTE = "約定日基準近似・損失繰越0・他口座通算0"
ROUNDING_NOTE = (
    "税額は円へ丸めない無丸めの近似であり、実際の所得税・住民税の"
    "端数処理とは異なりうる")
DATA_COST_DEDUCTION_NOTE = (
    "データ費用は課税所得から控除していない（必要経費になるかは未確認）")


def _decimal(name, value, *, non_negative=False):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _tax_rate(year):
    if year in CONFIRMED_TAX_RATES:
        return CONFIRMED_TAX_RATES[year]
    if year >= 2027:
        return PROVISIONAL_TAX_RATE
    raise ValueError(f"tax rate for {year} is unconfirmed")


@dataclass(frozen=True)
class TaxDiagnosticConfig:
    monthly_data_cost_yen: Decimal = Decimal("7150")

    def __post_init__(self):
        _decimal("monthly_data_cost_yen", self.monthly_data_cost_yen,
                 non_negative=True)


@dataclass(frozen=True)
class TaxPnlEntry:
    trade_date: date
    segment_id: str
    pre_tax_pnl_yen: Decimal

    def __post_init__(self):
        if (not isinstance(self.trade_date, date)
                or isinstance(self.trade_date, datetime)):
            raise ValueError("trade_date must be a date")
        if not isinstance(self.segment_id, str) or not self.segment_id:
            raise ValueError("segment_id must be a non-empty str")
        _decimal("pre_tax_pnl_yen", self.pre_tax_pnl_yen)
        _tax_rate(self.trade_date.year)


@dataclass(frozen=True)
class TaxYearDiagnostic:
    year: int
    pre_tax_pnl_yen: Decimal
    tax_rate: Decimal
    tax_yen: Decimal
    after_tax_pnl_yen: Decimal
    rate_confirmed: bool


@dataclass(frozen=True)
class TaxSegmentDiagnostic:
    segment_id: str
    year: int
    pre_tax_pnl_yen: Decimal
    approximate_tax_yen: Decimal
    approximate_after_tax_pnl_yen: Decimal


@dataclass(frozen=True)
class TaxDiagnosticReport:
    years: Tuple[TaxYearDiagnostic, ...]
    segment_approximations: Tuple[TaxSegmentDiagnostic, ...]
    pre_tax_pnl_yen: Decimal
    tax_yen: Decimal
    after_tax_pnl_yen: Decimal
    data_cost_yen: Decimal
    final_take_home_yen: Decimal
    warnings: Tuple[str, ...]
    notes: Tuple[str, ...] = (BASIS_NOTE, SEGMENT_APPROXIMATION_NOTE,
                              ROUNDING_NOTE, DATA_COST_DEDUCTION_NOTE)


def build_tax_diagnostic(
        entries: Iterable[TaxPnlEntry], *, data_cost_months: int,
        config: TaxDiagnosticConfig = TaxDiagnosticConfig(),
        ) -> TaxDiagnosticReport:
    if isinstance(data_cost_months, bool) or not isinstance(
            data_cost_months, int) or data_cost_months < 0:
        raise ValueError("data_cost_months must be a non-negative int")
    if not isinstance(config, TaxDiagnosticConfig):
        raise ValueError("config must be a TaxDiagnosticConfig")
    rows = tuple(entries)
    if any(not isinstance(row, TaxPnlEntry) for row in rows):
        raise ValueError("entries must be TaxPnlEntry values")

    by_year = {}
    by_segment_year = {}
    for row in rows:
        year = row.trade_date.year
        by_year[year] = by_year.get(year, Decimal("0")) + row.pre_tax_pnl_yen
        key = (row.segment_id, year)
        by_segment_year[key] = (by_segment_year.get(key, Decimal("0"))
                                + row.pre_tax_pnl_yen)

    years = []
    for year in sorted(by_year):
        pnl = by_year[year]
        rate = _tax_rate(year)
        tax = max(pnl, Decimal("0")) * rate
        years.append(TaxYearDiagnostic(
            year, pnl, rate, tax, pnl - tax, year in CONFIRMED_TAX_RATES))

    segments = []
    for (segment_id, year), pnl in sorted(by_segment_year.items()):
        tax = max(pnl, Decimal("0")) * _tax_rate(year)
        segments.append(TaxSegmentDiagnostic(
            segment_id, year, pnl, tax, pnl - tax))

    pre_tax = sum(by_year.values(), Decimal("0"))
    tax = sum((row.tax_yen for row in years), Decimal("0"))
    data_cost = config.monthly_data_cost_yen * data_cost_months
    warnings = ((UNCONFIRMED_RATE_WARNING,)
                if any(year >= 2027 for year in by_year) else ())
    return TaxDiagnosticReport(
        years=tuple(years), segment_approximations=tuple(segments),
        pre_tax_pnl_yen=pre_tax, tax_yen=tax,
        after_tax_pnl_yen=pre_tax - tax, data_cost_yen=data_cost,
        final_take_home_yen=pre_tax - tax - data_cost, warnings=warnings)
