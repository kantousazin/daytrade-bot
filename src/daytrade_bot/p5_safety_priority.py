"""P-5: 安全優先層 (決済優越・優先予約付きトークンバケット・二段キルスイッチ・
単一インスタンス mutex・アラート集約)。

フェーズ1。リスク制御のために置いたガードが、逆に決済 (損切り・利確・引け成行
エスカレーション・取消) を止めてしまい建玉が残る事故への対策。

設計不変条件:
  - 決済優越: C-1/WAL 受渡ロック (wal_locked)・Pmax 価格上限・45銘柄上限は
    NEW_BUY にのみ適用する。EXIT_SELL / ESCALATION_SELL (15:20 -> 15:30 引け
    エスカレーション) / CANCEL は型 (OrderKind.is_exit_like) によって
    これら3ガードを素通りし、いかなる入力でも遮断されない。
  - API レート予算は一般枠と予約枠に分割する。予約枠は決済系専用で、
    NEW_BUY は一般枠しか使えない。一般枠が尽きても決済系は予約枠から
    待ち時間なしで取得できる。決済系は一般枠を先に使い、予約枠を温存する。
  - ガードの拒否は必ず構造化された理由コード (非空) を伴う Decision で返す。
    黙って捨てる経路は存在しない。Decision は不許可かつ理由空を構築時に拒否する。
  - キルスイッチは二段: ENTRY_HALT は NEW_BUY のみ遮断、HARD_STOP は全 API 送信を
    遮断。HARD_STOP は厳密に強く、ENTRY_HALT -> HARD_STOP は昇格するが、
    HARD_STOP 中に ENTRY_HALT を掛けても降格しない。本モジュールには解除 API を
    置かない (解除はプロセス再起動＝新インスタンスでのみ)。
  - 単一インスタンス: 名前付き mutex を WAL/ブローカー接続より前に取得する。
    取得失敗は即 SingleInstanceError で、保護対象の起動 callable は一切呼ばない。
    古いロックファイルの自動掃除はしない (fail-closed、運用者が確認して消す)。
  - アラート集約: 同一 (cause, severity) は時間窓内で1件に集約し、抑制件数を
    次の発報・flush で必ず報告する。severity は CRITICAL / WARN / INFO のみ。
  - 不正入力はすべて ValueError で fail-closed。

本モジュールは標準ライブラリのみを使い、実口座・実発注・ネットワークには
一切接続しない。
"""
from __future__ import annotations

import os
import sys
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Dict, List, Optional, Protocol, Tuple, TypeVar

T = TypeVar("T")

# ---------------------------------------------------------------------------
# 理由コード
# ---------------------------------------------------------------------------
REASON_WAL_SETTLEMENT_LOCK = "wal_settlement_lock"
REASON_PMAX_EXCEEDED = "pmax_exceeded"
REASON_SYMBOL_CAP_EXCEEDED = "symbol_cap_45_exceeded"
REASON_ENTRY_HALT_ACTIVE = "entry_halt_active"
REASON_HARD_STOP_ACTIVE = "hard_stop_active"
REASON_RATE_GENERAL_EXHAUSTED = "rate_general_exhausted"
REASON_RATE_RESERVE_EXHAUSTED = "rate_reserve_exhausted"

TOKEN_SOURCE_GENERAL = "general"
TOKEN_SOURCE_RESERVE = "reserve"


# ---------------------------------------------------------------------------
# 注文種別と判定結果
# ---------------------------------------------------------------------------
class OrderKind(str, Enum):
    NEW_BUY = "NEW_BUY"
    EXIT_SELL = "EXIT_SELL"
    ESCALATION_SELL = "ESCALATION_SELL"
    CANCEL = "CANCEL"

    @property
    def is_exit_like(self) -> bool:
        """決済系 (リスクを減らす送信)。リスク制御ガードの対象外。"""
        return self in (OrderKind.EXIT_SELL, OrderKind.ESCALATION_SELL, OrderKind.CANCEL)


def _require_kind(kind: object) -> OrderKind:
    if not isinstance(kind, OrderKind):
        raise ValueError(f"unknown order kind: {kind!r}")
    return kind


