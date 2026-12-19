"""X-3: 照合イベント直列化（ゴースト建玉防止）＋起動時 VERIFYING 必須ゲート.

設計規約（PLAN.md タスク X-3）:
- 注文・約定の更新と定期 REST 照合は単一直列化キューで投入順にのみ処理し、
  順序の入れ替わりによる誤判定（ゴースト建玉）を構造的に防ぐ。
- インフライト注文（未終端）がある銘柄の照合乖離は即違反とせず保留し、
  終端確定後の再照合（バリア）を経て初めて違反判定する。
- 建玉正本はブローカー口座照会。乖離が確定したら買い増しによる補正は
  禁止し、HARD_STOP へ倒す。
- 起動は INITIALIZING -> VERIFYING -> NORMAL を必須経路とし、WAL 復元・
  REST 全件照会（注文/約定/建玉/余力）・鮮度・未解決 UNKNOWN なし・
  想定外持ち越しなしが全て揃うまで NORMAL 遷移を拒否する。
- 時刻は全て tz-aware の明示引数。検証は fail-closed。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Mapping, Optional, Sequence


def _require_aware(value: datetime, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return value


def _require_symbol(value: str, name: str = "symbol") -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_qty(value: int, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


class HaltLevel(str, Enum):
    NONE = "none"
    ENTRY_HALT = "entry_halt"
    HARD_STOP = "hard_stop"


class StartupState(str, Enum):
    INITIALIZING = "initializing"
    VERIFYING = "verifying"
    NORMAL = "normal"


@dataclass(frozen=True)
class BrokerSnapshot:
    """定期 REST 照合のスナップショット（建玉正本はブローカー側）。"""

    fetched_at: datetime
    positions: Mapping[str, int]

    def __post_init__(self) -> None:
        _require_aware(self.fetched_at, "fetched_at")
        for symbol, qty in self.positions.items():
            _require_symbol(symbol)
            _require_qty(qty, f"positions[{symbol}]")


@dataclass(frozen=True)
class OrderUpdate:
    """注文・約定の更新イベント。terminal=True で終端確定。"""

    order_id: str
    symbol: str
    terminal: bool
    position_qty_after: int
    at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.order_id, str) or not self.order_id.strip():
            raise ValueError("order_id must be a non-empty string")
        _require_symbol(self.symbol)
        if not isinstance(self.terminal, bool):
            raise ValueError("terminal must be bool")
        _require_qty(self.position_qty_after, "position_qty_after")
        _require_aware(self.at, "at")


@dataclass
class ReconcileOutcome:
    halt: HaltLevel = HaltLevel.NONE
    reason_codes: list[str] = field(default_factory=list)
    pending_divergences: dict[str, int] = field(default_factory=dict)
    confirmed_divergences: dict[str, tuple[int, int]] = field(default_factory=dict)
    stale_snapshots_rejected: int = 0

    @property
    def correction_by_buy_allowed(self) -> bool:
        # 乖離確定時の買い増し補正は恒常禁止（PLAN X-3）。
        return not self.confirmed_divergences


class SerializedReconciler:
    """単一直列化キューでイベントを投入順に処理する照合器。

    submit_* はキューへ積むだけ、process_all がシーケンス順に適用する。
    適用順序は投入順と完全一致するため、約定と照合の同時発火でも
    処理順序が一意に定まる。
    """

    def __init__(self) -> None:
        self._queue: list[object] = []
        self._next_seq = 0
        self._local_positions: dict[str, int] = {}
        self._inflight: dict[str, set[str]] = {}  # symbol -> order_ids
        self._barrier_pending: set[str] = set()
        self._last_snapshot_at: Optional[datetime] = None
        self.outcome = ReconcileOutcome()

    # --投入--
    def submit_order_update(self, update: OrderUpdate) -> int:
        if not isinstance(update, OrderUpdate):
            raise ValueError("update must be OrderUpdate")
        self._next_seq += 1
        self._queue.append((self._next_seq, update))
        return self._next_seq

    def submit_snapshot(self, snapshot: BrokerSnapshot) -> int:
        if not isinstance(snapshot, BrokerSnapshot):
            raise ValueError("snapshot must be BrokerSnapshot")
        self._next_seq += 1
        self._queue.append((self._next_seq, snapshot))
        return self._next_seq

    # --処理--
    def process_all(self) -> ReconcileOutcome:
        queue, self._queue = self._queue, []
        for _seq, event in queue:
            if isinstance(event, OrderUpdate):
                self._apply_order(event)
            else:
                self._apply_snapshot(event)  # type: ignore[arg-type]
        self.outcome.pending_divergences = {
            s: q for s, q in self.outcome.pending_divergences.items()
        }
        return self.outcome

    def _apply_order(self, update: OrderUpdate) -> None:
        symbol = update.symbol
        self._local_positions[symbol] = update.position_qty_after
        inflight = self._inflight.setdefault(symbol, set())
        if update.terminal:
            inflight.discard(update.order_id)
            if symbol in self.outcome.pending_divergences:
                # 終端確定: 次回照合がバリアになる。
                self._barrier_pending.add(symbol)
        else:
            inflight.add(update.order_id)

    def _apply_snapshot(self, snapshot: BrokerSnapshot) -> None:
        if (
            self._last_snapshot_at is not None
            and snapshot.fetched_at < self._last_snapshot_at
        ):
            # 既適用より古い照会レスポンスは受理しない。
            self.outcome.stale_snapshots_rejected += 1
            return
        self._last_snapshot_at = snapshot.fetched_at
        symbols = set(self._local_positions) | set(snapshot.positions)
        for symbol in sorted(symbols):
            local_qty = self._local_positions.get(symbol, 0)
            broker_qty = snapshot.positions.get(symbol, 0)
            if local_qty == broker_qty:
                self.outcome.pending_divergences.pop(symbol, None)
                self._barrier_pending.discard(symbol)
                continue
            if self._inflight.get(symbol):
                # インフライト中は違反判定せず保留する。
                self.outcome.pending_divergences[symbol] = broker_qty
                continue
            # 終端済み（またはバリア後の再照合）で乖離が残る = 確定。
            self.outcome.confirmed_divergences[symbol] = (local_qty, broker_qty)
            self.outcome.pending_divergences.pop(symbol, None)
            self._barrier_pending.discard(symbol)
            self.outcome.halt = HaltLevel.HARD_STOP
            code = "position_divergence_confirmed"
            if code not in self.outcome.reason_codes:
                self.outcome.reason_codes.append(code)

    def assert_no_buy_correction(self, symbol: str) -> None:
        _require_symbol(symbol)
        if symbol in self.outcome.confirmed_divergences:
            raise ValueError(
                f"buy correction prohibited for diverged symbol: {symbol}"
            )


@dataclass(frozen=True)
class VerificationResult:
    entered_normal: bool
    reasons: tuple[str, ...]
    quarantined_symbols: tuple[str, ...]


class StartupGate:
    """INITIALIZING -> VERIFYING -> NORMAL の必須経路ゲート。"""

    REQUIRED_SECTIONS = ("orders", "fills", "positions", "cash")

    def __init__(self, *, max_snapshot_age_seconds: float = 60.0) -> None:
        if max_snapshot_age_seconds <= 0:
            raise ValueError("max_snapshot_age_seconds must be positive")
        self._max_age = float(max_snapshot_age_seconds)
        self.state = StartupState.INITIALIZING
        self._wal_restored = False

    def begin_verifying(self, *, wal_restored: bool) -> StartupState:
        if self.state is StartupState.NORMAL:
            raise ValueError("already NORMAL; restart requires a new gate")
        if not isinstance(wal_restored, bool):
            raise ValueError("wal_restored must be bool")
        self._wal_restored = wal_restored
        self.state = StartupState.VERIFYING
        return self.state

    def try_enter_normal(
        self,
        *,
        now: datetime,
        snapshot_fetched_at: datetime,
        sections_present: Sequence[str],
        unresolved_unknown_symbols: Sequence[str],
        broker_positions: Mapping[str, int],
        expected_positions: Mapping[str, int],
    ) -> VerificationResult:
        _require_aware(now, "now")
        _require_aware(snapshot_fetched_at, "snapshot_fetched_at")
        if self.state is StartupState.INITIALIZING:
            return VerificationResult(False, ("not_verifying",), ())
        reasons: list[str] = []
        if not self._wal_restored:
            reasons.append("wal_not_restored")
        missing = [s for s in self.REQUIRED_SECTIONS if s not in sections_present]
        if missing:
            reasons.append("missing_sections:" + ",".join(missing))
        age = (now - snapshot_fetched_at).total_seconds()
        if age < 0 or age > self._max_age:
            reasons.append("stale_snapshot")
        unknown = sorted({_require_symbol(s) for s in unresolved_unknown_symbols})
        if unknown:
            reasons.append("unresolved_unknown:" + ",".join(unknown))
        quarantined = tuple(
            sorted(
                symbol
                for symbol, qty in broker_positions.items()
                if _require_qty(qty, f"broker_positions[{symbol}]") > 0
                and expected_positions.get(symbol, 0) <= 0
            )
        )
        if quarantined:
            reasons.append("unexpected_positions:" + ",".join(quarantined))
        if reasons:
            return VerificationResult(False, tuple(reasons), quarantined)
        self.state = StartupState.NORMAL
        return VerificationResult(True, (), ())
