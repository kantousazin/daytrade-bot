"""TOK-3: トークン失効復旧順序・CLOSE_ONLY決済優越オーケストレータ。

確定仕様 (PLAN TOK-3 / 2026-12-13 日次自己改善・agy Carbon High 判定):
- 401 を検知した注文は UNKNOWN として拘束を維持し、全発注を凍結して
  当日は終日 CLOSE_ONLY に入る (新規買いは当日二度と許可しない)。
- 再認証は世代一致の単一フライト (同一旧世代の並行 401 は合流し、
  発行は 1 回だけ) で、最大 1 回。緊急再認証は保有建玉または
  未突合注文がある場合のみ、明示注入されたクールダウン経過後に限る。
- 再認証に失敗した場合、新世代で再び 401 になった場合、突合で
  外部・未知注文が見つかった場合は追加発行を一切せず HARD_AUTH_HALT。
- 再認証後は旧板を全て破棄し、注文・保有・余力の突合を登録枠消費より
  先行する。突合で約定済みと判明した注文は再発注しない (二重発注 0)。
  未約定の新規買い注文は取消し、決済は保有銘柄のみ・再認証後の
  新鮮な REST 板 (新世代・鮮度内) でのみ現物売りで行う。
- 一連の復旧が終われば DAY_STOP (当日は新規も決済の自動再開もしない)。

TOK-1 (GuardedTokenSession) / TOK-2 (後継エラー分類) は変更しない。
本モジュールはその上位の復旧順序だけを担い、実配線は Pre-G2 で行う。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
新規戦略パラメータ 0 個・DSR 計上 0 試行。秘密値は保持・記録しない。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum
from typing import Callable, Optional, Sequence

__all__ = [
    "RecoveryState",
    "ReconciledOrder",
    "ReconciledPosition",
    "ReconcileResult",
    "BoardQuote",
    "RecoveryResult",
    "RecoveryOrchestrator",
]


class RecoveryState(Enum):
    NORMAL = "normal"
    RECOVERING = "recovering"
    CLOSE_ONLY = "close_only"
    HARD_AUTH_HALT = "hard_auth_halt"
    DAY_STOP = "day_stop"


def _check_symbol(symbol: object) -> str:
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError("symbol must be a non-blank string")
    return symbol


def _check_qty(qty: object) -> int:
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        raise ValueError("qty must be a positive int")
    return qty


def _check_generation(gen: object) -> int:
    if isinstance(gen, bool) or not isinstance(gen, int) or gen < 0:
        raise ValueError("generation must be a non-negative int")
    return gen


@dataclass(frozen=True)
class ReconciledOrder:
    """突合で得た注文。正本は口座側であり、ここは読み取り専用スナップショット。"""

    order_id: str
    symbol: str
    side: str  # "buy" / "sell"
    qty: int
    filled_qty: int = 0
    is_open: bool = False
    is_new_entry: bool = False
    is_external: bool = False  # bot 以外の未知注文なら True

    def __post_init__(self) -> None:
        if not isinstance(self.order_id, str) or not self.order_id.strip():
            raise ValueError("order_id must be a non-blank string")
        _check_symbol(self.symbol)
        if self.side not in ("buy", "sell"):
            raise ValueError("side must be 'buy' or 'sell'")
        _check_qty(self.qty)
        if isinstance(self.filled_qty, bool) or not isinstance(self.filled_qty, int) \
                or not (0 <= self.filled_qty <= self.qty):
            raise ValueError("filled_qty must be an int in [0, qty]")
        for name in ("is_open", "is_new_entry", "is_external"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a bool")


@dataclass(frozen=True)
class ReconciledPosition:
    symbol: str
    qty: int

    def __post_init__(self) -> None:
        _check_symbol(self.symbol)
        _check_qty(self.qty)


@dataclass(frozen=True)
class ReconcileResult:
    orders: tuple[ReconciledOrder, ...] = ()
    positions: tuple[ReconciledPosition, ...] = ()
    cash_available: Optional[int] = None

    def __post_init__(self) -> None:
        if not isinstance(self.orders, tuple) or not isinstance(self.positions, tuple):
            raise ValueError("orders/positions must be tuples")
        if self.cash_available is not None:
            if isinstance(self.cash_available, bool) \
                    or not isinstance(self.cash_available, int) or self.cash_available < 0:
                raise ValueError("cash_available must be a non-negative int or None")


@dataclass(frozen=True)
class BoardQuote:
    """再認証後に取得した REST 板。世代と取得時刻で鮮度を検証する。"""

    symbol: str
    generation: int
    observed_at: datetime

    def __post_init__(self) -> None:
        _check_symbol(self.symbol)
        _check_generation(self.generation)
        if not isinstance(self.observed_at, datetime) \
                or self.observed_at.tzinfo is None \
                or self.observed_at.utcoffset() is None:
            raise ValueError("observed_at must be a tz-aware datetime")


@dataclass
class RecoveryResult:
    final_state: RecoveryState
    old_generation: int
    new_generation: Optional[int] = None
    reauth_attempted: bool = False
    cancelled_order_ids: list[str] = field(default_factory=list)
    reconciled_filled_order_ids: list[str] = field(default_factory=list)
    exit_order_ids: list[str] = field(default_factory=list)
    refused_exit_symbols: list[str] = field(default_factory=list)
    halt_reason: Optional[str] = None
    waiting_cooldown: bool = False
    events: list[str] = field(default_factory=list)


class _Flight:
    __slots__ = ("done", "result")

    def __init__(self) -> None:
        self.done = threading.Event()
        self.result: Optional[RecoveryResult] = None


class RecoveryOrchestrator:
    """401 復旧の順序を固定するオーケストレータ (注入式・実送信なし)。

    reauth: () -> 新世代 (int) を返す明示再発行。例外は失敗として扱う。
    reconcile: (new_generation) -> ReconcileResult
    cancel_order: (order_id) -> None
    fetch_board: (symbol, generation) -> BoardQuote
    place_exit_sell: (symbol, qty, board) -> order_id (str)
    clock: () -> tz-aware datetime
    cooldown: 緊急再認証までの明示クールダウン (timedelta, >=0)
    """

    def __init__(self, *, reauth: Callable[[], int],
                 reconcile: Callable[[int], ReconcileResult],
                 cancel_order: Callable[[str], None],
                 fetch_board: Callable[[str, int], BoardQuote],
                 place_exit_sell: Callable[[str, int, BoardQuote], str],
                 clock: Callable[[], datetime],
                 cooldown: timedelta,
                 max_board_age: timedelta = timedelta(seconds=60)) -> None:
        for name, fn in (("reauth", reauth), ("reconcile", reconcile),
                         ("cancel_order", cancel_order),
                         ("fetch_board", fetch_board),
                         ("place_exit_sell", place_exit_sell), ("clock", clock)):
            if not callable(fn):
                raise ValueError(f"{name} must be callable")
        if not isinstance(cooldown, timedelta) or cooldown < timedelta(0):
            raise ValueError("cooldown must be a non-negative timedelta")
        if not isinstance(max_board_age, timedelta) or max_board_age <= timedelta(0):
            raise ValueError("max_board_age must be a positive timedelta")
        self._reauth = reauth
        self._reconcile = reconcile
        self._cancel_order = cancel_order
        self._fetch_board = fetch_board
        self._place_exit_sell = place_exit_sell
        self._clock = clock
        self._cooldown = cooldown
        self._max_board_age = max_board_age
        self._lock = threading.Lock()
        self._state = RecoveryState.NORMAL
        self._close_only_day = False
        self._reauth_used_for: set[int] = set()
        self._flights: dict[int, _Flight] = {}
        self._board_cache_generation: Optional[int] = None
        self._last_reauth_attempt_at: Optional[datetime] = None

    @property
    def state(self) -> RecoveryState:
        with self._lock:
            return self._state

    @property
    def close_only_day(self) -> bool:
        with self._lock:
            return self._close_only_day

    def allows_new_buy(self) -> bool:
        with self._lock:
            return self._state is RecoveryState.NORMAL and not self._close_only_day

    def _now(self) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime) or now.tzinfo is None \
                or now.utcoffset() is None:
            raise ValueError("clock must return a tz-aware datetime")
        return now

    def on_auth_failure(self, *, failed_generation: int,
                        has_positions_or_unreconciled: bool,
                        unknown_order_ids: Sequence[str] = ()) -> RecoveryResult:
        """401 検知時の入口。同一旧世代の並行呼び出しは単一フライトへ合流する。"""
        _check_generation(failed_generation)
        if not isinstance(has_positions_or_unreconciled, bool):
            raise ValueError("has_positions_or_unreconciled must be a bool")
        for oid in unknown_order_ids:
            if not isinstance(oid, str) or not oid.strip():
                raise ValueError("unknown_order_ids must be non-blank strings")
        with self._lock:
            if self._state is RecoveryState.HARD_AUTH_HALT:
                return RecoveryResult(
                    final_state=RecoveryState.HARD_AUTH_HALT,
                    old_generation=failed_generation,
                    halt_reason="already_halted",
                    events=["halt_no_additional_reauth"])
            flight = self._flights.get(failed_generation)
            if flight is None:
                flight = _Flight()
                self._flights[failed_generation] = flight
                leader = True
                # 凍結と当日 CLOSE_ONLY はリーダーが即時に確定させる。
                self._close_only_day = True
                if self._state is RecoveryState.NORMAL:
                    self._state = RecoveryState.RECOVERING
            else:
                leader = False
        if not leader:
            flight.done.wait()
            assert flight.result is not None
            return flight.result
        try:
            result = self._run_recovery(
                failed_generation=failed_generation,
                has_positions_or_unreconciled=has_positions_or_unreconciled,
                unknown_order_ids=tuple(unknown_order_ids))
            flight.result = result
            return result
        finally:
            flight.done.set()

    def _halt(self, result: RecoveryResult, reason: str) -> RecoveryResult:
        with self._lock:
            self._state = RecoveryState.HARD_AUTH_HALT
        result.final_state = RecoveryState.HARD_AUTH_HALT
        result.halt_reason = reason
        result.events.append(f"hard_auth_halt:{reason}")
        return result

    def _run_recovery(self, *, failed_generation: int,
                      has_positions_or_unreconciled: bool,
                      unknown_order_ids: tuple[str, ...]) -> RecoveryResult:
        events: list[str] = ["frozen_unknown_preserved", "close_only_day_latched"]
        result = RecoveryResult(final_state=RecoveryState.CLOSE_ONLY,
                                old_generation=failed_generation, events=events)
        # 緊急再認証の適格性: 保有・未突合注文がある場合のみ。
        if not has_positions_or_unreconciled:
            events.append("reauth_not_eligible_no_positions_or_unreconciled")
            with self._lock:
                self._state = RecoveryState.DAY_STOP
            result.final_state = RecoveryState.DAY_STOP
            return result
        # 世代あたり最大 1 回。
        with self._lock:
            already = failed_generation in self._reauth_used_for
        if already:
            return self._halt(result, "reauth_already_used_for_generation")
        # 明示クールダウン: 前回再認証試行から cooldown 未経過の再試行は
        # 発行せず待機する (初回試行は即時可。再認証ループの防止が目的)。
        with self._lock:
            last_attempt = self._last_reauth_attempt_at
        if last_attempt is not None and self._now() < last_attempt + self._cooldown:
            events.append("reauth_waiting_cooldown")
            result.waiting_cooldown = True
            with self._lock:
                self._state = RecoveryState.CLOSE_ONLY
            return result
        with self._lock:
            self._reauth_used_for.add(failed_generation)
            self._last_reauth_attempt_at = self._now()
        result.reauth_attempted = True
        events.append("reauth_started_single_flight")
        try:
            new_generation = self._reauth()
        except Exception:
            return self._halt(result, "reauth_failed")
        if isinstance(new_generation, bool) or not isinstance(new_generation, int) \
                or new_generation <= failed_generation:
            return self._halt(result, "generation_not_advanced")
        result.new_generation = new_generation
        reauth_at = self._now()
        events.append("reauth_succeeded")
        # 旧板は全て破棄する (世代を新世代へ切替え、旧世代板は以後使わない)。
        with self._lock:
            self._board_cache_generation = new_generation
        events.append("stale_boards_discarded")
        # 口座正本の突合を先行する。
        try:
            rec = self._reconcile(new_generation)
        except Exception:
            return self._halt(result, "reconcile_failed")
        if not isinstance(rec, ReconcileResult):
            return self._halt(result, "reconcile_failed")
        events.append("reconciled")
        # 外部・未知注文があれば追加発行せず停止する。
        if any(o.is_external for o in rec.orders):
            return self._halt(result, "external_order_found")
        # 突合で約定済みと判明した UNKNOWN 注文は再発注しない。
        filled_ids = {o.order_id for o in rec.orders if o.filled_qty > 0}
        for oid in unknown_order_ids:
            if oid in filled_ids:
                result.reconciled_filled_order_ids.append(oid)
                events.append(f"unknown_reconciled_filled:{oid}")
        # 未約定の新規買い注文は取消す (決済売り注文は取消さない)。
        for order in rec.orders:
            if order.is_open and order.is_new_entry and order.side == "buy" \
                    and order.filled_qty < order.qty:
                self._cancel_order(order.order_id)
                result.cancelled_order_ids.append(order.order_id)
                events.append(f"cancelled_open_new_buy:{order.order_id}")
        # 保有銘柄のみ、新鮮な REST 板で現物売り決済する。
        for pos in rec.positions:
            board = self._fetch_board(pos.symbol, new_generation)
            fresh = isinstance(board, BoardQuote) \
                and board.symbol == pos.symbol \
                and board.generation == new_generation \
                and board.observed_at >= reauth_at \
                and (board.observed_at - reauth_at) <= self._max_board_age
            if not fresh:
                result.refused_exit_symbols.append(pos.symbol)
                events.append(f"exit_refused_stale_board:{pos.symbol}")
                continue
            order_id = self._place_exit_sell(pos.symbol, pos.qty, board)
            if not isinstance(order_id, str) or not order_id.strip():
                raise ValueError("place_exit_sell must return a non-blank order id")
            result.exit_order_ids.append(order_id)
            events.append(f"exit_sell_placed:{pos.symbol}")
        with self._lock:
            self._state = RecoveryState.DAY_STOP
        result.final_state = RecoveryState.DAY_STOP
        events.append("day_stop")
        return result

    def on_new_generation_auth_failure(self, *, generation: int) -> RecoveryResult:
        """新世代での再 401。追加発行はせず HARD_AUTH_HALT へ倒す。"""
        _check_generation(generation)
        result = RecoveryResult(final_state=RecoveryState.HARD_AUTH_HALT,
                                old_generation=generation,
                                events=["new_generation_re401"])
        return self._halt(result, "new_generation_re401")
