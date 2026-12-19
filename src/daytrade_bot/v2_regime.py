"""V-2追補 (レジーム): 層別診断への3軸追加 + カレンダー区分の具体化。

診断専用モジュール。売買フィルターや合否ゲートには一切接続しない
(層別結果で候補を救済・棄却することは禁止。PLAN V-2追補 / RG調査対応)。
既存 v2_stratification (カレンダー3層・TOPIX寄付きギャップ3層) は無変更で、
本モジュールは差分のみを追加する:

1. 市場ボラティリティ3層: 前日確定 TOPIX 20日実現ボラ (当日より前の
   20リターンの RMS) を IS 期間の3分位で low/mid/high に分け、上位5%
   極端局面 (IS p95 超) を参考行 extreme_top5 として併記する (high の部分集合)。
2. 個別株寄付きギャップ率3層: gap < 0 = negative / 0 <= gap <= IS正ギャップ
   p80 = small_positive / gap > p80 = large_positive。
3. 日中地合い3層: RG-1 内部 A/D 比の層 (deteriorating/neutral/improving、
   判定不能は not_evaluated 行で分離し他層へ偽装しない)。
4. カレンダー具体化軸: week_start_or_after_long_break (週初=月曜または
   その週の初営業日、もしくは3連休以上の翌営業日) /
   pre_break (週末前・祝前日) / midweek (通常中日) / unknown (カレンダー端)。

各行は往復数・純損益・PF・最大DD (実現 net_pnl の累積曲線の
peak-to-trough、時系列順) を出す。PF は損失0かつ利益>0 で Infinity、
トレード0件または損益とも0では None (捏造しない)。
先読み防止: ボラは当日より前の終値だけ、閾値は IS 日付だけから算出する。
"""
from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Mapping, Sequence

from .intraday_breadth import (
    LAYER_DETERIORATING, LAYER_IMPROVING, LAYER_NEUTRAL, LAYER_NOT_EVALUATED,
)
from .replay import ReplayTrade
from .stage_diagnostics import StageDiagnostics, compute_stage_diagnostics
from .v2_stratification import _validate_calendar, classify_calendar_layer

VOL_LAYERS = ("low", "mid", "high")
VOL_EXTREME_LAYER = "extreme_top5"
STOCK_GAP_LAYERS = ("negative", "small_positive", "large_positive")
BREADTH_LAYERS = (LAYER_DETERIORATING, LAYER_NEUTRAL, LAYER_IMPROVING,
                  LAYER_NOT_EVALUATED)
CONCRETE_CALENDAR_LAYERS = ("week_start_or_after_long_break", "pre_break",
                            "midweek", "unknown")
VOL_WINDOW = 20


def _finite_decimal(v, name: str) -> Decimal:
    if not isinstance(v, Decimal) or not v.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    return v


def _nearest_rank(sorted_values: list[Decimal], p: float) -> Decimal:
    rank = max(1, math.ceil(p * len(sorted_values)))
    return sorted_values[rank - 1]


# ------------------------------------------------------------------ volatility
def realized_vol_asof(closes: Mapping[date, Decimal],
                      trading_calendar: Sequence[date], d: date,
                      window: int = VOL_WINDOW) -> Decimal | None:
    """d より前の直近 window リターンの RMS。当日終値は一切参照しない。

    リターンはカレンダー上で連続する営業日ペアの単純収益率。
    履歴不足 (window 本未満) は None (捏造しない)。
    """
    cal = _validate_calendar(trading_calendar)
    i = bisect_left(cal, d)
    if i >= len(cal) or cal[i] != d:
        raise ValueError(f"{d} is not in trading_calendar")
    if i < window:
        return None
    # window リターンに要る window+1 終値。全て d より前 (末尾は d-1)。
    days = cal[i - window - 1: i]
    if len(days) != window + 1:
        return None
    rets: list[Decimal] = []
    for prev, cur in zip(days, days[1:]):
        if prev not in closes or cur not in closes:
            raise ValueError(f"TOPIX close missing for {prev} or {cur}")
        p = _finite_decimal(closes[prev], "close")
        c = _finite_decimal(closes[cur], "close")
        if p <= 0:
            raise ValueError("TOPIX close must be positive")
        rets.append(c / p - Decimal("1"))
    mean_sq = sum((r * r for r in rets), Decimal("0")) / Decimal(len(rets))
    return mean_sq.sqrt()


