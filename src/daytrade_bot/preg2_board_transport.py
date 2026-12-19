"""Pre-G2: 板GETへの情報系リミッタ＋登録対象ガードの配線。

公式OpenAPI v1.5 を 2026-12-11 に一次確認: GET /board/{symbol} のタグは
info (情報系、秒間10件ほどの流量制限)。あわせて info タグ説明には
「リクエストされた銘柄は自動でAPI登録銘柄リストに登録されます」
(REST/PUSH含め最大50銘柄) とある。つまり未登録銘柄への板GETは読み取りの
つもりでも登録集合を黙って変え、起動時登録 (preg2_registration) の
完全一致確認と45銘柄マージンを後から崩す。

よって板 transport は必ず本ラッパーを通す:
- 起動時登録が READY (unregister/all→対象のみ登録→完全一致) の時だけ送る。
  状態は構築時でなく呼び出しごとに見る。
- 受け付けるのは GET /kabusapi/board/XXXX@1 で XXXX が登録対象内のみ。
  対象外・不正パス・発注系は時計もリミッタ枠も消費せず拒否する
  (自動登録の副作用を上流へ届かせない)。
- 送信は共有 KabuReadRateLimiter の INFO カテゴリ経由でちょうど1回。
  情報系の他クライアントと同一インスタンスを共有すること (別々に持つと
  合計が公式上限の半分を超えうる)。枠不足は RateLimitedError で下流未呼出、
  下流例外は再送せず伝播し枠は戻さない (上流到達の可能性)。
- 壁時計は注入 clock のみ。本番の流量値・宛先・認証は持たない。
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Callable

from daytrade_bot.kabu_board_client import BoardHttpResponse, Transport
from daytrade_bot.preg2_rate_limits import INFO, KabuReadRateLimiter
from daytrade_bot.preg2_registration import StartupRegistration

__all__ = ["RegisteredRateLimitedBoardTransport"]

_PATH = re.compile(r"/kabusapi/board/([0-9A-Z]{4})@1")


class RegisteredRateLimitedBoardTransport:
    """登録済み対象の板GETだけを情報系リミッタ経由で下流へ渡す。"""

    __slots__ = ("_transport", "_registration", "_limiter", "_clock")

    def __init__(self, transport: Transport, *,
                 registration: StartupRegistration,
                 limiter: KabuReadRateLimiter,
                 clock: Callable[[], datetime]) -> None:
        if not callable(transport):
            raise ValueError("transport must be callable")
        if not isinstance(registration, StartupRegistration):
            raise ValueError("registration must be a StartupRegistration")
        if not isinstance(limiter, KabuReadRateLimiter):
            raise ValueError("limiter must be a KabuReadRateLimiter")
        if not callable(clock):
            raise ValueError("clock must be callable")
        self._transport = transport
        self._registration = registration
        self._limiter = limiter
        self._clock = clock

    def __call__(self, method: str, path: str) -> BoardHttpResponse:
        match = _PATH.fullmatch(path) if isinstance(path, str) else None
        if method != "GET" or match is None:
            raise ValueError(
                "only GET /kabusapi/board/XXXX@1 is accepted")
        if not self._registration.result.ready:
            raise ValueError(
                "startup registration is not READY; board request refused "
                "(info requests auto-register symbols upstream)")
        if match.group(1) not in self._registration.targets:
            raise ValueError(
                f"{match.group(1)} is not a registered target; board "
                "request refused (it would auto-register upstream)")
        return self._limiter.run(
            INFO, self._clock(), lambda: self._transport(method, path))
