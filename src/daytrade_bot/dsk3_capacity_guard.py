"""DSK-3: staged capacity guard + exit-only emergency ballast + ban on
unrecorded orders.

Free-space levels fall monotonically through three protective stages
(BULK_SHED > ENTRY_HALT > EXIT_CRITICAL thresholds, all PROVISIONAL):

  - NORMAL:        everything allowed.
  - BULK_SHED:     bulky non-essential writes (board recording, verbose
                   logs) are shed first so the order/settlement WAL keeps
                   its space.
  - ENTRY_HALT:    new buys are latched off; exits, cancels and
                   reconciliation keep recording and executing.
  - EXIT_CRITICAL: the pre-allocated emergency ballast may be released,
                   but only for exit-like work.

Exit priority is achieved by reserving space, never by sending an order
without a persisted INTENT: if INTENT persistence fails, the order API is
never called and the guard latches HARD_STOP with a manual-handover flag
(the human settles directly in the broker UI after reconciliation).

Invariants:
  - Threshold monotonicity BULK_SHED > ENTRY_HALT > EXIT_CRITICAL > 0 is
    verified at construction; thresholds stay marked PROVISIONAL until
    Pre-G2 measurement and must not be relaxed after the fact in G2/G3.
  - The observed level is monotonic within the guard: a later healthier
    reading never lowers the latched level.
  - Ballast release fires at most once, only when all of these hold:
    a position exists, the purpose is exit-like (exit sell / cancel /
    reconcile), EXIT_CRITICAL was detected *before* the write, and the
    target store is not poisoned. It never fires for a new buy, and a
    poisoned store is never re-appended to even after a release.
  - record-then-place: place is called only after record succeeds. Any
    record failure means zero place calls plus HARD_STOP.

Standard library only. No real account, order, or network access.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from enum import IntEnum
from pathlib import Path
from typing import Callable, Optional, Tuple

BALLAST_FILENAME = ".wal_emergency_ballast.bin"

# PROVISIONAL thresholds (bytes): to be fixed by Pre-G2 measurement on the
# real host. Post-hoc relaxation during G2/G3 is prohibited.
BULK_SHED_FREE_BYTES_PROVISIONAL = 1024 * 1024 * 1024
ENTRY_HALT_FREE_BYTES_PROVISIONAL = 512 * 1024 * 1024
EXIT_CRITICAL_FREE_BYTES_PROVISIONAL = 64 * 1024 * 1024
BALLAST_BYTES_PROVISIONAL = 16 * 1024 * 1024

KIND_NEW_BUY = "new_buy"
KIND_EXIT_SELL = "exit_sell"
KIND_CANCEL = "cancel"
KIND_RECONCILE = "reconcile"
KIND_BULK_WRITE = "bulk_write"
_EXIT_LIKE = frozenset({KIND_EXIT_SELL, KIND_CANCEL, KIND_RECONCILE})
_KINDS = frozenset({KIND_NEW_BUY, KIND_BULK_WRITE}) | _EXIT_LIKE


class CapacityLevel(IntEnum):
    NORMAL = 0
    BULK_SHED = 1
    ENTRY_HALT = 2
    EXIT_CRITICAL = 3


@dataclass(frozen=True)
class CapacityThresholds:
    bulk_shed_free_bytes: int = BULK_SHED_FREE_BYTES_PROVISIONAL
    entry_halt_free_bytes: int = ENTRY_HALT_FREE_BYTES_PROVISIONAL
    exit_critical_free_bytes: int = EXIT_CRITICAL_FREE_BYTES_PROVISIONAL
    thresholds_provisional: bool = True

    def __post_init__(self) -> None:
        for name in ("bulk_shed_free_bytes", "entry_halt_free_bytes", "exit_critical_free_bytes"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int):
                raise ValueError(f"{name} must be an int, got {v!r}")
        if not (self.bulk_shed_free_bytes > self.entry_halt_free_bytes
                > self.exit_critical_free_bytes > 0):
            raise ValueError(
                "thresholds must satisfy BULK_SHED > ENTRY_HALT > EXIT_CRITICAL > 0, got "
                f"{self.bulk_shed_free_bytes}/{self.entry_halt_free_bytes}/"
                f"{self.exit_critical_free_bytes}")
        if not self.thresholds_provisional:
            raise ValueError("thresholds must stay marked PROVISIONAL until Pre-G2 measurement")


def classify_capacity(free_bytes: Optional[int],
                      thresholds: CapacityThresholds = CapacityThresholds()) -> CapacityLevel:
    """Pure classification. Unknown free space fails closed to EXIT_CRITICAL."""
    if not isinstance(thresholds, CapacityThresholds):
        raise ValueError(f"thresholds must be CapacityThresholds, got {type(thresholds).__name__}")
    if free_bytes is None:
        return CapacityLevel.EXIT_CRITICAL
    if isinstance(free_bytes, bool) or not isinstance(free_bytes, int) or free_bytes < 0:
        raise ValueError(f"free_bytes must be a non-negative int or None, got {free_bytes!r}")
    if free_bytes < thresholds.exit_critical_free_bytes:
        return CapacityLevel.EXIT_CRITICAL
    if free_bytes < thresholds.entry_halt_free_bytes:
        return CapacityLevel.ENTRY_HALT
    if free_bytes < thresholds.bulk_shed_free_bytes:
        return CapacityLevel.BULK_SHED
    return CapacityLevel.NORMAL


class CapacityGuard:
    """Monotonic staged guard. The level only ever worsens."""

    def __init__(self, thresholds: CapacityThresholds = CapacityThresholds()) -> None:
        if not isinstance(thresholds, CapacityThresholds):
            raise ValueError(f"thresholds must be CapacityThresholds, got {type(thresholds).__name__}")
        self._thresholds = thresholds
        self._level = CapacityLevel.NORMAL
        self._hard_stop = False
        self._hard_stop_reason: Optional[str] = None

    @property
    def thresholds(self) -> CapacityThresholds:
        return self._thresholds

    @property
    def level(self) -> CapacityLevel:
        return self._level

    @property
    def hard_stop(self) -> bool:
        return self._hard_stop

    @property
    def hard_stop_reason(self) -> Optional[str]:
        return self._hard_stop_reason

    @property
    def manual_handover_required(self) -> bool:
        # HARD_STOP from a failed persistence always hands settlement to a
        # human operating the broker UI directly (after reconciliation).
        return self._hard_stop

    def apply(self, free_bytes: Optional[int]) -> CapacityLevel:
        observed = classify_capacity(free_bytes, self._thresholds)
        if observed > self._level:
            self._level = observed
        return self._level

    def latch_hard_stop(self, reason: str) -> None:
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reason must be a non-blank str")
        self._hard_stop = True
        if self._hard_stop_reason is None:
            self._hard_stop_reason = reason

    # -- permissions -------------------------------------------------------
    def can_write_bulk(self) -> bool:
        return not self._hard_stop and self._level < CapacityLevel.BULK_SHED

    def can_place_new_buy(self) -> bool:
        return not self._hard_stop and self._level < CapacityLevel.ENTRY_HALT

    def can_place_exit(self) -> bool:
        # Exit priority: capacity levels never block exits; only a latched
        # HARD_STOP (persistence failure) stops bot-side automatic orders,
        # handing over to manual settlement instead.
        return not self._hard_stop

    def can_cancel(self) -> bool:
        return not self._hard_stop

    def can_reconcile(self) -> bool:
        return not self._hard_stop


@dataclass(frozen=True)
class BallastReleaseResult:
    released: bool
    reason: str


class EmergencyBallast:
    """Fixed-size reservation file created at preflight in the WAL directory.

    Release unlinks it at most once and only under the DSK-3 conditions
    checked by release(); the file content is never read as data.
    """

    def __init__(self, directory, *, size_bytes: int = BALLAST_BYTES_PROVISIONAL) -> None:
        if isinstance(size_bytes, bool) or not isinstance(size_bytes, int) or size_bytes <= 0:
            raise ValueError(f"size_bytes must be a positive int, got {size_bytes!r}")
        self._dir = Path(directory)
        self._size = size_bytes
        self._released = False

    @property
    def path(self) -> Path:
        return self._dir / BALLAST_FILENAME

    @property
    def released(self) -> bool:
        return self._released

    def ensure_created(self) -> None:
        self._dir.mkdir(parents=True, exist_ok=True)
        if self.path.exists():
            if self.path.stat().st_size != self._size:
                raise ValueError(
                    f"ballast size mismatch: {self.path.stat().st_size} != {self._size}")
            return
        with self.path.open("wb") as fh:
            fh.write(b"\0" * self._size)
            fh.flush()
            os.fsync(fh.fileno())
        if os.name == "posix":
            fd = os.open(self._dir, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)

    def release(self, *, has_position: bool, purpose: str, level: CapacityLevel,
                detected_before_write: bool, store_poisoned: bool) -> BallastReleaseResult:
        if purpose not in _KINDS:
            raise ValueError(f"purpose must be one of {sorted(_KINDS)}, got {purpose!r}")
        if not isinstance(level, CapacityLevel):
            raise ValueError(f"level must be CapacityLevel, got {level!r}")
        if self._released:
            return BallastReleaseResult(False, "already_released")
        if purpose not in _EXIT_LIKE:
            return BallastReleaseResult(False, "not_exit_like")
        if not has_position:
            return BallastReleaseResult(False, "no_position")
        if level is not CapacityLevel.EXIT_CRITICAL:
            return BallastReleaseResult(False, "not_exit_critical")
        if not detected_before_write:
            # Release is a pre-write remedy only; a store that already
            # failed (and may be poisoned) is never written to again.
            return BallastReleaseResult(False, "not_detected_before_write")
        if store_poisoned:
            return BallastReleaseResult(False, "store_poisoned")
        if not self.path.exists():
            return BallastReleaseResult(False, "ballast_missing")
        self.path.unlink()
        self._released = True
        return BallastReleaseResult(True, "released_for_exit")


@dataclass(frozen=True)
class RecordedExecutionResult:
    status: str  # "placed" | "blocked" | "hard_stop"
    recorded: bool
    placed: bool
    ballast_released: bool
    reason: str


def execute_recorded_order(
    *,
    kind: str,
    guard: CapacityGuard,
    record_intent: Callable[[], object],
    place_order: Callable[[], object],
    ballast: Optional[EmergencyBallast] = None,
    has_position: bool = False,
    store_poisoned: bool = False,
) -> RecordedExecutionResult:
    """Run one order as record-INTENT-then-place, with no unrecorded path.

    - Permission is checked before any recording or placing.
    - For exit-like work at EXIT_CRITICAL, the ballast is released once
      *before* recording (pre-write detection), never after a failure.
    - A poisoned store is never recorded to again: no release, no record,
      no place; HARD_STOP + manual handover.
    - If recording raises, place is called zero times and the guard
      latches HARD_STOP.
    """
    if kind not in _KINDS:
        raise ValueError(f"kind must be one of {sorted(_KINDS)}, got {kind!r}")
    if not isinstance(guard, CapacityGuard):
        raise ValueError(f"guard must be CapacityGuard, got {type(guard).__name__}")
    if kind == KIND_NEW_BUY and not guard.can_place_new_buy():
        return RecordedExecutionResult("blocked", False, False, False, "new_buy_blocked")
    if kind in _EXIT_LIKE and not guard.can_place_exit():
        return RecordedExecutionResult("hard_stop", False, False, False, "hard_stop_latched")
    if kind == KIND_BULK_WRITE:
        raise ValueError("bulk writes are not orders; use guard.can_write_bulk()")
    if store_poisoned:
        guard.latch_hard_stop("store_poisoned_no_reappend")
        return RecordedExecutionResult("hard_stop", False, False, False, "store_poisoned")
    ballast_released = False
    if (kind in _EXIT_LIKE and ballast is not None
            and guard.level is CapacityLevel.EXIT_CRITICAL):
        res = ballast.release(
            has_position=has_position, purpose=kind, level=guard.level,
            detected_before_write=True, store_poisoned=False)
        ballast_released = res.released
    try:
        record_intent()
    except Exception as exc:  # persistence failure: never place unrecorded
        guard.latch_hard_stop(f"intent_persistence_failed:{type(exc).__name__}")
        return RecordedExecutionResult(
            "hard_stop", False, False, ballast_released, "intent_persistence_failed")
    place_order()
    return RecordedExecutionResult("placed", True, True, ballast_released, "ok")
