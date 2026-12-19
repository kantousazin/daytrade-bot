"""DSK-4: capacity-anomaly clean-run accounting, evidence preservation,
manual recovery procedure, and the Pre-G2 measurement gate.

Spec (PLAN DSK-4 / 2026-12-13 daily improvement, agy Carbon High):
- A day with any of these four capacity events is NOT counted as a
  G2/G3 clean-run day, regardless of profit/loss or external cause:
  (1) capacity-caused write failure / store poisoning,
  (2) ballast release and/or EXIT_CRITICAL,
  (3) capacity-caused ENTRY_HALT,
  (4) BULK_SHED.
  Existing branches (e.g. MON-1) are not modified by this module.
- Retroactive relaxation is prohibited: a disqualified day can never be
  re-counted later by editing flags; summaries are immutable and the
  clean-run verdict is derived, never stored as an input.
- Corrupted originals are preserved by hash (sha256 + size) before any
  manual recovery; recovery itself is manual reconciliation of orders
  and balances in a fixed step order, never automatic re-append.
- Pre-G2 measurement gate: host OS/FS, fcntl availability, daily write
  volume, and real ballast behaviour must all be measured; while any
  item is unmeasured, proceeding to G2 is blocked (fail-closed).

Standard library only. No real account, order, or network access.
New strategy parameters: 0. DSR trials: 0.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional, Tuple

__all__ = [
    "CapacityAnomalyKind",
    "DISQUALIFYING_KINDS",
    "CapacityAnomalyRecord",
    "CapacityDaySummary",
    "CapacityAnomalyLedger",
    "count_clean_run_days",
    "CorruptedEvidence",
    "hash_preserved_bytes",
    "RECOVERY_STEPS",
    "validate_recovery_steps",
    "MEASUREMENT_ITEMS",
    "PreG2MeasurementChecklist",
    "assert_can_proceed_to_g2",
]

_SECRET_FIELD_NAMES = frozenset({
    "token", "api_token", "access_token", "password", "api_password",
    "secret", "api_secret", "authorization", "cookie",
    "credential", "credentials", "account", "account_id",
})
_ALLOWED_FIELDS = frozenset({
    "trading_day", "occurred_at", "kind", "store_id",
})


class CapacityAnomalyKind(Enum):
    WRITE_FAILURE_OR_POISONED = "write_failure_or_poisoned"
    BALLAST_RELEASED_OR_EXIT_CRITICAL = "ballast_released_or_exit_critical"
    CAPACITY_ENTRY_HALT = "capacity_entry_halt"
    BULK_SHED = "bulk_shed"


DISQUALIFYING_KINDS = frozenset(CapacityAnomalyKind)


def _check_trading_day(value: object) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError("trading_day must be a date")
    return value


def _check_occurred_at(value: object, trading_day: date) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError("occurred_at must be a tz-aware datetime")
    if value.date() != trading_day:
        raise ValueError("occurred_at date must equal trading_day")
    return value


@dataclass(frozen=True)
class CapacityAnomalyRecord:
    """One capacity anomaly. No secret / account / symbol / quantity fields."""

    trading_day: date
    occurred_at: datetime
    kind: CapacityAnomalyKind
    store_id: Optional[str] = None

    def __post_init__(self) -> None:
        _check_trading_day(self.trading_day)
        _check_occurred_at(self.occurred_at, self.trading_day)
        if not isinstance(self.kind, CapacityAnomalyKind):
            raise ValueError("kind must be CapacityAnomalyKind")
        if self.store_id is not None:
            if not isinstance(self.store_id, str) or not self.store_id.strip():
                raise ValueError("store_id must be a non-empty str or None")
            if self.store_id.strip().lower() in _SECRET_FIELD_NAMES:
                raise ValueError("store_id must not be a secret field name")

    def to_dict(self) -> dict:
        return {
            "trading_day": self.trading_day.isoformat(),
            "occurred_at": self.occurred_at.isoformat(),
            "kind": self.kind.value,
            "store_id": self.store_id,
        }

    @classmethod
    def from_dict(cls, data: object) -> "CapacityAnomalyRecord":
        if not isinstance(data, dict):
            raise ValueError("record must be a dict")
        keys = {str(k).lower() for k in data}
        if keys & _SECRET_FIELD_NAMES:
            raise ValueError("secret fields are forbidden in anomaly records")
        if keys - _ALLOWED_FIELDS:
            raise ValueError("unknown fields are forbidden in anomaly records")
        if not {"trading_day", "occurred_at", "kind"} <= keys:
            raise ValueError("trading_day, occurred_at and kind are required")
        try:
            trading_day = date.fromisoformat(data["trading_day"])
            occurred_at = datetime.fromisoformat(data["occurred_at"])
            kind = CapacityAnomalyKind(data["kind"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid anomaly record: {exc}") from exc
        return cls(trading_day=trading_day, occurred_at=occurred_at,
                   kind=kind, store_id=data.get("store_id"))


@dataclass(frozen=True)
class CapacityDaySummary:
    trading_day: date
    anomaly_kinds: Tuple[CapacityAnomalyKind, ...] = ()
    had_loss: bool = False
    external_cause: bool = False

    def __post_init__(self) -> None:
        _check_trading_day(self.trading_day)
        if not isinstance(self.anomaly_kinds, tuple) or any(
                not isinstance(k, CapacityAnomalyKind) for k in self.anomaly_kinds):
            raise ValueError("anomaly_kinds must be a tuple of CapacityAnomalyKind")
        for name in ("had_loss", "external_cause"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a bool")

    @property
    def clean_run_counted(self) -> bool:
        # Derived only: any of the 4 kinds disqualifies, even with no loss
        # or an external cause. No input flag can relax this retroactively.
        return not any(k in DISQUALIFYING_KINDS for k in self.anomaly_kinds)


def count_clean_run_days(summaries: Iterable[CapacityDaySummary]) -> Tuple[date, ...]:
    seen = set()
    counted = []
    for s in summaries:
        if not isinstance(s, CapacityDaySummary):
            raise ValueError("summaries must contain CapacityDaySummary only")
        if s.trading_day in seen:
            raise ValueError(f"duplicate day summary: {s.trading_day}")
        seen.add(s.trading_day)
        if s.clean_run_counted:
            counted.append(s.trading_day)
    return tuple(sorted(counted))


class CapacityAnomalyLedger:
    """Append-only JSONL ledger (optional persistence)."""

    def __init__(self, path: Optional[Path] = None) -> None:
        if path is not None and not isinstance(path, Path):
            raise ValueError("path must be a Path or None")
        self._path = path
        self._records: list[CapacityAnomalyRecord] = []
        if path is not None and path.exists():
            for line in path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    self._records.append(CapacityAnomalyRecord.from_dict(json.loads(line)))

    def record(self, rec: CapacityAnomalyRecord) -> CapacityAnomalyRecord:
        if not isinstance(rec, CapacityAnomalyRecord):
            raise ValueError("rec must be CapacityAnomalyRecord")
        if self._path is not None:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")
                fh.flush()
        self._records.append(rec)
        return rec

    def records(self, trading_day: Optional[date] = None) -> Tuple[CapacityAnomalyRecord, ...]:
        if trading_day is None:
            return tuple(self._records)
        _check_trading_day(trading_day)
        return tuple(r for r in self._records if r.trading_day == trading_day)

    def summarize_day(self, trading_day: date, *, had_loss: bool = False,
                      external_cause: bool = False) -> CapacityDaySummary:
        _check_trading_day(trading_day)
        kinds = tuple(r.kind for r in self.records(trading_day))
        return CapacityDaySummary(trading_day=trading_day, anomaly_kinds=kinds,
                                  had_loss=had_loss, external_cause=external_cause)

    def is_clean_run_day(self, trading_day: date) -> bool:
        return self.summarize_day(trading_day).clean_run_counted


# --- Evidence preservation -------------------------------------------------

@dataclass(frozen=True)
class CorruptedEvidence:
    """Hash-preserved reference to a corrupted original. Content is not copied."""

    trading_day: date
    store_id: str
    sha256: str
    byte_size: int

    def __post_init__(self) -> None:
        _check_trading_day(self.trading_day)
        if not isinstance(self.store_id, str) or not self.store_id.strip():
            raise ValueError("store_id must be a non-empty str")
        if not isinstance(self.sha256, str) or len(self.sha256) != 64 or \
                any(c not in "0123456789abcdef" for c in self.sha256):
            raise ValueError("sha256 must be 64 lowercase hex chars")
        if isinstance(self.byte_size, bool) or not isinstance(self.byte_size, int) or self.byte_size < 0:
            raise ValueError("byte_size must be a non-negative int")


def hash_preserved_bytes(trading_day: date, store_id: str, data: bytes) -> CorruptedEvidence:
    """Compute the preservation hash without modifying the original bytes."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError("data must be bytes")
    raw = bytes(data)
    return CorruptedEvidence(trading_day=trading_day, store_id=store_id,
                             sha256=hashlib.sha256(raw).hexdigest(), byte_size=len(raw))


