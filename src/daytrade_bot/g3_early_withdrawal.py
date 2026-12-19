"""G3 早期撤退（フェイルファスト）条件の純粋判定コア。

PLAN.md G3 のうち実運用・実観測配線を除く早期撤退だけを先行実装する。
実現＋評価の累積損失が15,000円に到達したら即終了とし、50往復または
20営業日のいずれか早い時点の中間チェックポイントでは、実測平均往復
コストがバックテスト想定の2.0倍超、または累積純損益が-7,500円以下
かつ実測PF<0.85 なら即停止する。日次／月次損失上限への到達は当該
期間の新規発注停止として返す（上限の本番値は捏造せず呼び出し側明示）。

呼び出し側はチェックポイント到達時点で本関数を呼び、通過済みなら
``checkpoint_already_passed=True`` を渡す。後日の状態を渡しても本コアは
過去のチェックポイント時点を復元できない。判定に必要な実測コスト／PF
が欠ける場合は値を捏造せず ValueError で止める。取引が無ければコスト
条件は成立せず、損失条件に触れていなければ PF も要求しない。注入
データのみで実口座・ネットワーク・壁時計・実発注には触れない。
現物限定・ブラックリストは変更しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Tuple

MAX_CUMULATIVE_LOSS_YEN = Decimal("15000")
CHECKPOINT_ROUND_TRIPS = 50
CHECKPOINT_BUSINESS_DAYS = 20
CHECKPOINT_LOSS_YEN = Decimal("7500")
CHECKPOINT_MAX_COST_MULTIPLE = Decimal("2.0")
CHECKPOINT_MIN_PROFIT_FACTOR = Decimal("0.85")


def _count(name, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _decimal(name, value, *, positive=False, non_negative=False,
             allow_infinity=False):
    if not isinstance(value, Decimal):
        raise ValueError(f"{name} must be a finite Decimal")
    # 既存PF定義（損失0・利益>0は +Infinity）だけを明示許可する。
    if allow_infinity and value == Decimal("Infinity"):
        return value
    if not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


@dataclass(frozen=True)
class G3EarlyWithdrawalState:
    operating_days: int
    round_trips: int
    realized_pnl_yen: Decimal
    unrealized_pnl_yen: Decimal
    measured_avg_round_trip_cost_yen: Optional[Decimal]
    assumed_avg_round_trip_cost_yen: Decimal
    profit_factor: Optional[Decimal]
    daily_pnl_yen: Decimal
    daily_loss_limit_yen: Decimal
    monthly_pnl_yen: Decimal
    monthly_loss_limit_yen: Decimal
    checkpoint_already_passed: bool = False

    def __post_init__(self):
        _count("operating_days", self.operating_days)
        _count("round_trips", self.round_trips)
        for name in ("realized_pnl_yen", "unrealized_pnl_yen",
                     "daily_pnl_yen", "monthly_pnl_yen"):
            _decimal(name, getattr(self, name))
        _decimal("assumed_avg_round_trip_cost_yen",
                 self.assumed_avg_round_trip_cost_yen, positive=True)
        _decimal("daily_loss_limit_yen", self.daily_loss_limit_yen, positive=True)
        _decimal("monthly_loss_limit_yen", self.monthly_loss_limit_yen, positive=True)
        if self.measured_avg_round_trip_cost_yen is not None:
            _decimal("measured_avg_round_trip_cost_yen",
                     self.measured_avg_round_trip_cost_yen, non_negative=True)
        if self.profit_factor is not None:
            _decimal("profit_factor", self.profit_factor, non_negative=True,
                     allow_infinity=True)
        if not isinstance(self.checkpoint_already_passed, bool):
            raise ValueError("checkpoint_already_passed must be a bool")

    @property
    def total_pnl_yen(self) -> Decimal:
        return self.realized_pnl_yen + self.unrealized_pnl_yen


@dataclass(frozen=True)
class G3EarlyWithdrawalVerdict:
    action: str  # continue / stop_new_entries_day / stop_new_entries_month / stop_phase2
    reasons: Tuple[str, ...]
    checkpoint_evaluated: bool
    total_pnl_yen: Decimal

    @property
    def new_entries_allowed(self) -> bool:
        return self.action == "continue"

    @property
    def phase2_terminated(self) -> bool:
        return self.action == "stop_phase2"


def evaluate_g3_early_withdrawal(
        state: G3EarlyWithdrawalState) -> G3EarlyWithdrawalVerdict:
    if not isinstance(state, G3EarlyWithdrawalState):
        raise ValueError("state must be a G3EarlyWithdrawalState")
    total = state.total_pnl_yen
    reasons = []
    if total <= -MAX_CUMULATIVE_LOSS_YEN:
        reasons.append("cumulative_loss_reached_15000_yen")

    checkpoint_due = (
        not state.checkpoint_already_passed
        and (state.round_trips >= CHECKPOINT_ROUND_TRIPS
             or state.operating_days >= CHECKPOINT_BUSINESS_DAYS)
    )
    if checkpoint_due:
        if state.round_trips:
            if state.measured_avg_round_trip_cost_yen is None:
                raise ValueError(
                    "measured_avg_round_trip_cost_yen is required at checkpoint")
            if (state.measured_avg_round_trip_cost_yen
                    > state.assumed_avg_round_trip_cost_yen
                    * CHECKPOINT_MAX_COST_MULTIPLE):
                reasons.append("checkpoint_cost_above_2x_assumed")
        if total <= -CHECKPOINT_LOSS_YEN:
            if state.profit_factor is None:
                raise ValueError("profit_factor is required at checkpoint loss")
            if state.profit_factor < CHECKPOINT_MIN_PROFIT_FACTOR:
                reasons.append("checkpoint_loss_and_profit_factor")

    period_reasons = []
    if state.daily_pnl_yen <= -state.daily_loss_limit_yen:
        period_reasons.append("daily_loss_limit_reached")
    if state.monthly_pnl_yen <= -state.monthly_loss_limit_yen:
        period_reasons.append("monthly_loss_limit_reached")

    if reasons:
        action = "stop_phase2"
    elif "monthly_loss_limit_reached" in period_reasons:
        action = "stop_new_entries_month"
    elif period_reasons:
        action = "stop_new_entries_day"
    else:
        action = "continue"
    return G3EarlyWithdrawalVerdict(
        action, tuple(reasons + period_reasons), checkpoint_due, total)