@dataclass(frozen=True)
class Decision:
    """ガード判定。拒否時は reason_code 非空が構築時に強制される。

    reason_codes は同時に成立した全拒否理由 (先頭が reason_code)。
    detail は許可時のトークン取得元 (general / reserve) 等の補足。
    """

    allowed: bool
    reason_code: str = ""
    reason_codes: Tuple[str, ...] = ()
    detail: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.allowed, bool):
            raise ValueError("allowed must be bool")
        if not isinstance(self.reason_code, str):
            raise ValueError("reason_code must be str")
        if self.allowed:
            if self.reason_code or self.reason_codes:
                raise ValueError("an allowed decision must not carry a reason code")
            return
        if not self.reason_code.strip():
            raise ValueError("a denial must carry a non-empty reason_code (no silent drop)")
        codes = tuple(self.reason_codes) or (self.reason_code,)
        if codes[0] != self.reason_code or any(not isinstance(c, str) or not c.strip() for c in codes):
            raise ValueError("reason_codes must be non-empty strings led by reason_code")
        object.__setattr__(self, "reason_codes", codes)

    @classmethod
    def allow(cls, detail: str = "") -> "Decision":
        return cls(True, "", (), detail)

    @classmethod
    def deny(cls, *reasons: str, detail: str = "") -> "Decision":
        if not reasons:
            raise ValueError("deny requires at least one reason code")
        return cls(False, reasons[0], tuple(reasons), detail)


# ---------------------------------------------------------------------------
# 1. 決済優越ガード
# ---------------------------------------------------------------------------
def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


@dataclass(frozen=True)
class GuardOrder:
    kind: OrderKind
    symbol: str
    price: Optional[float] = None
    current_symbol_count: int = 0

    def __post_init__(self) -> None:
        _require_kind(self.kind)
        if not isinstance(self.symbol, str) or not self.symbol.strip():
            raise ValueError("symbol must be a non-empty string")
        if self.price is not None:
            if not _is_number(self.price) or self.price != self.price:
                raise ValueError(f"price must be a number: {self.price!r}")
            if self.price < 0:
                raise ValueError(f"price must be non-negative: {self.price!r}")
        if not isinstance(self.current_symbol_count, int) or isinstance(self.current_symbol_count, bool):
            raise ValueError("current_symbol_count must be int")
        if self.current_symbol_count < 0:
            raise ValueError(f"current_symbol_count must be non-negative: {self.current_symbol_count}")


@dataclass(frozen=True)
class SafetyGate:
    """WAL 受渡ロック・Pmax・銘柄上限。NEW_BUY のみに作用する。"""

    wal_locked: frozenset = frozenset()
    pmax: Optional[float] = None
    symbol_cap: int = 45

    def __post_init__(self) -> None:
        if not isinstance(self.wal_locked, frozenset):
            raise ValueError("wal_locked must be a frozenset[str]")
        if any(not isinstance(s, str) or not s.strip() for s in self.wal_locked):
            raise ValueError("wal_locked must contain non-empty symbol strings")
        if self.pmax is not None:
            if not _is_number(self.pmax) or self.pmax != self.pmax or self.pmax <= 0:
                raise ValueError(f"pmax must be a positive number: {self.pmax!r}")
        if not isinstance(self.symbol_cap, int) or isinstance(self.symbol_cap, bool) or self.symbol_cap <= 0:
            raise ValueError(f"symbol_cap must be a positive int: {self.symbol_cap!r}")

    def denial_reasons(self, order: GuardOrder) -> Tuple[str, ...]:
        if not isinstance(order, GuardOrder):
            raise ValueError("order must be a GuardOrder")
        if order.kind.is_exit_like:
            return ()  # 決済優越: 型レベルで素通り
        reasons: List[str] = []
        if order.symbol in self.wal_locked:
            reasons.append(REASON_WAL_SETTLEMENT_LOCK)
        if order.price is not None and self.pmax is not None and order.price > self.pmax:
            reasons.append(REASON_PMAX_EXCEEDED)
        if order.current_symbol_count >= self.symbol_cap:
            reasons.append(REASON_SYMBOL_CAP_EXCEEDED)
        return tuple(reasons)

    def check(self, order: GuardOrder) -> Decision:
        reasons = self.denial_reasons(order)
        return Decision.deny(*reasons) if reasons else Decision.allow()


