"""TOK-1: KabuTokenSession の暗黙再発行防止・世代管理・単一所有者排他ロック。

確定仕様 (PLAN TOK-1 / 2026-12-13 日次自己改善・agy Carbon High 判定):
- 状態機械は UNINITIALIZED / ACTIVE(generation) / INVALIDATED(generation)。
  token() は絶対に発行しない。発行するのは明示的な bootstrap() と
  refresh() だけであり、未 bootstrap 時・refresh 失敗後の token() は
  transport を 1 回も呼ばずに例外を返す (暗黙再発行の禁止)。
- 世代 (generation) は成功した発行のたびに単調増加し、失敗・無効化では
  巻き戻らない。refresh は旧トークンを先に捨ててから 1 回だけ発行し、
  失敗しても旧トークンへは戻らない (INVALIDATED に留まる)。
- ポート単位の非ブロッキング排他ロックを取得する前に初回発行はしない。
  ロック競合時は送信前に停止する (単一所有者)。
- 秘密値 (トークン・API パスワード) は例外・ログ・repr に出さない。

既存の KabuTokenSession (暗黙初回発行あり) は変更しない。本モジュールは
その issue_token (公式プロトコル検証済み) を再利用するガード付き後継で、
実配線 (preg2_gateway_clients への接続) は Pre-G2 で行う。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
新規戦略パラメータ 0 個・DSR 計上 0 試行。
"""
from __future__ import annotations

import threading
from enum import Enum
from typing import Callable, Optional, Protocol

from .kabu_token_client import Transport, issue_token

__all__ = [
    "GuardedTokenSession",
    "PortLock",
    "ThreadingPortLock",
    "FilePortLock",
    "TokenLockError",
    "TokenState",
    "TokenStateError",
]


class TokenStateError(RuntimeError):
    """状態遷移違反。秘密値は含めない。"""


class TokenLockError(RuntimeError):
    """ポート排他ロックの競合。秘密値は含めない。"""


class TokenState(Enum):
    UNINITIALIZED = "uninitialized"
    ACTIVE = "active"
    INVALIDATED = "invalidated"


class PortLock(Protocol):
    """非ブロッキング排他ロックの注入境界。"""

    def try_acquire(self) -> bool: ...
    def release(self) -> None: ...


_REGISTRY_GUARD = threading.Lock()
_REGISTRY: dict[int, threading.Lock] = {}


class ThreadingPortLock:
    """同一プロセス内のポート単位 threading.Lock (非ブロッキング)。"""

    def __init__(self, port: int) -> None:
        with _REGISTRY_GUARD:
            lock = _REGISTRY.setdefault(port, threading.Lock())
        self._lock = lock
        self._held = False

    def try_acquire(self) -> bool:
        if self._held:
            return True
        self._held = self._lock.acquire(blocking=False)
        return self._held

    def release(self) -> None:
        if self._held:
            self._held = False
            self._lock.release()


