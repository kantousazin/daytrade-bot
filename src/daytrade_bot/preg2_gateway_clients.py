"""Pre-G2: 実ゲートウェイ用クライアントの唯一の組み立て点（フェーズ1）。

既存部品だけを繋ぎ、板クライアントが登録対象ガード＋情報系リミッタ
（preg2_board_transport）を迂回して組み立てられないようにし、トークン
発行をクライアントごとに重複させない。公式意味論（kabu_token_client に
一次確認済み）では別のトークンを新たに発行すると旧トークンが無効になる
ため、登録と板は単一の KabuTokenSession を共有する。読み取りリミッタも
単一インスタンスで、取引余力系クライアントを追加する時は read_limiter
を共有すること（別々に持つと合計が公式上限の半分を超えうる）。

- 宛先・タイムアウト・端点別本文上限・流量値・パスワード供給元・時計は
  全て呼び出し側明示必須で、本番既定値を持たず環境変数・ファイルも読まない。
  値の検証は既存コンストラクタに委ねる。
- 構築はネットワークに触れず、パスワード供給元も時計も呼ばない。
  起動時登録は既存手順へ1回だけ委譲し、リトライを足さない。登録READY前の
  板取得は既存ガードが接続・トークン発行前に拒否する。
- 素の板transport・トークンセッション・パスワード供給元は公開しない。
  発注・取消・汎用リクエストの口は持たない。

限界: 本番宛先等の確定と実疎通は未了であり、本モジュールは実接続できた
ことを主張しない。平文HTTPが許容できるのは呼び出し側が管理する薄
ゲートウェイ／私設ネットワーク配線に限る。標準ライブラリのみ。
現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

from datetime import datetime
from typing import Callable

from daytrade_bot.kabu_board_client import KabuBoardClient
from daytrade_bot.kabu_board_http_transport import GatewayBoardHttpTransport
from daytrade_bot.kabu_token_client import KabuTokenSession
from daytrade_bot.kabu_token_http_transport import GatewayTokenHttpTransport
from daytrade_bot.preg2_board_transport import RegisteredRateLimitedBoardTransport
from daytrade_bot.preg2_rate_limits import KabuReadRateLimiter
from daytrade_bot.preg2_registration import RegistrationResult, StartupRegistration
from daytrade_bot.preg2_registration_client import (
    run_startup_registration as _run_startup_registration,
)
from daytrade_bot.preg2_registration_http_transport import (
    GatewayRegistrationHttpTransport,
)

__all__ = ["PreG2GatewayClients", "build_preg2_gateway_clients"]


class PreG2GatewayClients:
    """共有トークン・共有リミッタで組み立てた登録手順と板クライアント。"""

    __slots__ = ("board_client", "read_limiter", "_registration",
                 "_registration_transport", "_registration_max_body_bytes")

    def __init__(self, *, board_client: KabuBoardClient,
                 read_limiter: KabuReadRateLimiter,
                 registration: StartupRegistration,
                 registration_transport: GatewayRegistrationHttpTransport,
                 registration_max_body_bytes: int) -> None:
        self.board_client = board_client
        self.read_limiter = read_limiter
        self._registration = registration
        self._registration_transport = registration_transport
        self._registration_max_body_bytes = registration_max_body_bytes

    def run_startup_registration(self) -> RegistrationResult:
        """unregister/all → 対象のみ登録 → 完全一致確認を1回だけ実行する。"""
        return _run_startup_registration(
            self._registration, self._registration_transport,
            max_body_bytes=self._registration_max_body_bytes)


def build_preg2_gateway_clients(
        registration: StartupRegistration, *,
        host: str, port: int, timeout_seconds: float,
        token_max_body_bytes: int, registration_max_body_bytes: int,
        board_max_body_bytes: int, info_per_second: int,
        wallet_per_second: int, password_provider: Callable[[], str],
        clock: Callable[[], datetime]) -> PreG2GatewayClients:
    """明示値だけから組み立てる。構築自体は接続も認証もしない。"""
    if not isinstance(registration, StartupRegistration):
        raise ValueError("registration must be a StartupRegistration")
    if not callable(password_provider):
        raise ValueError("password_provider must be callable")
    if not callable(clock):
        raise ValueError("clock must be callable")
    session = KabuTokenSession(
        GatewayTokenHttpTransport(
            host=host, port=port, timeout_seconds=timeout_seconds,
            max_body_bytes=token_max_body_bytes),
        password_provider, max_body_bytes=token_max_body_bytes)
    limiter = KabuReadRateLimiter(
        info_per_second=info_per_second, wallet_per_second=wallet_per_second)
    registration_transport = GatewayRegistrationHttpTransport(
        host=host, port=port, timeout_seconds=timeout_seconds,
        max_body_bytes=registration_max_body_bytes,
        token_provider=session.token)
    board_client = KabuBoardClient(
        RegisteredRateLimitedBoardTransport(
            GatewayBoardHttpTransport(
                host=host, port=port, timeout_seconds=timeout_seconds,
                max_body_bytes=board_max_body_bytes,
                token_provider=session.token),
            registration=registration, limiter=limiter, clock=clock),
        max_body_bytes=board_max_body_bytes)
    return PreG2GatewayClients(
        board_client=board_client, read_limiter=limiter,
        registration=registration,
        registration_transport=registration_transport,
        registration_max_body_bytes=registration_max_body_bytes)
