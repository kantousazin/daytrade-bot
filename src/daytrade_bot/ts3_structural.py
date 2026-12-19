"""TS-3: Stage2 構造診断 (D4 昼休みギャップ・D5 ヒート拘束機会損失・
D6 時間帯フェーズ分解) の実装。

規約 (出典 PLAN.md TS-3、TS-1 台帳 ts1_diagnostics_registry.py の凍結定義):
  - D4 = E0 の 11:30 跨ぎ玉における後場最初実在バー open -
    前場最終実在バー close の分布、および後場寄付きが stop を下回る
    ストップ貫通の頻度と超過損失幅 (stop - pm_open)。
  - D5 = 膠着玉 (実取引 tau >= 30分 かつ |r(t)| < 0.25R) の保有時間比率、
    および膠着玉保有中にヒート上限到達で見送った有効シグナルの回数・比率。
    r(t) は欠落分を直前実在バー終値 (LOCF) で評価する (TS-2 と同一規約)。
  - D6 = E0 の前場エントリー・11:20 生存玉における4フェーズ
    (Entry→11:20 / 11:20→後場初値 / 後場初値→14:00 / 14:00→決済) の
    限界寄与。各フェーズは境界価格の差分で定義し、4フェーズ合計は
    実現粗利 (exit_ref - entry_ref) と恒等的に一致する (加法恒等式)。
  - 本モジュールは診断専用で合否ゲートに接続せず、閾値で売買を変えず、
    台帳へも書かない。新規パラメータ 0 個・DSR 追加 0。
  - 不正入力は ValueError で fail-closed に拒否し、対象 0 件の集計値は
    None で返して捏造しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import Sequence

from .mfe_mae import TradePathInput, trading_minutes_between
from .strategy_orb import MinuteBar

LUNCH_START = time(11, 30)
LUNCH_END = time(12, 30)
PHASE1_END = time(11, 20)
PHASE3_END = time(14, 0)
STAGNATION_MIN_MINUTES = 30
STAGNATION_MAX_ABS_R = Decimal("0.25")
QUANTILES: tuple[int, ...] = (25, 50, 75)
_BPS = Decimal("10000")
_ZERO = Decimal("0")


def _quantile(values: Sequence[Decimal], pct: int) -> Decimal | None:
    """nearest-rank 法の分位点。空系列は None (値を捏造しない)。"""
    if not values:
        return None
    ordered = sorted(values)
    rank = (pct * len(ordered) + 99) // 100
    return ordered[min(max(rank, 1), len(ordered)) - 1]


def _quantiles(values: Sequence[Decimal]) -> dict[int, Decimal | None]:
    return {p: _quantile(values, p) for p in QUANTILES}


def _mean(values: Sequence[Decimal]) -> Decimal | None:
    if not values:
        return None
    return sum(values) / Decimal(len(values))


def _path(trade: TradePathInput) -> list[MinuteBar]:
    return [b for b in trade.bars if trade.entry_time <= b.ts <= trade.exit_time]


def _locf_close_at(trade: TradePathInput, at: datetime) -> Decimal | None:
    """at 以前の最終実在バー終値 (LOCF)。実在バーが無ければ None。"""
    close: Decimal | None = None
    for b in trade.bars:
        if b.ts > at:
            break
        close = b.close
    return close


def _lunch_split(trade: TradePathInput) -> tuple[MinuteBar | None, MinuteBar | None]:
    """(前場最終実在バー, 後場最初実在バー)。跨ぎでなければ片方は None。"""
    am_last: MinuteBar | None = None
    pm_first: MinuteBar | None = None
    lunch_start = datetime.combine(trade.trading_date, LUNCH_START,
                                   tzinfo=trade.entry_time.tzinfo)
    lunch_end = datetime.combine(trade.trading_date, LUNCH_END,
                                 tzinfo=trade.entry_time.tzinfo)
    for b in _path(trade):
        if b.ts <= lunch_start:
            am_last = b
        if b.ts >= lunch_end and pm_first is None:
            pm_first = b
    return am_last, pm_first


def crosses_lunch(trade: TradePathInput) -> bool:
    am_last, pm_first = _lunch_split(trade)
    return am_last is not None and pm_first is not None


# ---------------------------------------------------------------- D4

@dataclass(frozen=True)
class LunchGapTrade:
    code: str
    gap_price: Decimal
    gap_r: Decimal
    gap_bps: Decimal
    stop_penetrated: bool
    excess_loss_r: Decimal  # 貫通時のみ stop-gap 分、それ以外は 0
    excess_loss_bps: Decimal


@dataclass(frozen=True)
class LunchGapReport:
    n_trades: int  # 昼休み跨ぎ対象トレード数
    gaps: tuple[LunchGapTrade, ...]
    gap_r_quantiles: dict[int, Decimal | None]
    gap_bps_quantiles: dict[int, Decimal | None]
    penetration_count: int
    penetration_ratio: Decimal | None
    excess_loss_r_mean: Decimal | None  # 貫通トレードのみの平均
    excess_loss_r_max: Decimal | None


def compute_lunch_gap(trade: TradePathInput) -> LunchGapTrade | None:
    """1トレードの D4。昼休みを跨がなければ None (対象外)。"""
    am_last, pm_first = _lunch_split(trade)
    if am_last is None or pm_first is None:
        return None
    gap = pm_first.open - am_last.close
    risk = trade.risk_r
    penetrated = pm_first.open < trade.stop_price
    excess = (trade.stop_price - pm_first.open) if penetrated else _ZERO
    return LunchGapTrade(
        code=trade.code, gap_price=gap,
        gap_r=gap / risk, gap_bps=gap / am_last.close * _BPS,
        stop_penetrated=penetrated,
        excess_loss_r=excess / risk,
        excess_loss_bps=excess / trade.entry_ref * _BPS,
    )


def compute_d4_report(inputs: Sequence[TradePathInput]) -> LunchGapReport:
    gaps = tuple(g for t in inputs if (g := compute_lunch_gap(t)) is not None)
    n = len(gaps)
    pen = [g for g in gaps if g.stop_penetrated]
    return LunchGapReport(
        n_trades=n, gaps=gaps,
        gap_r_quantiles=_quantiles([g.gap_r for g in gaps]),
        gap_bps_quantiles=_quantiles([g.gap_bps for g in gaps]),
        penetration_count=len(pen),
        penetration_ratio=(Decimal(len(pen)) / Decimal(n) if n else None),
        excess_loss_r_mean=_mean([g.excess_loss_r for g in pen]),
        excess_loss_r_max=(max(g.excess_loss_r for g in pen) if pen else None),
    )


# ---------------------------------------------------------------- D5

@dataclass(frozen=True)
class MissedSignalInput:
    code: str
    signal_time: datetime
    heat_limit_reached: bool  # ヒート上限到達が原因で見送った場合のみ True

    def __post_init__(self) -> None:
        if not isinstance(self.signal_time, datetime):
            raise ValueError("signal_time must be a datetime")


@dataclass(frozen=True)
class StagnationTrade:
    code: str
    eligible_minutes: int  # tau >= 30 の評価点数 (tau=30..exit_elapsed)
    stagnant_minutes: int
    ratio: Decimal | None  # eligible=0 のとき None


@dataclass(frozen=True)
class HeatBoundReport:
    n_trades: int
    per_trade: tuple[StagnationTrade, ...]
    aggregate_ratio: Decimal | None  # 全トレード合算の膠着時間比率
    missed_total: int  # ヒート上限原因の見送り総数
    missed_due_stagnation: int  # うち膠着玉保有中に発生した件数
    missed_ratio: Decimal | None  # missed_due_stagnation / total_valid_signals


def _locf_r_at(trade: TradePathInput, at: datetime) -> Decimal | None:
    close = _locf_close_at(trade, at)
    if close is None:
        return None
    return (close - trade.entry_ref) / trade.risk_r


def is_stagnant_at(trade: TradePathInput, at: datetime) -> bool:
    """at 時点で trade が膠着状態か (tau>=30 かつ LOCF で |r|<0.25R)。"""
    if not (trade.entry_time <= at < trade.exit_time):
        return False
    if at.date() != trade.trading_date:
        return False
    tau = trading_minutes_between(trade.entry_time, at)
    if tau < STAGNATION_MIN_MINUTES:
        return False
    r = _locf_r_at(trade, at)
    return r is not None and abs(r) < STAGNATION_MAX_ABS_R


def compute_stagnation(trade: TradePathInput) -> StagnationTrade:
    """膠着時間比率。評価点は実在バーのうち tau>=30 のもの (LOCF 終値)。"""
    eligible = 0
    stagnant = 0
    for b in _path(trade):
        tau = trading_minutes_between(trade.entry_time, b.ts)
        if tau < STAGNATION_MIN_MINUTES:
            continue
        eligible += 1
        r = (b.close - trade.entry_ref) / trade.risk_r
        if abs(r) < STAGNATION_MAX_ABS_R:
            stagnant += 1
    return StagnationTrade(
        code=trade.code, eligible_minutes=eligible, stagnant_minutes=stagnant,
        ratio=(Decimal(stagnant) / Decimal(eligible) if eligible else None),
    )


def compute_d5_report(inputs: Sequence[TradePathInput],
                      missed_signals: Sequence[MissedSignalInput] = (),
                      total_valid_signals: int | None = None) -> HeatBoundReport:
    per_trade = tuple(compute_stagnation(t) for t in inputs)
    total_eligible = sum(s.eligible_minutes for s in per_trade)
    total_stagnant = sum(s.stagnant_minutes for s in per_trade)

    heat_missed = [m for m in missed_signals if m.heat_limit_reached]
    if total_valid_signals is not None:
        if total_valid_signals < 0:
            raise ValueError("total_valid_signals must be >= 0")
        if total_valid_signals < len(missed_signals):
            raise ValueError("total_valid_signals must be >= number of missed signals")
    due = 0
    for m in heat_missed:
        if any(t.trading_date == m.signal_time.date()
               and is_stagnant_at(t, m.signal_time) for t in inputs):
            due += 1
    denominator = (total_valid_signals if total_valid_signals is not None
                   else len(missed_signals))
    return HeatBoundReport(
        n_trades=len(per_trade), per_trade=per_trade,
        aggregate_ratio=(Decimal(total_stagnant) / Decimal(total_eligible)
                         if total_eligible else None),
        missed_total=len(heat_missed),
        missed_due_stagnation=due,
        missed_ratio=(Decimal(due) / Decimal(denominator) if denominator else None),
    )


# ---------------------------------------------------------------- D6

@dataclass(frozen=True)
class PhaseContribution:
    code: str
    phase_prices: tuple[Decimal, Decimal, Decimal, Decimal]
    total_price: Decimal  # exit_ref - entry_ref (4フェーズ合計と恒等一致)

    @property
    def phase_r(self) -> tuple[Decimal, ...]:
        return self.phase_prices  # 価格差分そのもの (R換算は集計側で銘柄別に行う)


@dataclass(frozen=True)
class PhaseReport:
    n_trades: int
    per_trade: tuple[PhaseContribution, ...]
    phase_sum_prices: tuple[Decimal, Decimal, Decimal, Decimal]
    total_sum_price: Decimal


def compute_phase_contribution(trade: TradePathInput,
                               risk_r: Decimal | None = None) -> PhaseContribution | None:
    """1トレードの D6。前場エントリーで 11:20 時点生存でなければ None。

    境界価格: p0=entry_ref, p1=11:20 の LOCF 終値, p2=後場最初実在バー open
    (後場バーが決済前に無ければ exit_ref), p3=14:00 の LOCF 終値
    (14:00 以前に決済していれば exit_ref), p4=exit_ref。
    フェーズ差分 (p1-p0, p2-p1, p3-p2, p4-p3) の合計は p4-p0 と恒等一致する。
    """
    _ = risk_r
    phase1_end = datetime.combine(trade.trading_date, PHASE1_END,
                                  tzinfo=trade.entry_time.tzinfo)
    if trade.entry_time >= phase1_end or trade.exit_time <= phase1_end:
        return None
    p0 = trade.entry_ref
    p1 = _locf_close_at(trade, phase1_end)
    if p1 is None:
        return None
    _am, pm_first = _lunch_split(trade)
    if pm_first is not None and trade.exit_time >= pm_first.ts:
        p2 = pm_first.open
    else:
        p2 = trade.exit_ref
    phase3_end = datetime.combine(trade.trading_date, PHASE3_END,
                                  tzinfo=trade.entry_time.tzinfo)
    if p2 == trade.exit_ref and (pm_first is None or trade.exit_time < pm_first.ts):
        p3 = trade.exit_ref
    elif trade.exit_time <= phase3_end:
        p3 = trade.exit_ref
    else:
        locf = _locf_close_at(trade, phase3_end)
        p3 = locf if locf is not None else p2
    p4 = trade.exit_ref
    phases = (p1 - p0, p2 - p1, p3 - p2, p4 - p3)
    total = p4 - p0
    if sum(phases) != total:  # Decimal の差分分解であり構造的に一致するはず
        raise ValueError("phase contributions must sum to realized gross")
    return PhaseContribution(code=trade.code, phase_prices=phases,
                             total_price=total)


def compute_d6_report(inputs: Sequence[TradePathInput]) -> PhaseReport:
    per_trade = tuple(c for t in inputs
                      if (c := compute_phase_contribution(t)) is not None)
    sums = tuple(
        sum((c.phase_prices[i] for c in per_trade), _ZERO) for i in range(4)
    )
    return PhaseReport(
        n_trades=len(per_trade), per_trade=per_trade,
        phase_sum_prices=sums,  # type: ignore[arg-type]
        total_sum_price=sum((c.total_price for c in per_trade), _ZERO),
    )


# ---------------------------------------------------------------- 統合

@dataclass(frozen=True)
class Ts3Report:
    d4: LunchGapReport
    d5: HeatBoundReport
    d6: PhaseReport


def compute_ts3_report(inputs: Sequence[TradePathInput],
                       missed_signals: Sequence[MissedSignalInput] = (),
                       total_valid_signals: int | None = None) -> Ts3Report:
    """D4〜D6 の統合診断レポート (ゲート非接続・診断専用)。"""
    return Ts3Report(
        d4=compute_d4_report(inputs),
        d5=compute_d5_report(inputs, missed_signals, total_valid_signals),
        d6=compute_d6_report(inputs),
    )
