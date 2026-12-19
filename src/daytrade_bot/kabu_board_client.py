"""kabu Station API /board の読み取り専用取得コア。

注入された HTTP transport と kabu_board_parser.parse_board の間だけを繋ぐ。
認証・ゲートウェイの host/port・タイムアウト・実ソケットは transport 側
(後続の配線) の責務であり、本モジュールは認証情報を受け取らず保持もせず、
本番値も持たない。

規約:
- 銘柄コードは厳密に ASCII 英大文字/数字 4 文字 (例 7203, 299A)。正規化
  (小文字→大文字等) はせず、不正なら transport を呼ばずに ValueError。
- transport 呼び出しは ("GET", "/kabusapi/board/{code}@1") の 1 回だけ。
  リトライしない。transport の例外はそのまま伝播する (結果を推測しない)。
- HTTP 200 以外・応答型不正・本文過大/空・UTF-8/JSON 不正は
  KabuBoardClientError。エラーには上流本文を含めない (漏えい防止)。
- JSON は fail-closed: 最上位はオブジェクト、全階層で重複キー禁止、
  NaN/Infinity/-Infinity および非有限へ溢れる数値を拒否。
- 構造的に読み取り専用: 発注・取消・登録や汎用リクエストの口を持たない。
"""
from __future__ import annotations

import json
import math
from dataclasses import dataclass
from typing import Any, Callable

from daytrade_bot.kabu_board_parser import KabuBoard, parse_board

_CODE_CHARS = frozenset("0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ")
_CODE_LEN = 4
_EXCHANGE_TSE = 1


class KabuBoardClientError(RuntimeError):
    """transport 応答・プロトコル上の失敗。上流本文は含めない。"""


@dataclass(frozen=True)
class BoardHttpResponse:
    status: int
    body: bytes


Transport = Callable[[str, str], BoardHttpResponse]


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


def _validate_code(code: Any) -> str:
    if (
        not isinstance(code, str)
        or len(code) != _CODE_LEN
        or not all(c in _CODE_CHARS for c in code)
    ):
        raise ValueError(
            "code must be exactly 4 ASCII uppercase letters/digits")
    return code


class KabuBoardClient:
    """読み取り専用の板取得クライアント。公開操作は fetch のみ。"""

    __slots__ = ("_transport", "_max_body_bytes")

    def __init__(self, transport: Transport, *, max_body_bytes: int) -> None:
        if not callable(transport):
            raise ValueError("transport must be callable")
        if (
            isinstance(max_body_bytes, bool)
            or not isinstance(max_body_bytes, int)
            or max_body_bytes <= 0
        ):
            raise ValueError("max_body_bytes must be a positive int")
        self._transport = transport
        self._max_body_bytes = max_body_bytes

    def fetch(self, code: str) -> KabuBoard:
        code = _validate_code(code)
        path = f"/kabusapi/board/{code}@{_EXCHANGE_TSE}"
        response = self._transport("GET", path)  # 例外はそのまま伝播
        payload = self._decode(response)
        return parse_board(payload, expected_symbol=code)

    def _decode(self, response: Any) -> dict[str, Any]:
        if not isinstance(response, BoardHttpResponse):
            raise KabuBoardClientError(
                "transport must return BoardHttpResponse")
        status = response.status
        if isinstance(status, bool) or not isinstance(status, int):
            raise KabuBoardClientError("response status must be an int")
        body = response.body
        if not isinstance(body, bytes):
            raise KabuBoardClientError("response body must be bytes")
        if status != 200:
            # 本文は含めない (上流データの漏えい防止)。
            raise KabuBoardClientError(f"board request failed: HTTP {status}")
        if not body:
            raise KabuBoardClientError("response body is empty")
        if len(body) > self._max_body_bytes:
            raise KabuBoardClientError(
                f"response body exceeds max_body_bytes "
                f"({len(body)} > {self._max_body_bytes})")
        try:
            text = body.decode("utf-8", errors="strict")
        except UnicodeDecodeError:
            raise KabuBoardClientError(
                "response body is not valid UTF-8") from None
        try:
            payload = json.loads(
                text,
                object_pairs_hook=_no_duplicates,
                parse_constant=_reject_constant,
                parse_float=_finite_float,
            )
        except _JsonRejected as exc:
            raise KabuBoardClientError(
                f"response JSON rejected: {exc}") from None
        except (ValueError, RecursionError):
            raise KabuBoardClientError(
                "response body is not valid JSON") from None
        if not isinstance(payload, dict):
            raise KabuBoardClientError("response JSON must be an object")
        return payload