# ---------------------------------------------------------------------------
# 2. 優先予約付きトークンバケット
# ---------------------------------------------------------------------------
class PriorityTokenBucket:
    """一般枠＋決済専用予約枠。時刻は呼び出し側が明示 (非減少) で渡す。

    補充は予約枠を先に満たし、余りを一般枠へ回す。
    NEW_BUY は一般枠のみ。決済系は一般枠 -> 予約枠の順で取得する。
    """

    def __init__(
        self,
        general_capacity: int,
        reserve_capacity: int,
        refill_per_second: float = 0.0,
        start_time: float = 0.0,
    ) -> None:
        for name, value in (("general_capacity", general_capacity), ("reserve_capacity", reserve_capacity)):
            if not isinstance(value, int) or isinstance(value, bool) or value < 0:
                raise ValueError(f"{name} must be a non-negative int: {value!r}")
        if reserve_capacity < 1:
            raise ValueError("reserve_capacity must be >= 1 (exits need a guaranteed reserve)")
        if not _is_number(refill_per_second) or refill_per_second != refill_per_second or refill_per_second < 0:
            raise ValueError(f"refill_per_second must be non-negative: {refill_per_second!r}")
        if not _is_number(start_time):
            raise ValueError("start_time must be a number")
        self._general_cap = float(general_capacity)
        self._reserve_cap = float(reserve_capacity)
        self._rate = float(refill_per_second)
        self._general = float(general_capacity)
        self._reserve = float(reserve_capacity)
        self._last = float(start_time)

    @property
    def general_tokens(self) -> float:
        return self._general

    @property
    def reserve_tokens(self) -> float:
        return self._reserve

    def _advance(self, now: float) -> None:
        if not _is_number(now) or now != now:
            raise ValueError(f"now must be a number: {now!r}")
        if now < self._last:
            raise ValueError(f"time went backwards: {now} < {self._last}")
        added = (now - self._last) * self._rate
        self._last = float(now)
        if added <= 0:
            return
        to_reserve = min(added, self._reserve_cap - self._reserve)
        self._reserve += to_reserve
        self._general = min(self._general_cap, self._general + (added - to_reserve))

    def acquire(self, kind: OrderKind, now: float) -> Decision:
        _require_kind(kind)
        self._advance(now)
        if self._general >= 1.0:
            self._general -= 1.0
            return Decision.allow(TOKEN_SOURCE_GENERAL)
        if not kind.is_exit_like:
            return Decision.deny(REASON_RATE_GENERAL_EXHAUSTED)
        if self._reserve >= 1.0:
            self._reserve -= 1.0
            return Decision.allow(TOKEN_SOURCE_RESERVE)
        return Decision.deny(REASON_RATE_RESERVE_EXHAUSTED)


# ---------------------------------------------------------------------------
# 4. 二段キルスイッチ
# ---------------------------------------------------------------------------
class KillLevel(int, Enum):
    NONE = 0
    ENTRY_HALT = 1
    HARD_STOP = 2


class KillSwitch:
    """単調増加のみ。解除 API は持たない (再起動で新インスタンス)。"""

    def __init__(self) -> None:
        self._level = KillLevel.NONE
        self._reasons: List[str] = []

    @property
    def level(self) -> KillLevel:
        return self._level

    @property
    def engage_history(self) -> Tuple[str, ...]:
        return tuple(self._reasons)

    def engage(self, level: KillLevel, reason: str = "") -> KillLevel:
        if not isinstance(level, KillLevel) or level is KillLevel.NONE:
            raise ValueError(f"engage requires ENTRY_HALT or HARD_STOP: {level!r}")
        if not isinstance(reason, str):
            raise ValueError("reason must be str")
        self._reasons.append(f"{level.name}:{reason}")
        if level > self._level:
            self._level = level  # 昇格のみ。降格は構造的に起きない
        return self._level

    def entry_halt(self, reason: str = "") -> KillLevel:
        return self.engage(KillLevel.ENTRY_HALT, reason)

    def hard_stop(self, reason: str = "") -> KillLevel:
        return self.engage(KillLevel.HARD_STOP, reason)

    def check(self, order_kind: OrderKind) -> Decision:
        _require_kind(order_kind)
        if self._level is KillLevel.HARD_STOP:
            return Decision.deny(REASON_HARD_STOP_ACTIVE)
        if self._level is KillLevel.ENTRY_HALT and not order_kind.is_exit_like:
            return Decision.deny(REASON_ENTRY_HALT_ACTIVE)
        return Decision.allow()


# ---------------------------------------------------------------------------
# 統合判定
# ---------------------------------------------------------------------------
def authorize(
    order: GuardOrder,
    gate: SafetyGate,
    kill_switch: KillSwitch,
    bucket: PriorityTokenBucket,
    now: float,
) -> Decision:
    """キルスイッチ -> 決済優越ガード -> レート の順に判定する。

    静的ガード (キルスイッチ・SafetyGate) の拒否理由は全て reason_codes に集め、
    拒否時はトークンを消費しない。静的ガードを通った時だけバケットから取得する。
    """
    if not isinstance(order, GuardOrder):
        raise ValueError("order must be a GuardOrder")
    if not isinstance(gate, SafetyGate) or not isinstance(kill_switch, KillSwitch):
        raise ValueError("gate / kill_switch have wrong types")
    if not isinstance(bucket, PriorityTokenBucket):
        raise ValueError("bucket must be a PriorityTokenBucket")
    reasons: List[str] = list(kill_switch.check(order.kind).reason_codes)
    reasons.extend(gate.denial_reasons(order))
    if reasons:
        return Decision.deny(*reasons)
    return bucket.acquire(order.kind, now)


