"""G3 B（統計的パフォーマンス・実コスト耐性・モデル整合性）の純粋判定コア。

PLAN.md G3 B のうち実運用・実観測配線・バックテスター再実行そのものを
除く判定だけを先行実装する。平均純期待値は0より大きいだけでなく
max(実測平均往復コスト×1.5, 平均1トレード投入金額×0.0005) を厳密に
上回ることを要求する（5bpsの絶対下限フロア）。トリムは g1_runner と
同じく損益上位 ceil(5%) 件を除外し、PFも既存定義（損失0・利益>0は
+Infinity、利益も損失も0は未定義）に合わせる。最大DDと最大累積損失は
実現損益だけで楽観化せず、呼び出し側が時系列で渡す実現＋評価の累積
損益観測列から算出する。観測列の末尾は往復合計と一致しなければ
fail-closed で止める（建玉が残ったまま・観測漏れのまま判定しない）。
バックテスター再検証は証拠（純益・PF）が無ければ値を捏造せず不合格
理由に残す。サンプル数・期間は G3 A の責務で本コアでは重複判定しない。
注入データのみで実口座・ネットワーク・壁時計・実発注には触れない。
現物限定・ブラックリストは変更しない。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Iterable, Optional, Tuple

COST_FLOOR_MULTIPLIER = Decimal("1.5")
ABSOLUTE_FLOOR_FRACTION = Decimal("0.0005")
MIN_PROFIT_FACTOR = Decimal("1.15")
MAX_DRAWDOWN_FRACTION = Decimal("0.08")
MAX_CUMULATIVE_LOSS_YEN = Decimal("15000")
MAX_WIN_RATE_DROP = Decimal("0.08")
MAX_R_DROP = Decimal("0.15")
MAX_COST_RATIO = Decimal("1.5")


def _decimal(name, value, *, allow_infinity=False):
    if not isinstance(value, Decimal):
        raise ValueError(f"{name} must be a Decimal")
    if allow_infinity and value == Decimal("Infinity"):
        return value
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


@dataclass(frozen=True)
class G3MeasuredRoundTrip:
    trade_date: date
    net_pnl_yen: Decimal          # 実測スリッページ・スプレッド控除後
    round_trip_cost_yen: Decimal
    invested_yen: Decimal
    r_multiple: Decimal

    def __post_init__(self):
        if not isinstance(self.trade_date, date) or isinstance(self.trade_date, datetime):
            raise ValueError("trade_date must be a date")
        _decimal("net_pnl_yen", self.net_pnl_yen)
        _decimal("round_trip_cost_yen", self.round_trip_cost_yen)
        _decimal("invested_yen", self.invested_yen)
        _decimal("r_multiple", self.r_multiple)
        if self.round_trip_cost_yen < 0:
            raise ValueError("round_trip_cost_yen must be >= 0")
        if self.invested_yen <= 0:
            raise ValueError("invested_yen must be > 0")


@dataclass(frozen=True)
class G3BacktestReference:
    oos_win_rate: Decimal
    oos_mean_r: Decimal
    assumed_mean_round_trip_cost_yen: Decimal
    # 実測誤差反映後の同一OOS再実行の証拠。未実施は None（捏造しない）
    revalidation_net_profit_yen: Optional[Decimal]
    revalidation_profit_factor: Optional[Decimal]

    def __post_init__(self):
        _decimal("oos_win_rate", self.oos_win_rate)
        _decimal("oos_mean_r", self.oos_mean_r)
        _decimal("assumed_mean_round_trip_cost_yen",
                 self.assumed_mean_round_trip_cost_yen)
        if not Decimal("0") <= self.oos_win_rate <= Decimal("1"):
            raise ValueError("oos_win_rate must be within [0, 1]")
        if self.assumed_mean_round_trip_cost_yen < 0:
            raise ValueError("assumed cost must be >= 0")
        if self.revalidation_net_profit_yen is not None:
            _decimal("revalidation_net_profit_yen",
                     self.revalidation_net_profit_yen)
        if self.revalidation_profit_factor is not None:
            _decimal("revalidation_profit_factor",
                     self.revalidation_profit_factor, allow_infinity=True)
            if self.revalidation_profit_factor < 0:
                raise ValueError("revalidation_profit_factor must be >= 0")


@dataclass(frozen=True)
class G3SectionBVerdict:
    passed: bool
    reasons: Tuple[str, ...]
    round_trips: int
    mean_net_pnl_yen: Decimal
    expectancy_floor_yen: Decimal
    trimmed_mean_net_pnl_yen: Optional[Decimal]
    profit_factor: Optional[Decimal]
    max_drawdown_yen: Decimal
    max_cumulative_loss_yen: Decimal
    win_rate: Decimal
    mean_r: Decimal
    mean_round_trip_cost_yen: Decimal


def evaluate_g3_section_b(round_trips: Iterable[G3MeasuredRoundTrip],
                          cumulative_pnl_observations_yen: Iterable[Decimal],
                          capital_c2_yen: Decimal,
                          reference: G3BacktestReference
                          ) -> G3SectionBVerdict:
    trips = tuple(round_trips)
    if not trips:
        raise ValueError("round_trips must not be empty")
    for t in trips:
        if not isinstance(t, G3MeasuredRoundTrip):
            raise ValueError("round_trips must contain G3MeasuredRoundTrip")
    if tuple(t.trade_date for t in trips) != tuple(
            sorted(t.trade_date for t in trips)):
        raise ValueError("round_trips must be chronological")
    _decimal("capital_c2_yen", capital_c2_yen)
    if capital_c2_yen <= 0:
        raise ValueError("capital_c2_yen must be > 0")
    if not isinstance(reference, G3BacktestReference):
        raise ValueError("reference must be G3BacktestReference")

    observations = tuple(cumulative_pnl_observations_yen)
    if not observations:
        raise ValueError("cumulative pnl observations must not be empty")
    for v in observations:
        _decimal("cumulative_pnl_observations_yen", v)
    total = sum((t.net_pnl_yen for t in trips), Decimal("0"))
    if observations[-1] != total:
        raise ValueError(
            "final cumulative pnl must equal total round-trip net pnl")

    n = len(trips)
    mean_net = total / n
    mean_cost = sum((t.round_trip_cost_yen for t in trips), Decimal("0")) / n
    mean_invested = sum((t.invested_yen for t in trips), Decimal("0")) / n
    floor = max(mean_cost * COST_FLOOR_MULTIPLIER,
                mean_invested * ABSOLUTE_FLOOR_FRACTION)

    drop = math.ceil(Decimal("0.05") * n)
    remaining = sorted((t.net_pnl_yen for t in trips), reverse=True)[drop:]
    trimmed_mean = (sum(remaining, Decimal("0")) / len(remaining)
                    if remaining else None)

    gross_profit = sum((t.net_pnl_yen for t in trips if t.net_pnl_yen > 0),
                       Decimal("0"))
    gross_loss = -sum((t.net_pnl_yen for t in trips if t.net_pnl_yen < 0),
                      Decimal("0"))
    if gross_loss > 0:
        pf = gross_profit / gross_loss
    elif gross_profit > 0:
        pf = Decimal("Infinity")
    else:
        pf = None

    peak = Decimal("0")
    max_dd = Decimal("0")
    for v in observations:
        peak = max(peak, v)
        max_dd = max(max_dd, peak - v)
    max_cum_loss = max(Decimal("0"), -min(observations))

    win_rate = Decimal(sum(1 for t in trips if t.net_pnl_yen > 0)) / n
    mean_r = sum((t.r_multiple for t in trips), Decimal("0")) / n

    reasons = []
    if mean_net <= 0 or mean_net <= floor:
        reasons.append("mean_net_expectancy_not_above_floor")
    if trimmed_mean is None or trimmed_mean <= 0:
        reasons.append("trimmed_mean_not_positive")
    if pf is None or pf < MIN_PROFIT_FACTOR:
        reasons.append("profit_factor_below_1_15")
    if max_dd >= capital_c2_yen * MAX_DRAWDOWN_FRACTION:
        reasons.append("max_drawdown_not_below_8_percent_of_c2")
    if max_cum_loss > MAX_CUMULATIVE_LOSS_YEN:
        reasons.append("max_cumulative_loss_above_15000_yen")
    if win_rate < reference.oos_win_rate - MAX_WIN_RATE_DROP:
        reasons.append("win_rate_more_than_8pt_below_oos")
    if mean_r < reference.oos_mean_r - MAX_R_DROP:
        reasons.append("mean_r_more_than_0_15_below_oos")
    if mean_cost > reference.assumed_mean_round_trip_cost_yen * MAX_COST_RATIO:
        reasons.append("mean_cost_above_1_5x_assumed")
    if (reference.revalidation_net_profit_yen is None
            or reference.revalidation_profit_factor is None):
        reasons.append("backtester_revalidation_evidence_missing")
    elif (reference.revalidation_net_profit_yen <= 0
            or reference.revalidation_profit_factor < MIN_PROFIT_FACTOR):
        reasons.append("backtester_revalidation_failed")

    return G3SectionBVerdict(
        not reasons, tuple(reasons), n, mean_net, floor, trimmed_mean, pf,
        max_dd, max_cum_loss, win_rate, mean_r, mean_cost)
