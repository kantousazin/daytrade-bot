"""ALT-1: alert_sink 例外隔離と CRITICAL/HARD_STOP 集約抑制バイパス契約。

確定仕様 (PLAN ALT-1 / 2026-12-14 日次自己改善・agy Carbon High 判定):
- sink 呼び出しは完全例外捕捉し、内部失敗カウンタのみに残す。通知障害が
  状態遷移・清算売り・決済・取消へ波及してはならない (EV-4 側の隔離は
  ev4_closing_escalation._alert が担い、本モジュールの SafeAlertSink は
  他の発報経路向けの再利用部品)。
- 即時配送は HARD_STOP と CRITICAL のみ。WARN/INFO は日次要約行きで
  即時には出さない (先頭遅延ゼロは即時対象について維持する)。
- HARD_STOP は集約抑制を常にバイパスする (窓内・反復でも即時)。
- CRITICAL はスコープ分離する: 銘柄スコープ (SYMBOL) と全体スコープ
  (SYSTEM) は別々に集約し、複数銘柄の同時発生が互いを抑制しない。
  同一スコープ・同一 reason の窓内重複は抑制するが、状態悪化
  (保有化 / 対象増 / キルスイッチ昇格 / 清算失敗・結果不明化) が
  新たに観測された場合と、対象件数が増えた場合は窓内でも即時再発報する。

本モジュールは実送信を行わない (配送ワーカは ALT-3)。新規戦略パラメータ
0 個・DSR 計上 0 試行。
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Callable, FrozenSet, Optional, Tuple

SEVERITY_HARD_STOP = "HARD_STOP"
SEVERITY_CRITICAL = "CRITICAL"
SEVERITY_WARN = "WARN"
SEVERITY_INFO = "INFO"
SEVERITIES = (SEVERITY_HARD_STOP, SEVERITY_CRITICAL, SEVERITY_WARN, SEVERITY_INFO)

SCOPE_SYMBOL = "SYMBOL"
SCOPE_SYSTEM = "SYSTEM"

WORSENING_BECAME_POSITION = "became_position_held"
WORSENING_SCOPE_EXPANDED = "scope_expanded"
WORSENING_KILL_SWITCH_ESCALATED = "kill_switch_escalated"
WORSENING_LIQUIDATION_FAILED_OR_UNKNOWN = "liquidation_failed_or_unknown"
WORSENING_KINDS = frozenset({
    WORSENING_BECAME_POSITION,
    WORSENING_SCOPE_EXPANDED,
    WORSENING_KILL_SWITCH_ESCALATED,
    WORSENING_LIQUIDATION_FAILED_OR_UNKNOWN,
})

REASON_IMMEDIATE_FIRST = "immediate_first"
REASON_HARD_STOP_BYPASS = "hard_stop_bypass"
REASON_WORSENING_REEMIT = "worsening_reemit"
REASON_SUPPRESSED_DUPLICATE = "suppressed_duplicate"
REASON_SUMMARY_ONLY = "summary_only"


def _require_number(value, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number: {value!r}")
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{name} must be finite: {value!r}")
    return v


@dataclass(frozen=True)
class AlertEvent:
    """即時配送判定への入力。秘密値・口座情報は持たない。"""

    severity: str
    reason_code: str
    scope_kind: str
    symbol: Optional[str] = None
    worsening: FrozenSet[str] = frozenset()
    affected_count: int = 1

    def __post_init__(self) -> None:
        if self.severity not in SEVERITIES:
            raise ValueError(f"unknown severity: {self.severity!r}")
        if not isinstance(self.reason_code, str) or not self.reason_code.strip():
            raise ValueError("reason_code must be a non-empty string")
        if self.scope_kind not in (SCOPE_SYMBOL, SCOPE_SYSTEM):
            raise ValueError(f"unknown scope_kind: {self.scope_kind!r}")
        if self.scope_kind == SCOPE_SYMBOL:
            if not isinstance(self.symbol, str) or not self.symbol.strip():
                raise ValueError("symbol is required for SYMBOL scope")
        elif self.symbol is not None:
            raise ValueError("symbol must be None for SYSTEM scope")
        w = frozenset(self.worsening)
        unknown = w - WORSENING_KINDS
        if unknown:
            raise ValueError(f"unknown worsening kinds: {sorted(unknown)!r}")
        object.__setattr__(self, "worsening", w)
        if isinstance(self.affected_count, bool) or not isinstance(self.affected_count, int):
            raise ValueError("affected_count must be an int")
        if self.affected_count < 1:
            raise ValueError("affected_count must be >= 1")

    @property
    def scope_key(self) -> Tuple[str, Optional[str]]:
        return (self.scope_kind, self.symbol)


@dataclass(frozen=True)
class DispatchDecision:
    immediate: bool
    reason: str
    suppressed_before: int = 0


@dataclass
class _CriticalWindow:
    start: float
    seen_worsening: set = field(default_factory=set)
    max_affected: int = 0
    suppressed: int = 0


class ImmediateAlertDispatcher:
    """CRITICAL/HARD_STOP の即時配送可否を決める集約器 (実送信なし)。"""

    def __init__(self, window_seconds: float, clock: Optional[Callable[[], float]] = None) -> None:
        w = _require_number(window_seconds, "window_seconds")
        if w <= 0:
            raise ValueError("window_seconds must be positive")
        if clock is not None and not callable(clock):
            raise ValueError("clock must be callable")
        self._window = w
        self._clock = clock
        self._windows: dict = {}
        self._last_ts: Optional[float] = None
        self.summary_only_count: int = 0

    def _resolve_time(self, ts: Optional[float]) -> float:
        if ts is None:
            if self._clock is None:
                raise ValueError("timestamp required when no clock is injected")
            ts = self._clock()
        v = _require_number(ts, "timestamp")
        if self._last_ts is not None and v < self._last_ts:
            raise ValueError(f"timestamp went backwards: {v} < {self._last_ts}")
        self._last_ts = v
        return v

    def dispatch(self, event: AlertEvent, ts: Optional[float] = None) -> DispatchDecision:
        if not isinstance(event, AlertEvent):
            raise ValueError("event must be an AlertEvent")
        now = self._resolve_time(ts)
        if event.severity in (SEVERITY_WARN, SEVERITY_INFO):
            self.summary_only_count += 1
            return DispatchDecision(False, REASON_SUMMARY_ONLY)
        if event.severity == SEVERITY_HARD_STOP:
            # 集約窓を作らず・消費もしない。何度でも即時。
            return DispatchDecision(True, REASON_HARD_STOP_BYPASS)
        # CRITICAL
        key = (event.reason_code, event.scope_key)
        win = self._windows.get(key)
        if win is None or now >= win.start + self._window:
            prior = win.suppressed if win is not None else 0
            self._windows[key] = _CriticalWindow(
                start=now,
                seen_worsening=set(event.worsening),
                max_affected=event.affected_count,
                suppressed=0,
            )
            return DispatchDecision(True, REASON_IMMEDIATE_FIRST, suppressed_before=prior)
        new_worsening = set(event.worsening) - win.seen_worsening
        expanded = event.affected_count > win.max_affected
        if new_worsening or expanded:
            win.seen_worsening |= set(event.worsening)
            win.max_affected = max(win.max_affected, event.affected_count)
            return DispatchDecision(True, REASON_WORSENING_REEMIT, suppressed_before=win.suppressed)
        win.suppressed += 1
        return DispatchDecision(False, REASON_SUPPRESSED_DUPLICATE, suppressed_before=win.suppressed)

    def suppressed_count(self, reason_code: str, scope_kind: str, symbol: Optional[str] = None) -> int:
        ev = AlertEvent(SEVERITY_CRITICAL, reason_code, scope_kind, symbol)
        win = self._windows.get((reason_code, ev.scope_key))
        return win.suppressed if win is not None else 0


class SafeAlertSink:
    """任意の sink を例外隔離して包む。失敗はカウンタのみ、例外は伝播しない。"""

    def __init__(self, sink: Callable[[object], None]) -> None:
        if not callable(sink):
            raise ValueError("sink must be callable")
        self._sink = sink
        self.failures: int = 0
        self.delivered: int = 0

    def __call__(self, alert: object) -> bool:
        try:
            self._sink(alert)
        except Exception:
            self.failures += 1
            return False
        self.delivered += 1
        return True
