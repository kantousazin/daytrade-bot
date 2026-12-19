"""PLM-3: 配当落ち近似日と当日 UL/LL 日の Stage1 層別診断。

診断専用。当日 UL/LL は実行後に得たトレードの集計にだけ使い、戦略、
サイジング、ユニバース、残余値幅ガード、合否判定へは接続しない。
整理銘柄は PLM-1 で明確なマスタ識別カラムが確認できなかったため、
本モジュールでも推測判定しない。

Stage1 レポートへの配線は run_stage1_sweep_with_plm3 が担う
(フラグは DayInput.limit_flags_by_code から導出する)。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Mapping, Sequence

from .config import CostConfig
from .ev3_event_stratification import DIVIDEND_LAYERS, classify_dividend_layer
from .replay import (
    DayInput, G1MathConfig, LockedSizingParams, ReplayTrade,
    run_historical_replay,
)
from .stage_diagnostics import (
    StageDiagnostics, SweepEntry, compute_stage_diagnostics,
    run_stage1_sweep, trade_series_fingerprint,
)
from .strategy_orb import OrbParams
from .v2_stratification import StratifiedRow

PRICE_LIMIT_FLAG_LAYERS = (
    "ul_only", "ll_only", "ul_and_ll", "no_ul_ll",
)


@dataclass(frozen=True)
class PriceLimitFlags:
    ul: int
    ll: int

    def __post_init__(self) -> None:
        for name, value in (("ul", self.ul), ("ll", self.ll)):
            if isinstance(value, bool) or not isinstance(value, int) or value not in (0, 1):
                raise ValueError(f"{name} must be int 0 or 1: {value!r}")


@dataclass(frozen=True)
class Plm3Report:
    overall: StageDiagnostics
    dividend_rows: tuple[StratifiedRow, ...]
    price_limit_flag_rows: tuple[StratifiedRow, ...]

    def to_dict(self) -> dict:
        return {
            "overall": self.overall.to_dict(),
            "dividend_rows": [r.to_dict() for r in self.dividend_rows],
            "price_limit_flag_rows": [
                r.to_dict() for r in self.price_limit_flag_rows
            ],
        }


def _flag_layer(flags: PriceLimitFlags) -> str:
    if flags.ul and flags.ll:
        return "ul_and_ll"
    if flags.ul:
        return "ul_only"
    if flags.ll:
        return "ll_only"
    return "no_ul_ll"


def _rows(trades: Sequence[ReplayTrade], names: Sequence[str],
          labels: Sequence[str]) -> tuple[StratifiedRow, ...]:
    total = len(trades)
    rows = []
    for name in names:
        subset = [t for t, label in zip(trades, labels) if label == name]
        share = Decimal(len(subset)) / Decimal(total) if total else Decimal("0")
        rows.append(StratifiedRow(name, compute_stage_diagnostics(subset), share))
    return tuple(rows)


def build_plm3_report(
    trades: Sequence[ReplayTrade],
    trading_calendar: Sequence[date],
    flags_by_code_date: Mapping[tuple[str, date], PriceLimitFlags],
) -> Plm3Report:
    """配当落ちカレンダー近似層と UL/LL 層の件数・損益を出す。

    トレードに対応するフラグが無い場合は、フラグ無しへ倒さず ValueError。
    余分なフラグは集計対象外として許容するが、キーと値の型は全件検証する。
    """
    trades = tuple(trades)
    for key, flags in flags_by_code_date.items():
        if (not isinstance(key, tuple) or len(key) != 2
                or not isinstance(key[0], str) or not key[0].strip()
                or isinstance(key[1], datetime) or not isinstance(key[1], date)):
            raise ValueError(f"invalid flags key: {key!r}")
        if not isinstance(flags, PriceLimitFlags):
            raise ValueError(f"flags must be PriceLimitFlags: {key!r}")

    dividend_labels = []
    flag_labels = []
    for trade in trades:
        if not isinstance(trade, ReplayTrade):
            raise ValueError("trades must contain ReplayTrade")
        key = (trade.code, trade.trading_date)
        if key not in flags_by_code_date:
            raise ValueError(f"missing UL/LL flags for trade: {key!r}")
        dividend_labels.append(
            classify_dividend_layer(trade.trading_date, trading_calendar)
        )
        flag_labels.append(_flag_layer(flags_by_code_date[key]))

    return Plm3Report(
        overall=compute_stage_diagnostics(trades),
        dividend_rows=_rows(trades, DIVIDEND_LAYERS, dividend_labels),
        price_limit_flag_rows=_rows(
            trades, PRICE_LIMIT_FLAG_LAYERS, flag_labels
        ),
    )


# ------------------------------------------------- Stage1 スイープへの配線
#
# 配線は本モジュール側に置く: stage_diagnostics.py は sp10 evaluator 閉包
# (33ファイル) の収載ファイルであり、そこへ本モジュールへの import を足すと
# 閉包と evaluator_hash が変わってしまうため変更しない (本モジュールは
# どの閉包にも収載されていない)。フラグは新規入力を作らず、PLM-2 の封印欄
# DayInput.limit_flags_by_code から導出する。


def flags_from_days(
    days: Sequence[DayInput],
) -> dict[tuple[str, date], PriceLimitFlags]:
    """DayInput.limit_flags_by_code から (code, 営業日) -> フラグ表を作る。

    同一キーで同一値の重複は許容するが、矛盾する値は ValueError。
    値が (UL, LL) の2要素でない場合と 0/1 以外は PriceLimitFlags の
    検証で ValueError になる (fail-closed)。
    """
    out: dict[tuple[str, date], PriceLimitFlags] = {}
    for day in days:
        if not isinstance(day, DayInput):
            raise ValueError("days must contain DayInput")
        if isinstance(day.trading_date, datetime) or not isinstance(
            day.trading_date, date
        ):
            raise ValueError(f"invalid trading_date: {day.trading_date!r}")
        for code, pair in day.limit_flags_by_code.items():
            try:
                ul, ll = pair
            except (TypeError, ValueError) as exc:
                raise ValueError(
                    f"limit_flags must be a (UL, LL) pair: {code!r} {pair!r}"
                ) from exc
            flags = PriceLimitFlags(ul, ll)
            key = (code, day.trading_date)
            if key in out and out[key] != flags:
                raise ValueError(f"conflicting limit flags for {key!r}")
            out[key] = flags
    return out


@dataclass(frozen=True)
class Plm3SweepEntry:
    """Stage1 スイープ1条件分の要素に PLM-3 診断を付けたレポート要素。"""

    sweep_entry: SweepEntry
    plm3_report: Plm3Report

    def to_dict(self) -> dict:
        d = self.sweep_entry.to_dict()
        d["plm3"] = self.plm3_report.to_dict()
        return d


def run_stage1_sweep_with_plm3(
    days: Sequence[DayInput],
    variants: Mapping[str, OrbParams], *,
    trading_calendar: Sequence[date],
    cost_cfg: CostConfig = CostConfig(),
    math_cfg: G1MathConfig,
    locked: LockedSizingParams,
    engine_cfg=None,
) -> tuple[Plm3SweepEntry, ...]:
    """Stage1 スイープを実行し、条件ごとに PLM-3 診断を付けた要素を返す。

    先に run_stage1_sweep をそのまま実行する (重複検知を含む従来規律は
    不変)。次に条件ごとに同一引数で replay を再実行し、取引系列の
    フィンガープリントがスイープ側と完全一致することを確認してから
    build_plm3_report を付ける (不一致は ValueError で、診断を別の
    取引系列へ貼らない)。トレードに対応するフラグが DayInput に無い
    場合は build_plm3_report の規律どおり ValueError になる。
    診断は合否・DSR へ接続しない。
    """
    days = tuple(days)
    kw = {}
    if engine_cfg is not None:
        kw["engine_cfg"] = engine_cfg
    entries = run_stage1_sweep(
        days, variants, cost_cfg=cost_cfg, math_cfg=math_cfg,
        locked=locked, **kw,
    )
    flags = flags_from_days(days)
    out: list[Plm3SweepEntry] = []
    for entry in entries:
        result = run_historical_replay(
            days, orb_params=entry.params, cost_cfg=cost_cfg,
            math_cfg=math_cfg, locked=locked, **kw,
        )
        if trade_series_fingerprint(result.trades) != entry.fingerprint:
            raise ValueError(
                f"plm3 wiring fingerprint mismatch for {entry.key!r}: "
                "replayed trades differ from the sweep entry"
            )
        out.append(Plm3SweepEntry(
            sweep_entry=entry,
            plm3_report=build_plm3_report(
                result.trades, trading_calendar, flags
            ),
        ))
    return tuple(out)
