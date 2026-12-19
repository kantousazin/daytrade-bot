"""X-2: 注文状態UNKNOWNのWAL永続化＋取消完了確認前の決済再発注禁止ガード。

フェーズ1。タオオの取消競合による持ち越し障害／KinyuLab・abbamboo の
信頼性設計への対策。

設計不変条件:
  - 発注送信前に送信意図 (INTENT) を WAL へ記録する。通信不定・5xx時は
    独立状態 UNKNOWN として永続化し、GET /orders 突合 (reconcile) で
    終端確定するまで当該銘柄の新規発注・再送・重複決済をブロックする。
  - UNKNOWN の解決は reconcile のみ。送信成功扱いの mark_open では
    絶対に解決できない。
  - 現物1建玉あたり有効な売り注文は最大1本。取消は
    CANCEL_REQUESTED → (突合で) CANCELED 確認まで次注文を禁止し、
    入れ違い FILLED の場合は再発注を中止する (状態は FILLED 終端)。
  - 取消デッドライン超過時は盲目再発注をせず HARD_STOP 相当アラート
    (hard_stop_alert) を永続化してブロックを維持する。
  - WAL は trial_ledger と同じ作法: fcntl.flock 排他ロック内で
    追記 → flush + fsync。再起動時は再生し、破損行・未知状態・
    未知 order_id への遷移記録は ValueError で fail-closed。
  - DSK-1: 構築時に WAL ファイルの存在を事前確保し親ディレクトリ
    まで fsync する。書込で一度でも I/O 例外が出たらストアを毒化し
    (poisoned)、メモリは更新せず、以後の全追記と can_place_order を
    fail-closed にする。末尾破損行の自動切り捨て・場中自動復旧は
    しない (再読込は ValueError のまま)。
  - 時刻は全て明示引数 (tz-aware 必須)。壁時計は読まない。

本モジュールは実口座・実発注には一切接続しない。現物限定・
ブラックリストには触れない。
"""
from __future__ import annotations

import fcntl
import json
import os
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from pathlib import Path


class OrderState(str, Enum):
    INTENT = "INTENT"
    UNKNOWN = "UNKNOWN"
    OPEN = "OPEN"
    CANCEL_REQUESTED = "CANCEL_REQUESTED"
    CANCELED = "CANCELED"
    FILLED = "FILLED"
    REJECTED = "REJECTED"


TERMINAL_STATES = frozenset({OrderState.CANCELED, OrderState.FILLED, OrderState.REJECTED})
_SIDES = frozenset({"buy", "sell"})
_RECONCILABLE = frozenset(
    {OrderState.OPEN, OrderState.CANCELED, OrderState.FILLED, OrderState.REJECTED}
)

REASON_UNKNOWN_UNRESOLVED = "unknown_unresolved"
REASON_CANCEL_UNCONFIRMED = "cancel_unconfirmed"
REASON_ACTIVE_SELL_EXISTS = "active_sell_exists"
REASON_STORE_POISONED = "store_poisoned"


class WalPoisonedError(RuntimeError):
    """DSK-1: 一度でも書込 I/O 例外が出たストアへの再追記を拒否する。"""


