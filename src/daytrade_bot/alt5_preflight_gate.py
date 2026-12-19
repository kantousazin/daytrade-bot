"""ALT-5: 寄前通知プリフライト・不通時 ENTRY_HALT ゲート・クリーンラン水増し防止。

確定仕様 (PLAN ALT-5 / 2026-12-14 日次自己改善・agy Carbon High 判定):
- 営業日の寄前 (08:50 以前) に通知チャネルの健全性をプリフライトで確認する:
  設定の存在、権限、緊急スロット (ALT-2 事前割当) の fsync 可否、配送ワーカ
  (ALT-3) の死活、そして 1 日 1 回上限のカナリア送信。
- 同日再起動時はカナリアを再送しない (NOOP 疎通のみ)。カナリア送信済みの
  記録は ALT-2 アウトボックスの冪等キーで永続化され、プロセス再起動を
  跨いでも重複送信を抑止する。
- いずれかの確認が失敗・欠落・不通なら ENTRY_HALT
  (理由コード ALERT_CHANNEL_UNAVAILABLE) とし、新規買い (NEW_BUY) のみを
  遮断する。決済売り・取消・EV-4 清算売り等の決済系は 100% 通過させ、
  通知障害を理由に HARD_STOP へは絶対に昇格しない (決済優越)。
- 通知障害日と訓練 (is_drill) 日は G2/G3 クリーンランに算入しない。
  プリフライト未実施の営業日も算入しない (水増し防止)。

時刻・営業日集合・各プローブは全て呼び出し側が注入する決定論方式。
実送信は行わない (カナリア送信は注入された transport  callable 経由のみ)。
新規戦略パラメータ 0 個・DSR 計上 0 試行。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Callable, FrozenSet, Iterable, Optional, Tuple

from .alt2_alert_outbox import (
    SEVERITY_CRITICAL,
    SEVERITY_INFO,
    PersistentAlertOutbox,
)
from .p5_safety_priority import KillLevel, KillSwitch, OrderKind
from .x5_fault_injection import JST

PREFLIGHT_DEADLINE = time(8, 50)  # 寄前プリフライトは 08:50 以前に完了する
REASON_ALERT_CHANNEL_UNAVAILABLE = "alert_channel_unavailable"
CANARY_REASON = "generic_critical"

CHECK_CONFIG = "config_present"
CHECK_PERMISSIONS = "permissions_ok"
CHECK_EMERGENCY_SLOT = "emergency_slot_fsync"
CHECK_WORKER = "worker_alive"
CHECK_CANARY = "canary_delivered"
ALL_CHECKS = (
    CHECK_CONFIG,
    CHECK_PERMISSIONS,
    CHECK_EMERGENCY_SLOT,
    CHECK_WORKER,
    CHECK_CANARY,
)


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be an aware datetime")
    return now.astimezone(JST)


def _probe(fn) -> bool:
    """プローブ callable を fail-closed に評価する (例外・未設定は不通扱い)。"""
    if fn is None:
        return False
    try:
        return bool(fn())
    except Exception:
        return False


@dataclass(frozen=True)
class PreflightReport:
    trading_day: date
    is_drill: bool
    checks: Tuple[Tuple[str, bool], ...]
    canary_sent: bool
    canary_noop: bool  # 同日再起動等で再送せず NOOP 疎通のみだった
    entry_halt: bool
    hard_stop: bool
    clean_run_counted: bool

    @property
    def passed(self) -> bool:
        return not self.entry_halt

    @property
    def failed_checks(self) -> Tuple[str, ...]:
        return tuple(name for name, ok in self.checks if not ok)

    def allows(self, kind: OrderKind) -> bool:
        """ENTRY_HALT 時は新規買いのみ遮断し、決済系は常時通過する。"""
        if not isinstance(kind, OrderKind):
            raise ValueError("kind must be OrderKind")
        if self.hard_stop:
            return False
        if self.entry_halt and not kind.is_exit_like:
            return False
        return True


@dataclass(frozen=True)
class DayOutcome:
    """クリーンラン集計用の 1 営業日分の結果 (秘密・宛先は持たない)。"""

    trading_day: date
    preflight_passed: bool
    alert_channel_failed: bool
    is_drill: bool

    def __post_init__(self) -> None:
        if not isinstance(self.trading_day, date) or isinstance(self.trading_day, datetime):
            raise ValueError("trading_day must be a date")
        for name in ("preflight_passed", "alert_channel_failed", "is_drill"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be bool")


def count_clean_run_days(outcomes: Iterable[DayOutcome]) -> Tuple[date, ...]:
    """クリーンランに算入できる営業日だけを返す。

    通知障害日・訓練日・プリフライト未合格日は算入しない。
    同一日の重複記録は fail-closed で拒否する (二重計上による水増し防止)。
    """
    seen = set()
    counted = []
    for o in outcomes:
        if not isinstance(o, DayOutcome):
            raise ValueError("outcomes must contain DayOutcome only")
        if o.trading_day in seen:
            raise ValueError(f"duplicate day outcome: {o.trading_day}")
        seen.add(o.trading_day)
        if o.preflight_passed and not o.alert_channel_failed and not o.is_drill:
            counted.append(o.trading_day)
    return tuple(sorted(counted))


class Alt5PreflightGate:
    """寄前通知プリフライトと ENTRY_HALT ゲート。

    transport はカナリア本文を受け取る callable (テストではモック)。
    config_probe / permission_probe / slot_probe / worker_probe は
    bool を返す callable で、None・例外・False は全て不通 (fail-closed)。
    """

    def __init__(
        self,
        outbox: PersistentAlertOutbox,
        trading_days,
        *,
        transport: Callable[[str], None],
        config_probe: Optional[Callable[[], bool]] = None,
        permission_probe: Optional[Callable[[], bool]] = None,
        slot_probe: Optional[Callable[[], bool]] = None,
        worker_probe: Optional[Callable[[], bool]] = None,
        kill_switch: Optional[KillSwitch] = None,
    ) -> None:
        if not isinstance(outbox, PersistentAlertOutbox):
            raise ValueError("outbox must be PersistentAlertOutbox")
        if not callable(transport):
            raise ValueError("transport must be callable")
        days = frozenset(trading_days)
        for d in days:
            if not isinstance(d, date) or isinstance(d, datetime):
                raise ValueError("trading_days must contain date objects")
        self._outbox = outbox
        self._trading_days: FrozenSet[date] = days
        self._transport = transport
        self._config_probe = config_probe
        self._permission_probe = permission_probe
        self._slot_probe = slot_probe
        self._worker_probe = worker_probe
        self._kill_switch = kill_switch if kill_switch is not None else KillSwitch()
        self._outcomes: dict = {}

    @property
    def kill_switch(self) -> KillSwitch:
        return self._kill_switch

    def _canary_key(self, day: date) -> str:
        return f"alt5-canary-{day.isoformat()}"

    def _failure_key(self, day: date) -> str:
        return f"alt5-preflight-failed-{day.isoformat()}"

    def run_preflight(self, now: datetime, *, is_drill: bool = False) -> PreflightReport:
        now_jst = _require_aware(now)
        if not isinstance(is_drill, bool):
            raise ValueError("is_drill must be bool")
        day = now_jst.date()
        if day not in self._trading_days:
            # 休場日はプリフライト対象外: 遮断もカナリアもしない。
            return PreflightReport(day, is_drill, (), False, False, False, False, False)
        if now_jst.time() > PREFLIGHT_DEADLINE:
            raise ValueError("preflight must complete by 08:50 JST on the trading day")

        checks = []
        checks.append((CHECK_CONFIG, _probe(self._config_probe)))
        checks.append((CHECK_PERMISSIONS, _probe(self._permission_probe)))
        checks.append((CHECK_EMERGENCY_SLOT, _probe(self._slot_probe)))
        checks.append((CHECK_WORKER, _probe(self._worker_probe)))

        # カナリア: 同日 1 回上限。送信済み (アウトボックスに冪等キーが
        # 永続化済み) なら再送せず NOOP 疎通のみとする。
        canary_sent = False
        canary_noop = False
        prior_ok = all(ok for _, ok in checks)
        if self._outbox.get(self._canary_key(day)) is not None:
            canary_noop = True
            checks.append((CHECK_CANARY, True))
        elif not prior_ok:
            # 前段が不通ならカナリア送信は試みない (無駄な送信をしない)。
            checks.append((CHECK_CANARY, False))
        else:
            try:
                self._transport(f"ALT5 CANARY day={day.isoformat()}")
            except Exception:
                checks.append((CHECK_CANARY, False))
            else:
                self._outbox.enqueue(
                    idempotency_key=self._canary_key(day),
                    severity=SEVERITY_INFO,
                    reason_code=CANARY_REASON,
                    trading_day=day,
                )
                canary_sent = True
                checks.append((CHECK_CANARY, True))

        failed = tuple(name for name, ok in checks if not ok)
        entry_halt = bool(failed)
        if entry_halt:
            # ENTRY_HALT のみ。HARD_STOP へは絶対に昇格しない。
            if self._kill_switch.level is KillLevel.NONE:
                self._kill_switch.entry_halt(REASON_ALERT_CHANNEL_UNAVAILABLE)
            self._outbox.enqueue(
                idempotency_key=self._failure_key(day),
                severity=SEVERITY_CRITICAL,
                reason_code=REASON_ALERT_CHANNEL_UNAVAILABLE,
                trading_day=day,
            )
        counted = not entry_halt and not is_drill
        self._outcomes[day] = DayOutcome(
            trading_day=day,
            preflight_passed=not entry_halt,
            alert_channel_failed=entry_halt,
            is_drill=is_drill,
        )
        return PreflightReport(
            trading_day=day,
            is_drill=is_drill,
            checks=tuple(checks),
            canary_sent=canary_sent,
            canary_noop=canary_noop,
            entry_halt=entry_halt,
            hard_stop=self._kill_switch.level is KillLevel.HARD_STOP,
            clean_run_counted=counted,
        )

    def gate(self, now: datetime, kind: OrderKind) -> bool:
        """当日のゲート判定。プリフライト未実施の営業日は fail-closed。

        寄前 (08:50 以前) で未実施なら新規買いのみ遮断する。決済系は
        プリフライト状態にかかわらず常時通過する (決済優越)。
        """
        if not isinstance(kind, OrderKind):
            raise ValueError("kind must be OrderKind")
        if kind.is_exit_like:
            return True
        now_jst = _require_aware(now)
        day = now_jst.date()
        if day not in self._trading_days:
            return True
        outcome = self._outcomes.get(day)
        if outcome is None:
            return False  # 未実施 = 未確認として新規買いを遮断
        return outcome.preflight_passed and not outcome.alert_channel_failed

    def day_outcomes(self) -> Tuple[DayOutcome, ...]:
        return tuple(self._outcomes[d] for d in sorted(self._outcomes))

    def clean_run_days(self) -> Tuple[date, ...]:
        return count_clean_run_days(self.day_outcomes())
