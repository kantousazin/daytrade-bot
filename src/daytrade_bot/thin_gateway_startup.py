"""薄ゲートウェイの起動配線（フェーズ1、PLAN）。

起動時環境から単一モードと全設定を確定し、transport→中継コア→
HTTPアダプタ→HTTPサーバを繋ぐだけ。発注ロジック・認証情報・独自認証は
持たず、影モード遮断は P-4、上流宛先の固定は中継コア／transport が担う。

不変条件:
  - モードは ``resolve_execution_mode`` で起動時に1回だけ確定し、実行時
    切替の経路は作らない。bind先・上流ポート・本文上限・2種のタイム
    アウトは本番既定値を捏造せず全て環境変数で明示必須（欠落・空・
    不正表記・非有限は fail-closed で、サーバを作る前に止まる）。
  - bind ポートに上流の 18080/18081 を許さない（kabuステーションとの
    衝突や自分自身への中継を、インターフェースの違いに頼らず防ぐ）。
  - 本文上限は transport／中継コア／アダプタで単一の値を共有し、層ごとに
    食い違う上限を設定できる経路を作らない。
  - ``build_gateway_server`` は生成のみで受付を開始しない。
    ``run_gateway`` は1回だけ serve し、KeyboardInterrupt は正常停止、
    その他の例外は再起動・再送せず伝播する。いずれもサーバは必ず閉じる。
  - 環境変数の値（モード含む）をログへ出さない。
"""
from __future__ import annotations

import math
import os
import re
from typing import Mapping

from .p4_mode_guard import resolve_execution_mode
from .thin_gateway import ALLOWED_PORTS, ThinGateway
from .thin_gateway_http_adapter import ThinGatewayHttpAdapter
from .thin_gateway_server import create_server
from .thin_gateway_transport import LocalhostHttpTransport

_BIND_HOST = "DAYTRADE_GATEWAY_BIND_HOST"
_BIND_PORT = "DAYTRADE_GATEWAY_BIND_PORT"
_UPSTREAM_PORT = "DAYTRADE_GATEWAY_UPSTREAM_PORT"
_MAX_BODY = "DAYTRADE_GATEWAY_MAX_BODY_BYTES"
_REQUEST_TIMEOUT = "DAYTRADE_GATEWAY_REQUEST_TIMEOUT_SECONDS"
_UPSTREAM_TIMEOUT = "DAYTRADE_GATEWAY_UPSTREAM_TIMEOUT_SECONDS"
_INT_RE = re.compile(r"^[0-9]+$")
_FLOAT_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")


def _required(env: Mapping[str, str], key: str) -> str:
    raw = env.get(key)
    if not isinstance(raw, str) or not raw or raw.strip() != raw:
        raise ValueError(f"{key} must be set explicitly at startup (fail-closed)")
    return raw


def _positive_int(env: Mapping[str, str], key: str) -> int:
    raw = _required(env, key)
    if not _INT_RE.fullmatch(raw) or int(raw) <= 0:
        raise ValueError(f"{key} must be a positive decimal integer")
    return int(raw)


def _positive_seconds(env: Mapping[str, str], key: str) -> float:
    raw = _required(env, key)
    if not _FLOAT_RE.fullmatch(raw):
        raise ValueError(f"{key} must be a positive finite decimal number")
    value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{key} must be a positive finite decimal number")
    return value


def build_gateway_server(env: Mapping[str, str] | None = None, *,
                         transport_factory=LocalhostHttpTransport,
                         server_class=None):
    """起動時環境から全層を配線したサーバを返す（受付開始はしない）。"""
    source = os.environ if env is None else env
    if not isinstance(source, Mapping):
        raise ValueError("env must be a mapping")
    mode = resolve_execution_mode(source)
    bind_host = _required(source, _BIND_HOST)
    bind_port = _positive_int(source, _BIND_PORT)
    upstream_port = _positive_int(source, _UPSTREAM_PORT)
    max_body_bytes = _positive_int(source, _MAX_BODY)
    request_timeout = _positive_seconds(source, _REQUEST_TIMEOUT)
    upstream_timeout = _positive_seconds(source, _UPSTREAM_TIMEOUT)
    if bind_port in ALLOWED_PORTS:
        raise ValueError(
            "bind port must not be an upstream kabu port (collision/self-relay)")
    if not callable(transport_factory):
        raise ValueError("transport_factory must be callable")
    transport = transport_factory(timeout_seconds=upstream_timeout,
                                  max_body_bytes=max_body_bytes)
    gateway = ThinGateway(mode, upstream_port, transport=transport,
                          max_body_bytes=max_body_bytes)
    adapter = ThinGatewayHttpAdapter(gateway, max_body_bytes=max_body_bytes)
    kwargs = {} if server_class is None else {"server_class": server_class}
    return create_server(adapter, bind_host=bind_host, bind_port=bind_port,
                         request_timeout_seconds=request_timeout, **kwargs)


def run_gateway(env: Mapping[str, str] | None = None, *,
                transport_factory=LocalhostHttpTransport,
                server_class=None) -> None:
    """配線して1回だけ受付ける。中断は正常停止、その他は伝播し必ず閉じる。"""
    server = build_gateway_server(env, transport_factory=transport_factory,
                                  server_class=server_class)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
