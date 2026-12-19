"""DSK-2: storage inspection adapter + x4_preflight pure-function extension.

Measures free bytes (shutil.disk_usage) and a dedicated temporary-file probe
(write/flush/fsync/unlink) through an injectable external adapter, and feeds
the observations into a pure, deterministic evaluation that latches
ENTRY_HALT with fixed reason codes when storage is insufficient or the
probe fails. The probe never touches the production WAL.

Invariants:
  - evaluate_storage_preflight is a pure function: it reads no clock, file,
    network or environment. Same inputs -> equal results.
  - Thresholds are PROVISIONAL (to be fixed by Pre-G2 measurement); they are
    marked as such in every result and must not be relaxed after the fact
    during G2/G3.
  - Reason codes are emitted in REASON_ORDER regardless of detection order.
  - The probe uses only its own temporary file inside the target directory
    and always unlinks it; the production WAL is never opened or modified.
  - The latch, once set, is never cleared by this module (no release API);
    exits/cancels/reconciliation are never blocked (exit priority).

Standard library only. No real account, order, or network access.
"""
from __future__ import annotations

import errno
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Optional, Protocol, Tuple

# ---------------------------------------------------------------------------
# Reason codes (emitted in this fixed order)
# ---------------------------------------------------------------------------
REASON_FREE_UNKNOWN = "storage_free_unknown"
REASON_FREE_BELOW_MINIMUM = "storage_free_below_minimum"
REASON_PROBE_NOT_RUN = "storage_probe_not_run"
REASON_PROBE_ENOSPC = "storage_probe_enospc"
REASON_PROBE_EACCES = "storage_probe_eacces"
REASON_PROBE_FAILED = "storage_probe_failed"

REASON_ORDER: Tuple[str, ...] = (
    REASON_FREE_UNKNOWN,
    REASON_FREE_BELOW_MINIMUM,
    REASON_PROBE_NOT_RUN,
    REASON_PROBE_ENOSPC,
    REASON_PROBE_EACCES,
    REASON_PROBE_FAILED,
)

PROBE_OK = "ok"
PROBE_NOT_RUN = "not_run"
PROBE_ENOSPC = "enospc"
PROBE_EACCES = "eacces"
PROBE_ERROR = "error"
_PROBE_STATUSES = frozenset({PROBE_OK, PROBE_NOT_RUN, PROBE_ENOSPC, PROBE_EACCES, PROBE_ERROR})

# PROVISIONAL thresholds: to be confirmed by Pre-G2 measurement on the real
# host. Post-hoc relaxation during G2/G3 is prohibited.
MIN_FREE_BYTES_PROVISIONAL = 512 * 1024 * 1024
PROBE_PAYLOAD_BYTES = 4096


@dataclass(frozen=True)
class StorageObservation:
    """Injected observation values. Invalid values fail closed (ValueError)."""

    free_bytes: Optional[int]
    probe_status: str

    def __post_init__(self) -> None:
        if self.free_bytes is not None:
            if isinstance(self.free_bytes, bool) or not isinstance(self.free_bytes, int):
                raise ValueError(f"free_bytes must be int or None, got {self.free_bytes!r}")
            if self.free_bytes < 0:
                raise ValueError(f"free_bytes must be >= 0, got {self.free_bytes!r}")
        if self.probe_status not in _PROBE_STATUSES:
            raise ValueError(f"probe_status must be one of {sorted(_PROBE_STATUSES)}, got {self.probe_status!r}")


@dataclass(frozen=True)
class StoragePreflightResult:
    entry_halt_latched: bool
    reason_codes: Tuple[str, ...]
    free_bytes: Optional[int]
    min_free_bytes: int
    thresholds_provisional: bool

    def __post_init__(self) -> None:
        if self.entry_halt_latched != bool(self.reason_codes):
            raise ValueError("entry_halt_latched must match presence of reason codes")
        if tuple(c for c in REASON_ORDER if c in self.reason_codes) != self.reason_codes:
            raise ValueError("reason_codes must follow REASON_ORDER without duplicates")
        if not self.thresholds_provisional:
            raise ValueError("thresholds must stay marked PROVISIONAL until Pre-G2 measurement")


