"""Windows側・薄ゲートウェイの中継コア（フェーズ1、PLAN）。

localhost:18080/18081 への中継だけを行い、発注ロジックを持たない。
上流ホストは設定不能（常に localhost）で、ポートは 18080/18081 の
明示選択のみ。実際のHTTP送信は呼び出し側注入の transport に委ね、
本モジュール自体はネットワーク・実口座に接続しない。

不変条件:
  - P-4 gateway_guard を必ず通す（SHADOW_PAPER の発注系は403で遮断し
    transport を呼ばない）。
  - transport は最大1回だけ呼ぶ。例外は握り潰さず伝播し、再送しない
    （発注成否不明時の扱いは P-4 分類／GET /orders 突合の責務）。
  - 要求パスは origin-form（単一 "/" 始まり）のみ。絶対URL・
    プロトコル相対 "//"・フラグメント・制御文字は fail-closed。
  - Host／Content-Length 等の hop-by-hop ヘッダは転送せず、
    ヘッダ名の大文字小文字違い重複・改行混入は拒否する。
  - 本文上限は本番既定値を捏造せず呼び出し側明示必須。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Mapping

from .p4_mode_guard import ExecutionMode, gateway_guard

ALLOWED_PORTS = (18080, 18081)
_HOP_BY_HOP = {
    "host", "content-length", "connection", "transfer-encoding",
    "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailer", "upgrade",
}
_HEADER_NAME_RE = re.compile(r"^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$")


def _clean_headers(headers: Mapping[str, str]) -> dict[str, str]:
    if not isinstance(headers, Mapping):
        raise ValueError("headers must be a mapping")
    seen: set[str] = set()
    out: dict[str, str] = {}
    for name, value in headers.items():
        if not isinstance(name, str) or not _HEADER_NAME_RE.fullmatch(name):
            raise ValueError(f"malformed header name: {name!r}")
        if not isinstance(value, str) or any(
            ord(c) < 32 or ord(c) == 127 for c in value
        ):
            raise ValueError(f"malformed header value for {name!r}")
        key = name.lower()
        if key in seen:
            raise ValueError(f"duplicate header (case-insensitive): {name!r}")
        seen.add(key)
        if key not in _HOP_BY_HOP:
            out[name] = value
    return out


@dataclass(frozen=True)
class UpstreamRequest:
    host: str
    port: int
    method: str
    path: str
    headers: Mapping[str, str]
    body: bytes


@dataclass(frozen=True)
class RelayResponse:
    status: int
    headers: Mapping[str, str]
    body: bytes
    downstream_called: bool


Transport = Callable[[UpstreamRequest], "tuple[int, Mapping[str, str], bytes]"]


class ThinGateway:
    """モードと上流ポートを起動時に固定する中継。実行時切替APIは無い。"""

    def __init__(self, mode: ExecutionMode, port: int, *,
                 transport: Transport, max_body_bytes: int) -> None:
        if not isinstance(mode, ExecutionMode):
            raise ValueError("mode must be an ExecutionMode")
        if port not in ALLOWED_PORTS or isinstance(port, bool):
            raise ValueError(f"port must be one of {ALLOWED_PORTS}")
        if not callable(transport):
            raise ValueError("transport must be callable")
        if (not isinstance(max_body_bytes, int)
                or isinstance(max_body_bytes, bool) or max_body_bytes <= 0):
            raise ValueError("max_body_bytes must be a positive int (caller-explicit)")
        self._mode = mode
        self._port = port
        self._transport = transport
        self._max_body_bytes = max_body_bytes

    @property
    def port(self) -> int:
        return self._port

    def relay(self, method: str, path: str,
              headers: Mapping[str, str] | None = None,
              body: bytes = b"") -> RelayResponse:
        if (not isinstance(path, str) or not path.startswith("/")
                or path.startswith("//") or "#" in path
                or any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in path)):
            raise ValueError("path must be origin-form without fragment/whitespace")
        if not isinstance(body, (bytes, bytearray)):
            raise ValueError("body must be bytes")
        body = bytes(body)
        if len(body) > self._max_body_bytes:
            raise ValueError("request body exceeds caller-explicit max_body_bytes")
        clean = _clean_headers({} if headers is None else headers)
        captured: dict = {}

        def downstream():
            status, resp_headers, resp_body = self._transport(UpstreamRequest(
                host="localhost", port=self._port, method=method, path=path,
                headers=clean, body=body))
            if (not isinstance(status, int) or isinstance(status, bool)
                    or not 100 <= status <= 599):
                raise ValueError("upstream status must be an int in [100, 599]")
            if not isinstance(resp_body, (bytes, bytearray)):
                raise ValueError("upstream body must be bytes")
            resp_body = bytes(resp_body)
            if len(resp_body) > self._max_body_bytes:
                raise ValueError("upstream body exceeds max_body_bytes")
            captured["headers"] = _clean_headers(resp_headers)
            captured["body"] = resp_body
            return status, resp_body

        result = gateway_guard(self._mode, method, path, downstream)
        if not result.downstream_called:
            return RelayResponse(result.status, {}, b'{"error":"shadow_paper_blocked"}', False)
        return RelayResponse(result.status, captured["headers"], captured["body"], True)
