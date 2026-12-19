"""薄ゲートウェイのHTTPサーバ本体（フェーズ1、PLAN）。

`thin_gateway_http_adapter.ThinGatewayHttpAdapter` を stdlib HTTP サーバに
載せるだけの受付層。発注ロジック・モード判定・認証は持たず、影モード遮断は
中継コア側の P-4、上流宛先の固定は中継コア／transport が担う。

不変条件:
  - bind 先ホスト／ポートとクライアント要求タイムアウトは本番既定値を
    捏造せず呼び出し側明示必須。ワイルドカード bind（0.0.0.0／::／*／空）は
    拒否するので、呼び出し側はループバックか Tailscale インターフェース等
    の単一アドレスを明示すること。本モジュールは独自認証を追加しない
    （到達範囲の制限は bind 先とネットワーク側の責務）。
  - 中継するのは GET／POST／PUT／DELETE／HEAD のみ。それ以外は stdlib の
    501 で下流へ渡さない。1要求につきアダプタ呼び出しは最大1回。
  - Expect: 100-continue は本文受信前に 417 で拒否する（上限超過・不正
    ヘッダの検証前に本文を送らせる経路を作らない）。
  - アダプタから伝播した例外（transport タイムアウト等、発注成否不明を
    含みうる）は再送せず 502 ``upstream_outcome_unknown`` 1回だけ返す。
    成否の確定は GET /orders 突合側の責務で、本層は成功とも失敗とも言わない。
  - 応答はアダプタのステータス／ヘッダ／本文をそのまま書き（Server／Date
    は付加しない）、接続は要求ごとに閉じる。既定アクセスログは出さない
    （クエリ文字列を標準エラーへ残さない。観測配線は運用側）。
  - サーバの生成だけを行い serve_forever は呼ばない（起動・停止は
    呼び出し側のライフサイクル責務）。
"""
from __future__ import annotations

import math
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .thin_gateway_http_adapter import ThinGatewayHttpAdapter

_WILDCARD_HOSTS = {"", "0.0.0.0", "::", "*", "[::]"}
_UNKNOWN_BODY = b'{"error":"upstream_outcome_unknown"}'


def _validate_timeout(value) -> float:
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not math.isfinite(value) or value <= 0):
        raise ValueError(
            "request_timeout_seconds must be a positive finite number "
            "(caller-explicit)")
    return float(value)


def make_handler_class(adapter: ThinGatewayHttpAdapter, *,
                       request_timeout_seconds: float):
    """アダプタと要求タイムアウトを起動時に固定したハンドラクラスを作る。"""
    if not isinstance(adapter, ThinGatewayHttpAdapter):
        raise ValueError("adapter must be a ThinGatewayHttpAdapter")
    validated_timeout = _validate_timeout(request_timeout_seconds)

    class ThinGatewayHandler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        server_version = "ThinGateway"
        sys_version = ""
        timeout = validated_timeout  # socket timeout (StreamRequestHandler)

        def log_message(self, format, *args):  # noqa: A002 - stdlib name
            pass

        def handle_expect_100(self):
            self.close_connection = True
            body = b'{"error":"expect_100_unsupported"}'
            self.send_response_only(417)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(body)
            return False

        def _relay(self):
            self.close_connection = True
            try:
                result = adapter.handle(
                    self.command, self.path, list(self.headers.items()),
                    self.rfile.read)
            except Exception:
                # 成否不明を含みうる。ここで再送も成否の断定もしない。
                status = 502
                headers = (("Content-Type", "application/json"),
                           ("Content-Length", str(len(_UNKNOWN_BODY))),
                           ("Connection", "close"))
                body = b"" if self.command == "HEAD" else _UNKNOWN_BODY
            else:
                status, headers, body = result.status, result.headers, result.body
            self.send_response_only(status)
            for name, value in headers:
                self.send_header(name, value)
            self.end_headers()
            if body:
                self.wfile.write(body)

        do_GET = _relay
        do_POST = _relay
        do_PUT = _relay
        do_DELETE = _relay
        do_HEAD = _relay

    return ThinGatewayHandler


def create_server(adapter: ThinGatewayHttpAdapter, *, bind_host: str,
                  bind_port: int, request_timeout_seconds: float,
                  server_class=ThreadingHTTPServer):
    """明示された単一アドレスに bind したサーバを返す（受付開始はしない）。"""
    if (not isinstance(bind_host, str) or bind_host.strip() != bind_host
            or bind_host in _WILDCARD_HOSTS
            or any(ord(c) < 32 or ord(c) == 127 or c.isspace()
                   for c in bind_host)):
        raise ValueError(
            "bind_host must be one explicit non-wildcard address")
    if (not isinstance(bind_port, int) or isinstance(bind_port, bool)
            or not 1 <= bind_port <= 65535):
        raise ValueError("bind_port must be an int in [1, 65535] (caller-explicit)")
    handler = make_handler_class(
        adapter, request_timeout_seconds=request_timeout_seconds)
    return server_class((bind_host, bind_port), handler)
