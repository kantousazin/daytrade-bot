"""薄ゲートウェイ中継コア用の stdlib HTTP transport（フェーズ1、PLAN）。

`thin_gateway.ThinGateway` に注入する実HTTP送信だけを担い、発注ロジック・
モード判定は持たない（遮断は中継コア側の P-4 gateway_guard が済ませる）。

不変条件:
  - 直接呼ばれても localhost＋18080/18081 以外へは接続しない
    （中継コアの固定に依存しない二重の宛先検証）。
  - 送信は1接続・1要求のみ。例外・タイムアウトで再送せずそのまま伝播する
    （発注成否不明時の扱いは P-4 分類／GET /orders 突合の責務）。
  - タイムアウトと応答本文上限は本番既定値を捏造せず呼び出し側明示必須。
    本文は上限+1 バイトまでしか読まず、超過は fail-closed
    （無制限読み取りでメモリを潰さない）。
  - 応答ヘッダの大小違い重複は、どちらが正か決められないため拒否する。
  - 接続は成否によらず必ず閉じる（keep-alive の使い回しをしない）。
"""
from __future__ import annotations

import http.client
import math
from typing import Mapping

from .thin_gateway import ALLOWED_PORTS, UpstreamRequest


class LocalhostHttpTransport:
    """localhost の kabu ポートへ1要求だけ送る transport。"""

    def __init__(self, *, timeout_seconds: float, max_body_bytes: int) -> None:
        if (isinstance(timeout_seconds, bool)
                or not isinstance(timeout_seconds, (int, float))
                or not math.isfinite(timeout_seconds) or timeout_seconds <= 0):
            raise ValueError("timeout_seconds must be positive and finite (caller-explicit)")
        if (not isinstance(max_body_bytes, int)
                or isinstance(max_body_bytes, bool) or max_body_bytes <= 0):
            raise ValueError("max_body_bytes must be a positive int (caller-explicit)")
        self._timeout = float(timeout_seconds)
        self._max_body_bytes = max_body_bytes

    def __call__(self, request: UpstreamRequest) -> tuple[int, Mapping[str, str], bytes]:
        if not isinstance(request, UpstreamRequest):
            raise ValueError("request must be an UpstreamRequest")
        if request.host != "localhost":
            raise ValueError("upstream host must be localhost")
        if request.port not in ALLOWED_PORTS or isinstance(request.port, bool):
            raise ValueError(f"upstream port must be one of {ALLOWED_PORTS}")
        conn = http.client.HTTPConnection(
            request.host, request.port, timeout=self._timeout)
        try:
            conn.request(request.method, request.path, body=request.body,
                         headers=dict(request.headers))
            response = conn.getresponse()
            body = response.read(self._max_body_bytes + 1)
            if len(body) > self._max_body_bytes:
                raise ValueError("upstream body exceeds max_body_bytes")
            headers: dict[str, str] = {}
            seen: set[str] = set()
            for name, value in response.getheaders():
                key = name.lower()
                if key in seen:
                    raise ValueError(f"duplicate upstream header: {name!r}")
                seen.add(key)
                headers[name] = value
            return response.status, headers, body
        finally:
            conn.close()
