"""UC-1 間引き対照 (thinning control) の診断モジュール。

目的:
    候補戦略のトレード集合が「ベースラインのトレードを単に間引いただけ」の場合と
    比べて良いのか悪いのかを、同件数のランダム間引き分布に対する位置 (パーセンタイル)
    で診断する。

規約:
    - 診断専用。G1 ゲートの合否判定には接続しない (判定ロジックはこの結果を読まない)。
    - DSR (Deflated Sharpe Ratio) の試行回数には数えない。対照分布の計算そのものは
      新たな戦略候補の試行ではないため、試行カウントを増やさない。
    - 間引きは「トレード丸ごと」の非復元ランダム抽出で行う。各トレードの qty は
      元の値 (100株単位) のまま保持し、qty を比例縮小したり 0 株へ丸めたりしない。
    - 乱数は random.Random(seed) で固定し、同じ seed なら抽出添字・分布・
      パーセンタイルが完全に再現する。
    - OOS モード (is_oos=True) では集計値 (件数・パーセンタイル) だけを出力し、
      反復ごとの標本・抽出添字は保持も出力もしない (fail-closed)。
      percentile_of も OOS では None を返し、値を捏造しない。

指標:
    - 最大ドローダウンは決済時刻順 (exit_time, entry_time, code) の累積損益から、
      開始時点 0 を含むピーク→谷の最大下落幅 (>= 0) として求める。
    - パーセンタイルは nearest-rank 法: rank = ceil(q/100 * n)、添字 rank-1 (範囲内へ丸め)。
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Sequence

if TYPE_CHECKING:  # pragma: no cover
    from .replay import ReplayTrade

DEFAULT_ITERATIONS = 1000
DEFAULT_SEED = 12345

_DECIMAL_TRADE_FIELDS = ("entry_ref", "exit_ref", "entry_exec_price",
                         "exit_exec_price", "net_pnl")
_PERCENTILE_METRICS = ("net_profit", "max_drawdown", "total_capital_deployed",
                       "time_weighted_exposure_yen_minutes")


def _dec_str(value: Decimal | None) -> str | None:
    return None if value is None else str(value)


@dataclass(frozen=True)
class ThinningMetrics:
    round_trips: int
    net_profit: Decimal
    max_drawdown: Decimal
    pnl_dd_ratio: Decimal | None
    total_capital_deployed: Decimal
    time_weighted_exposure_yen_minutes: Decimal

    def to_dict(self) -> dict[str, Any]:
        return {
            "round_trips": self.round_trips,
            "net_profit": _dec_str(self.net_profit),
            "max_drawdown": _dec_str(self.max_drawdown),
            "pnl_dd_ratio": _dec_str(self.pnl_dd_ratio),
            "total_capital_deployed": _dec_str(self.total_capital_deployed),
            "time_weighted_exposure_yen_minutes":
                _dec_str(self.time_weighted_exposure_yen_minutes),
        }


def _validate_trade(trade: Any) -> None:
    qty = getattr(trade, "qty", None)
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        raise ValueError(f"trade qty must be a positive int: {qty!r}")
    for name in _DECIMAL_TRADE_FIELDS:
        value = getattr(trade, name, None)
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError(f"trade.{name} must be a finite Decimal: {value!r}")
    entry = getattr(trade, "entry_time", None)
    exit_ = getattr(trade, "exit_time", None)
    if not isinstance(entry, datetime) or not isinstance(exit_, datetime):
        raise ValueError("trade entry_time/exit_time must be datetime")
    if exit_ < entry:
        raise ValueError("trade exit_time must be >= entry_time")


def compute_metrics(trades: Sequence[ReplayTrade]) -> ThinningMetrics:
    """トレード集合の診断指標を計算する (入力は検証し、不正なら ValueError)。"""
    if trades is None or len(trades) == 0:
        raise ValueError("trades must not be empty")
    for t in trades:
        _validate_trade(t)
    ordered = sorted(trades, key=lambda t: (t.exit_time, t.entry_time, t.code))

    cum = Decimal("0")
    peak = Decimal("0")
    max_dd = Decimal("0")
    capital = Decimal("0")
    exposure = Decimal("0")
    for t in ordered:
        cum += t.net_pnl
        if cum > peak:
            peak = cum
        dd = peak - cum
        if dd > max_dd:
            max_dd = dd
        notional = t.entry_exec_price * Decimal(t.qty)
        capital += notional
        minutes = (Decimal(str((t.exit_time - t.entry_time).total_seconds()))
                   / Decimal(60))
        exposure += notional * minutes

    ratio = cum / max_dd if max_dd > 0 else None
    return ThinningMetrics(
        round_trips=len(ordered),
        net_profit=cum,
        max_drawdown=max_dd,
        pnl_dd_ratio=ratio,
        total_capital_deployed=capital,
        time_weighted_exposure_yen_minutes=exposure,
    )


def _nearest_rank(sorted_values: Sequence[Decimal], q: int) -> Decimal:
    n = len(sorted_values)
    if n == 0:
        raise ValueError("cannot take percentile of empty sequence")
    rank = math.ceil(Decimal(q) / Decimal(100) * Decimal(n))
    idx = min(max(rank - 1, 0), n - 1)
    return sorted_values[idx]


@dataclass(frozen=True)
class ThinningControlReport:
    n_base: int
    n_target: int
    iterations_requested: int
    iterations_valid: int
    is_oos: bool
    baseline: ThinningMetrics
    distributions: tuple[ThinningMetrics, ...]
    net_profit_p5: Decimal
    net_profit_p50: Decimal
    net_profit_p95: Decimal
    max_drawdown_p50: Decimal
    max_drawdown_p95: Decimal
    exposure_ratio_p50: Decimal
    sampled_indices: tuple[tuple[int, ...], ...]

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "n_base": self.n_base,
            "n_target": self.n_target,
            "iterations_requested": self.iterations_requested,
            "iterations_valid": self.iterations_valid,
            "is_oos": self.is_oos,
            "baseline": self.baseline.to_dict(),
            "net_profit_p5": str(self.net_profit_p5),
            "net_profit_p50": str(self.net_profit_p50),
            "net_profit_p95": str(self.net_profit_p95),
            "max_drawdown_p50": str(self.max_drawdown_p50),
            "max_drawdown_p95": str(self.max_drawdown_p95),
            "exposure_ratio_p50": str(self.exposure_ratio_p50),
        }
        if not self.is_oos:
            out["samples"] = [m.to_dict() for m in self.distributions]
        return out

    def percentile_of(self, value: Decimal,
                      metric: str = "net_profit") -> Decimal | None:
        """分布中で value 以下の割合 x 100。OOS・分布空なら None (捏造しない)。"""
        if metric not in _PERCENTILE_METRICS:
            raise ValueError(f"unsupported metric: {metric!r}")
        if self.is_oos or not self.distributions:
            return None
        if not isinstance(value, Decimal) or not value.is_finite():
            raise ValueError("value must be a finite Decimal")
        count = sum(1 for m in self.distributions if getattr(m, metric) <= value)
        return Decimal(count) * Decimal(100) / Decimal(len(self.distributions))


def _require_int(name: str, value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be int: {value!r}")
    return value


def run_thinning_control(baseline_trades: Sequence[ReplayTrade],
                         target_count: int,
                         *,
                         iterations: int = DEFAULT_ITERATIONS,
                         seed: int = DEFAULT_SEED,
                         is_oos: bool = False) -> ThinningControlReport:
    """ベースラインから target_count 件をトレード丸ごと非復元抽出する対照分布を作る。"""
    if baseline_trades is None or isinstance(baseline_trades, (str, bytes)) \
            or not isinstance(baseline_trades, Sequence):
        raise ValueError("baseline_trades must be a Sequence")
    n_base = len(baseline_trades)
    if n_base == 0:
        raise ValueError("baseline_trades must not be empty")
    target_count = _require_int("target_count", target_count)
    if not (1 <= target_count < n_base):
        raise ValueError("target_count must satisfy 1 <= target_count < len(baseline)")
    iterations = _require_int("iterations", iterations)
    if iterations <= 0:
        raise ValueError("iterations must be positive")
    seed = _require_int("seed", seed)
    if not isinstance(is_oos, bool):
        raise ValueError("is_oos must be bool")

    baseline = compute_metrics(baseline_trades)
    base_exposure = baseline.time_weighted_exposure_yen_minutes
    if base_exposure <= 0:
        raise ValueError("baseline time-weighted exposure must be positive")

    rng = random.Random(seed)
    net_values: list[Decimal] = []
    dd_values: list[Decimal] = []
    exposure_ratios: list[Decimal] = []
    kept_metrics: list[ThinningMetrics] = []
    kept_indices: list[tuple[int, ...]] = []
    for _ in range(iterations):
        indices = tuple(sorted(rng.sample(range(n_base), target_count)))
        m = compute_metrics([baseline_trades[i] for i in indices])
        net_values.append(m.net_profit)
        dd_values.append(m.max_drawdown)
        exposure_ratios.append(m.time_weighted_exposure_yen_minutes / base_exposure)
        if not is_oos:
            kept_metrics.append(m)
            kept_indices.append(indices)

    net_values.sort()
    dd_values.sort()
    exposure_ratios.sort()
    return ThinningControlReport(
        n_base=n_base,
        n_target=target_count,
        iterations_requested=iterations,
        iterations_valid=len(net_values),
        is_oos=is_oos,
        baseline=baseline,
        distributions=tuple(kept_metrics),
        net_profit_p5=_nearest_rank(net_values, 5),
        net_profit_p50=_nearest_rank(net_values, 50),
        net_profit_p95=_nearest_rank(net_values, 95),
        max_drawdown_p50=_nearest_rank(dd_values, 50),
        max_drawdown_p95=_nearest_rank(dd_values, 95),
        exposure_ratio_p50=_nearest_rank(exposure_ratios, 50),
        sampled_indices=tuple(kept_indices),
    )


def evaluate_candidate_percentile(candidate_trades: Sequence[ReplayTrade],
                                  baseline_trades: Sequence[ReplayTrade],
                                  *,
                                  iterations: int = DEFAULT_ITERATIONS,
                                  seed: int = DEFAULT_SEED) -> dict[str, Any]:
    """候補の純損益が同件数ランダム間引き分布の何パーセンタイルかを返す (診断専用)。"""
    if candidate_trades is None or len(candidate_trades) == 0:
        raise ValueError("candidate_trades must not be empty")
    if baseline_trades is None or len(candidate_trades) >= len(baseline_trades):
        raise ValueError("candidate must have fewer trades than baseline")
    candidate = compute_metrics(candidate_trades)
    report = run_thinning_control(baseline_trades, len(candidate_trades),
                                  iterations=iterations, seed=seed, is_oos=False)
    pct = report.percentile_of(candidate.net_profit, "net_profit")
    exposure_ratio = (candidate.time_weighted_exposure_yen_minutes
                      / report.baseline.time_weighted_exposure_yen_minutes)
    return {
        "candidate": candidate.to_dict(),
        "n_candidate": len(candidate_trades),
        "n_base": report.n_base,
        "iterations": report.iterations_valid,
        "seed": seed,
        "net_profit_percentile": _dec_str(pct),
        "exposure_ratio": str(exposure_ratio),
        "control_net_profit_p5": str(report.net_profit_p5),
        "control_net_profit_p50": str(report.net_profit_p50),
        "control_net_profit_p95": str(report.net_profit_p95),
        "control_exposure_ratio_p50": str(report.exposure_ratio_p50),
    }