class FilePortLock:
    """別プロセス間でも効くポート単位ファイルロック (POSIX flock・非ブロッキング)。

    ロックファイル自体に秘密は書かない。非 POSIX 環境では利用不可として
    明示的に例外を出す (fail-closed)。
    """

    def __init__(self, path: str) -> None:
        if not isinstance(path, str) or not path:
            raise ValueError("lock path must be a non-empty string")
        self._path = path
        self._fd = None

    def try_acquire(self) -> bool:
        if self._fd is not None:
            return True
        import fcntl  # POSIX 専用。無い環境では ImportError で fail-closed
        import os

        fd = os.open(self._path, os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            os.close(fd)
            return False
        self._fd = fd
        return True

    def release(self) -> None:
        if self._fd is not None:
            import os

            fd, self._fd = self._fd, None
            os.close(fd)


class GuardedTokenSession:
    """暗黙再発行をしない世代管理付きトークンセッション。

    発行は bootstrap() (初回) と refresh() (明示再発行) のみ。
    token() は ACTIVE の時だけ保持中トークンを返し、それ以外は
    transport を呼ばず TokenStateError を返す。
    """

    __slots__ = ("_transport", "_password_provider", "_max_body_bytes",
                 "_port", "_lock_backend", "_token", "_state",
                 "_generation", "_lock_held", "_mutex")

    def __init__(self, transport: Transport,
                 password_provider: Callable[[], str], *,
                 max_body_bytes: int, port: int,
                 lock_backend: Optional[PortLock] = None) -> None:
        if not callable(transport) or not callable(password_provider):
            raise ValueError("transport and password_provider must be callable")
        if isinstance(max_body_bytes, bool) \
                or not isinstance(max_body_bytes, int) or max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be a positive int")
        if isinstance(port, bool) or not isinstance(port, int) \
                or not (1 <= port <= 65535):
            raise ValueError("port must be an int in 1..65535")
        self._transport = transport
        self._password_provider = password_provider
        self._max_body_bytes = max_body_bytes
        self._port = port
        self._lock_backend: PortLock = (
            lock_backend if lock_backend is not None
            else ThreadingPortLock(port))
        self._token: Optional[str] = None
        self._state = TokenState.UNINITIALIZED
        self._generation = 0
        self._lock_held = False
        self._mutex = threading.Lock()

    @property
    def state(self) -> TokenState:
        return self._state

    @property
    def generation(self) -> int:
        """最後に成功した発行の世代。単調増加し巻き戻らない。"""
        return self._generation

    @property
    def port(self) -> int:
        return self._port

    def _issue_once(self) -> str:
        return issue_token(self._transport, self._password_provider,
                           max_body_bytes=self._max_body_bytes)

    def bootstrap(self) -> str:
        """初回発行。ポート排他ロック取得が発行に先行する。"""
        with self._mutex:
            if self._state is TokenState.ACTIVE:
                raise TokenStateError("session is already ACTIVE; use refresh()")
            if not self._lock_held:
                if not self._lock_backend.try_acquire():
                    # 競合時は送信前に停止する (transport 呼び出し 0 回)。
                    raise TokenLockError(
                        f"port {self._port} is already owned by another session")
                self._lock_held = True
            try:
                token = self._issue_once()
            except Exception:
                # 発行失敗: 状態は変えず (UNINITIALIZED/INVALIDATED のまま)、
                # ロックは保持し続ける (所有者の明示判断で再試行できる)。
                raise
            self._token = token
            self._generation += 1
            self._state = TokenState.ACTIVE
            return token

    def refresh(self) -> str:
        """明示再発行。旧トークンを先に捨て、失敗しても戻らない。"""
        with self._mutex:
            if self._state is TokenState.UNINITIALIZED:
                raise TokenStateError("refresh() requires bootstrap() first")
            if not self._lock_held:
                raise TokenStateError("refresh() requires the port lock held")
            self._token = None
            try:
                token = self._issue_once()
            except Exception:
                self._state = TokenState.INVALIDATED
                raise
            self._token = token
            self._generation += 1
            self._state = TokenState.ACTIVE
            return token

    def token(self) -> str:
        """保持中トークンを返すだけ。発行は絶対にしない。"""
        with self._mutex:
            if self._state is not TokenState.ACTIVE or self._token is None:
                raise TokenStateError(
                    f"no active token (state={self._state.value}, "
                    f"generation={self._generation})")
            return self._token

    def invalidate(self) -> None:
        """明示無効化。transport は呼ばない。"""
        with self._mutex:
            self._token = None
            if self._state is TokenState.ACTIVE:
                self._state = TokenState.INVALIDATED

    def close(self) -> None:
        """トークンを捨てポートロックを解放する。世代は巻き戻らない。"""
        with self._mutex:
            self._token = None
            self._state = TokenState.UNINITIALIZED
            if self._lock_held:
                self._lock_held = False
                self._lock_backend.release()

    def __repr__(self) -> str:
        return (f"GuardedTokenSession(state={self._state.value}, "
                f"generation={self._generation}, port={self._port}, "
                f"has_token={self._token is not None})")