def compute_vol_series(closes: Mapping[date, Decimal],
                       trading_calendar: Sequence[date]) -> dict[date, Decimal]:
    """全営業日について realized_vol_asof を算出する (None の日は含めない)。"""
    cal = _validate_calendar(trading_calendar)
    out: dict[date, Decimal] = {}
    for d in cal:
        v = realized_vol_asof(closes, cal, d)
        if v is not None:
            out[d] = v
    return out


@dataclass(frozen=True)
class VolThresholds:
    """IS期間で凍結するボラ閾値 (3分位 p33/p66 + 極端 p95)。"""
    p33: Decimal
    p66: Decimal
    p95: Decimal

    def __post_init__(self) -> None:
        for v in (self.p33, self.p66, self.p95):
            _finite_decimal(v, "vol threshold")
        if not (Decimal("0") <= self.p33 <= self.p66 <= self.p95):
            raise ValueError("vol thresholds must satisfy 0 <= p33 <= p66 <= p95")

    @classmethod
    def from_is(cls, vol_by_date: Mapping[date, Decimal],
                is_dates: Sequence[date]) -> "VolThresholds":
        values: list[Decimal] = []
        for d in is_dates:
            if d not in vol_by_date:
                raise ValueError(f"vol missing for IS date {d}")
            values.append(_finite_decimal(vol_by_date[d], "vol"))
        if not values:
            raise ValueError("no IS vols to compute thresholds")
        values.sort()
        return cls(p33=_nearest_rank(values, 1 / 3),
                   p66=_nearest_rank(values, 2 / 3),
                   p95=_nearest_rank(values, 0.95))


def classify_vol_layer(vol: Decimal, thresholds: VolThresholds) -> str:
    _finite_decimal(vol, "vol")
    if vol <= thresholds.p33:
        return "low"
    if vol <= thresholds.p66:
        return "mid"
    return "high"


def is_vol_extreme(vol: Decimal, thresholds: VolThresholds) -> bool:
    _finite_decimal(vol, "vol")
    return vol > thresholds.p95


# ------------------------------------------------------------------ stock gap
@dataclass(frozen=True)
class StockGapThresholds:
    """IS期間の正ギャップ p80 (大幅プラスの境界)。"""
    positive_p80: Decimal

    def __post_init__(self) -> None:
        _finite_decimal(self.positive_p80, "stock gap threshold")
        if self.positive_p80 < 0:
            raise ValueError("stock gap threshold must be >= 0")

    @classmethod
    def from_is(cls, gaps: Sequence[Decimal]) -> "StockGapThresholds":
        positives = sorted(
            _finite_decimal(g, "stock gap") for g in gaps if g > 0)
        if not positives:
            raise ValueError("no positive IS stock gaps to compute threshold")
        return cls(positive_p80=_nearest_rank(positives, 0.8))


def classify_stock_gap_layer(gap: Decimal,
                             thresholds: StockGapThresholds) -> str:
    _finite_decimal(gap, "stock gap")
    if gap < 0:
        return "negative"
    if gap <= thresholds.positive_p80:
        return "small_positive"
    return "large_positive"


# ------------------------------------------------------------------ calendar
def classify_concrete_calendar_layer(d: date,
                                     trading_calendar: Sequence[date]) -> str:
    """具体化カレンダー軸。週初/連休明けを最優先し、次に週末前・祝前日。"""
    cal = _validate_calendar(trading_calendar)
    base = classify_calendar_layer(d, cal)
    if base == "unknown":
        return "unknown"
    if base == "after_long_break":
        return "week_start_or_after_long_break"
    i = bisect_left(cal, d)
    # 週初: 月曜、または前営業日が前週 (暦週が異なる)
    if d.weekday() == 0 or cal[i - 1].isocalendar()[:2] != d.isocalendar()[:2]:
        return "week_start_or_after_long_break"
    if base == "pre_break":
        return "pre_break"
    return "midweek"


# ------------------------------------------------------------------ report
@dataclass(frozen=True)
class RegimeRow:
    layer: str
    diagnostics: StageDiagnostics
    profit_factor: Decimal | None  # None=未定義, Infinity=損失なしで利益あり
    max_drawdown: Decimal          # >= 0 (円)
    trade_share: Decimal

    def to_dict(self) -> dict:
        d = {"layer": self.layer, "trade_share": str(self.trade_share),
             "profit_factor": (None if self.profit_factor is None
                               else str(self.profit_factor)),
             "max_drawdown": str(self.max_drawdown)}
        d.update(self.diagnostics.to_dict())
        return d


