"""kabu Station API トークン発行専用の stdlib HTTP transport（フェーズ1）。

``kabu_token_client.issue_token`` に注入する実HTTP送信だけを担う。
公式OpenAPI v1.5 の POST /kabusapi/token（本文は APIPassword のみ、
2026-12-11にクライアント側で一次確認済み）は発行前なので X-API-KEY を
持たない。宛先・タイムアウト・本文上限の本番値は後続配線の責務であり、
本モジュールは既定値を持たず、環境変数・ファイルも読まない。

境界:
- 受け付けるのは POST /kabusapi/token（空でない bytes 本文）のみ。
  発注・取消・登録・板・汎用リクエストの口を持たない。本文の中身は
  解釈も書き換えもせず、保持・記録もしない（APIパスワードを含む）。
- 1呼び出し1接続1要求。リトライ・リダイレクト追随をせず、例外は
  そのまま伝播し（本文反響防止のため内容を畳むのはクライアント側）、
  接続は成否によらず閉じる。応答が失われた発行でも旧トークンが
  無効化されている可能性があるため、暗黙リトライで再発行しない。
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

from daytrade_bot.kabu_token_client import TokenHttpResponse

__all__ = ["GatewayTokenHttpTransport"]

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


class GatewayTokenHttpTransport:
    """明示宛先の薄ゲートウェイへ POST /kabusapi/token だけを送る transport。"""

    __slots__ = ("_host", "_port", "_timeout", "_max_body_bytes")

    def __init__(self, *, host: str, port: int, timeout_seconds: float,
                 max_body_bytes: int) -> None:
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
        self._port = port
        self._timeout = float(timeout_seconds)
        self._max_body_bytes = max_body_bytes

    def __repr__(self) -> str:
        return (f"GatewayTokenHttpTransport(host={self._host!r}, port={self._port}, "
                f"timeout_seconds={self._timeout}, max_body_bytes={self._max_body_bytes})")

    def __call__(self, method: str, path: str, body: bytes) -> TokenHttpResponse:
        if method != "POST" or path != "/kabusapi/token":
            raise ValueError("only POST /kabusapi/token is allowed")
        if not (isinstance(body, bytes) and body):
            raise ValueError("token request requires a non-empty bytes body")
        conn = http.client.HTTPConnection(self._host, self._port, timeout=self._timeout)
        try:
            conn.request("POST", path, body=body, headers={
                "Accept": "application/json",
                "Content-Type": "application/json",
                "Connection": "close",
            })
            response = conn.getresponse()
            return TokenHttpResponse(
                status=response.status,
                body=response.read(self._max_body_bytes + 1),
            )
        finally:
            conn.close()
