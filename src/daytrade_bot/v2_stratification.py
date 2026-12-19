"""V-2: Stage2/3 カレンダー・TOPIX寄付きギャップ層別診断レポート。

診断専用モジュール。売買フィルターや合否ゲートには一切接続しない
(層別結果で候補を救済・棄却することは禁止。PLAN V-2 / Jin 2023 対応)。

層別:
- カレンダー3層 + unknown: after_long_break (3連休以上の翌営業日) /
  pre_break (週末・祝前日) / normal / unknown (カレンダー端で判定不能)
- TOPIX寄付きギャップ絶対値3層: IS分位で凍結した閾値 (p50/p80) で
  low / mid / high に分け、符号別 (positive/negative/zero) 内訳も併記する。
  OOS では IS 閾値を固定適用する (再計算しない = 先読み防止)。

bps の分母規約は stage_diagnostics.compute_stage_diagnostics と同一
(仲値想定元本 entry_ref x qty 合計)。入力欠落は捏造せず ValueError。
"""

from __future__ import annotations

import math
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Mapping, Sequence

from .replay import ReplayTrade
from .stage_diagnostics import StageDiagnostics, compute_stage_diagnostics

CALENDAR_LAYERS = ("after_long_break", "pre_break", "normal", "unknown")
GAP_LAYERS = ("low", "mid", "high")
GAP_SIGNS = ("positive", "negative", "zero")


def _validate_calendar(trading_calendar: Sequence[date]) -> tuple[date, ...]:
    cal = tuple(trading_calendar)
    if not cal:
        raise ValueError("trading_calendar must not be empty")
    if any(not isinstance(d, date) for d in cal):
        raise ValueError("trading_calendar must contain date objects")
    if list(cal) != sorted(set(cal)):
        raise ValueError("trading_calendar must be sorted and unique")
    return cal


def classify_calendar_layer(d: date, trading_calendar: Sequence[date]) -> str:
    """営業日カレンダーから d のカレンダー層を返す。

    after_long_break: 前営業日との暦日差 >= 4 (3連休以上の翌営業日)
    pre_break: 翌営業日との暦日差 >= 2 (週末・祝前日)
    両該当時は after_long_break 優先。カレンダー端 (前/翌が不明) は
    判定不能として unknown (normal へ偽装しない)。
    """
    cal = _validate_calendar(trading_calendar)
    i = bisect_left(cal, d)
    if i >= len(cal) or cal[i] != d:
        raise ValueError(f"{d} is not in trading_calendar")
    if i == 0 or i == len(cal) - 1:
        return "unknown"
    if (d - cal[i - 1]).days >= 4:
        return "after_long_break"
    if (cal[i + 1] - d).days >= 2:
        return "pre_break"
    return "normal"


@dataclass(frozen=True)
class GapThresholds:
    """IS期間で凍結する TOPIX 寄付きギャップ絶対値の分位閾値。"""

    p50: Decimal
    p80: Decimal

    def __post_init__(self) -> None:
        for v in (self.p50, self.p80):
            if not isinstance(v, Decimal) or not v.is_finite():
                raise ValueError("gap thresholds must be finite Decimal")
        if self.p50 < 0 or self.p80 < self.p50:
            raise ValueError("gap thresholds must satisfy 0 <= p50 <= p80")

    @classmethod
    def from_is(cls, gaps_by_date: Mapping[date, Decimal],
                is_dates: Sequence[date]) -> "GapThresholds":
        """IS期間の日付だけの |gap| から nearest-rank で閾値を算出する。

        IS期間外の日付が gaps_by_date に含まれていても参照しない。
        """
        values: list[Decimal] = []
        for d in is_dates:
            if d not in gaps_by_date:
                raise ValueError(f"gap missing for IS date {d}")
            g = gaps_by_date[d]
            if not isinstance(g, Decimal) or not g.is_finite():
                raise ValueError("gap must be a finite Decimal")
            values.append(abs(g))
        if not values:
            raise ValueError("no IS gaps to compute thresholds")
        values.sort()
        n = len(values)

        def nearest_rank(p: float) -> Decimal:
            rank = max(1, math.ceil(p * n))
            return values[rank - 1]

        return cls(p50=nearest_rank(0.5), p80=nearest_rank(0.8))


