"""Pre-G2: 起動時銘柄登録のHTTPプロトコル配線。

注入された transport と preg2_registration.StartupRegistration の間だけを
繋ぐ。公式 kabuステーション OpenAPI v1.5（司令塔が2026-12-11に一次確認）:

- PUT /kabusapi/unregister/all（本文なし）。200 UnregisterAllSuccess は
  {"RegistList": []} で、解除でエラー等が発生した場合は現在登録されて
  いる銘柄のリストを返す。スキーマは RegistList を type object と宣言
  しつつ example は [] という食い違いがあるため、JSONリストのみを受け
  付け、それ以外は fail-closed にする。非空リストは「全解除できて
  いない」として登録へ進まず FAILED を返す（例外にはしない）。
- PUT /kabusapi/register。本文 RequestRegister は
  {"Symbols": [{"Symbol": "7203", "Exchange": 1}, ...]}（1＝東証）。
  200 RegistSuccess の RegistList が現在登録されている銘柄のリストで、
  登録済み集合を別途 GET する口は公式定義に無い。したがってこの応答
  リストが StartupRegistration.verify へ渡す唯一の観測になる。
- 両端点とも X-API-KEY 必須だが、トークン・宛先・実ソケットは後続の
  socket transport の責務であり、本モジュールは認証情報を受け取らず
  本番既定値も持たない（kabu_board_client と同じ境界）。

規約:
- 対象銘柄は状態機械が検証済みの targets（1〜45件・ブラックリスト
  除外・昇順）だけを使い、ここでコードを受け取り直さない。
- transport 呼び出しは最大2回（各端点1回）、リトライは一切しない。
  transport 例外・非200・応答不正では当該段階を FAILED にしてから
  例外を出し、再開は restart() のうえ unregister/all からに限る。
- 応答JSONは kabu_board_client と同じ厳密さ（全階層の重複キー禁止、
  NaN/Infinity・非有限数値の拒否、最上位オブジェクトのみ、本文上限）。
  未知キー・東証以外の Exchange・重複銘柄も fail-closed。エラーには
  上流本文を含めない。
- 不足・余分はプロトコル不正ではなく状態機械の FAILED 結果として返す。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

from .preg2_registration import (
    RegistrationResult, RegistrationState, StartupRegistration,
)

__all__ = [
    "RegistrationClientError", "RegistrationHttpResponse",
    "run_startup_registration",
]

_CODE_RE = re.compile(r"[0-9A-Z]{4}")
_EXCHANGE_TSE = 1


class RegistrationClientError(RuntimeError):
    """transport 応答・プロトコル上の失敗。上流本文は含めない。"""


@dataclass(frozen=True)
class RegistrationHttpResponse:
    status: int
    body: bytes


Transport = Callable[[str, str, Optional[bytes]], RegistrationHttpResponse]


class _JsonRejected(Exception):
    pass


def _reject_constant(name: str) -> Any:
    raise _JsonRejected(f"non-finite JSON constant {name}")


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


def _decode(response: Any, max_body_bytes: int, step: str) -> list:
    """200応答を厳密に解読し RegistList（リスト）を返す。不正は例外。"""
    if not isinstance(response, RegistrationHttpResponse):
        raise RegistrationClientError(
            "transport must return RegistrationHttpResponse")
    status, body = response.status, response.body
    if isinstance(status, bool) or not isinstance(status, int):
        raise RegistrationClientError("response status must be an int")
    if not isinstance(body, bytes):
        raise RegistrationClientError("response body must be bytes")
    if status != 200:
        raise RegistrationClientError(f"{step} failed: HTTP {status}")
    if not body:
        raise RegistrationClientError("response body is empty")
    if len(body) > max_body_bytes:
        raise RegistrationClientError(
            f"response body exceeds max_body_bytes ({len(body)} > {max_body_bytes})")
    try:
        text = body.decode("utf-8", errors="strict")
    except UnicodeDecodeError:
        raise RegistrationClientError("response body is not valid UTF-8") from None
    try:
        payload = json.loads(
            text, object_pairs_hook=_no_duplicates,
            parse_constant=_reject_constant, parse_float=_finite_float)
    except _JsonRejected as exc:
        raise RegistrationClientError(f"response JSON rejected: {exc}") from None
    except (ValueError, RecursionError):
        raise RegistrationClientError("response body is not valid JSON") from None
    if not isinstance(payload, dict) or set(payload) != {"RegistList"}:
        raise RegistrationClientError(
            "response JSON must be an object with exactly RegistList")
    regist_list = payload["RegistList"]
    if not isinstance(regist_list, list):
        raise RegistrationClientError("RegistList must be a list")
    return regist_list


def _observed_symbols(regist_list: list) -> tuple[str, ...]:
    symbols = []
    for entry in regist_list:
        if not isinstance(entry, dict) or set(entry) != {"Symbol", "Exchange"}:
            raise RegistrationClientError(
                "RegistList entries must have exactly Symbol and Exchange")
        symbol, exchange = entry["Symbol"], entry["Exchange"]
        if not isinstance(symbol, str) or _CODE_RE.fullmatch(symbol) is None:
            raise RegistrationClientError("RegistList Symbol is not a 4-char code")
        if isinstance(exchange, bool) or exchange != _EXCHANGE_TSE \
                or not isinstance(exchange, int):
            # 東証以外の登録は本クライアントの観測で表現できない。
            raise RegistrationClientError("RegistList Exchange must be 1 (TSE)")
        symbols.append(symbol)
    if len(set(symbols)) != len(symbols):
        raise RegistrationClientError("RegistList contains duplicate symbols")
    return tuple(symbols)


def run_startup_registration(
        registration: StartupRegistration, transport: Transport, *,
        max_body_bytes: int) -> RegistrationResult:
    """unregister/all → 対象のみ登録 → 応答リストで完全一致確認。"""
    if not isinstance(registration, StartupRegistration):
        raise ValueError("registration must be a StartupRegistration")
    if registration.result.state is not RegistrationState.INITIAL:
        raise ValueError(
            "registration must be INITIAL (restart() a FAILED one first)")
    if not callable(transport):
        raise ValueError("transport must be callable")
    if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int) \
            or max_body_bytes <= 0:
        raise ValueError("max_body_bytes must be a positive int (caller-explicit)")

    try:
        response = transport("PUT", "/kabusapi/unregister/all", None)
        remaining = _decode(response, max_body_bytes, "unregister/all")
    except Exception:
        registration.mark_unregister_all(False)
        raise
    if remaining:
        # 公式意味論: 解除し切れていない銘柄が残っている。登録へ進まない。
        return registration.mark_unregister_all(False)
    registration.mark_unregister_all(True)

    body = json.dumps(
        {"Symbols": [{"Symbol": code, "Exchange": _EXCHANGE_TSE}
                     for code in registration.targets]},
        separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    try:
        response = transport("PUT", "/kabusapi/register", body)
        observed = _observed_symbols(
            _decode(response, max_body_bytes, "register"))
    except Exception:
        registration.mark_register(False)
        raise
    registration.mark_register(True)
    return registration.verify(observed)
