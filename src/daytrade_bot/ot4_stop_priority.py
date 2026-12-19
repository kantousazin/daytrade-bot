"""OT-4: リアルタイム現値監視ストップ執行＋優先発注キュー＋定時決済のストップ排他ロック。

設計不変条件:
- ストップ監視は1分足確定待ちではなく現値イベント（tick）駆動。到達した単一tickで即時発火する。
- 優先順位は stop_exit(0) > forced_close(1) > new_entry(2)。API制限は秒間10件。
- 強制決済（E0 15:20 / E4 11:20）発火時は同一銘柄のストップを排他ロックし二重売りを防ぐ。
  逆にストップ発火済み銘柄への強制決済も already_exiting として二重売りを作らない。
- 既存 ev4 の 15:20->15:30 エスカレーション状態機械は再実装しない。本モジュールは
  強制決済の売り意図とロック事象を生む接続確認レベルに留まる。
- 時刻は全て明示引数（tz-aware必須）。壁時計・ネットワーク・実ブローカーには触れない。
- 現物ロングの決済売りのみ。空売り・信用の概念は持たない。
- 不正入力は ValueError で fail-closed。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal

PRIORITY = {"stop_exit": 0, "forced_close": 1, "new_entry": 2}
SELL_KINDS = frozenset({"stop_exit", "forced_close"})
FORCED_SOURCES = {"E0_1520": time(15, 20), "E4_1120": time(11, 20)}
RATE_LIMIT_PER_SECOND = 10


def _require_aware(ts: datetime) -> None:
    if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError("tz-aware datetime required")


def _require_symbol(symbol: str) -> None:
    if not isinstance(symbol, str) or not symbol:
        raise ValueError("symbol must be non-empty str")


def _require_price(value: Decimal, name: str) -> None:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError(f"{name} must be a positive finite Decimal")


@dataclass(frozen=True)
class PriceTick:
    symbol: str
    price: Decimal
    ts: datetime

    def __post_init__(self) -> None:
        _require_symbol(self.symbol)
        _require_price(self.price, "price")
        _require_aware(self.ts)


@dataclass(frozen=True)
class StopTrigger:
    symbol: str
    qty: int
    stop_price: Decimal
    trigger_price: Decimal
    ts: datetime
    order_kind: str = "stop_market_sell_sor"


@dataclass(frozen=True)
class SuppressionRecord:
    symbol: str
    ts: datetime
    reason: str


@dataclass(frozen=True)
class OrderIntent:
    kind: str
    symbol: str
    qty: int
    ts: datetime

    def __post_init__(self) -> None:
        if self.kind not in PRIORITY:
            raise ValueError(f"unknown intent kind: {self.kind!r}")
        _require_symbol(self.symbol)
        if not isinstance(self.qty, int) or isinstance(self.qty, bool) or self.qty <= 0:
            raise ValueError("qty must be positive int")
        _require_aware(self.ts)


@dataclass(frozen=True)
class EnqueueResult:
    queued: bool
    reason: str  # "queued" | "duplicate_sell_suppressed"


@dataclass(frozen=True)
class ForcedCloseResult:
    acquired: bool
    reason: str  # "acquired" | "already_exiting"


class ForcedCloseExclusionLock:
    """銘柄単位の強制決済排他ロック。"""

    def __init__(self) -> None:
        self._held: dict[str, str] = {}
        self._exiting: set[str] = set()

    def mark_exiting(self, symbol: str) -> None:
        _require_symbol(symbol)
        self._exiting.add(symbol)

    def is_exiting(self, symbol: str) -> bool:
        return symbol in self._exiting

    def is_locked(self, symbol: str) -> bool:
        _require_symbol(symbol)
        return symbol in self._held

    def acquire_forced_close(self, symbol: str, now: datetime, source: str) -> ForcedCloseResult:
        _require_symbol(symbol)
        _require_aware(now)
        if source not in FORCED_SOURCES:
            raise ValueError(f"unknown forced-close source: {source!r}")
        if symbol in self._exiting or symbol in self._held:
            return ForcedCloseResult(acquired=False, reason="already_exiting")
        self._held[symbol] = source
        self._exiting.add(symbol)
        return ForcedCloseResult(acquired=True, reason="acquired")

    def release(self, symbol: str) -> None:
        _require_symbol(symbol)
        if symbol not in self._held:
            raise ValueError(f"symbol not locked: {symbol!r}")
        del self._held[symbol]


@dataclass
class _Watch:
    qty: int
    stop_price: Decimal


class StopMonitor:
    """現値tick駆動のストップ監視。発火したwatchは消費され二度発火しない。"""

    def __init__(self, lock: ForcedCloseExclusionLock | None = None) -> None:
        self._lock = lock
        self._watches: dict[str, _Watch] = {}
        self._last_ts: datetime | None = None
        self.suppressions: list[SuppressionRecord] = []

    @property
    def suppressed_stop_count(self) -> int:
        return len(self.suppressions)

    def register(self, symbol: str, qty: int, stop_price: Decimal, registered_at: datetime) -> None:
        _require_symbol(symbol)
        if not isinstance(qty, int) or isinstance(qty, bool) or qty <= 0:
            raise ValueError("qty must be positive int")
        _require_price(stop_price, "stop_price")
        _require_aware(registered_at)
        if symbol in self._watches:
            raise ValueError(f"watch already active: {symbol!r}")
        self._watches[symbol] = _Watch(qty=qty, stop_price=stop_price)

    def unregister(self, symbol: str) -> None:
        _require_symbol(symbol)
        if symbol not in self._watches:
            raise ValueError(f"no active watch: {symbol!r}")
        del self._watches[symbol]

    def on_tick(self, tick: PriceTick) -> StopTrigger | None:
        if not isinstance(tick, PriceTick):
            raise ValueError("tick must be PriceTick")
        if self._last_ts is not None and tick.ts < self._last_ts:
            raise ValueError("out-of-order tick (older than last processed)")
        self._last_ts = tick.ts
        watch = self._watches.get(tick.symbol)
        if watch is None:
            return None
        if self._lock is not None and self._lock.is_locked(tick.symbol):
            if tick.price <= watch.stop_price:
                self.suppressions.append(
                    SuppressionRecord(symbol=tick.symbol, ts=tick.ts, reason="forced_close_lock")
                )
            return None
        if tick.price > watch.stop_price:
            return None
        del self._watches[tick.symbol]
        if self._lock is not None:
            self._lock.mark_exiting(tick.symbol)
        return StopTrigger(
            symbol=tick.symbol, qty=watch.qty, stop_price=watch.stop_price,
            trigger_price=tick.price, ts=tick.ts,
        )


class PriorityOrderQueue:
    """優先キュー＋秒間10件レート制限。売り意図は銘柄ごとに1件だけ（重複は構造化抑制）。"""

    def __init__(self) -> None:
        self._seq = 0
        self._pending: list[tuple[int, int, OrderIntent]] = []
        self._sell_symbols: set[str] = set()
        self._dispatch_times: list[datetime] = []
        self.dispatched: list[OrderIntent] = []
        self.suppressed: list[OrderIntent] = []

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def enqueue(self, intent: OrderIntent, now: datetime) -> EnqueueResult:
        if not isinstance(intent, OrderIntent):
            raise ValueError("intent must be OrderIntent")
        _require_aware(now)
        if intent.kind in SELL_KINDS and intent.symbol in self._sell_symbols:
            self.suppressed.append(intent)
            return EnqueueResult(queued=False, reason="duplicate_sell_suppressed")
        if intent.kind in SELL_KINDS:
            self._sell_symbols.add(intent.symbol)
        self._seq += 1
        self._pending.append((PRIORITY[intent.kind], self._seq, intent))
        return EnqueueResult(queued=True, reason="queued")

    def dispatch(self, now: datetime, max_count: int | None = None) -> list[OrderIntent]:
        _require_aware(now)
        if max_count is not None and (not isinstance(max_count, int) or max_count <= 0):
            raise ValueError("max_count must be positive int or None")
        window_start = now - timedelta(seconds=1)
        recent = [t for t in self._dispatch_times if window_start < t <= now]
        allowance = RATE_LIMIT_PER_SECOND - len(recent)
        if allowance <= 0:
            return []
        limit = allowance if max_count is None else min(allowance, max_count)
        ordered = sorted(self._pending, key=lambda item: (item[0], item[1]))
        chosen, rest = ordered[:limit], ordered[limit:]
        self._pending = rest
        result = [intent for _, _, intent in chosen]
        for _ in result:
            self._dispatch_times.append(now)
        self.dispatched.extend(result)
        return result


def forced_close_due(ts: datetime, kind: str) -> bool:
    """E0は15:20以降、E4は11:20以降に強制決済が due か（同一営業日内の時刻判定のみ）。"""
    _require_aware(ts)
    if kind not in FORCED_SOURCES:
        raise ValueError(f"unknown forced-close kind: {kind!r}")
    return ts.time() >= FORCED_SOURCES[kind]
