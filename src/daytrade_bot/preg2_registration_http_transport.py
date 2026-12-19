"""Pre-G2 起動時銘柄登録用の stdlib HTTP transport（フェーズ1）。

``preg2_registration_client.run_startup_registration`` に注入する実HTTP
送信だけを担う。公式OpenAPI v1.5 の PUT /unregister/all と PUT /register
が必須とする X-API-KEY ヘッダーへ、呼び出し側注入の token_provider が
返したトークンを載せる。トークンの発行・取得、宛先・タイムアウト・
本文上限の本番値は後続配線の責務であり、本モジュールは既定値を持たず、
環境変数・ファイルも読まず、トークンを保持しない（kabu_board_http_
transport と同じ境界）。

境界:
- 受け付けるのは PUT /kabusapi/unregister/all（本文なし）と
  PUT /kabusapi/register（空でない bytes 本文）のみ。発注・取消・
  トークン発行・汎用リクエストの口を持たない。本文の中身（対象銘柄が
  状態機械検証済み targets だけであること）はクライアント側の責務で、
  ここでは解釈も書き換えもしない。
- 1呼び出し1接続1要求。リトライ・リダイレクト追随をせず、例外は
  そのまま伝播し、接続は成否によらず閉じる（登録の再開は状態機械の
  restart() 後の unregister/all から、という規約を transport 側の
  暗黙リトライで崩さない）。
- 応答本文は上限+1バイトまでしか読まず、ステータス・本文の判定は
  クライアントに一本化する（非200・上限超過もそのまま返す）。
- 平文HTTPが許容できるのは呼び出し側が管理する薄ゲートウェイ／私設
  ネットワーク配線に限る。本モジュールは宛先の構文だけを検証し、
  そのネットワークが安全かどうかは決めない。
"""
from __future__ import annotations

import http.client
import ipaddress
import math
import re
from typing import Callable, Optional

from daytrade_bot.preg2_registration_client import RegistrationHttpResponse

__all__ = ["GatewayRegistrationHttpTransport"]

_HOSTNAME = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
    r"(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*"
)


def _validate_host(host: object) -> str:
    if not isinstance(host, str) or not host or host != host.strip():
        raise ValueError("host must be a non-blank string without surrounding whitespace")
    try:
        address = ipaddress.ip_address(host)  # IPv6 は角括弧なしの字面のみ
    except ValueError:
        if len(host) > 253 or _HOSTNAME.fullmatch(host) is None:
            raise ValueError("host must be a hostname or IP literal, without scheme/path/userinfo") from None
    else:
        if address.is_unspecified:
            raise ValueError("host must not be a wildcard address")
    return host


def _validate_token(token: object) -> str:
    if (not isinstance(token, str) or not token or token != token.strip()
            or any(ord(c) < 32 or ord(c) == 127 for c in token)):
        # 値そのものはエラーへ含めない。
        raise ValueError("token_provider must return a non-blank token without controls")
    return token


class GatewayRegistrationHttpTransport:
    """明示宛先の薄ゲートウェイへ登録PUT2端点だけを送る transport。"""

    __slots__ = ("_host", "_port", "_timeout", "_max_body_bytes", "_token_provider")

    def __init__(self, *, host: str, port: int, timeout_seconds: float,
                 max_body_bytes: int, token_provider: Callable[[], str]) -> None:
        self._host = _validate_host(host)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ValueError("port must be an int in 1..65535 (caller-explicit)")
        if (isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be positive and finite (caller-explicit)")
        if (isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int)
                or max_body_bytes <= 0):
            raise ValueError("max_body_bytes must be a positive int (caller-explicit)")
        if not callable(token_provider):
            raise ValueError("token_provider must be callable")
        self._port = port
        self._timeout = float(timeout_seconds)
        self._max_body_bytes = max_body_bytes
        self._token_provider = token_provider

    def __repr__(self) -> str:
        return (f"GatewayRegistrationHttpTransport(host={self._host!r}, port={self._port}, "
                f"timeout_seconds={self._timeout}, max_body_bytes={self._max_body_bytes})")

    def __call__(self, method: str, path: str,
                 body: Optional[bytes]) -> RegistrationHttpResponse:
        if method != "PUT" or path not in ("/kabusapi/unregister/all",
                                           "/kabusapi/register"):
            raise ValueError("only PUT /kabusapi/unregister/all or /kabusapi/register is allowed")
        if path == "/kabusapi/unregister/all" and body is not None:
            raise ValueError("unregister/all takes no body")
        if path == "/kabusapi/register" and not (isinstance(body, bytes) and body):
            raise ValueError("register requires a non-empty bytes body")
        token = _validate_token(self._token_provider())
        headers = {
            "X-API-KEY": token,
            "Accept": "application/json",
            "Connection": "close",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        try:
            conn.request("PUT", path, body=body, headers=headers)
            response = conn.getresponse()
            return RegistrationHttpResponse(
                status=response.status,
                body=response.read(self._max_body_bytes + 1),
            )
        finally:
            conn.close()
