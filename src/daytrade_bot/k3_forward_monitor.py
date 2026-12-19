"""K-3 / MON-1: G2/G3 フォワード性能劣化モニターと ENTRY_HALT 自動接続。

日次バッチ (引け後または翌朝寄前、建玉フラット状態) で直近実績と
G1 ロック基準値 (1倍コスト控除後 Net_PnL_bps 平均 mu0・勝率 p0) を統計比較する。

判定規約 (PLAN K-3 で事前固定。新規パラメータ・閾値探索は行わない):
  - 累積 30 往復未満または稼働 5 営業日未満は INSUFFICIENT_SAMPLE で不判定。
  - 30〜49 往復は累積全件、50 往復以上は直近ローリング 50 往復で評価する。
  - WARN: t_base < -2.0 だが PF_w >= 1.05 かつ窓平均 > 0 (黒字ヘアカット)。
    警告ログとスリッページ点検のみで停止しない。
  - DEGRADED チャネルA: t_base < -2.33 かつ (PF_w < 1.05 または平均 <= 0)、
    もしくは対ゼロ検定 t_zero < -1.65。
  - DEGRADED チャネルB: 片側正確二項検定 p < 0.01 かつ PF_w < 1.15。
  - DEGRADED 発火時は ENTRY_HALT を自動有効化する (HARD_STOP は発火させない)。

DEGRADED 後の遷移は 3 経路のみ (plan_degraded_recovery):
  1. system_bug: システムバグ/執行障害が原因と特定された場合のみ、
     既存の障害時ゲートリセット規定へ合流する。
  2. rule_change: ルール・パラメータ改変は Stage1 へ差戻し (trial_ledger 新規計上必須)。
  3. pure_decay: 障害なしの純粋な性能劣化は退役し、strategy_graveyard.jsonl に
     死因コード FORWARD_DECAY を記録する。
未修正戦略のまま G2/G3 カウンタをリセットして再試行することは禁止する。

PH-4 追補: 監視ログにはゲート判定用 open_heat_capital_yen と監視用
open_heat_mtm_yen の二系統ヒートを併記できる (任意入力、検証は fail-closed)。
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass, field
from datetime import date
from enum import Enum
from pathlib import Path
from typing import List, Optional, Sequence

from .p5_safety_priority import KillSwitch

MIN_TRADES = 30
MIN_OPERATING_DAYS = 5
ROLLING_WINDOW = 50

WARN_T_BASE = -2.0
DEGRADED_T_BASE = -2.33
DEGRADED_T_ZERO = -1.65
WARN_MIN_PF = 1.05
DEGRADED_CHANNEL_B_MAX_PF = 1.15
BINOMIAL_ALPHA = 0.01

DEATH_CODE_FORWARD_DECAY = "FORWARD_DECAY"
ENTRY_HALT_REASON = "mon1_forward_degraded"


class MonitorStatus(str, Enum):
    INSUFFICIENT_SAMPLE = "insufficient_sample"
    OK = "ok"
    WARN = "warn"
    DEGRADED = "degraded"


class RecoveryRoute(str, Enum):
    GATE_RESET = "gate_reset"  # 障害時ゲートリセット規定へ合流
    RETURN_TO_STAGE1 = "return_to_stage1"  # Stage1 差戻し
    RETIRE = "retire"  # FORWARD_DECAY で退役


@dataclass(frozen=True)
class LockedBaseline:
    """G1 でロックされた基準値。検証は fail-closed。"""

    mu0_bps: float
    p0_win_rate: float

    def __post_init__(self) -> None:
        if isinstance(self.mu0_bps, bool) or not isinstance(self.mu0_bps, (int, float)):
            raise ValueError("mu0_bps must be a real number")
        if not math.isfinite(float(self.mu0_bps)):
            raise ValueError("mu0_bps must be finite")
        if isinstance(self.p0_win_rate, bool) or not isinstance(
            self.p0_win_rate, (int, float)
        ):
            raise ValueError("p0_win_rate must be a real number")
        if not 0.0 < float(self.p0_win_rate) < 1.0:
            raise ValueError("p0_win_rate must be in (0, 1) for the binomial test")


@dataclass(frozen=True)
class ForwardTrade:
    """完了した 1 往復トレードの実績 (bps は元本基準のネット損益)。"""

    day: date
    net_bps: float

    def __post_init__(self) -> None:
        if not isinstance(self.day, date):
            raise ValueError("day must be a date")
        if isinstance(self.net_bps, bool) or not isinstance(self.net_bps, (int, float)):
            raise ValueError("net_bps must be a real number")
        if not math.isfinite(float(self.net_bps)):
            raise ValueError("net_bps must be finite")


@dataclass(frozen=True)
class MonitorReport:
    status: MonitorStatus
    total_trades: int
    operating_days: int
    window_trades: int
    mean_bps: Optional[float]
    profit_factor: Optional[float]
    win_rate: Optional[float]
    t_base: Optional[float]
    t_zero: Optional[float]
    binomial_p: Optional[float]
    channels: tuple = ()
    entry_halt_engaged: bool = False
    open_heat_capital_yen: Optional[float] = None
    open_heat_mtm_yen: Optional[float] = None

    def to_dict(self) -> dict:
        return {
            "status": self.status.value,
            "total_trades": self.total_trades,
            "operating_days": self.operating_days,
            "window_trades": self.window_trades,
            "mean_bps": self.mean_bps,
            "profit_factor": self.profit_factor,
            "win_rate": self.win_rate,
            "t_base": self.t_base,
            "t_zero": self.t_zero,
            "binomial_p": self.binomial_p,
            "channels": list(self.channels),
            "entry_halt_engaged": self.entry_halt_engaged,
            "open_heat_capital_yen": self.open_heat_capital_yen,
            "open_heat_mtm_yen": self.open_heat_mtm_yen,
        }


def _t_stat(values: Sequence[float], mu: float) -> float:
    n = len(values)
    mean = sum(values) / n
    if n < 2:
        # 分散が定義できない場合は差の符号だけで決める (捏造しない)。
        if mean == mu:
            return 0.0
        return math.inf if mean > mu else -math.inf
    var = sum((v - mean) ** 2 for v in values) / (n - 1)
    if var <= 0.0:
        if mean == mu:
            return 0.0
        return math.inf if mean > mu else -math.inf
    return (mean - mu) / (math.sqrt(var) / math.sqrt(n))


def _binomial_cdf(k: int, n: int, p: float) -> float:
    """P(X <= k), X ~ Bin(n, p) の片側正確検定。"""
    return sum(
        math.comb(n, i) * (p**i) * ((1.0 - p) ** (n - i)) for i in range(0, k + 1)
    )


def _profit_factor(values: Sequence[float]) -> float:
    gains = sum(v for v in values if v > 0)
    losses = -sum(v for v in values if v < 0)
    if losses == 0.0:
        return math.inf if gains > 0 else 0.0
    return gains / losses


def _validate_heat(name: str, value: Optional[float]) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number")
    v = float(value)
    if not math.isfinite(v) or v < 0:
        raise ValueError(f"{name} must be finite and >= 0")
    return v


def evaluate_forward_performance(
    trades: Sequence[ForwardTrade],
    baseline: LockedBaseline,
    *,
    kill_switch: Optional[KillSwitch] = None,
    open_heat_capital_yen: Optional[float] = None,
    open_heat_mtm_yen: Optional[float] = None,
) -> MonitorReport:
    """直近実績を基準値と比較し、DEGRADED なら ENTRY_HALT を自動接続する。"""
    if not isinstance(baseline, LockedBaseline):
        raise ValueError("baseline must be a LockedBaseline")
    trades = list(trades)
    for t in trades:
        if not isinstance(t, ForwardTrade):
            raise ValueError("trades must contain ForwardTrade only")
    heat_cap = _validate_heat("open_heat_capital_yen", open_heat_capital_yen)
    heat_mtm = _validate_heat("open_heat_mtm_yen", open_heat_mtm_yen)

    total = len(trades)
    operating_days = len({t.day for t in trades})

    if total < MIN_TRADES or operating_days < MIN_OPERATING_DAYS:
        return MonitorReport(
            status=MonitorStatus.INSUFFICIENT_SAMPLE,
            total_trades=total,
            operating_days=operating_days,
            window_trades=0,
            mean_bps=None,
            profit_factor=None,
            win_rate=None,
            t_base=None,
            t_zero=None,
            binomial_p=None,
            open_heat_capital_yen=heat_cap,
            open_heat_mtm_yen=heat_mtm,
        )

    window = trades[-ROLLING_WINDOW:] if total >= ROLLING_WINDOW else trades
    values = [float(t.net_bps) for t in window]
    n = len(values)
    mean = sum(values) / n
    pf = _profit_factor(values)
    wins = sum(1 for v in values if v > 0)
    win_rate = wins / n
    t_base = _t_stat(values, float(baseline.mu0_bps))
    t_zero = _t_stat(values, 0.0)
    binom_p = _binomial_cdf(wins, n, float(baseline.p0_win_rate))

    channels: List[str] = []
    if (t_base < DEGRADED_T_BASE and (pf < WARN_MIN_PF or mean <= 0)) or (
        t_zero < DEGRADED_T_ZERO
    ):
        channels.append("A")
    if binom_p < BINOMIAL_ALPHA and pf < DEGRADED_CHANNEL_B_MAX_PF:
        channels.append("B")

    if channels:
        status = MonitorStatus.DEGRADED
    elif t_base < WARN_T_BASE and pf >= WARN_MIN_PF and mean > 0:
        status = MonitorStatus.WARN
    else:
        status = MonitorStatus.OK

    halted = False
    if status is MonitorStatus.DEGRADED and kill_switch is not None:
        # ENTRY_HALT のみ。HARD_STOP は本モニターからは決して発火させない。
        kill_switch.entry_halt(ENTRY_HALT_REASON)
        halted = True

    return MonitorReport(
        status=status,
        total_trades=total,
        operating_days=operating_days,
        window_trades=n,
        mean_bps=mean,
        profit_factor=pf,
        win_rate=win_rate,
        t_base=t_base,
        t_zero=t_zero,
        binomial_p=binom_p,
        channels=tuple(channels),
        entry_halt_engaged=halted,
        open_heat_capital_yen=heat_cap,
        open_heat_mtm_yen=heat_mtm,
    )


@dataclass(frozen=True)
class RecoveryPlan:
    route: RecoveryRoute
    death_code: Optional[str] = None
    requires_trial_ledger_entry: bool = False
    counter_reset_allowed: bool = False


def plan_degraded_recovery(
    cause: str, *, trial_ledger_recorded: bool = False
) -> RecoveryPlan:
    """DEGRADED 後の遷移を 3 経路に限定する。未修正リセットは ValueError。"""
    if cause == "system_bug":
        # バグ/執行障害が特定された場合のみ障害時リセット規定へ合流できる。
        # 合流先の規定自体が「原因修正+再発防止テスト+クリーンラン再達成」を要求する。
        return RecoveryPlan(route=RecoveryRoute.GATE_RESET, counter_reset_allowed=True)
    if cause == "rule_change":
        if not trial_ledger_recorded:
            raise ValueError(
                "rule_change requires a new trial_ledger entry before Stage1 return"
            )
        return RecoveryPlan(
            route=RecoveryRoute.RETURN_TO_STAGE1, requires_trial_ledger_entry=True
        )
    if cause == "pure_decay":
        return RecoveryPlan(
            route=RecoveryRoute.RETIRE, death_code=DEATH_CODE_FORWARD_DECAY
        )
    raise ValueError(
        f"unknown DEGRADED cause {cause!r}: unmodified counter reset is prohibited"
    )


def record_forward_decay_retirement(
    graveyard_path: Path,
    *,
    strategy_id: str,
    dataset_digest: str,
    report: MonitorReport,
    recorded_at: str,
) -> dict:
    """退役を strategy_graveyard.jsonl へ append-only で記録する。"""
    if report.status is not MonitorStatus.DEGRADED:
        raise ValueError("retirement requires a DEGRADED report")
    if not strategy_id or not dataset_digest or not recorded_at:
        raise ValueError("strategy_id / dataset_digest / recorded_at are required")
    record = {
        "strategy_id": strategy_id,
        "death_code": DEATH_CODE_FORWARD_DECAY,
        "dataset_digest": dataset_digest,
        "recorded_at": recorded_at,
        "monitor": report.to_dict(),
    }
    graveyard_path = Path(graveyard_path)
    graveyard_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    with open(graveyard_path, "a", encoding="utf-8") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())
    return record
