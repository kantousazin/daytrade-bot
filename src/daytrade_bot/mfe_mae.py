"""TS-2: MFE/MAE 診断算出器 (D1〜D3) の実装。

規約 (出典 PLAN.md TS-2、TS-1 台帳 ts1_diagnostics_registry.py の凍結定義):
  - D1 = エントリー後 tau 実取引分時点の MFE・MAE・評価損益の四分位
    (全エントリーコホートと保有継続コホートの2表並列)。
  - D2 = MFE/MAE 到達時刻分布と到達順序比率。
  - D3 = 差額吐き出し量 G_i (主指標) と MFE>=0.5R サブセット限定の
    実現捕捉率 eta_i (補助指標、ゼロ除算回避)。
  - 実経過分数は昼休み (11:30-12:30) を除外した実取引分で数える。
  - 欠落分は直前実在バーの終値 (LOCF) で評価する。
  - MFE の主系列は Stop-First 保守系列 MFE_strict: ストップ到達バーの
    高値は数えず、そのバー以降は累積しない。参考系列 MFE_optimistic は
    全バーの高値を数える。同一バーで low<=stop かつ high>entry_ref の
    バーは曖昧フラグを立てる。
  - 正規化は R 倍数 (R = entry_ref - stop_price) と bps の併記。
  - 本モジュールは診断専用で合否ゲートに接続せず、閾値を持たず、
    台帳へも書かない (gate_connected=False は TS-1 台帳で凍結済み)。
  - 不正入力は ValueError で fail-closed に拒否する。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time
from decimal import Decimal
from typing import Mapping, Sequence

from .strategy_orb import MinuteBar

TAU_MINUTES: tuple[int, ...] = (5, 10, 15, 30, 60)
QUANTILES_D1: tuple[int, ...] = (25, 50, 75)
QUANTILES_D2: tuple[int, ...] = (10, 25, 50, 75, 90)
LUNCH_START = time(11, 30)
LUNCH_END = time(12, 30)
ETA_MIN_MFE_R = Decimal("0.5")
_BPS = Decimal("10000")


def trading_minutes_between(start: datetime, end: datetime) -> int:
    """昼休み (11:30-12:30) を除外した実経過分数 (同一営業日内専用)。

    例: 11:20 -> 12:35 は 10 + 5 = 15 実取引分。
    """
    if start.date() != end.date():
        raise ValueError("trading_minutes_between requires the same calendar day")
    if end < start:
        raise ValueError("end must be >= start")
    total = int((end - start).total_seconds() // 60)
    lunch_lo = datetime.combine(start.date(), LUNCH_START, tzinfo=start.tzinfo)
    lunch_hi = datetime.combine(start.date(), LUNCH_END, tzinfo=start.tzinfo)
    overlap_lo = max(start, lunch_lo)
    overlap_hi = min(end, lunch_hi)
    if overlap_hi > overlap_lo:
        total -= int((overlap_hi - overlap_lo).total_seconds() // 60)
    return total


def _quantile(values: Sequence[Decimal], pct: int) -> Decimal | None:
    """nearest-rank 法の分位点。空系列は None (値を捏造しない)。"""
    if not values:
        return None
    ordered = sorted(values)
    rank = (pct * len(ordered) + 99) // 100  # ceil(pct/100 * n), 1-indexed
    return ordered[min(max(rank, 1), len(ordered)) - 1]


def _quantiles(values: Sequence[Decimal], pcts: tuple[int, ...]) -> dict[int, Decimal | None]:
    return {p: _quantile(values, p) for p in pcts}


def _mean(values: Sequence[Decimal]) -> Decimal | None:
    if not values:
        return None
    return sum(values) / Decimal(len(values))


@dataclass(frozen=True)
class TradePathInput:
    code: str
    trading_date: date
    entry_time: datetime
    exit_time: datetime
    entry_ref: Decimal
    exit_ref: Decimal
    stop_price: Decimal
    bars: Sequence[MinuteBar]  # 当該銘柄・当日の全実在バー (時刻昇順)

    def __post_init__(self) -> None:
        for name, v in (("entry_ref", self.entry_ref), ("exit_ref", self.exit_ref),
                        ("stop_price", self.stop_price)):
            if not isinstance(v, Decimal) or not v.is_finite():
                raise ValueError(f"{name} must be a finite Decimal")
        if self.entry_ref <= 0 or self.exit_ref <= 0:
            raise ValueError("entry_ref/exit_ref must be positive")
        if not (Decimal("0") < self.stop_price < self.entry_ref):
            raise ValueError("stop_price must satisfy 0 < stop < entry_ref (long only)")
        if self.entry_time.date() != self.trading_date or self.exit_time.date() != self.trading_date:
            raise ValueError("entry/exit times must be on trading_date")
        if self.exit_time < self.entry_time:
            raise ValueError("exit_time must be >= entry_time")
        prev_ts = None
        for b in self.bars:
            if b.ts.date() != self.trading_date:
                raise ValueError("bar date must equal trading_date")
            if prev_ts is not None and b.ts <= prev_ts:
                raise ValueError("bars must be strictly increasing in ts")
            prev_ts = b.ts
            for v in (b.open, b.high, b.low, b.close):
                if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
                    raise ValueError("bar prices must be positive finite Decimals")
            if b.high < b.low or b.high < max(b.open, b.close) or b.low > min(b.open, b.close):
                raise ValueError("bar OHLC is inconsistent")

    @property
    def risk_r(self) -> Decimal:
        return self.entry_ref - self.stop_price


@dataclass(frozen=True)
class SnapshotPoint:
    tau: int
    mfe_strict_r: Decimal
    mae_r: Decimal
    r_r: Decimal  # 評価損益 (決済済みは実現損益で固定)
    still_holding: bool


@dataclass(frozen=True)
class TradeExcursion:
    code: str
    trading_date: date
    mfe_strict_r: Decimal
    mfe_optimistic_r: Decimal
    mae_r: Decimal
    mfe_strict_bps: Decimal
    mfe_optimistic_bps: Decimal
    mae_bps: Decimal
    realized_r: Decimal
    realized_bps: Decimal
    giveback_r: Decimal
    giveback_bps: Decimal
    eta: Decimal | None  # MFE_strict >= 0.5R のときのみ (それ以外は None)
    ambiguous: bool
    arrival_mfe_min: int | None
    arrival_mae_min: int | None
    arrival_order: str | None  # mfe_first | mae_first | same_bar_ambiguous | None
    exit_elapsed_min: int
    snapshots: Mapping[int, SnapshotPoint] = field(default_factory=dict)


def compute_trade_excursion(trade: TradePathInput) -> TradeExcursion:
    """1トレードの MFE/MAE 経路診断 (D1 スナップショット込み) を算出する。"""
    risk = trade.risk_r
    entry = trade.entry_ref
    path = [b for b in trade.bars if trade.entry_time <= b.ts <= trade.exit_time]
    exit_elapsed = trading_minutes_between(trade.entry_time, trade.exit_time)

    def elapsed(b: MinuteBar) -> int:
        return trading_minutes_between(trade.entry_time, b.ts)

    # --- 全期間の累積 (strict は最初のストップ到達バーで高値累積を打ち切る) ---
    best_high_strict = entry
    best_high_opt = entry
    worst_low = entry
    strict_frozen = False
    ambiguous = False
    arrival_mfe: int | None = None
    arrival_mae: int | None = None
    for b in path:
        stop_hit = b.low <= trade.stop_price
        if stop_hit and b.high > entry:
            ambiguous = True
        if b.high > best_high_opt:
            best_high_opt = b.high
        if not strict_frozen:
            if stop_hit:
                strict_frozen = True  # Stop-First: このバーの高値は数えない
            elif b.high > best_high_strict:
                best_high_strict = b.high
        if b.low < worst_low:
            worst_low = b.low
    mfe_strict_r = (best_high_strict - entry) / risk
    mfe_opt_r = (best_high_opt - entry) / risk
    mae_r = (entry - worst_low) / risk

    # 到達時刻: strict 累積が最終値へ初めて達したバーの実経過分
    if mfe_strict_r > 0:
        run = entry
        frozen = False
        for b in path:
            if b.low <= trade.stop_price:
                frozen = True
            if not frozen and b.high > run:
                run = b.high
                if run == best_high_strict:
                    arrival_mfe = elapsed(b)
                    break
    if mae_r > 0:
        run_low = entry
        for b in path:
            if b.low < run_low:
                run_low = b.low
                if run_low == worst_low:
                    arrival_mae = elapsed(b)
                    break
    if arrival_mfe is None and arrival_mae is None:
        order = None
    elif arrival_mae is None or (arrival_mfe is not None and arrival_mfe < arrival_mae):
        order = "mfe_first"
    elif arrival_mfe is None or arrival_mae < arrival_mfe:
        order = "mae_first"
    else:
        order = "same_bar_ambiguous"

    realized_r = (trade.exit_ref - entry) / risk
    realized_bps = (trade.exit_ref - entry) / entry * _BPS
    mfe_strict_bps = (best_high_strict - entry) / entry * _BPS
    mfe_opt_bps = (best_high_opt - entry) / entry * _BPS
    mae_bps = (entry - worst_low) / entry * _BPS
    eta = (realized_r / mfe_strict_r) if mfe_strict_r >= ETA_MIN_MFE_R else None

    # --- D1 スナップショット (LOCF 評価) ---
    snapshots: dict[int, SnapshotPoint] = {}
    for tau in TAU_MINUTES:
        run_high = entry
        run_low = entry
        frozen = False
        locf_close: Decimal | None = None
        for b in path:
            if elapsed(b) > tau:
                break
            locf_close = b.close
            if b.low < run_low:
                run_low = b.low
            if b.low <= trade.stop_price:
                frozen = True
            elif not frozen and b.high > run_high:
                run_high = b.high
        if exit_elapsed <= tau:
            r_at = realized_r
        elif locf_close is None:
            r_at = Decimal("0")
        else:
            r_at = (locf_close - entry) / risk
        snapshots[tau] = SnapshotPoint(
            tau=tau,
            mfe_strict_r=(run_high - entry) / risk,
            mae_r=(entry - run_low) / risk,
            r_r=r_at,
            still_holding=exit_elapsed > tau,
        )

    return TradeExcursion(
        code=trade.code, trading_date=trade.trading_date,
        mfe_strict_r=mfe_strict_r, mfe_optimistic_r=mfe_opt_r, mae_r=mae_r,
        mfe_strict_bps=mfe_strict_bps, mfe_optimistic_bps=mfe_opt_bps, mae_bps=mae_bps,
        realized_r=realized_r, realized_bps=realized_bps,
        giveback_r=mfe_strict_r - realized_r, giveback_bps=mfe_strict_bps - realized_bps,
        eta=eta, ambiguous=ambiguous,
        arrival_mfe_min=arrival_mfe, arrival_mae_min=arrival_mae, arrival_order=order,
        exit_elapsed_min=exit_elapsed, snapshots=snapshots,
    )


@dataclass(frozen=True)
class CohortStats:
    n: int
    mfe_strict_r: Mapping[int, Decimal | None]
    mae_r: Mapping[int, Decimal | None]
    r_r: Mapping[int, Decimal | None]


@dataclass(frozen=True)
class MfeMaeReport:
    n_trades: int
    trades: tuple[TradeExcursion, ...]
    d1: Mapping[int, Mapping[str, CohortStats]]  # tau -> {all_entries, still_holding}
    d2_mfe_arrival_quantiles: Mapping[int, Decimal | None]
    d2_mae_arrival_quantiles: Mapping[int, Decimal | None]
    d2_order_counts: Mapping[str, int]
    d2_order_ratios: Mapping[str, Decimal | None]
    ambiguous_flag_rate: Decimal | None
    d3_giveback_r_mean: Decimal | None
    d3_giveback_bps_mean: Decimal | None
    d3_eta_n: int
    d3_eta_mean: Decimal | None


def compute_mfe_mae_report(inputs: Sequence[TradePathInput]) -> MfeMaeReport:
    """D1〜D3 の集計レポートを算出する (0件時は値を捏造せず None/空で返す)。"""
    trades = tuple(compute_trade_excursion(t) for t in inputs)
    n = len(trades)

    d1: dict[int, dict[str, CohortStats]] = {}
    for tau in TAU_MINUTES:
        cohorts: dict[str, CohortStats] = {}
        for name, subset in (
            ("all_entries", trades),
            ("still_holding", tuple(t for t in trades if t.snapshots[tau].still_holding)),
        ):
            cohorts[name] = CohortStats(
                n=len(subset),
                mfe_strict_r=_quantiles([t.snapshots[tau].mfe_strict_r for t in subset], QUANTILES_D1),
                mae_r=_quantiles([t.snapshots[tau].mae_r for t in subset], QUANTILES_D1),
                r_r=_quantiles([t.snapshots[tau].r_r for t in subset], QUANTILES_D1),
            )
        d1[tau] = cohorts

    mfe_arr = [Decimal(t.arrival_mfe_min) for t in trades if t.arrival_mfe_min is not None]
    mae_arr = [Decimal(t.arrival_mae_min) for t in trades if t.arrival_mae_min is not None]
    order_counts = {"mfe_first": 0, "mae_first": 0, "same_bar_ambiguous": 0}
    for t in trades:
        if t.arrival_order is not None:
            order_counts[t.arrival_order] += 1
    order_total = sum(order_counts.values())
    order_ratios = {
        k: (Decimal(v) / Decimal(order_total) if order_total else None)
        for k, v in order_counts.items()
    }
    etas = [t.eta for t in trades if t.eta is not None]

    return MfeMaeReport(
        n_trades=n,
        trades=trades,
        d1=d1,
        d2_mfe_arrival_quantiles=_quantiles(mfe_arr, QUANTILES_D2),
        d2_mae_arrival_quantiles=_quantiles(mae_arr, QUANTILES_D2),
        d2_order_counts=order_counts,
        d2_order_ratios=order_ratios,
        ambiguous_flag_rate=(Decimal(sum(1 for t in trades if t.ambiguous)) / Decimal(n)
                             if n else None),
        d3_giveback_r_mean=_mean([t.giveback_r for t in trades]),
        d3_giveback_bps_mean=_mean([t.giveback_bps for t in trades]),
        d3_eta_n=len(etas),
        d3_eta_mean=_mean(etas),
    )
