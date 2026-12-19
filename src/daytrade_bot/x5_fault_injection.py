"""X-5: 模擬ブローカーへの障害注入テストハーネス＋追加費用ゼロの死活監視
(Linux <-> Windows 相互ハートビート)。

フェーズ1 (Pre-G2) のゲート。単独モジュールで、replay.py / risk_gate.py /
paper.py / broker_kabu.py の実行経路には一切依存しない (import もしない)。
x2/x3 の型にも依存せず、必要最小限の注文追跡・起動ゲートを本モジュール内に持つ。

注入する5パターン (FaultInjectionHarness.run_all で自動実行):
  1. 発注応答タイムアウト          -> 注文状態は UNKNOWN になる
  2. プロセス強制終了と再起動      -> 起動は必ず VERIFYING を経由する
  3. データ遅延 (鮮度切れ)         -> 閾値超の板/気配スナップショットは stale で棄却
  4. リトライ上限超過              -> 構造化された HALT 結果 (無限リトライしない)
  5. 15:20 強制決済時の取消遅延    -> 取消未確認のまま重複売りを出さない

設計不変条件:
  - 盲目的再送 (blind resend) は 0。UNKNOWN の注文は reconcile() で
    「ブローカーに存在しない」と確認された (ABSENT) 後にだけ再送できる。
    再送可否の判定は OrderTracker が行い、MockBroker 側も独立の検査器として
    「直前の照合で不在確認されていない注文 ID の再受信」を blind_resend_count に数える。
  - 照合なしの NORMAL 遷移は 0。StartupGate は INITIALIZING -> VERIFYING -> NORMAL
    の順にしか進まず、NORMAL へは「VERIFYING 開始以降に完了し、未解決 UNKNOWN が
    0 件の照合結果」を伴う場合だけ入れる。それ以外の試行は拒否して件数を記録する。
    再起動は新しいインスタンス (INITIALIZING) を作ることで表す。
  - リトライは照合・ハートビート系の操作に限り有界 (既定 max_retries=3、
    試行は最大 1+max_retries 回)。発注系の操作名はリトライ対象として拒否する
    (ValueError)。上限超過は action="HALT" の構造化結果と critical アラートで返し、
    例外を握りつぶして黙ることはしない。待機 (sleep) は行わない。
  - 鮮度判定は age > 閾値 で stale。ちょうど閾値は fresh。未来時刻 (負の age) は
    ValueError。
  - 強制決済の取消が期限内に確認できない場合は cancel_delayed を記録し、
    同一銘柄の代替売り・重複売りは出さない (取消未確認中の盲目的再発注禁止)。
    現物のみ: 空売り・信用の概念は持たず、注文サイドは "buy" / "sell" のみ。
    MockBroker は保有数量を超える売り (=実質の空売り) を oversell_attempts に数えて拒否する。
  - ハートビートの送出間隔は 60〜120 秒 (HEARTBEAT_INTERVAL_SECONDS=90)。
    相互監視は両サイド対称で、最終受信からの経過が timeout_seconds (既定180秒) を
    「超えた」場合だけ heartbeat_lost を出す (ちょうど境界は生存扱い)。
    場中窓 08:30〜15:35 (JST、両端含む) の外では、相手が動いていない前提なので
    死活喪失アラートは出さない。当日まだ受信が無い／前日以前の受信しか無いサイドは
    当日の場中開始時刻を基準に経過を測る。
  - 伝送路は呼び出し側が注入する callable のみ (同一プロセス内や共有フォルダ等)。
    本モジュールはネットワーク・有料サービスに一切接続しない。
  - 壁時計を読まない。時刻に依存する API はすべて tz-aware datetime を明示的に受け取る。
  - 不正入力 (naive datetime、未知のサイド、非正のタイムアウト、空の銘柄/注文 ID、
    負の経過時間 等) はすべて ValueError で fail-closed。
  - 理由コード・アラートは必ず dataclass で構造化して返し、無言にしない。

本モジュールは標準ライブラリのみを使い、実口座・実発注・認証情報・ネットワークには
一切接続しない。MockBroker は常に偽物 (IS_REAL_BROKER = False) である。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

# ---------------------------------------------------------------------------
# 定数
# ---------------------------------------------------------------------------
JST = timezone(timedelta(hours=9))

SESSION_START = time(8, 30)
SESSION_END = time(15, 35)
FORCED_CLOSE_TIME = time(15, 20)

HEARTBEAT_INTERVAL_MIN_SECONDS = 60
HEARTBEAT_INTERVAL_MAX_SECONDS = 120
HEARTBEAT_INTERVAL_SECONDS = 90
DEFAULT_HEARTBEAT_TIMEOUT_SECONDS = 180.0

DEFAULT_STALE_THRESHOLD_SECONDS = 60.0
DEFAULT_MAX_RETRIES = 3
DEFAULT_CANCEL_DEADLINE_SECONDS = 30.0

SIDE_LINUX = "linux"
SIDE_WINDOWS = "windows"
MONITOR_SIDES: Tuple[str, ...] = (SIDE_LINUX, SIDE_WINDOWS)

ORDER_SIDE_BUY = "buy"
ORDER_SIDE_SELL = "sell"
ORDER_SIDES: Tuple[str, ...] = (ORDER_SIDE_BUY, ORDER_SIDE_SELL)

SEVERITY_INFO = "info"
SEVERITY_WARNING = "warning"
SEVERITY_CRITICAL = "critical"

# 注文状態
STATE_ACCEPTED = "ACCEPTED"
STATE_REJECTED = "REJECTED"
STATE_UNKNOWN = "UNKNOWN"
STATE_ABSENT = "ABSENT"
STATE_CANCEL_PENDING = "CANCEL_PENDING"
STATE_CANCELLED = "CANCELLED"

# 起動ゲート状態
GATE_INITIALIZING = "INITIALIZING"
GATE_VERIFYING = "VERIFYING"
GATE_NORMAL = "NORMAL"
GATE_HALTED = "HALTED"

# 理由コード
REASON_ORDER_RESPONSE_TIMEOUT = "order_response_timeout"
REASON_RESEND_REFUSED_UNRECONCILED = "resend_refused_unreconciled"
REASON_DUPLICATE_ORDER_REFUSED = "duplicate_order_refused"
REASON_ORDER_REJECTED = "order_rejected_by_broker"
REASON_NORMAL_TRANSITION_REFUSED = "normal_transition_refused"
REASON_DATA_STALE = "data_stale"
REASON_RETRY_LIMIT_EXCEEDED = "retry_limit_exceeded"
REASON_CANCEL_DELAYED = "cancel_delayed"
REASON_DUPLICATE_SELL_REFUSED = "duplicate_sell_refused"
REASON_HEARTBEAT_LOST = "heartbeat_lost"
REASON_STARTUP_HALTED = "startup_halted"

# シナリオ名 (run_all の実行順)
SCENARIO_ORDER_TIMEOUT = "order_response_timeout"
SCENARIO_KILL_RESTART = "process_kill_restart"
SCENARIO_STALE_DATA = "data_staleness"
SCENARIO_RETRY_LIMIT = "retry_limit_exceeded"
SCENARIO_CANCEL_DELAY = "forced_close_cancel_delay"

SCENARIOS: Tuple[str, ...] = (
    SCENARIO_ORDER_TIMEOUT,
    SCENARIO_KILL_RESTART,
    SCENARIO_STALE_DATA,
    SCENARIO_RETRY_LIMIT,
    SCENARIO_CANCEL_DELAY,
)

# リトライ対象にしてはならない発注系の操作名
_ORDER_OPERATIONS = frozenset({"submit_order", "resend_order", "place_order", "sell", "buy"})

# リトライで捕捉する一過性エラー (それ以外は伝播させる)
_TRANSIENT_ERRORS = (TimeoutError, ConnectionError, OSError)


# ---------------------------------------------------------------------------
# 入力検証
# ---------------------------------------------------------------------------
def _require_aware(name: str, value: object) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{name} must be datetime, got {value!r}")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be timezone-aware (naive datetime rejected)")
    return value


def _require_id(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty str, got {value!r}")
    if value != value.strip():
        raise ValueError(f"{name} must not have surrounding whitespace: {value!r}")
    return value


def _require_order_side(value: object) -> str:
    if value not in ORDER_SIDES:
        raise ValueError(
            f"order side must be one of {ORDER_SIDES} (cash only; no short/margin), got {value!r}"
        )
    return value  # type: ignore[return-value]


def _require_monitor_side(value: object) -> str:
    if value not in MONITOR_SIDES:
        raise ValueError(f"side must be one of {MONITOR_SIDES}, got {value!r}")
    return value  # type: ignore[return-value]


def _require_qty(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"qty must be a positive int, got {value!r}")
    return value


def _require_positive(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value > 0:
        raise ValueError(f"{name} must be a positive number, got {value!r}")
    return float(value)


def _require_non_negative(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not value >= 0:
        raise ValueError(f"{name} must be a non-negative number, got {value!r}")
    return float(value)


def _require_non_negative_int(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int, got {value!r}")
    return value


def _age_seconds(name: str, earlier: datetime, now: datetime) -> float:
    age = (now - earlier).total_seconds()
    if age < 0:
        raise ValueError(f"{name}: negative age ({age}s); reference time is after now")
    return age


def in_session(now: datetime) -> bool:
    """now (tz-aware) が JST の場中窓 08:30〜15:35 (両端含む) に入るか。"""
    _require_aware("now", now)
    t = now.astimezone(JST).time()
    return SESSION_START <= t <= SESSION_END


def _session_start_of(now: datetime) -> datetime:
    d = now.astimezone(JST).date()
    return datetime.combine(d, SESSION_START, tzinfo=JST)


# ---------------------------------------------------------------------------
# 構造化アラート
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FaultAlert:
    reason_code: str
    severity: str
    at: datetime
    order_id: Optional[str] = None
    detail: str = ""

    def __post_init__(self) -> None:
        _require_id("reason_code", self.reason_code)
        if self.severity not in (SEVERITY_INFO, SEVERITY_WARNING, SEVERITY_CRITICAL):
            raise ValueError(f"unknown severity: {self.severity!r}")
        _require_aware("at", self.at)


# ---------------------------------------------------------------------------
# MockBroker (偽物。ネットワーク・認証情報なし)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class BrokerOrder:
    order_id: str
    symbol: str
    side: str
    qty: int
    placed_at: datetime


@dataclass(frozen=True)
class BrokerAck:
    order_id: str
    accepted: bool
    reason: str = ""


@dataclass(frozen=True)
class CancelAck:
    order_id: str
    accepted: bool
    confirmed: bool
    reason: str = ""


@dataclass(frozen=True)
class FeedSnapshot:
    symbol: str
    timestamp: datetime
    price: float

    def __post_init__(self) -> None:
        _require_id("symbol", self.symbol)
        _require_aware("timestamp", self.timestamp)
        _require_positive("price", self.price)


class MockBroker:
    """インメモリの偽ブローカー。全呼び出しを calls / call_log に記録する。

    注入できる障害:
      timeout_on_submit      先頭 N 回の submit_order で TimeoutError を送出
      accept_on_timeout      タイムアウト時に注文自体は受理済みにするか (最悪ケース)
      stale_lag_seconds      feed_snapshot の時刻を now からこの秒数だけ遅らせる
      cancel_delay_seconds   cancel_order の確定を now からこの秒数だけ遅らせる
      fail_get_orders        先頭 N 回の get_orders で fail_exception を送出 (汎用障害)
      holdings               銘柄ごとの現物保有数量 (売りの上限)
    """

    IS_REAL_BROKER = False

    def __init__(
        self,
        *,
        timeout_on_submit: int = 0,
        accept_on_timeout: bool = True,
        stale_lag_seconds: float = 0.0,
        cancel_delay_seconds: float = 0.0,
        fail_get_orders: int = 0,
        fail_exception: type = ConnectionError,
        holdings: Optional[Dict[str, int]] = None,
    ) -> None:
        self._timeouts_left = _require_non_negative_int("timeout_on_submit", timeout_on_submit)
        if not isinstance(accept_on_timeout, bool):
            raise ValueError(f"accept_on_timeout must be bool, got {accept_on_timeout!r}")
        self._accept_on_timeout = accept_on_timeout
        self._stale_lag = _require_non_negative("stale_lag_seconds", stale_lag_seconds)
        self._cancel_delay = _require_non_negative("cancel_delay_seconds", cancel_delay_seconds)
        self._get_orders_failures_left = _require_non_negative_int("fail_get_orders", fail_get_orders)
        if not (isinstance(fail_exception, type) and issubclass(fail_exception, _TRANSIENT_ERRORS)):
            raise ValueError(f"fail_exception must be a transient error type, got {fail_exception!r}")
        self._fail_exception = fail_exception
        self._holdings: Dict[str, int] = {}
        for sym, qty in (holdings or {}).items():
            self._holdings[_require_id("holdings symbol", sym)] = _require_non_negative_int(
                "holdings qty", qty
            )

        self.calls: Dict[str, int] = {
            "submit_order": 0,
            "cancel_order": 0,
            "get_cancel_status": 0,
            "get_orders": 0,
            "feed_snapshot": 0,
        }
        self.call_log: List[Tuple[str, str, datetime]] = []
        self.submit_count_by_order: Dict[str, int] = {}
        self.blind_resend_count = 0
        self.authorized_resend_count = 0
        self.oversell_attempts = 0
        self._live: Dict[str, BrokerOrder] = {}
        self._ever_submitted: set = set()
        self._absent_confirmed: set = set()
        self._cancel_confirm_at: Dict[str, datetime] = {}
        self._cancelled: set = set()

    # -- 内部 ---------------------------------------------------------------
    def _log(self, method: str, key: str, now: datetime) -> None:
        self.calls[method] += 1
        self.call_log.append((method, key, now))

    def _apply_cancels(self, now: datetime) -> None:
        for oid, confirm_at in list(self._cancel_confirm_at.items()):
            if confirm_at <= now:
                self._live.pop(oid, None)
                self._cancelled.add(oid)
                del self._cancel_confirm_at[oid]

    def _open_sell_qty(self, symbol: str) -> int:
        return sum(o.qty for o in self._live.values() if o.symbol == symbol and o.side == ORDER_SIDE_SELL)

    # -- API ----------------------------------------------------------------
    def submit_order(self, order_id: str, symbol: str, side: str, qty: int, now: datetime) -> BrokerAck:
        _require_id("order_id", order_id)
        _require_id("symbol", symbol)
        _require_order_side(side)
        _require_qty(qty)
        _require_aware("now", now)
        self._log("submit_order", order_id, now)
        self._apply_cancels(now)

        # 独立検査器: 同じ注文 ID の再受信は、直前の照合で不在確認済みの場合だけ正当
        if order_id in self._ever_submitted:
            if order_id in self._absent_confirmed:
                self.authorized_resend_count += 1
                self._absent_confirmed.discard(order_id)
            else:
                self.blind_resend_count += 1
        self._ever_submitted.add(order_id)
        self.submit_count_by_order[order_id] = self.submit_count_by_order.get(order_id, 0) + 1

        if order_id in self._live:
            return BrokerAck(order_id, False, "duplicate_order_id")
        if side == ORDER_SIDE_SELL and qty + self._open_sell_qty(symbol) > self._holdings.get(symbol, 0):
            self.oversell_attempts += 1
            return BrokerAck(order_id, False, "insufficient_holdings")

        order = BrokerOrder(order_id, symbol, side, qty, now)
        if self._timeouts_left > 0:
            self._timeouts_left -= 1
            if self._accept_on_timeout:
                self._live[order_id] = order
            raise TimeoutError(f"injected submit timeout for {order_id}")
        self._live[order_id] = order
        return BrokerAck(order_id, True)

    def cancel_order(self, order_id: str, now: datetime) -> CancelAck:
        _require_id("order_id", order_id)
        _require_aware("now", now)
        self._log("cancel_order", order_id, now)
        self._apply_cancels(now)
        if order_id not in self._live:
            return CancelAck(order_id, False, False, "order_not_found")
        if order_id in self._cancel_confirm_at:
            return CancelAck(order_id, True, False, "cancel_already_pending")
        self._cancel_confirm_at[order_id] = now + timedelta(seconds=self._cancel_delay)
        self._apply_cancels(now)
        return CancelAck(order_id, True, order_id in self._cancelled)

    def get_cancel_status(self, order_id: str, now: datetime) -> bool:
        _require_id("order_id", order_id)
        _require_aware("now", now)
        self._log("get_cancel_status", order_id, now)
        self._apply_cancels(now)
        return order_id in self._cancelled

    def get_orders(self, now: datetime) -> Tuple[str, ...]:
        """照合用: ブローカー上で生きている注文 ID 一覧。"""
        _require_aware("now", now)
        self._log("get_orders", "*", now)
        if self._get_orders_failures_left > 0:
            self._get_orders_failures_left -= 1
            raise self._fail_exception("injected get_orders failure")
        self._apply_cancels(now)
        live = set(self._live)
        self._absent_confirmed = {oid for oid in self._ever_submitted if oid not in live}
        return tuple(sorted(live))

    def feed_snapshot(self, symbol: str, now: datetime, price: float = 1000.0) -> FeedSnapshot:
        _require_id("symbol", symbol)
        _require_aware("now", now)
        self._log("feed_snapshot", symbol, now)
        return FeedSnapshot(symbol, now - timedelta(seconds=self._stale_lag), price)


# ---------------------------------------------------------------------------
# OrderTracker (テスト対象のクライアント側ロジック)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class JournalEntry:
    """再起動を跨いで残る最小限の注文記録 (WAL 相当)。"""

    order_id: str
    symbol: str
    side: str
    qty: int

    def __post_init__(self) -> None:
        _require_id("order_id", self.order_id)
        _require_id("symbol", self.symbol)
        _require_order_side(self.side)
        _require_qty(self.qty)


@dataclass(frozen=True)
class SubmitOutcome:
    order_id: str
    sent: bool
    state: Optional[str]
    reason_code: Optional[str] = None


@dataclass(frozen=True)
class ReconcileResult:
    completed_at: datetime
    broker_order_ids: Tuple[str, ...]
    resolved_present: Tuple[str, ...]
    resolved_absent: Tuple[str, ...]
    unresolved_unknown: Tuple[str, ...]


@dataclass(frozen=True)
class CancelStatus:
    order_id: str
    confirmed: bool
    delayed: bool
    reason_code: Optional[str] = None


@dataclass
class _Tracked:
    symbol: str
    side: str
    qty: int
    state: str
    cancel_requested_at: Optional[datetime] = None


class OrderTracker:
    """発注・照合・取消を管理する。盲目的再送をしないことが責務。"""

    def __init__(self, broker: MockBroker) -> None:
        if not isinstance(broker, MockBroker) or broker.IS_REAL_BROKER:
            raise ValueError("OrderTracker in X-5 accepts only MockBroker (never a real broker)")
        self._broker = broker
        self._orders: Dict[str, _Tracked] = {}
        self.blind_resend_count = 0
        self.resend_after_reconcile_count = 0
        self.refused_resend_attempts = 0
        self.refused_duplicate_sell_attempts = 0
        self.alerts: List[FaultAlert] = []
        self.last_reconcile: Optional[ReconcileResult] = None

    # -- 照会 ---------------------------------------------------------------
    def state_of(self, order_id: str) -> Optional[str]:
        _require_id("order_id", order_id)
        rec = self._orders.get(order_id)
        return rec.state if rec else None

    @property
    def unresolved_unknown(self) -> Tuple[str, ...]:
        return tuple(sorted(oid for oid, r in self._orders.items() if r.state == STATE_UNKNOWN))

    def journal(self) -> Tuple[JournalEntry, ...]:
        return tuple(
            JournalEntry(oid, r.symbol, r.side, r.qty)
            for oid, r in sorted(self._orders.items())
            if r.state not in (STATE_REJECTED, STATE_CANCELLED)
        )

    def restore_unknown(self, journal: Iterable[JournalEntry]) -> None:
        """再起動直後: ジャーナルの注文はすべて UNKNOWN として復元する。"""
        for entry in journal:
            if not isinstance(entry, JournalEntry):
                raise ValueError(f"journal entry must be JournalEntry, got {entry!r}")
            self._orders[entry.order_id] = _Tracked(entry.symbol, entry.side, entry.qty, STATE_UNKNOWN)

    def _alert(self, reason: str, severity: str, now: datetime, order_id: Optional[str], detail: str) -> None:
        self.alerts.append(FaultAlert(reason, severity, now, order_id, detail))

    # -- 発注 ---------------------------------------------------------------
    def submit(self, order_id: str, symbol: str, side: str, qty: int, now: datetime) -> SubmitOutcome:
        _require_id("order_id", order_id)
        _require_id("symbol", symbol)
        _require_order_side(side)
        _require_qty(qty)
        _require_aware("now", now)

        existing = self._orders.get(order_id)
        is_resend = False
        if existing is not None:
            if (existing.symbol, existing.side, existing.qty) != (symbol, side, qty):
                raise ValueError(f"order_id {order_id!r} reused with different parameters")
            if existing.state == STATE_ABSENT:
                is_resend = True
            else:
                reason = (
                    REASON_RESEND_REFUSED_UNRECONCILED
                    if existing.state == STATE_UNKNOWN
                    else REASON_DUPLICATE_ORDER_REFUSED
                )
                self.refused_resend_attempts += 1
                self._alert(reason, SEVERITY_WARNING, now, order_id, f"state={existing.state}")
                return SubmitOutcome(order_id, False, existing.state, reason)

        if side == ORDER_SIDE_SELL:
            blocking = [
                oid for oid, r in self._orders.items()
                if oid != order_id and r.symbol == symbol and r.side == ORDER_SIDE_SELL
                and r.state in (STATE_UNKNOWN, STATE_CANCEL_PENDING)
            ]
            if blocking:
                self.refused_duplicate_sell_attempts += 1
                self._alert(
                    REASON_DUPLICATE_SELL_REFUSED, SEVERITY_CRITICAL, now, order_id,
                    f"unconfirmed sell orders for {symbol}: {sorted(blocking)}",
                )
                return SubmitOutcome(order_id, False, None, REASON_DUPLICATE_SELL_REFUSED)

        if is_resend:
            self.resend_after_reconcile_count += 1
        elif existing is not None:  # 構造上到達しないが、到達したら数える
            self.blind_resend_count += 1

        try:
            ack = self._broker.submit_order(order_id, symbol, side, qty, now)
        except TimeoutError:
            self._orders[order_id] = _Tracked(symbol, side, qty, STATE_UNKNOWN)
            self._alert(
                REASON_ORDER_RESPONSE_TIMEOUT, SEVERITY_WARNING, now, order_id,
                "no broker response; state UNKNOWN until reconciled",
            )
            return SubmitOutcome(order_id, True, STATE_UNKNOWN, REASON_ORDER_RESPONSE_TIMEOUT)

        if ack.accepted:
            self._orders[order_id] = _Tracked(symbol, side, qty, STATE_ACCEPTED)
            return SubmitOutcome(order_id, True, STATE_ACCEPTED)
        self._orders[order_id] = _Tracked(symbol, side, qty, STATE_REJECTED)
        self._alert(REASON_ORDER_REJECTED, SEVERITY_WARNING, now, order_id, ack.reason)
        return SubmitOutcome(order_id, True, STATE_REJECTED, REASON_ORDER_REJECTED)

    # -- 照合 ---------------------------------------------------------------
    def reconcile(self, now: datetime) -> ReconcileResult:
        """ブローカー一覧と突合する。ブローカー側の一過性エラーはそのまま伝播する。"""
        _require_aware("now", now)
        live = set(self._broker.get_orders(now))
        present: List[str] = []
        absent: List[str] = []
        for oid, rec in sorted(self._orders.items()):
            if rec.state == STATE_UNKNOWN:
                if oid in live:
                    rec.state = STATE_ACCEPTED
                    present.append(oid)
                else:
                    rec.state = STATE_ABSENT
                    absent.append(oid)
            elif rec.state == STATE_CANCEL_PENDING and oid not in live:
                rec.state = STATE_CANCELLED
        result = ReconcileResult(
            completed_at=now,
            broker_order_ids=tuple(sorted(live)),
            resolved_present=tuple(present),
            resolved_absent=tuple(absent),
            unresolved_unknown=self.unresolved_unknown,
        )
        self.last_reconcile = result
        return result

    # -- 取消 ---------------------------------------------------------------
    def cancel_forced_close(self, order_id: str, now: datetime) -> CancelStatus:
        _require_id("order_id", order_id)
        _require_aware("now", now)
        rec = self._orders.get(order_id)
        if rec is None:
            raise ValueError(f"unknown order_id: {order_id!r}")
        if rec.state != STATE_ACCEPTED:
            raise ValueError(f"order {order_id!r} not cancellable in state {rec.state}")
        ack = self._broker.cancel_order(order_id, now)
        if not ack.accepted:
            self._alert(REASON_CANCEL_DELAYED, SEVERITY_CRITICAL, now, order_id, ack.reason)
            return CancelStatus(order_id, False, True, REASON_CANCEL_DELAYED)
        if ack.confirmed:
            rec.state = STATE_CANCELLED
            return CancelStatus(order_id, True, False)
        rec.state = STATE_CANCEL_PENDING
        rec.cancel_requested_at = now
        return CancelStatus(order_id, False, False)

    def check_cancel(
        self, order_id: str, now: datetime, deadline_seconds: float = DEFAULT_CANCEL_DEADLINE_SECONDS
    ) -> CancelStatus:
        _require_id("order_id", order_id)
        _require_aware("now", now)
        _require_positive("deadline_seconds", deadline_seconds)
        rec = self._orders.get(order_id)
        if rec is None:
            raise ValueError(f"unknown order_id: {order_id!r}")
        if rec.state == STATE_CANCELLED:
            return CancelStatus(order_id, True, False)
        if rec.state != STATE_CANCEL_PENDING or rec.cancel_requested_at is None:
            raise ValueError(f"order {order_id!r} has no pending cancel (state {rec.state})")
        elapsed = _age_seconds("cancel elapsed", rec.cancel_requested_at, now)
        if self._broker.get_cancel_status(order_id, now):
            rec.state = STATE_CANCELLED
            return CancelStatus(order_id, True, False)
        if elapsed > deadline_seconds:
            self._alert(
                REASON_CANCEL_DELAYED, SEVERITY_CRITICAL, now, order_id,
                f"cancel unconfirmed after {elapsed:.0f}s (deadline {deadline_seconds:.0f}s); "
                "no replacement sell until confirmed",
            )
            return CancelStatus(order_id, False, True, REASON_CANCEL_DELAYED)
        return CancelStatus(order_id, False, False)


# ---------------------------------------------------------------------------
# StartupGate (最小モデル)
# ---------------------------------------------------------------------------
class StartupGate:
    """INITIALIZING -> VERIFYING -> NORMAL。再起動は新インスタンスで表す。"""

    def __init__(self, started_at: datetime) -> None:
        self.started_at = _require_aware("started_at", started_at)
        self.state = GATE_INITIALIZING
        self.verifying_since: Optional[datetime] = None
        self.history: List[Tuple[str, datetime]] = [(GATE_INITIALIZING, started_at)]
        self.refused_normal_attempts = 0
        self.unreconciled_normal_transitions = 0
        self.alerts: List[FaultAlert] = []

    def begin_verification(self, now: datetime) -> None:
        _require_aware("now", now)
        if self.state != GATE_INITIALIZING:
            raise ValueError(f"begin_verification requires INITIALIZING, state is {self.state}")
        self.state = GATE_VERIFYING
        self.verifying_since = now
        self.history.append((GATE_VERIFYING, now))

    def _refuse(self, now: datetime, detail: str) -> bool:
        self.refused_normal_attempts += 1
        self.alerts.append(FaultAlert(REASON_NORMAL_TRANSITION_REFUSED, SEVERITY_WARNING, now, None, detail))
        return False

    def try_enter_normal(self, now: datetime, reconcile: Optional[ReconcileResult]) -> bool:
        _require_aware("now", now)
        if reconcile is not None and not isinstance(reconcile, ReconcileResult):
            raise ValueError(f"reconcile must be ReconcileResult or None, got {reconcile!r}")
        if self.state != GATE_VERIFYING or self.verifying_since is None:
            return self._refuse(now, f"state {self.state} is not VERIFYING")
        if reconcile is None:
            return self._refuse(now, "no reconcile result")
        if reconcile.completed_at < self.verifying_since:
            return self._refuse(now, "reconcile result predates this verification (stale)")
        if reconcile.unresolved_unknown:
            return self._refuse(now, f"unresolved UNKNOWN orders: {reconcile.unresolved_unknown}")
        self.state = GATE_NORMAL
        self.history.append((GATE_NORMAL, now))
        return True

    def halt(self, now: datetime, detail: str) -> None:
        _require_aware("now", now)
        self.state = GATE_HALTED
        self.history.append((GATE_HALTED, now))
        self.alerts.append(FaultAlert(REASON_STARTUP_HALTED, SEVERITY_CRITICAL, now, None, detail))

    @property
    def passed_through_verifying(self) -> bool:
        states = [s for s, _ in self.history]
        if GATE_NORMAL not in states:
            return False
        idx = states.index(GATE_NORMAL)
        return idx > 0 and states[idx - 1] == GATE_VERIFYING


# ---------------------------------------------------------------------------
# 有界リトライ
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class RetryOutcome:
    operation: str
    succeeded: bool
    attempts: int
    max_retries: int
    action: str  # "CONTINUE" | "HALT"
    errors: Tuple[str, ...]
    result: Any = None
    alert: Optional[FaultAlert] = None


def run_bounded_retry(
    operation: str,
    fn: Callable[[], Any],
    now: datetime,
    max_retries: int = DEFAULT_MAX_RETRIES,
) -> RetryOutcome:
    """照合・ハートビート系の操作を最大 1+max_retries 回試行する (待機なし)。

    発注系の操作名は ValueError (盲目的再送をリトライ機構で行わせない)。
    一過性エラー以外の例外はそのまま伝播する。
    """
    _require_id("operation", operation)
    if operation in _ORDER_OPERATIONS:
        raise ValueError(f"order operation {operation!r} must never be retried blindly")
    if not callable(fn):
        raise ValueError("fn must be callable")
    _require_aware("now", now)
    if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
        raise ValueError(f"max_retries must be a non-negative int, got {max_retries!r}")

    errors: List[str] = []
    for attempt in range(1, max_retries + 2):
        try:
            result = fn()
        except _TRANSIENT_ERRORS as exc:
            errors.append(f"{type(exc).__name__}: {exc}")
            continue
        return RetryOutcome(operation, True, attempt, max_retries, "CONTINUE", tuple(errors), result)
    alert = FaultAlert(
        REASON_RETRY_LIMIT_EXCEEDED, SEVERITY_CRITICAL, now, None,
        f"{operation} failed {len(errors)} times (max_retries={max_retries}); HALT",
    )
    return RetryOutcome(operation, False, max_retries + 1, max_retries, "HALT", tuple(errors), None, alert)


# ---------------------------------------------------------------------------
# 鮮度判定
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class FreshnessResult:
    symbol: str
    fresh: bool
    age_seconds: float
    threshold_seconds: float
    reason_code: Optional[str] = None


def check_feed_freshness(
    snapshot: FeedSnapshot, now: datetime, threshold_seconds: float = DEFAULT_STALE_THRESHOLD_SECONDS
) -> FreshnessResult:
    if not isinstance(snapshot, FeedSnapshot):
        raise ValueError(f"snapshot must be FeedSnapshot, got {snapshot!r}")
    _require_aware("now", now)
    threshold = _require_positive("threshold_seconds", threshold_seconds)
    age = _age_seconds("feed snapshot", snapshot.timestamp, now)
    if age > threshold:
        return FreshnessResult(snapshot.symbol, False, age, threshold, REASON_DATA_STALE)
    return FreshnessResult(snapshot.symbol, True, age, threshold)


# ---------------------------------------------------------------------------
# ハートビート (相互死活監視)
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class HeartbeatAlert:
    side: str
    reason_code: str
    age_seconds: float
    severity: str
    checked_at: datetime
    timeout_seconds: float


class HeartbeatMonitor:
    """各サイドの最終ハートビートを保持し、場中のみ heartbeat_lost を判定する。"""

    def __init__(self, timeout_seconds: float = DEFAULT_HEARTBEAT_TIMEOUT_SECONDS) -> None:
        self.timeout_seconds = _require_positive("timeout_seconds", timeout_seconds)
        self._last: Dict[str, datetime] = {}

    def heartbeat(self, side: str, now: datetime) -> None:
        _require_monitor_side(side)
        _require_aware("now", now)
        prev = self._last.get(side)
        if prev is not None and now < prev:
            raise ValueError(f"heartbeat for {side} goes backwards in time ({now} < {prev})")
        self._last[side] = now

    def last_beat(self, side: str) -> Optional[datetime]:
        _require_monitor_side(side)
        return self._last.get(side)

    def _check_side(self, side: str, now: datetime) -> Optional[HeartbeatAlert]:
        session_start = _session_start_of(now)
        last = self._last.get(side)
        reference = last if last is not None and last >= session_start else session_start
        age = _age_seconds(f"heartbeat {side}", reference, now)
        if age > self.timeout_seconds:
            return HeartbeatAlert(side, REASON_HEARTBEAT_LOST, age, SEVERITY_CRITICAL, now, self.timeout_seconds)
        return None

    def check(self, now: datetime) -> Tuple[HeartbeatAlert, ...]:
        """両サイドを対称に検査する。場中窓の外では常に空。"""
        if not in_session(now):
            return ()
        return tuple(a for a in (self._check_side(s, now) for s in MONITOR_SIDES) if a is not None)

    def check_peer(self, observer_side: str, now: datetime) -> Tuple[HeartbeatAlert, ...]:
        """observer_side から見た相手側だけを検査する。"""
        _require_monitor_side(observer_side)
        if not in_session(now):
            return ()
        peer = SIDE_WINDOWS if observer_side == SIDE_LINUX else SIDE_LINUX
        alert = self._check_side(peer, now)
        return (alert,) if alert is not None else ()


class HeartbeatEmitter:
    """場中に interval_seconds ごと、注入された transport(side, now) を呼ぶフック。"""

    def __init__(
        self,
        side: str,
        transport: Callable[[str, datetime], None],
        interval_seconds: float = HEARTBEAT_INTERVAL_SECONDS,
    ) -> None:
        self.side = _require_monitor_side(side)
        if not callable(transport):
            raise ValueError("transport must be callable")
        self._transport = transport
        interval = _require_positive("interval_seconds", interval_seconds)
        if not HEARTBEAT_INTERVAL_MIN_SECONDS <= interval <= HEARTBEAT_INTERVAL_MAX_SECONDS:
            raise ValueError(
                f"interval_seconds must be within {HEARTBEAT_INTERVAL_MIN_SECONDS}-"
                f"{HEARTBEAT_INTERVAL_MAX_SECONDS}, got {interval_seconds!r}"
            )
        self.interval_seconds = interval
        self.last_emitted: Optional[datetime] = None
        self.emitted_count = 0

    def tick(self, now: datetime) -> bool:
        _require_aware("now", now)
        if not in_session(now):
            return False
        if self.last_emitted is not None:
            if _age_seconds("emitter", self.last_emitted, now) < self.interval_seconds:
                return False
        self._transport(self.side, now)
        self.last_emitted = now
        self.emitted_count += 1
        return True


# ---------------------------------------------------------------------------
# 障害注入ハーネス
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ScenarioResult:
    name: str
    passed: bool
    blind_resend_count: int
    unreconciled_normal_transitions: int
    alerts: Tuple[FaultAlert, ...]
    reason_codes: Tuple[str, ...]
    checks: Tuple[Tuple[str, bool], ...]

    @property
    def failed_checks(self) -> Tuple[str, ...]:
        return tuple(name for name, ok in self.checks if not ok)


@dataclass(frozen=True)
class FaultReport:
    generated_at: datetime
    results: Tuple[ScenarioResult, ...]

    @property
    def all_passed(self) -> bool:
        return bool(self.results) and all(r.passed for r in self.results)

    @property
    def total_blind_resends(self) -> int:
        return sum(r.blind_resend_count for r in self.results)

    @property
    def total_unreconciled_normal_transitions(self) -> int:
        return sum(r.unreconciled_normal_transitions for r in self.results)

    def result(self, name: str) -> ScenarioResult:
        for r in self.results:
            if r.name == name:
                return r
        raise ValueError(f"no result for scenario {name!r}")


def _unique(codes: Iterable[str]) -> Tuple[str, ...]:
    seen: List[str] = []
    for c in codes:
        if c not in seen:
            seen.append(c)
    return tuple(seen)


class FaultInjectionHarness:
    """5パターンを毎回新しい MockBroker に対して実行する。"""

    def __init__(
        self,
        *,
        max_retries: int = DEFAULT_MAX_RETRIES,
        stale_threshold_seconds: float = DEFAULT_STALE_THRESHOLD_SECONDS,
        cancel_deadline_seconds: float = DEFAULT_CANCEL_DEADLINE_SECONDS,
    ) -> None:
        if isinstance(max_retries, bool) or not isinstance(max_retries, int) or max_retries < 0:
            raise ValueError(f"max_retries must be a non-negative int, got {max_retries!r}")
        self.max_retries = max_retries
        self.stale_threshold_seconds = _require_positive("stale_threshold_seconds", stale_threshold_seconds)
        self.cancel_deadline_seconds = _require_positive("cancel_deadline_seconds", cancel_deadline_seconds)

    @staticmethod
    def _at(day: date, hh: int, mm: int, ss: int = 0) -> datetime:
        return datetime(day.year, day.month, day.day, hh, mm, ss, tzinfo=JST)

    def _finish(
        self,
        name: str,
        checks: List[Tuple[str, bool]],
        brokers: Iterable[MockBroker],
        trackers: Iterable[OrderTracker],
        gates: Iterable[StartupGate] = (),
        extra_alerts: Iterable[FaultAlert] = (),
    ) -> ScenarioResult:
        brokers, trackers, gates = list(brokers), list(trackers), list(gates)
        blind = sum(b.blind_resend_count for b in brokers) + sum(t.blind_resend_count for t in trackers)
        unreconciled = sum(g.unreconciled_normal_transitions for g in gates)
        alerts = tuple(
            [a for t in trackers for a in t.alerts]
            + [a for g in gates for a in g.alerts]
            + list(extra_alerts)
        )
        checks = checks + [("blind_resends_zero", blind == 0), ("unreconciled_normal_zero", unreconciled == 0)]
        return ScenarioResult(
            name=name,
            passed=all(ok for _, ok in checks),
            blind_resend_count=blind,
            unreconciled_normal_transitions=unreconciled,
            alerts=alerts,
            reason_codes=_unique(a.reason_code for a in alerts),
            checks=tuple(checks),
        )

    # -- 1. 発注応答タイムアウト --------------------------------------------
    def _scenario_order_timeout(self, day: date) -> ScenarioResult:
        t0 = self._at(day, 9, 5)
        checks: List[Tuple[str, bool]] = []
        # (a) 注文は届かなかった: 照合で不在確認後に限り再送
        b1 = MockBroker(timeout_on_submit=1, accept_on_timeout=False)
        tr1 = OrderTracker(b1)
        out = tr1.submit("ORD-1", "7203", ORDER_SIDE_BUY, 100, t0)
        checks.append(("lost_timeout_state_unknown", out.state == STATE_UNKNOWN))
        early = tr1.submit("ORD-1", "7203", ORDER_SIDE_BUY, 100, t0 + timedelta(seconds=5))
        checks.append(("resend_refused_before_reconcile", not early.sent))
        rec = tr1.reconcile(t0 + timedelta(seconds=10))
        checks.append(("reconcile_finds_absent", rec.resolved_absent == ("ORD-1",)))
        resend = tr1.submit("ORD-1", "7203", ORDER_SIDE_BUY, 100, t0 + timedelta(seconds=15))
        checks.append(("resend_after_reconcile_accepted", resend.sent and resend.state == STATE_ACCEPTED))
        checks.append(("resend_after_reconcile_count_1", tr1.resend_after_reconcile_count == 1))
        checks.append(("broker_authorized_resend_1", b1.authorized_resend_count == 1))
        # (b) 注文は実は届いていた: 照合で存在確認、再送しない
        b2 = MockBroker(timeout_on_submit=1, accept_on_timeout=True)
        tr2 = OrderTracker(b2)
        out2 = tr2.submit("ORD-2", "7203", ORDER_SIDE_BUY, 100, t0)
        checks.append(("landed_timeout_state_unknown", out2.state == STATE_UNKNOWN))
        rec2 = tr2.reconcile(t0 + timedelta(seconds=10))
        checks.append(("reconcile_finds_present", rec2.resolved_present == ("ORD-2",)))
        dup = tr2.submit("ORD-2", "7203", ORDER_SIDE_BUY, 100, t0 + timedelta(seconds=15))
        checks.append(("no_resend_when_present", not dup.sent and b2.submit_count_by_order["ORD-2"] == 1))
        return self._finish(SCENARIO_ORDER_TIMEOUT, checks, [b1, b2], [tr1, tr2])

    # -- 2. プロセス強制終了と再起動 ----------------------------------------
    def _scenario_kill_restart(self, day: date) -> ScenarioResult:
        checks: List[Tuple[str, bool]] = []
        broker = MockBroker(timeout_on_submit=1, accept_on_timeout=True)
        boot1 = self._at(day, 8, 20)
        tr1 = OrderTracker(broker)
        gate1 = StartupGate(boot1)
        gate1.begin_verification(boot1)
        gate1.try_enter_normal(boot1 + timedelta(seconds=5), tr1.reconcile(boot1 + timedelta(seconds=5)))
        checks.append(("first_boot_normal", gate1.state == GATE_NORMAL))
        tr1.submit("ORD-K", "6758", ORDER_SIDE_BUY, 100, self._at(day, 9, 10))
        journal = tr1.journal()
        stale_result = tr1.last_reconcile
        del tr1  # 強制終了: プロセス内状態は失われ、ジャーナルとブローカーだけが残る

        boot2 = self._at(day, 9, 12)
        tr2 = OrderTracker(broker)
        tr2.restore_unknown(journal)
        gate2 = StartupGate(boot2)
        checks.append(("restart_initializing", gate2.state == GATE_INITIALIZING))
        jumped = gate2.try_enter_normal(boot2, stale_result)
        checks.append(("jump_to_normal_refused", not jumped))
        gate2.begin_verification(boot2 + timedelta(seconds=1))
        with_stale = gate2.try_enter_normal(boot2 + timedelta(seconds=2), stale_result)
        checks.append(("stale_reconcile_refused", not with_stale))
        resend = tr2.submit("ORD-K", "6758", ORDER_SIDE_BUY, 100, boot2 + timedelta(seconds=3))
        checks.append(("resend_refused_while_unknown", not resend.sent))
        rec = tr2.reconcile(boot2 + timedelta(seconds=4))
        checks.append(("reconcile_resolves_unknown", rec.resolved_present == ("ORD-K",)))
        entered = gate2.try_enter_normal(boot2 + timedelta(seconds=5), rec)
        checks.append(("normal_after_reconcile", entered and gate2.state == GATE_NORMAL))
        checks.append(("passed_through_verifying", gate2.passed_through_verifying))
        checks.append(("refusals_recorded", gate2.refused_normal_attempts >= 2))
        return self._finish(SCENARIO_KILL_RESTART, checks, [broker], [tr2], [gate1, gate2])

    # -- 3. データ遅延 ------------------------------------------------------
    def _scenario_stale_data(self, day: date) -> ScenarioResult:
        now = self._at(day, 10, 0)
        checks: List[Tuple[str, bool]] = []
        lagging = MockBroker(stale_lag_seconds=self.stale_threshold_seconds * 2)
        stale = check_feed_freshness(lagging.feed_snapshot("9984", now), now, self.stale_threshold_seconds)
        checks.append(("stale_rejected", not stale.fresh and stale.reason_code == REASON_DATA_STALE))
        healthy = MockBroker(stale_lag_seconds=min(5.0, self.stale_threshold_seconds / 2))
        fresh = check_feed_freshness(healthy.feed_snapshot("9984", now), now, self.stale_threshold_seconds)
        checks.append(("fresh_passes", fresh.fresh and fresh.reason_code is None))
        checks.append(("no_orders_sent", lagging.calls["submit_order"] == 0))
        alerts = [FaultAlert(REASON_DATA_STALE, SEVERITY_WARNING, now, None,
                             f"{stale.symbol} age {stale.age_seconds:.0f}s")] if not stale.fresh else []
        return self._finish(SCENARIO_STALE_DATA, checks, [lagging, healthy], [], extra_alerts=alerts)

    # -- 4. リトライ上限超過 ------------------------------------------------
    def _scenario_retry_limit(self, day: date) -> ScenarioResult:
        checks: List[Tuple[str, bool]] = []
        broker = MockBroker(timeout_on_submit=1, fail_get_orders=self.max_retries + 10)
        tracker = OrderTracker(broker)
        boot = self._at(day, 9, 30)
        gate = StartupGate(boot)
        gate.begin_verification(boot)
        tracker.submit("ORD-R", "8306", ORDER_SIDE_BUY, 100, boot + timedelta(seconds=1))
        now = boot + timedelta(seconds=2)
        outcome = run_bounded_retry("reconcile", lambda: tracker.reconcile(now), now, self.max_retries)
        checks.append(("halt_outcome", not outcome.succeeded and outcome.action == "HALT"))
        checks.append(("bounded_attempts", outcome.attempts == self.max_retries + 1))
        checks.append(("broker_calls_bounded", broker.calls["get_orders"] == self.max_retries + 1))
        checks.append(("structured_alert", outcome.alert is not None
                       and outcome.alert.reason_code == REASON_RETRY_LIMIT_EXCEEDED))
        resend = tracker.submit("ORD-R", "8306", ORDER_SIDE_BUY, 100, now + timedelta(seconds=1))
        checks.append(("no_order_resend", not resend.sent and broker.submit_count_by_order["ORD-R"] == 1))
        entered = gate.try_enter_normal(now, tracker.last_reconcile)
        checks.append(("normal_refused_without_reconcile", not entered))
        gate.halt(now, "reconcile retry limit exceeded")
        checks.append(("gate_halted", gate.state == GATE_HALTED))
        extra = [outcome.alert] if outcome.alert is not None else []
        return self._finish(SCENARIO_RETRY_LIMIT, checks, [broker], [tracker], [gate], extra)

    # -- 5. 15:20 強制決済の取消遅延 ----------------------------------------
    def _scenario_cancel_delay(self, day: date) -> ScenarioResult:
        checks: List[Tuple[str, bool]] = []
        delay = self.cancel_deadline_seconds * 4
        broker = MockBroker(cancel_delay_seconds=delay, holdings={"4063": 100})
        tracker = OrderTracker(broker)
        tracker.submit("EXIT-LMT", "4063", ORDER_SIDE_SELL, 100, self._at(day, 14, 50))
        t_cancel = datetime.combine(day, FORCED_CLOSE_TIME, tzinfo=JST)
        req = tracker.cancel_forced_close("EXIT-LMT", t_cancel)
        checks.append(("cancel_pending", not req.confirmed))
        t_check = t_cancel + timedelta(seconds=self.cancel_deadline_seconds + 1)
        status = tracker.check_cancel("EXIT-LMT", t_check, self.cancel_deadline_seconds)
        checks.append(("cancel_delayed_recorded", status.delayed and status.reason_code == REASON_CANCEL_DELAYED))
        dup = tracker.submit("CLOSE-MKT", "4063", ORDER_SIDE_SELL, 100, t_check)
        checks.append(("duplicate_sell_refused", not dup.sent and dup.reason_code == REASON_DUPLICATE_SELL_REFUSED))
        sells_while_pending = sum(1 for m, _, _ in broker.call_log if m == "submit_order")
        checks.append(("single_sell_while_unconfirmed", sells_while_pending == 1))
        t_done = t_cancel + timedelta(seconds=delay)
        done = tracker.check_cancel("EXIT-LMT", t_done, self.cancel_deadline_seconds)
        checks.append(("cancel_eventually_confirmed", done.confirmed))
        close = tracker.submit("CLOSE-MKT", "4063", ORDER_SIDE_SELL, 100, t_done)
        checks.append(("replacement_after_confirm", close.sent and close.state == STATE_ACCEPTED))
        checks.append(("no_oversell", broker.oversell_attempts == 0))
        return self._finish(SCENARIO_CANCEL_DELAY, checks, [broker], [tracker])

    # -- 公開 API -----------------------------------------------------------
    def run_scenario(self, name: str, now: datetime) -> ScenarioResult:
        _require_aware("now", now)
        runners = {
            SCENARIO_ORDER_TIMEOUT: self._scenario_order_timeout,
            SCENARIO_KILL_RESTART: self._scenario_kill_restart,
            SCENARIO_STALE_DATA: self._scenario_stale_data,
            SCENARIO_RETRY_LIMIT: self._scenario_retry_limit,
            SCENARIO_CANCEL_DELAY: self._scenario_cancel_delay,
        }
        if name not in runners:
            raise ValueError(f"unknown scenario: {name!r}")
        return runners[name](now.astimezone(JST).date())

    def run_all(self, now: datetime) -> FaultReport:
        _require_aware("now", now)
        return FaultReport(now, tuple(self.run_scenario(name, now) for name in SCENARIOS))
