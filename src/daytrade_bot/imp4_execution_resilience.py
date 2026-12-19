"""IMP-4: 執行基盤の耐障害設計（フェーズ1、オフラインの意図・台帳層）。

PLAN.md の4要件を、既存モジュールと役割を分けて実装する。

- レート制御キュー: 公式の発注系上限（秒間10件、VERIFY.md）に対し、PLAN の
  Pre-G2 規約「公式上限の半分以下」に従い設定上限を秒間5件以下へ制限する。
  スライディングウィンドウで数え、新規買いは決済用予約枠を使えない。
  新規買い同士は RVOL 降順（同値は投入順）、シグナル価格からの乖離が
  呼び出し側明示の許容 bps を超えた買いは送信せず見送りとして返す。
- 決済優先レーン: ストップ決済、次に強制決済が常に新規買いより先に出る。
  買いが先にキューへ入っていても、また買い枠が尽きていても予約枠で出られる。
- ローカル悲観台帳: 買いはハードキャップ価格×全数量を送信前に現金から拘束し、
  売りは保有株を拘束するが売却代金は約定確認まで現金へ入れない。
  当日買った銘柄を当日少しでも売れば C-1 として同日の再買付を拒否する。
  通信不定（UNKNOWN）の予約は突合結果（約定／取消確認）が来るまで保持し、
  同一銘柄の新規予約を止める。
- エラー分類別リカバリ: 分類そのものは P-4（p4_mode_guard）に委ねる。
  再送・数量変更は P-4 の不変条件どおり常に禁止。突合／再認証系は予約保持、
  明示的な業務拒否だけ予約を解放して新規買いを当日ロックし、不変条件違反は
  HARD_STOP として予約を保持したまま新規予約を止める。

乖離閾値・予約枠数・秒間上限の本番値はここで最適化しない。全て呼び出し側が
明示し、本モジュールは上限違反や不正値を ValueError で fail-closed に拒否する。

実口座・実発注・ネットワーク・壁時計には一切触れない。現物ロングと
保有現物の売却のみで、信用・空売りの概念を持たない。時刻は tz-aware の
明示引数、価格・現金・RVOL は Decimal。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Mapping

from .p4_mode_guard import (
    HARD_STOP,
    LOCK_SYMBOL_DAY,
    REAUTH_ONCE,
    RECONCILE_ORDERS,
    ErrorActionTracker,
    ErrorDecision,
    KabuErrorInfo,
    classify_kabu_error,
)

# VERIFY.md: 発注系は秒間10件制限。PLAN Pre-G2: 公式上限の半分以下。
OFFICIAL_ORDER_LIMIT_PER_SECOND = 10
MAX_CONFIGURABLE_ORDERS_PER_SECOND = 5

STOP_EXIT = "stop_exit"
FORCED_CLOSE = "forced_close"
NEW_BUY = "new_buy"
_EXIT_PRIORITY = {STOP_EXIT: 0, FORCED_CLOSE: 1}

REASON_QUEUED = "queued"
REASON_DUPLICATE_EXIT_SUPPRESSED = "duplicate_exit_suppressed"
REASON_DEVIATION_EXCEEDED = "deviation_exceeded"

REASON_OK = "ok"
REASON_INSUFFICIENT_CASH = "insufficient_cash"
REASON_INSUFFICIENT_SHARES = "insufficient_shares"
REASON_C1_SAME_DAY_REENTRY = "c1_same_day_reentry"
REASON_SYMBOL_UNKNOWN_UNRESOLVED = "symbol_unknown_unresolved"
REASON_SYMBOL_LOCKED_FOR_NEW_BUYS = "symbol_locked_for_new_buys"
REASON_HARD_STOP = "hard_stop"

KEEP_UNTIL_RECONCILED = "keep_reservation_until_reconciled"
RELEASE_EXPLICIT_REJECTION = "release_reservation_explicit_rejection"
KEEP_HARD_STOP = "keep_reservation_hard_stop"


def _require_clean_str(value, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-blank string without surrounding whitespace")
    return value


def _require_aware(value, name: str = "ts") -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return value


def _require_positive_decimal(value, name: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise ValueError(f"{name} must be a positive finite Decimal")
    return value


def _require_positive_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int")
    return value


# ---------------------------------------------------------------------------
# レート制御キュー（決済優先レーン＋RVOL順＋乖離見送り）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class QueuedIntent:
    """送信意図。実発注ではない。

    new_buy は rvol と signal_price が必須。決済系はどちらも持たない
    （決済を RVOL や乖離で遅らせる経路を型の側で作らない）。
    """

    order_id: str
    kind: str
    symbol: str
    qty: int
    submitted_at: datetime
    rvol: Decimal | None = None
    signal_price: Decimal | None = None

    def __post_init__(self) -> None:
        _require_clean_str(self.order_id, "order_id")
        _require_clean_str(self.symbol, "symbol")
        _require_positive_int(self.qty, "qty")
        _require_aware(self.submitted_at, "submitted_at")
        if self.kind == NEW_BUY:
            if self.rvol is None or self.signal_price is None:
                raise ValueError("new_buy requires rvol and signal_price")
            if not isinstance(self.rvol, Decimal) or not self.rvol.is_finite() or self.rvol < 0:
                raise ValueError("rvol must be a non-negative finite Decimal")
            _require_positive_decimal(self.signal_price, "signal_price")
        elif self.kind in _EXIT_PRIORITY:
            if self.rvol is not None or self.signal_price is not None:
                raise ValueError("exit intents must not carry rvol/signal_price")
        else:
            raise ValueError(f"unknown intent kind: {self.kind!r}")

    @property
    def is_exit(self) -> bool:
        return self.kind in _EXIT_PRIORITY


@dataclass(frozen=True)
class EnqueueResult:
    queued: bool
    reason: str


@dataclass(frozen=True)
class SkippedIntent:
    intent: QueuedIntent
    reason: str
    deviation_bps: Decimal


@dataclass(frozen=True)
class DispatchResult:
    dispatched: tuple[QueuedIntent, ...]
    skipped: tuple[SkippedIntent, ...]


class RateControlledQueue:
    """秒間上限の半分以下・決済予約枠付きの送信キュー。

    dispatch は「いま送信してよい意図」を順序付きで返すだけで、送信自体は
    行わない。乖離超過の買いはレート枠を消費せずキューから外して返す。
    """

    def __init__(self, *, max_orders_per_second: int,
                 exit_reserve_per_second: int,
                 max_deviation_bps: Decimal) -> None:
        _require_positive_int(max_orders_per_second, "max_orders_per_second")
        if max_orders_per_second > MAX_CONFIGURABLE_ORDERS_PER_SECOND:
            raise ValueError(
                "max_orders_per_second must be <= 5 "
                "(half the official 10/s order limit, PLAN Pre-G2)")
        _require_positive_int(exit_reserve_per_second, "exit_reserve_per_second")
        if exit_reserve_per_second >= max_orders_per_second:
            raise ValueError("exit reserve must leave at least one slot for new buys")
        _require_positive_decimal(max_deviation_bps, "max_deviation_bps")
        self._max = max_orders_per_second
        self._reserve = exit_reserve_per_second
        self._max_deviation_bps = max_deviation_bps
        self._seq = 0
        self._pending: list[tuple[int, QueuedIntent]] = []
        self._seen_order_ids: set[str] = set()
        self._dispatch_times: list[datetime] = []
        self._last_dispatch_at: datetime | None = None

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def enqueue(self, intent: QueuedIntent) -> EnqueueResult:
        if not isinstance(intent, QueuedIntent):
            raise ValueError("intent must be a QueuedIntent")
        if intent.order_id in self._seen_order_ids:
            raise ValueError(f"duplicate order_id: {intent.order_id!r}")
        self._seen_order_ids.add(intent.order_id)
        if intent.is_exit and any(
                p.is_exit and p.symbol == intent.symbol for _, p in self._pending):
            # 同一建玉への決済は1本だけ。二重売りをキュー入口で止める。
            return EnqueueResult(queued=False, reason=REASON_DUPLICATE_EXIT_SUPPRESSED)
        self._seq += 1
        self._pending.append((self._seq, intent))
        return EnqueueResult(queued=True, reason=REASON_QUEUED)

    def dispatch(self, now: datetime,
                 current_prices: Mapping[str, Decimal]) -> DispatchResult:
        _require_aware(now, "now")
        if self._last_dispatch_at is not None and now < self._last_dispatch_at:
            raise ValueError("dispatch time went backwards")
        if not isinstance(current_prices, Mapping):
            raise ValueError("current_prices must be a mapping")

        eligible = [(s, i) for s, i in self._pending if i.submitted_at <= now]
        future = [(s, i) for s, i in self._pending if i.submitted_at > now]

        # 乖離判定に要る価格は、状態を一切変える前に全件検証する。
        deviations: dict[str, Decimal] = {}
        for _, intent in eligible:
            if intent.kind != NEW_BUY:
                continue
            if intent.symbol not in current_prices:
                raise ValueError(f"current price missing for {intent.symbol!r} (fail-closed)")
            price = _require_positive_decimal(
                current_prices[intent.symbol], f"current_prices[{intent.symbol!r}]")
            deviations[intent.order_id] = (
                abs(price - intent.signal_price) / intent.signal_price * Decimal("10000"))

        self._last_dispatch_at = now
        skipped: list[SkippedIntent] = []
        buys: list[tuple[int, QueuedIntent]] = []
        for seq, intent in eligible:
            if intent.kind != NEW_BUY:
                continue
            dev = deviations[intent.order_id]
            if dev > self._max_deviation_bps:
                skipped.append(SkippedIntent(intent, REASON_DEVIATION_EXCEEDED, dev))
            else:
                buys.append((seq, intent))
        exits = sorted(
            ((s, i) for s, i in eligible if i.is_exit),
            key=lambda item: (_EXIT_PRIORITY[item[1].kind], item[1].submitted_at, item[0]))
        buys.sort(key=lambda item: (-item[1].rvol, item[0]))

        window_start = now - timedelta(seconds=1)
        recent = sum(1 for t in self._dispatch_times if window_start < t <= now)
        dispatched: list[QueuedIntent] = []
        remaining: list[tuple[int, QueuedIntent]] = []
        for seq, intent in exits:
            if recent < self._max:
                dispatched.append(intent)
                recent += 1
            else:
                remaining.append((seq, intent))
        for seq, intent in buys:
            # 買いは決済予約枠へ食い込めない。
            if recent < self._max - self._reserve:
                dispatched.append(intent)
                recent += 1
            else:
                remaining.append((seq, intent))

        self._pending = remaining + future
        self._dispatch_times.extend([now] * len(dispatched))
        return DispatchResult(tuple(dispatched), tuple(skipped))


# ---------------------------------------------------------------------------
# ローカル悲観台帳（現物余力・差金状態）
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class LedgerResult:
    allowed: bool
    reason: str


@dataclass
class _BuyReservation:
    symbol: str
    qty: int
    hard_cap_price: Decimal
    amount: Decimal
    unknown: bool = False


@dataclass
class _SellReservation:
    symbol: str
    remaining_qty: int
    unknown: bool = False


@dataclass(frozen=True)
class RecoveryResult:
    decision: ErrorDecision
    reservation_action: str


class PessimisticLedger:
    """API の余力反映ラグを前提にしない、ローカルで先に拘束する台帳。

    買いの拘束額はハードキャップ価格×全数量。約定確認で未約定分と
    キャップとの差額だけを戻す（IOC 残数量の追撃経路は持たない）。
    売りの代金は約定確認まで現金へ入れない。
    """

    def __init__(self, initial_cash: Decimal,
                 holdings: Mapping[str, int] | None = None) -> None:
        if not isinstance(initial_cash, Decimal) or not initial_cash.is_finite() \
                or initial_cash < 0:
            raise ValueError("initial_cash must be a non-negative finite Decimal")
        self._cash = initial_cash
        self._holdings: dict[str, int] = {}
        for symbol, qty in (holdings or {}).items():
            _require_clean_str(symbol, "symbol")
            self._holdings[symbol] = _require_positive_int(qty, "holdings qty")
        self._buys: dict[str, _BuyReservation] = {}
        self._sells: dict[str, _SellReservation] = {}
        self._bought_today: set[str] = set()
        self._exited_today: set[str] = set()
        self._locked_for_new_buys: set[str] = set()
        self._hard_stop = False

    @property
    def available_cash(self) -> Decimal:
        return self._cash

    @property
    def reserved_cash(self) -> Decimal:
        return sum((r.amount for r in self._buys.values()), Decimal("0"))

    @property
    def holdings(self) -> dict[str, int]:
        return dict(self._holdings)

    @property
    def exited_today(self) -> frozenset[str]:
        return frozenset(self._exited_today)

    @property
    def hard_stop(self) -> bool:
        return self._hard_stop

    @property
    def unknown_order_ids(self) -> frozenset[str]:
        return frozenset(
            [oid for oid, r in self._buys.items() if r.unknown]
            + [oid for oid, r in self._sells.items() if r.unknown])

    def available_shares(self, symbol: str) -> int:
        _require_clean_str(symbol, "symbol")
        reserved = sum(r.remaining_qty for r in self._sells.values() if r.symbol == symbol)
        return self._holdings.get(symbol, 0) - reserved

    def _check_new_order_id(self, order_id: str) -> None:
        _require_clean_str(order_id, "order_id")
        if order_id in self._buys or order_id in self._sells:
            raise ValueError(f"duplicate open order_id: {order_id!r}")

    def _symbol_unknown(self, symbol: str) -> bool:
        return any(r.unknown and r.symbol == symbol
                   for r in list(self._buys.values()) + list(self._sells.values()))

    def reserve_buy(self, order_id: str, symbol: str, qty: int,
                    hard_cap_price: Decimal) -> LedgerResult:
        self._check_new_order_id(order_id)
        _require_clean_str(symbol, "symbol")
        _require_positive_int(qty, "qty")
        _require_positive_decimal(hard_cap_price, "hard_cap_price")
        if self._hard_stop:
            return LedgerResult(False, REASON_HARD_STOP)
        if symbol in self._exited_today:
            return LedgerResult(False, REASON_C1_SAME_DAY_REENTRY)
        if symbol in self._locked_for_new_buys:
            return LedgerResult(False, REASON_SYMBOL_LOCKED_FOR_NEW_BUYS)
        if self._symbol_unknown(symbol):
            return LedgerResult(False, REASON_SYMBOL_UNKNOWN_UNRESOLVED)
        amount = hard_cap_price * qty
        if amount > self._cash:
            return LedgerResult(False, REASON_INSUFFICIENT_CASH)
        self._cash -= amount
        self._buys[order_id] = _BuyReservation(symbol, qty, hard_cap_price, amount)
        return LedgerResult(True, REASON_OK)

    def reserve_sell(self, order_id: str, symbol: str, qty: int) -> LedgerResult:
        self._check_new_order_id(order_id)
        _require_clean_str(symbol, "symbol")
        _require_positive_int(qty, "qty")
        if self._hard_stop:
            return LedgerResult(False, REASON_HARD_STOP)
        if self._symbol_unknown(symbol):
            return LedgerResult(False, REASON_SYMBOL_UNKNOWN_UNRESOLVED)
        if qty > self.available_shares(symbol):
            return LedgerResult(False, REASON_INSUFFICIENT_SHARES)
        self._sells[order_id] = _SellReservation(symbol, qty)
        return LedgerResult(True, REASON_OK)

    def confirm_buy_fill(self, order_id: str, filled_qty: int,
                         fill_price: Decimal | None = None) -> None:
        """買い約定の確定。未約定残は失効として拘束を全て解く（追撃しない）。"""
        r = self._buys.get(order_id)
        if r is None:
            raise ValueError(f"no open buy reservation: {order_id!r}")
        if isinstance(filled_qty, bool) or not isinstance(filled_qty, int) \
                or not (0 <= filled_qty <= r.qty):
            raise ValueError("filled_qty must be an int within the reserved qty")
        if filled_qty == 0:
            if fill_price is not None:
                raise ValueError("fill_price must be omitted when nothing filled")
            spent = Decimal("0")
        else:
            _require_positive_decimal(fill_price, "fill_price")
            if fill_price > r.hard_cap_price:
                raise ValueError("fill_price exceeds the reserved hard cap")
            spent = fill_price * filled_qty
        self._cash += r.amount - spent
        if filled_qty:
            self._holdings[r.symbol] = self._holdings.get(r.symbol, 0) + filled_qty
            self._bought_today.add(r.symbol)
        del self._buys[order_id]

    def cancel_buy_confirmed(self, order_id: str) -> None:
        r = self._buys.pop(order_id, None)
        if r is None:
            raise ValueError(f"no open buy reservation: {order_id!r}")
        self._cash += r.amount

    def confirm_sell_fill(self, order_id: str, filled_qty: int,
                          fill_price: Decimal) -> None:
        """売り約定の確定。代金はここで初めて現金へ入る。残数量は拘束のまま。"""
        r = self._sells.get(order_id)
        if r is None:
            raise ValueError(f"no open sell reservation: {order_id!r}")
        _require_positive_int(filled_qty, "filled_qty")
        if filled_qty > r.remaining_qty:
            raise ValueError("filled_qty exceeds the reserved remaining qty")
        _require_positive_decimal(fill_price, "fill_price")
        self._holdings[r.symbol] -= filled_qty
        if self._holdings[r.symbol] == 0:
            del self._holdings[r.symbol]
        self._cash += fill_price * filled_qty
        r.remaining_qty -= filled_qty
        if r.symbol in self._bought_today:
            # 部分売却でも同日の再買付は C-1 で止める（risk_gate と同一定義）。
            self._exited_today.add(r.symbol)
        if r.remaining_qty == 0:
            del self._sells[order_id]

    def cancel_sell_confirmed(self, order_id: str) -> None:
        if self._sells.pop(order_id, None) is None:
            raise ValueError(f"no open sell reservation: {order_id!r}")

    def mark_unknown(self, order_id: str) -> None:
        r = self._buys.get(order_id) or self._sells.get(order_id)
        if r is None:
            raise ValueError(f"no open reservation: {order_id!r}")
        r.unknown = True

    def apply_error(self, order_id: str, info: KabuErrorInfo,
                    tracker: ErrorActionTracker) -> RecoveryResult:
        """P-4 分類を予約の扱いへ接続する。再送・数量変更は常に禁止のまま。"""
        if not isinstance(info, KabuErrorInfo):
            raise ValueError("info must be a KabuErrorInfo")
        if not isinstance(tracker, ErrorActionTracker):
            raise ValueError("tracker must be an ErrorActionTracker")
        r = self._buys.get(order_id) or self._sells.get(order_id)
        if r is None:
            raise ValueError(f"no open reservation: {order_id!r}")
        if info.symbol is not None and info.symbol != r.symbol:
            raise ValueError("error symbol does not match the reservation")
        if info.symbol is None:
            info = KabuErrorInfo(
                http_status=info.http_status, error_code=info.error_code,
                message=info.message, symbol=r.symbol, timed_out=info.timed_out)
        decision = tracker.apply(classify_kabu_error(info))
        if decision.may_resend or decision.may_change_quantity:
            raise ValueError("P-4 invariant broken: resend/quantity change must stay forbidden")
        if decision.category in (RECONCILE_ORDERS, REAUTH_ONCE):
            r.unknown = True
            return RecoveryResult(decision, KEEP_UNTIL_RECONCILED)
        if decision.category == HARD_STOP:
            self._hard_stop = True
            return RecoveryResult(decision, KEEP_HARD_STOP)
        if decision.category == LOCK_SYMBOL_DAY:
            # 明示拒否だけが「板に無い」と言える。予約を解放し、新規買いは当日ロック。
            self._locked_for_new_buys.add(r.symbol)
            if order_id in self._buys:
                self.cancel_buy_confirmed(order_id)
            else:
                self.cancel_sell_confirmed(order_id)
            return RecoveryResult(decision, RELEASE_EXPLICIT_REJECTION)
        raise ValueError(f"unknown P-4 error category: {decision.category!r}")