def _extended_row(layer: str, subset: list[ReplayTrade],
                  total: int) -> RegimeRow:
    ordered = sorted(subset,
                     key=lambda t: (t.trading_date, t.entry_time, t.code))
    gains = sum((t.net_pnl for t in ordered if t.net_pnl > 0), Decimal("0"))
    losses = sum((-t.net_pnl for t in ordered if t.net_pnl < 0), Decimal("0"))
    if not ordered or (gains == 0 and losses == 0):
        pf = None
    elif losses == 0:
        pf = Decimal("Infinity")
    else:
        pf = gains / losses
    cum = peak = Decimal("0")
    max_dd = Decimal("0")
    for t in ordered:
        cum += t.net_pnl
        peak = max(peak, cum)
        max_dd = max(max_dd, peak - cum)
    share = (Decimal(len(ordered)) / Decimal(total)) if total else Decimal("0")
    return RegimeRow(layer, compute_stage_diagnostics(ordered), pf, max_dd, share)


def _rows(trades: list[ReplayTrade], total: int,
          layer_names: Sequence[str], key) -> tuple[RegimeRow, ...]:
    return tuple(_extended_row(name, [t for t in trades if key(t) == name], total)
                 for name in layer_names)


@dataclass(frozen=True)
class V2RegimeReport:
    overall: RegimeRow
    vol_rows: tuple[RegimeRow, ...]
    vol_extreme_row: RegimeRow
    stock_gap_rows: tuple[RegimeRow, ...]
    breadth_rows: tuple[RegimeRow, ...]
    concrete_calendar_rows: tuple[RegimeRow, ...]

    def to_dict(self) -> dict:
        return {
            "overall": self.overall.to_dict(),
            "vol_rows": [r.to_dict() for r in self.vol_rows],
            "vol_extreme_row": self.vol_extreme_row.to_dict(),
            "stock_gap_rows": [r.to_dict() for r in self.stock_gap_rows],
            "breadth_rows": [r.to_dict() for r in self.breadth_rows],
            "concrete_calendar_rows":
                [r.to_dict() for r in self.concrete_calendar_rows],
        }


def build_v2_regime_report(
        trades: Sequence[ReplayTrade],
        trading_calendar: Sequence[date],
        topix_closes: Mapping[date, Decimal],
        vol_thresholds: VolThresholds,
        stock_gaps: Mapping[tuple[str, date], Decimal],
        stock_gap_thresholds: StockGapThresholds,
        breadth_layer_by_date: Mapping[date, str]) -> V2RegimeReport:
    """追加3軸 + 具体化カレンダーの層別診断。欠落入力は ValueError で fail-closed。"""
    cal = _validate_calendar(trading_calendar)
    trades = list(trades)
    vol_by_trade: dict[int, Decimal] = {}
    for idx, t in enumerate(trades):
        v = realized_vol_asof(topix_closes, cal, t.trading_date)
        if v is None:
            raise ValueError(f"vol history insufficient for {t.trading_date}")
        vol_by_trade[idx] = v
        key = (t.code, t.trading_date)
        if key not in stock_gaps:
            raise ValueError(f"stock gap missing for {key}")
        _finite_decimal(stock_gaps[key], "stock gap")
        if t.trading_date not in breadth_layer_by_date:
            raise ValueError(f"breadth layer missing for {t.trading_date}")
        if breadth_layer_by_date[t.trading_date] not in BREADTH_LAYERS:
            raise ValueError("breadth layer must be an RG-1 layer")
    total = len(trades)
    indexed = list(enumerate(trades))
    vol_rows = tuple(
        _extended_row(name,
                      [t for i, t in indexed
                       if classify_vol_layer(vol_by_trade[i], vol_thresholds) == name],
                      total)
        for name in VOL_LAYERS)
    extreme = _extended_row(
        VOL_EXTREME_LAYER,
        [t for i, t in indexed if is_vol_extreme(vol_by_trade[i], vol_thresholds)],
        total)
    stock_gap_rows = _rows(
        trades, total, STOCK_GAP_LAYERS,
        lambda t: classify_stock_gap_layer(
            stock_gaps[(t.code, t.trading_date)], stock_gap_thresholds))
    breadth_rows = _rows(
        trades, total, BREADTH_LAYERS,
        lambda t: breadth_layer_by_date[t.trading_date])
    concrete_rows = _rows(
        trades, total, CONCRETE_CALENDAR_LAYERS,
        lambda t: classify_concrete_calendar_layer(t.trading_date, cal))
    return V2RegimeReport(
        overall=_extended_row("overall", trades, total),
        vol_rows=vol_rows, vol_extreme_row=extreme,
        stock_gap_rows=stock_gap_rows, breadth_rows=breadth_rows,
        concrete_calendar_rows=concrete_rows)