def _require_clean_str(value, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-blank string without surrounding whitespace")
    return value


def _require_aware(value, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return value


def _require_qty(value) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError("qty must be a positive int")
    return value


def _coerce_state(value, name: str = "observed_state") -> OrderState:
    if isinstance(value, OrderState):
        return value
    if isinstance(value, str):
        try:
            return OrderState(value)
        except ValueError:
            pass
    raise ValueError(f"{name} is not a valid OrderState: {value!r}")


@dataclass(frozen=True)
class OrderRecord:
    order_id: str
    symbol: str
    side: str
    qty: int
    state: OrderState
    updated_at: datetime
    cancel_deadline: datetime | None = None
    hard_stop_alert: bool = False

    @property
    def is_terminal(self) -> bool:
        return self.state in TERMINAL_STATES


class OrderWal:
    """append-only JSONL WAL で注文状態を永続化するストア。"""

    def __init__(self, path) -> None:
        self._path = Path(path)
        self._orders: dict[str, OrderRecord] = {}
        self._poisoned = False
        self._poison_reason: str | None = None
        self._ensure_store()
        self._load()

    # ---------------------------------------------------------- 永続化
    @property
    def poisoned(self) -> bool:
        return self._poisoned

    @property
    def poison_reason(self) -> str | None:
        return self._poison_reason

    def _fsync_parent_dir(self) -> None:
        # DSK-1: 親ディレクトリ fsync は POSIX 前提。非対応 OS は黙って
        # 省略せず明示的に失敗させる (fail-closed)。
        if os.name != "posix":
            raise OSError("parent directory fsync requires a POSIX OS")
        fd = os.open(self._path.parent, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    def _ensure_store(self) -> None:
        # DSK-1: WAL ファイルの存在を構築時に事前確保し、親ディレクトリ
        # まで fsync して「ファイル自体の存在」を永続化する。
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as fh:
            fh.flush()
            os.fsync(fh.fileno())
        self._fsync_parent_dir()
    def _load(self) -> None:
        if not self._path.exists():
            return
        with self._path.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                    record = self._decode(raw)
                except (ValueError, KeyError, TypeError) as exc:
                    raise ValueError(f"corrupt WAL line {lineno} in {self._path}: {exc}") from exc
                prev = self._orders.get(record.order_id)
                if prev is None:
                    if record.state is not OrderState.INTENT:
                        raise ValueError(
                            f"WAL line {lineno}: first record for {record.order_id!r} "
                            f"must be INTENT, got {record.state.value}"
                        )
                else:
                    if (record.symbol, record.side, record.qty) != (prev.symbol, prev.side, prev.qty):
                        raise ValueError(
                            f"WAL line {lineno}: identity mismatch for {record.order_id!r}"
                        )
                self._orders[record.order_id] = record

    @staticmethod
    def _decode(raw) -> OrderRecord:
        if not isinstance(raw, dict):
            raise ValueError("WAL record must be a JSON object")
        order_id = _require_clean_str(raw["order_id"], "order_id")
        symbol = _require_clean_str(raw["symbol"], "symbol")
        side = raw["side"]
        if side not in _SIDES:
            raise ValueError(f"invalid side in WAL: {side!r}")
        qty = _require_qty(raw["qty"])
        state = _coerce_state(raw["state"], "state")
        updated_at = _require_aware(datetime.fromisoformat(raw["updated_at"]), "updated_at")
        deadline_raw = raw["cancel_deadline"]
        deadline = (
            None
            if deadline_raw is None
            else _require_aware(datetime.fromisoformat(deadline_raw), "cancel_deadline")
        )
        alert = raw["hard_stop_alert"]
        if not isinstance(alert, bool):
            raise ValueError("hard_stop_alert must be a bool")
        return OrderRecord(order_id, symbol, side, qty, state, updated_at, deadline, alert)

    def _append(self, record: OrderRecord) -> OrderRecord:
        payload = {
            "order_id": record.order_id,
            "symbol": record.symbol,
            "side": record.side,
            "qty": record.qty,
            "state": record.state.value,
            "updated_at": record.updated_at.isoformat(),
            "cancel_deadline": (
                None if record.cancel_deadline is None else record.cancel_deadline.isoformat()
            ),
            "hard_stop_alert": record.hard_stop_alert,
        }
        line = json.dumps(payload, ensure_ascii=False, sort_keys=True)
        if self._poisoned:
            raise WalPoisonedError(
                f"order WAL store is poisoned ({self._poison_reason}); "
                "no further appends are allowed"
            )
        try:
            self._write_line_bytes((line + "\n").encode("utf-8"))
        except Exception as exc:
            # DSK-1: 一度でも I/O 例外が出たらストアを毒化し、メモリは
            # 更新しない。以後の追記は1バイトも書かず fail-closed に
            # 拒否する (部分行への次JSON直結を構造的に防ぐ)。
            self._poisoned = True
            self._poison_reason = f"{type(exc).__name__}: {exc}"
            raise
        self._orders[record.order_id] = record
        return record

    def _write_line_bytes(self, data: bytes) -> None:
        """flock 内でバイト列を書込→flush→fsync→親dir fsync まで完結する。

        テストはこのメソッドを差し替えて部分書込 ENOSPC 等を注入する。
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("ab") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        self._fsync_parent_dir()

    def _transition(self, record: OrderRecord, state: OrderState, at: datetime, **kw) -> OrderRecord:
        return self._append(
            OrderRecord(
                order_id=record.order_id,
                symbol=record.symbol,
                side=record.side,
                qty=record.qty,
                state=state,
                updated_at=at,
                cancel_deadline=kw.get("cancel_deadline", record.cancel_deadline),
                hard_stop_alert=kw.get("hard_stop_alert", record.hard_stop_alert),
            )
        )

    # ---------------------------------------------------------- 参照
    def get(self, order_id: str) -> OrderRecord:
        _require_clean_str(order_id, "order_id")
        return self._orders[order_id]

    def orders_for(self, symbol: str) -> tuple[OrderRecord, ...]:
        _require_clean_str(symbol, "symbol")
        return tuple(
            sorted(
                (r for r in self._orders.values() if r.symbol == symbol),
                key=lambda r: r.order_id,
            )
        )

    def active_sell_order(self, symbol: str) -> OrderRecord | None:
        for record in self.orders_for(symbol):
            if record.side == "sell" and not record.is_terminal:
                return record
        return None

    def blocking_reasons(self, symbol: str, side: str) -> tuple[str, ...]:
        _require_clean_str(symbol, "symbol")
        if side not in _SIDES:
            raise ValueError(f"invalid side: {side!r}")
        reasons: list[str] = []
        if self._poisoned:
            reasons.append(REASON_STORE_POISONED)
        records = self.orders_for(symbol)
        if any(r.state is OrderState.UNKNOWN for r in records):
            reasons.append(REASON_UNKNOWN_UNRESOLVED)
        if any(r.state is OrderState.CANCEL_REQUESTED for r in records):
            reasons.append(REASON_CANCEL_UNCONFIRMED)
        if side == "sell" and self.active_sell_order(symbol) is not None:
            reasons.append(REASON_ACTIVE_SELL_EXISTS)
        return tuple(reasons)

    def can_place_order(self, symbol: str, side: str) -> bool:
        return not self.blocking_reasons(symbol, side)

    # ---------------------------------------------------------- 遷移
    def record_intent(self, order_id, symbol, side, qty, *, at) -> OrderRecord:
        _require_clean_str(order_id, "order_id")
        _require_clean_str(symbol, "symbol")
        if side not in _SIDES:
            raise ValueError(f"invalid side: {side!r}")
        _require_qty(qty)
        _require_aware(at, "at")
        if order_id in self._orders:
            raise ValueError(f"duplicate order_id: {order_id!r}")
        reasons = self.blocking_reasons(symbol, side)
        if reasons:
            raise ValueError(f"order blocked for {symbol}: {', '.join(reasons)}")
        return self._append(OrderRecord(order_id, symbol, side, qty, OrderState.INTENT, at))

    def mark_unknown(self, order_id, *, at) -> OrderRecord:
        _require_aware(at, "at")
        record = self.get(order_id)
        if record.state not in (OrderState.INTENT, OrderState.OPEN):
            raise ValueError(f"mark_unknown not allowed from {record.state.value}")
        return self._transition(record, OrderState.UNKNOWN, at)

    def mark_open(self, order_id, *, at) -> OrderRecord:
        _require_aware(at, "at")
        record = self.get(order_id)
        if record.state is OrderState.UNKNOWN:
            raise ValueError("UNKNOWN can only be resolved by reconcile")
        if record.state is not OrderState.INTENT:
            raise ValueError(f"mark_open not allowed from {record.state.value}")
        return self._transition(record, OrderState.OPEN, at)

    def reconcile(self, order_id, observed_state, *, at) -> OrderRecord:
        _require_aware(at, "at")
        observed = _coerce_state(observed_state)
        if observed not in _RECONCILABLE:
            raise ValueError(f"observed_state not reconcilable: {observed.value}")
        record = self.get(order_id)
        if record.state is OrderState.UNKNOWN:
            pass
        elif record.state is OrderState.CANCEL_REQUESTED:
            if observed not in (OrderState.CANCELED, OrderState.FILLED):
                raise ValueError(
                    "CANCEL_REQUESTED can only reconcile to CANCELED or FILLED"
                )
        elif record.state is OrderState.OPEN:
            if observed not in (OrderState.CANCELED, OrderState.FILLED, OrderState.REJECTED):
                raise ValueError(f"OPEN cannot reconcile to {observed.value}")
        else:
            raise ValueError(f"reconcile not allowed from {record.state.value}")
        return self._transition(record, observed, at)

    def request_cancel(self, order_id, *, at, deadline) -> OrderRecord:
        _require_aware(at, "at")
        _require_aware(deadline, "deadline")
        if deadline <= at:
            raise ValueError("deadline must be after at")
        record = self.get(order_id)
        if record.state is not OrderState.OPEN:
            raise ValueError(f"request_cancel not allowed from {record.state.value}")
        return self._transition(record, OrderState.CANCEL_REQUESTED, at, cancel_deadline=deadline)

    def check_cancel_deadline(self, order_id, *, at) -> OrderRecord:
        _require_aware(at, "at")
        record = self.get(order_id)
        if record.state is not OrderState.CANCEL_REQUESTED:
            raise ValueError(f"check_cancel_deadline not allowed from {record.state.value}")
        if record.cancel_deadline is not None and at > record.cancel_deadline:
            if record.hard_stop_alert:
                return record
            return self._transition(record, record.state, at, hard_stop_alert=True)
        return record
