"""kabu Station API トークン発行のHTTPプロトコル配線。

公式 kabuステーション OpenAPI v1.5（2026-12-11に一次確認）:
POST /kabusapi/token、本文 RequestToken は APIPassword（文字列・必須）のみ、
200 TokenSuccess は ResultCode（0が成功）と Token。発行したトークンは
有効である限り使い回せ、リクエストごとに発行する必要はない。別のトークンが
新たに発行されると旧トークンは無効になる（終了・ログアウト時も無効）。

境界:
- APIパスワードは注入 provider から発行時に1回だけ受け、保持・記録・
  エラーへの混入をしない。transport 例外も本文を反響しうるため、内容を
  含めない TokenClientError に畳む（連鎖も切る）。
- 宛先・実ソケット・タイムアウト・本番既定値は後続 socket transport の
  責務。発注・取消・登録・汎用リクエストの口は持たない。
- リトライしない。応答が失われた発行でもサーバ側では新トークンが発行され
  旧トークンが無効化されている可能性があるため、再発行は呼び出し側の
  明示判断に限る。
- KabuTokenSession はトークンをメモリ内にだけ保持し、token() の繰り返しで
  再発行しない。refresh() は旧トークンを先に捨ててから1回だけ発行する
  （失敗時に無効化済みの可能性がある旧トークンへ戻らない）。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import json
import math
import threading
from dataclasses import dataclass
from typing import Any, Callable, Optional

__all__ = ["KabuTokenSession", "TokenClientError", "TokenHttpResponse",
           "issue_token"]


class TokenClientError(RuntimeError):
    """発行失敗。パスワード・トークン・上流本文は含めない。"""


@dataclass(frozen=True)
class TokenHttpResponse:
    status: int
    body: bytes


Transport = Callable[[str, str, bytes], TokenHttpResponse]


class _JsonRejected(Exception):
    pass


def _reject_constant(name: str) -> Any:
    raise _JsonRejected("non-finite JSON constant")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise _JsonRejected("JSON number overflows to non-finite")
    return value


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    obj: dict[str, Any] = {}
    for key, value in pairs:
        if key in obj:
            raise _JsonRejected("duplicate JSON object key")
        obj[key] = value
    return obj


def issue_token(transport: Transport, password_provider: Callable[[], str],
                *, max_body_bytes: int) -> str:
    """POST /kabusapi/token をちょうど1回送り、検証済みトークンを返す。"""
    if not callable(transport) or not callable(password_provider):
        raise ValueError("transport and password_provider must be callable")
    if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int) \
            or max_body_bytes <= 0:
        raise ValueError("max_body_bytes must be a positive int")
    password = password_provider()
    if not isinstance(password, str) or not password:
        raise ValueError("password_provider must return a non-empty string")
    body = json.dumps({"APIPassword": password},
                      ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    del password
    try:
        response = transport("POST", "/kabusapi/token", body)
    except Exception:
        # 例外文が要求本文を反響しうるため内容も連鎖も残さない。
        raise TokenClientError("token transport failed") from None
    if not isinstance(response, TokenHttpResponse):
        raise TokenClientError("transport must return TokenHttpResponse")
    status, raw = response.status, response.body
    if isinstance(status, bool) or not isinstance(status, int):
        raise TokenClientError("response status must be an int")
    if not isinstance(raw, bytes):
        raise TokenClientError("response body must be bytes")
    if status != 200:
        raise TokenClientError(f"token request failed: HTTP {status}")
    if not raw or len(raw) > max_body_bytes:
        raise TokenClientError("response body is empty or exceeds max_body_bytes")
    try:
        payload = json.loads(raw.decode("utf-8", errors="strict"),
                             object_pairs_hook=_no_duplicates,
                             parse_constant=_reject_constant,
                             parse_float=_finite_float)
    except _JsonRejected as exc:
        raise TokenClientError(f"response JSON rejected: {exc}") from None
    except (ValueError, RecursionError):
        raise TokenClientError("response body is not valid UTF-8 JSON") from None
    if not isinstance(payload, dict) or set(payload) != {"ResultCode", "Token"}:
        raise TokenClientError(
            "response JSON must be an object with exactly ResultCode and Token")
    code = payload["ResultCode"]
    if isinstance(code, bool) or not isinstance(code, int):
        raise TokenClientError("ResultCode must be an int")
    if code != 0:
        raise TokenClientError(f"token request failed: ResultCode {code}")
    token = payload["Token"]
    if not isinstance(token, str) or not token or token != token.strip() \
            or any(ord(c) < 32 or ord(c) == 127 for c in token):
        raise TokenClientError("Token must be a non-blank string without controls")
    return token


class KabuTokenSession:
    """メモリ内だけのトークン保持。token() は初回だけ発行し以後使い回す。"""

    __slots__ = ("_transport", "_password_provider", "_max_body_bytes",
                 "_token", "_lock")

    def __init__(self, transport: Transport,
                 password_provider: Callable[[], str], *,
                 max_body_bytes: int) -> None:
        if not callable(transport) or not callable(password_provider):
            raise ValueError("transport and password_provider must be callable")
        if isinstance(max_body_bytes, bool) \
                or not isinstance(max_body_bytes, int) or max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be a positive int")
        self._transport = transport
        self._password_provider = password_provider
        self._max_body_bytes = max_body_bytes
        self._token: Optional[str] = None
        self._lock = threading.Lock()

    def token(self) -> str:
        with self._lock:
            if self._token is None:
                self._token = issue_token(
                    self._transport, self._password_provider,
                    max_body_bytes=self._max_body_bytes)
            return self._token

    def refresh(self) -> str:
        """明示的な再発行。旧トークンを先に捨て、失敗しても戻らない。"""
        with self._lock:
            self._token = None
            self._token = issue_token(
                self._transport, self._password_provider,
                max_body_bytes=self._max_body_bytes)
            return self._token

    def __repr__(self) -> str:
        return f"KabuTokenSession(has_token={self._token is not None})"