def evaluate_storage_preflight(
    obs: StorageObservation,
    *,
    min_free_bytes: int = MIN_FREE_BYTES_PROVISIONAL,
) -> StoragePreflightResult:
    """Pure function: injected observation -> deterministic ENTRY_HALT decision."""
    if not isinstance(obs, StorageObservation):
        raise ValueError(f"obs must be StorageObservation, got {type(obs).__name__}")
    if isinstance(min_free_bytes, bool) or not isinstance(min_free_bytes, int) or min_free_bytes <= 0:
        raise ValueError(f"min_free_bytes must be a positive int, got {min_free_bytes!r}")
    reasons = set()
    if obs.free_bytes is None:
        reasons.add(REASON_FREE_UNKNOWN)
    elif obs.free_bytes < min_free_bytes:
        reasons.add(REASON_FREE_BELOW_MINIMUM)
    if obs.probe_status == PROBE_NOT_RUN:
        reasons.add(REASON_PROBE_NOT_RUN)
    elif obs.probe_status == PROBE_ENOSPC:
        reasons.add(REASON_PROBE_ENOSPC)
    elif obs.probe_status == PROBE_EACCES:
        reasons.add(REASON_PROBE_EACCES)
    elif obs.probe_status == PROBE_ERROR:
        reasons.add(REASON_PROBE_FAILED)
    codes = tuple(c for c in REASON_ORDER if c in reasons)
    return StoragePreflightResult(
        entry_halt_latched=bool(codes),
        reason_codes=codes,
        free_bytes=obs.free_bytes,
        min_free_bytes=min_free_bytes,
        thresholds_provisional=True,
    )


class StorageProbeAdapter(Protocol):
    def measure(self) -> StorageObservation: ...


class ShutilStorageProbeAdapter:
    """Real adapter: disk_usage + dedicated temp-file probe in `directory`.

    The probe file is created with a dsk2_probe_ prefix, written, flushed,
    fsynced and always unlinked. No other file (in particular no WAL) is
    opened for writing.
    """

    def __init__(self, directory: str) -> None:
        if not isinstance(directory, str) or not directory.strip():
            raise ValueError("directory must be a non-blank str")
        self._directory = directory

    def measure(self) -> StorageObservation:
        try:
            free = shutil.disk_usage(self._directory).free
        except OSError:
            free = None
        status = PROBE_OK
        path = None
        try:
            fd, path = tempfile.mkstemp(prefix="dsk2_probe_", dir=self._directory)
            try:
                os.write(fd, b"\0" * PROBE_PAYLOAD_BYTES)
                os.fsync(fd)
            finally:
                os.close(fd)
        except OSError as exc:
            if exc.errno == errno.ENOSPC:
                status = PROBE_ENOSPC
            elif exc.errno in (errno.EACCES, errno.EPERM):
                status = PROBE_EACCES
            else:
                status = PROBE_ERROR
        finally:
            if path is not None:
                try:
                    os.unlink(path)
                except OSError:
                    pass
        return StorageObservation(free_bytes=free, probe_status=status)


class StorageEntryHaltLatch:
    """Monotonic ENTRY_HALT latch fed by evaluate_storage_preflight results."""

    def __init__(self) -> None:
        self._reasons: Tuple[str, ...] = ()

    def apply(self, result: StoragePreflightResult) -> bool:
        if not isinstance(result, StoragePreflightResult):
            raise ValueError(f"result must be StoragePreflightResult, got {type(result).__name__}")
        if result.entry_halt_latched:
            merged = set(self._reasons) | set(result.reason_codes)
            self._reasons = tuple(c for c in REASON_ORDER if c in merged)
        return self.latched

    @property
    def latched(self) -> bool:
        return bool(self._reasons)

    @property
    def reason_codes(self) -> Tuple[str, ...]:
        return self._reasons

    def can_place_new_buy(self) -> bool:
        return not self.latched

    def can_place_exit(self) -> bool:
        # Exit priority: storage ENTRY_HALT never blocks exits/cancels.
        return True