def classify_gap_layer(gap: Decimal, thresholds: GapThresholds) -> str:
    if not isinstance(gap, Decimal) or not gap.is_finite():
        raise ValueError("gap must be a finite Decimal")
    a = abs(gap)
    if a <= thresholds.p50:
        return "low"
    if a <= thresholds.p80:
        return "mid"
    return "high"


def _gap_sign(gap: Decimal) -> str:
    if gap > 0:
        return "positive"
    if gap < 0:
        return "negative"
    return "zero"


@dataclass(frozen=True)
class StratifiedRow:
    layer: str
    diagnostics: StageDiagnostics
    trade_share: Decimal  # 全体件数に対する比率 (全体0件時は 0)

    def to_dict(self) -> dict:
        d = {"layer": self.layer, "trade_share": str(self.trade_share)}
        d.update(self.diagnostics.to_dict())
        return d


@dataclass(frozen=True)
class V2Report:
    overall: StageDiagnostics
    calendar_rows: tuple[StratifiedRow, ...]
    gap_rows: tuple[StratifiedRow, ...]
    gap_sign_rows: tuple[StratifiedRow, ...]

    def to_dict(self) -> dict:
        return {
            "overall": self.overall.to_dict(),
            "calendar_rows": [r.to_dict() for r in self.calendar_rows],
            "gap_rows": [r.to_dict() for r in self.gap_rows],
            "gap_sign_rows": [r.to_dict() for r in self.gap_sign_rows],
        }


def _rows(trades: Sequence[ReplayTrade], total: int,
          layer_names: Sequence[str], key) -> tuple[StratifiedRow, ...]:
    rows = []
    for name in layer_names:
        subset = [t for t in trades if key(t) == name]
        share = (Decimal(len(subset)) / Decimal(total)) if total else Decimal("0")
        rows.append(StratifiedRow(name, compute_stage_diagnostics(subset), share))
    return tuple(rows)


def build_v2_report(trades: Sequence[ReplayTrade],
                    trading_calendar: Sequence[date],
                    topix_gaps: Mapping[date, Decimal],
                    gap_thresholds: GapThresholds) -> V2Report:
    """層別診断レポートを構築する。閾値は呼び出し側が IS で凍結したものを渡す。"""
    cal = _validate_calendar(trading_calendar)
    trades = list(trades)
    for t in trades:
        if t.trading_date not in topix_gaps:
            raise ValueError(f"gap missing for trade date {t.trading_date}")
        g = topix_gaps[t.trading_date]
        if not isinstance(g, Decimal) or not g.is_finite():
            raise ValueError("gap must be a finite Decimal")
    total = len(trades)
    calendar_rows = _rows(
        trades, total, CALENDAR_LAYERS,
        lambda t: classify_calendar_layer(t.trading_date, cal))
    gap_rows = _rows(
        trades, total, GAP_LAYERS,
        lambda t: classify_gap_layer(topix_gaps[t.trading_date], gap_thresholds))
    sign_names = tuple(f"{layer}:{sign}" for layer in GAP_LAYERS for sign in GAP_SIGNS)
    gap_sign_rows = _rows(
        trades, total, sign_names,
        lambda t: f"{classify_gap_layer(topix_gaps[t.trading_date], gap_thresholds)}"
                  f":{_gap_sign(topix_gaps[t.trading_date])}")
    return V2Report(
        overall=compute_stage_diagnostics(trades),
        calendar_rows=calendar_rows,
        gap_rows=gap_rows,
        gap_sign_rows=gap_sign_rows,
    )
