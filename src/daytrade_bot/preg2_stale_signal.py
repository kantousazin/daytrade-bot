"""Pre-G2: シグナル鮮度 TTL ガード (純粋コア)。

PLAN「Pre-G2」の「シグナル鮮度TTL（許容遅延超過の新規エントリーは
STALE_SIGNAL として破棄、決済注文は執行）」の判定だけを担う。

- TTL の本番値は確定仕様に数値が無いため捏造せず、呼び出し側明示必須。
  本モジュールで最適化・調整はしない。
- 境界ちょうど (age == TTL) は「超過」ではないので通す。
- 決済系 (EXIT_SELL / ESCALATION_SELL / CANCEL) は鮮度では一切止めない
  (P-5 の決済優越と同一定義。OrderKind を再利用する)。古い／未来の
  タイムスタンプでも執行し、観測コードとして残すだけにする。
- 未来時刻の新規買いは時計・配線異常として fail-closed で破棄する。
- 45銘柄上限 (P-5 SafetyGate) とトークンバケット (P-5 / IMP-4) は
  既存実装があり、本モジュールでは重複させない。
- 注入された時刻のみで決定的に判定する。実口座・実発注・ネットワーク・
  壁時計には一切接続しない。破棄の記録・計数は呼び出し側の責務。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from .p5_safety_priority import OrderKind

STALE_SIGNAL = "STALE_SIGNAL"
FUTURE_SIGNAL = "FUTURE_SIGNAL"


def _aware(value: object, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return value


@dataclass(frozen=True)
class FreshnessDecision:
    """鮮度判定。破棄時は discard_reason が必ず入り、黙って捨てない。

    observation は決済系を通した際の異常観測 (古い／未来) で、破棄理由
    ではない。age は now - signal_at (未来時刻では負)。
    """

    allowed: bool
    symbol: str
    kind: OrderKind
    age: timedelta
    discard_reason: Optional[str] = None
    observation: Optional[str] = None

    def __post_init__(self) -> None:
        if not self.allowed and not self.discard_reason:
            raise ValueError("discard requires a reason code")
        if self.allowed and self.discard_reason:
            raise ValueError("allowed decision must not carry a discard reason")


class SignalFreshnessGuard:
    def __init__(self, max_entry_age: timedelta) -> None:
        if not isinstance(max_entry_age, timedelta):
            raise ValueError("max_entry_age must be a timedelta")
        if max_entry_age < timedelta(0):
            raise ValueError("max_entry_age must not be negative")
        self._max_entry_age = max_entry_age

    @property
    def max_entry_age(self) -> timedelta:
        return self._max_entry_age

    def evaluate(
        self,
        kind: OrderKind,
        symbol: str,
        signal_at: datetime,
        now: datetime,
    ) -> FreshnessDecision:
        if not isinstance(kind, OrderKind):
            raise ValueError(f"unknown order kind: {kind!r}")
        if not isinstance(symbol, str) or not symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        signal_at = _aware(signal_at, "signal_at")
        now = _aware(now, "now")
        age = now - signal_at
        anomaly = None
        if age < timedelta(0):
            anomaly = FUTURE_SIGNAL
        elif age > self._max_entry_age:
            anomaly = STALE_SIGNAL
        if kind.is_exit_like:
            # 決済優越: 鮮度異常でも執行し、観測としてだけ残す。
            return FreshnessDecision(True, symbol, kind, age, observation=anomaly)
        if anomaly is not None:
            return FreshnessDecision(False, symbol, kind, age, discard_reason=anomaly)
        return FreshnessDecision(True, symbol, kind, age)