# ---------------------------------------------------------------------------
# 5. 単一インスタンス mutex
# ---------------------------------------------------------------------------
class SingleInstanceError(RuntimeError):
    """別インスタンスが mutex を保持している。起動は中止される。"""


class MutexBackend(Protocol):
    def acquire(self, name: str) -> bool:
        """取得できたら True、他者保持なら False。"""

    def release(self, name: str) -> None:
        ...


def _validate_mutex_name(name: object) -> str:
    if not isinstance(name, str) or not name.strip():
        raise ValueError("mutex name must be a non-empty string")
    if "/" in name or "\x00" in name or name in (".", ".."):
        raise ValueError(f"invalid mutex name: {name!r}")
    return name


class WindowsNamedMutexBackend:
    """CreateMutexW + GetLastError(ERROR_ALREADY_EXISTS) による名前付き mutex。win32 専用。"""

    ERROR_ALREADY_EXISTS = 183

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise RuntimeError("WindowsNamedMutexBackend is only usable on win32")
        import ctypes
        from ctypes import wintypes

        self._ctypes = ctypes
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        kernel32.ReleaseMutex.argtypes = [wintypes.HANDLE]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        self._k32 = kernel32
        self._handles: Dict[str, int] = {}

    def acquire(self, name: str) -> bool:
        name = _validate_mutex_name(name)
        if name in self._handles:
            return False
        handle = self._k32.CreateMutexW(None, True, name)
        err = self._ctypes.get_last_error()
        if not handle:
            return False  # fail-closed: 作成失敗も「取得できなかった」扱い
        if err == self.ERROR_ALREADY_EXISTS:
            self._k32.CloseHandle(handle)
            return False
        self._handles[name] = handle
        return True

    def release(self, name: str) -> None:
        handle = self._handles.pop(name, None)
        if handle:
            self._k32.ReleaseMutex(handle)
            self._k32.CloseHandle(handle)


class FileLockBackend:
    """O_CREAT|O_EXCL のロックファイル。Linux / テスト用。古いロックは自動削除しない。"""

    def __init__(self, directory: str) -> None:
        if not isinstance(directory, str) or not directory.strip():
            raise ValueError("directory must be a non-empty string")
        if not os.path.isdir(directory):
            raise ValueError(f"lock directory does not exist: {directory!r}")
        self._dir = directory
        self._fds: Dict[str, int] = {}

    def lock_path(self, name: str) -> str:
        return os.path.join(self._dir, _validate_mutex_name(name) + ".lock")

    def acquire(self, name: str) -> bool:
        path = self.lock_path(name)
        if name in self._fds:
            return False
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        try:
            os.write(fd, str(os.getpid()).encode("ascii"))
        except OSError:
            os.close(fd)
            os.unlink(path)
            raise
        self._fds[name] = fd
        return True

    def release(self, name: str) -> None:
        fd = self._fds.pop(name, None)
        if fd is None:
            return
        os.close(fd)
        try:
            os.unlink(self.lock_path(name))
        except FileNotFoundError:
            pass


class SingleInstanceGuard:
    """コンテキストマネージャ。__enter__ で取得失敗なら即 SingleInstanceError。"""

    def __init__(self, name: str, backend: MutexBackend) -> None:
        self._name = _validate_mutex_name(name)
        if backend is None or not callable(getattr(backend, "acquire", None)) or not callable(
            getattr(backend, "release", None)
        ):
            raise ValueError("backend must provide acquire(name) and release(name)")
        self._backend = backend
        self._held = False

    @property
    def held(self) -> bool:
        return self._held

    def __enter__(self) -> "SingleInstanceGuard":
        if self._held:
            raise SingleInstanceError(f"mutex {self._name!r} already held by this guard")
        if self._backend.acquire(self._name) is not True:
            raise SingleInstanceError(f"another instance holds mutex {self._name!r}")
        self._held = True
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        if self._held:
            self._held = False
            self._backend.release(self._name)


def run_single_instance(name: str, backend: MutexBackend, main_callable: Callable[[], T]) -> T:
    """mutex 取得後にのみ main_callable (WAL/ブローカー接続を含む起動処理) を呼ぶ。"""
    if not callable(main_callable):
        raise ValueError("main_callable must be callable")
    with SingleInstanceGuard(name, backend):
        return main_callable()


