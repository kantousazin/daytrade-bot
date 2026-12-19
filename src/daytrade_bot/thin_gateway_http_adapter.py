"""薄ゲートウェイのHTTP要求アダプタ（フェーズ1、PLAN）。

ソケットを開かず、HTTPサーバが受けた（メソッド・パス・ヘッダ列・本文
リーダー）を検証して `thin_gateway.ThinGateway` へ1回だけ渡す。発注
ロジック・モード判定は持たず、影モード遮断は中継コア側の P-4 が担う。

不変条件:
  - 重複ヘッダ（大小違い含む）・Transfer-Encoding（chunked未対応）・
    不正な Content-Length は下流を呼ばず400、上限超過は本文を読まず413。
    本文上限は本番既定値を捏造せず呼び出し側明示必須。
  - 本文は宣言バイト数ちょうどだけ読み、短い／長い読み取りは400。
  - 中継コアの ValueError（不正パス等）は400に畳むが、それ以外の transport 例外（タイムアウト等、成否不明を
    含みうる）は再送せずそのまま伝播する。
  - 応答は実本文長の Content-Length と Connection: close を付け、
    HEAD では本文だけを抑止する（長さは元のまま）。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Iterable

from .thin_gateway import ThinGateway

_DIGITS = re.compile(r"^[0-9]+$")


@dataclass(frozen=True)
class AdapterResponse:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


def _response(status: int, headers, body: bytes, *, head: bool = False) -> AdapterResponse:
    items = tuple(headers) + (("Content-Length", str(len(body))),
                              ("Connection", "close"))
    return AdapterResponse(status, items, b"" if head else body)


def _error(status: int, code: str) -> AdapterResponse:
    return _response(status, (("Content-Type", "application/json"),),
                     ('{"error":"%s"}' % code).encode())


class ThinGatewayHttpAdapter:
    def __init__(self, gateway: ThinGateway, *, max_body_bytes: int) -> None:
        if not isinstance(gateway, ThinGateway):
            raise ValueError("gateway must be a ThinGateway")
        if (not isinstance(max_body_bytes, int)
                or isinstance(max_body_bytes, bool) or max_body_bytes <= 0):
            raise ValueError("max_body_bytes must be a positive int (caller-explicit)")
        self._gateway = gateway
        self._max_body_bytes = max_body_bytes

    def handle(self, method: str, path: str,
               header_items: Iterable[tuple[str, str]],
               read_body: Callable[[int], bytes]) -> AdapterResponse:
        if not callable(read_body):
            raise ValueError("read_body must be callable")
        headers: dict[str, str] = {}
        seen: set[str] = set()
        for item in header_items:
            if (not isinstance(item, (tuple, list)) or len(item) != 2
                    or not all(isinstance(x, str) for x in item)):
                return _error(400, "malformed_headers")
            name, value = item
            key = name.lower()
            if key in seen:
                return _error(400, "duplicate_header")
            seen.add(key)
            headers[name] = value
        lowered = {k.lower(): v for k, v in headers.items()}
        if "transfer-encoding" in lowered:
            return _error(400, "transfer_encoding_unsupported")
        raw_length = lowered.get("content-length")
        if raw_length is None:
            length = 0
        elif not _DIGITS.fullmatch(raw_length.strip()):
            return _error(400, "malformed_content_length")
        else:
            length = int(raw_length.strip())
        if length > self._max_body_bytes:
            return _error(413, "body_too_large")
        body = read_body(length) if length else b""
        if not isinstance(body, (bytes, bytearray)) or len(body) != length:
            return _error(400, "body_length_mismatch")
        try:
            result = self._gateway.relay(method, path, headers, bytes(body))
        except ValueError:
            return _error(400, "malformed_request_or_upstream")
        return _response(result.status, result.headers.items(), result.body,
                         head=isinstance(method, str) and method.upper() == "HEAD")