# --- Manual recovery procedure ----------------------------------------------

RECOVERY_STEPS = (
    "halt_new_buys",
    "preserve_corrupted_hash",
    "reconcile_orders",
    "reconcile_balances",
    "verify_no_unrecorded_order",
    "human_confirm_resume",
)


def validate_recovery_steps(completed: Tuple[str, ...]) -> bool:
    """True only when every step was completed in the fixed order.

    Any missing, unknown, duplicated, or out-of-order step is fail-closed.
    """
    if not isinstance(completed, tuple) or any(not isinstance(s, str) for s in completed):
        raise ValueError("completed must be a tuple of step names")
    if tuple(completed) != RECOVERY_STEPS:
        raise ValueError(
            f"recovery is incomplete or out of order: expected {RECOVERY_STEPS}, got {completed}")
    return True


# --- Pre-G2 measurement gate --------------------------------------------------

MEASUREMENT_ITEMS = (
    "host_os_fs",
    "fcntl_available",
    "daily_write_bytes",
    "ballast_real_behavior",
)


@dataclass(frozen=True)
class PreG2MeasurementChecklist:
    host_os_fs: bool = False
    fcntl_available: bool = False
    daily_write_bytes: bool = False
    ballast_real_behavior: bool = False

    def __post_init__(self) -> None:
        for name in MEASUREMENT_ITEMS:
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a bool")

    @property
    def missing_items(self) -> Tuple[str, ...]:
        return tuple(n for n in MEASUREMENT_ITEMS if not getattr(self, n))

    @property
    def is_complete(self) -> bool:
        return not self.missing_items

    @property
    def can_proceed_to_g2(self) -> bool:
        return self.is_complete


def assert_can_proceed_to_g2(checklist: PreG2MeasurementChecklist) -> bool:
    if not isinstance(checklist, PreG2MeasurementChecklist):
        raise ValueError("checklist must be PreG2MeasurementChecklist")
    if not checklist.is_complete:
        raise ValueError(f"Pre-G2 measurement incomplete, missing: {checklist.missing_items}")
    return True