# ---------------------------------------------------------------------------
# 6. アラート集約
# ---------------------------------------------------------------------------
class Severity(str, Enum):
    CRITICAL = "CRITICAL"
    WARN = "WARN"
    INFO = "INFO"


def _require_severity(value: object) -> Severity:
    if isinstance(value, Severity):
        return value
    if isinstance(value, str):
        try:
            return Severity(value)
        except ValueError:
            pass
    raise ValueError(f"severity must be one of CRITICAL/WARN/INFO: {value!r}")


@dataclass(frozen=True)
class Alert:
    cause: str
    severity: Severity
    message: str = ""
    timestamp: Optional[float] = None

    def __post_init__(self) -> None:
        if not isinstance(self.cause, str) or not self.cause.strip():
            raise ValueError("cause must be a non-empty string")
        object.__setattr__(self, "severity", _require_severity(self.severity))
        if not isinstance(self.message, str):
            raise ValueError("message must be str")
        if self.timestamp is not None and (not _is_number(self.timestamp) or self.timestamp != self.timestamp):
            raise ValueError(f"timestamp must be a number: {self.timestamp!r}")


@dataclass(frozen=True)
class EmittedAlert:
    """発報される集約アラート。

    emit 由来: 窓の先頭アラート。prior_suppressed は直前窓で抑制された件数。
    flush 由来: 閉じた窓の要約。suppressed_count はその窓で抑制した件数。
    """

    cause: str
    severity: Severity
    message: str
    window_start: float
    prior_suppressed: int = 0
    suppressed_count: int = 0
    is_summary: bool = False


@dataclass
class _Window:
    start: float
    message: str
    suppressed: int = 0
    last_message: str = field(default="")


class AlertAggregator:
    def __init__(self, window_seconds: float, clock: Optional[Callable[[], float]] = None) -> None:
        if not _is_number(window_seconds) or window_seconds != window_seconds or window_seconds <= 0:
            raise ValueError(f"window_seconds must be positive: {window_seconds!r}")
        if clock is not None and not callable(clock):
            raise ValueError("clock must be callable")
        self._window = float(window_seconds)
        self._clock = clock
        self._windows: Dict[Tuple[str, Severity], _Window] = {}
        self._last_ts: Optional[float] = None

    def _resolve_time(self, ts: Optional[float]) -> float:
        if ts is None:
            if self._clock is None:
                raise ValueError("timestamp required when no clock is injected")
            ts = self._clock()
        if not _is_number(ts) or ts != ts:
            raise ValueError(f"timestamp must be a number: {ts!r}")
        if self._last_ts is not None and ts < self._last_ts:
            raise ValueError(f"timestamp went backwards: {ts} < {self._last_ts}")
        self._last_ts = float(ts)
        return float(ts)

    def emit(self, alert: Alert) -> Optional[EmittedAlert]:
        """窓の先頭なら EmittedAlert、窓内の重複なら None (抑制件数を加算)。"""
        if not isinstance(alert, Alert):
            raise ValueError("alert must be an Alert")
        now = self._resolve_time(alert.timestamp)
        key = (alert.cause, alert.severity)
        win = self._windows.get(key)
        if win is not None and now < win.start + self._window:
            win.suppressed += 1
            win.last_message = alert.message
            return None
        prior = win.suppressed if win is not None else 0
        self._windows[key] = _Window(start=now, message=alert.message, last_message=alert.message)
        return EmittedAlert(alert.cause, alert.severity, alert.message, now, prior_suppressed=prior)

    def suppressed_count(self, cause: str, severity: object) -> int:
        win = self._windows.get((cause, _require_severity(severity)))
        return win.suppressed if win is not None else 0

    def flush(self, now: Optional[float] = None) -> Tuple[EmittedAlert, ...]:
        """窓が閉じた (start + window <= now) 集約のうち抑制件数 >0 のものを要約発報する。

        要約済みの件数は次窓の prior_suppressed へ二重計上しない。
        """
        now_f = self._resolve_time(now)
        out: List[EmittedAlert] = []
        for key in sorted(self._windows, key=lambda k: (self._windows[k].start, k[0], k[1].value)):
            win = self._windows[key]
            if win.start + self._window > now_f:
                continue
            del self._windows[key]
            if win.suppressed > 0:
                out.append(
                    EmittedAlert(
                        key[0], key[1], win.last_message, win.start,
                        suppressed_count=win.suppressed, is_summary=True,
                    )
                )
        return tuple(out)
