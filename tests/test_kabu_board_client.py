"""kabu_board_client (読み取り専用の板取得コア) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
ネットワーク・口座・認証情報には触れない (transport は全て偽物)。
"""
from __future__ import annotations

import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.kabu_board_client import (  # noqa: E402
    BoardHttpResponse,
    KabuBoardClient,
    KabuBoardClientError,
)

SYM = "7203"
SECRET = b"UPSTREAM-SECRET-DETAIL"


def _body(symbol: str = SYM) -> bytes:
    return json.dumps({
        "Symbol": symbol,
        "Exchange": 1,
        "CurrentPrice": 1000,
        "CurrentPriceTime": "2026-12-10T09:30:00+09:00",
        "CurrentPriceStatus": 1,
        "TradingVolume": 12300,
        "Sell1": {"Time": "2026-12-10T09:30:01+09:00", "Sign": "0101",
                  "Price": 1001, "Qty": 300},
        "Buy1": {"Time": "2026-12-10T09:30:02+09:00", "Sign": "0101",
                 "Price": 999, "Qty": 500},
    }).encode("utf-8")


class FakeTransport:
    def __init__(self, response=None, exc=None):
        self.response = response
        self.exc = exc
        self.calls = []

    def __call__(self, method, path):
        self.calls.append((method, path))
        if self.exc is not None:
            raise self.exc
        return self.response


def _client(response=None, exc=None, max_body_bytes=4096):
    t = FakeTransport(response, exc)
    return KabuBoardClient(t, max_body_bytes=max_body_bytes), t


def _ok(body: bytes) -> BoardHttpResponse:
    return BoardHttpResponse(status=200, body=body)


class FetchSuccessTest(unittest.TestCase):
    def test_exact_get_path_and_bbo(self):
        # 退行: パス/メソッド/取引所サフィックスの変化、BBO 受け渡しの破損で赤。
        client, t = _client(_ok(_body()))
        board = client.fetch(SYM)
        self.assertEqual(t.calls, [("GET", "/kabusapi/board/7203@1")])
        self.assertEqual(board.snapshot.ask, Decimal("1001"))
        self.assertEqual(board.snapshot.bid, Decimal("999"))
        self.assertEqual(board.snapshot.code, SYM)

    def test_alphanumeric_code(self):
        # 退行: 英字入り新コード (299A) を数字限定で弾くと赤。
        client, t = _client(_ok(_body("299A")))
        self.assertEqual(client.fetch("299A").snapshot.code, "299A")
        self.assertEqual(t.calls, [("GET", "/kabusapi/board/299A@1")])


class CodeValidationTest(unittest.TestCase):
    def test_invalid_codes_do_not_call_transport(self):
        # 退行: 不正コードの正規化/素通し、または検証前の transport 呼び出しで赤。
        bad = ["", "720", "72030", "299a", " 7203", "7203 ", "72 3", "7/03",
               "72@1", "7203?", "72#3", "%37203"[:4], "７２０３", "72\n3",
               None, 7203, b"7203"]
        for code in bad:
            with self.subTest(code=code):
                client, t = _client(_ok(_body()))
                with self.assertRaises(ValueError):
                    client.fetch(code)
                self.assertEqual(t.calls, [])


class TransportFailureTest(unittest.TestCase):
    def test_exception_propagates_single_call(self):
        # 退行: transport 例外の握り潰し/包み直し/リトライで赤。
        boom = ConnectionError("down")
        client, t = _client(exc=boom)
        with self.assertRaises(ConnectionError) as cm:
            client.fetch(SYM)
        self.assertIs(cm.exception, boom)
        self.assertEqual(len(t.calls), 1)

    def test_non_200_excludes_body(self):
        # 退行: 非200の成功扱い、status 欠落、上流本文のエラー文混入で赤。
        for status in (201, 204, 400, 401, 404, 429, 500, 502, 503):
            with self.subTest(status=status):
                client, t = _client(BoardHttpResponse(status, SECRET))
                with self.assertRaises(KabuBoardClientError) as cm:
                    client.fetch(SYM)
                self.assertIn(str(status), str(cm.exception))
                self.assertNotIn(SECRET.decode(), str(cm.exception))
                self.assertEqual(len(t.calls), 1)


class BodyRejectionTest(unittest.TestCase):
    def _reject(self, body: bytes, max_body_bytes=4096):
        client, _ = _client(_ok(body), max_body_bytes=max_body_bytes)
        with self.assertRaises(KabuBoardClientError) as cm:
            client.fetch(SYM)
        self.assertIsNone(cm.exception.__cause__)
        return cm.exception

    def test_oversized_body(self):
        # 退行: 上限超過本文を JSON 解析へ進めると赤。
        body = _body()
        self._reject(body, max_body_bytes=len(body) - 1)
        client, _ = _client(_ok(body), max_body_bytes=len(body))
        client.fetch(SYM)  # ちょうど上限は通る

    def test_empty_body(self):
        # 退行: 空本文を受理すると赤。
        self._reject(b"")

    def test_invalid_utf8(self):
        # 退行: UTF-8 の緩い復号 (replace/ignore) で赤。
        self._reject(b'{"Symbol": "\xff"}')

    def test_invalid_json(self):
        # 退行: 壊れた JSON を受理/別例外で漏らすと赤。
        self._reject(b'{"Symbol": ')

    def test_non_object_top_level(self):
        # 退行: 最上位が配列/スカラーでも parser へ渡すと赤。
        for body in (b"[]", b"null", b'"7203"', b"1"):
            with self.subTest(body=body):
                self._reject(body)

    def test_duplicate_keys_any_level(self):
        # 退行: 重複キーを後勝ちで受理 (最上位・入れ子とも) すると赤。
        self._reject(b'{"Symbol": "7203", "Symbol": "7203"}')
        good = json.loads(_body())
        nested = json.dumps(good)[:-1] + ', "X": {"a": 1, "a": 2}}'
        self._reject(nested.encode())

    def test_non_finite_constants(self):
        # 退行: NaN/Infinity/-Infinity や溢れて inf になる数値の受理で赤。
        for lit in ("NaN", "Infinity", "-Infinity", "1e400"):
            with self.subTest(lit=lit):
                text = json.dumps(json.loads(_body()))[:-1] + f', "X": {lit}}}'
                self._reject(text.encode())


class ParserPropagationTest(unittest.TestCase):
    def test_symbol_mismatch_raises_value_error(self):
        # 退行: 応答 Symbol と要求コードの不一致を通すと赤。
        client, _ = _client(_ok(_body("6758")))
        with self.assertRaises(ValueError) as cm:
            client.fetch(SYM)
        self.assertNotIsInstance(cm.exception, KabuBoardClientError)


class ConfigAndResponseTypeTest(unittest.TestCase):
    def test_invalid_config(self):
        # 退行: 非 callable transport や bool/非正/非 int の上限を受理すると赤。
        t = FakeTransport(_ok(_body()))
        for bad in (0, -1, True, False, 1.0, "4096", None):
            with self.subTest(max_body_bytes=bad):
                with self.assertRaises(ValueError):
                    KabuBoardClient(t, max_body_bytes=bad)
        with self.assertRaises(ValueError):
            KabuBoardClient(object(), max_body_bytes=4096)
        with self.assertRaises(TypeError):
            KabuBoardClient(t)  # 上限は明示必須

    def test_invalid_response_types(self):
        # 退行: 応答型・status 型 (bool 含む)・body 型の検証漏れで赤。
        bad = [
            None,
            (200, _body()),
            {"status": 200, "body": _body()},
            BoardHttpResponse(True, _body()),
            BoardHttpResponse("200", _body()),
            BoardHttpResponse(200, _body().decode()),
            BoardHttpResponse(200, bytearray(_body())),
        ]
        for resp in bad:
            with self.subTest(resp=type(resp).__name__):
                client, _ = _client(resp)
                with self.assertRaises(KabuBoardClientError):
                    client.fetch(SYM)


class ReadOnlySurfaceTest(unittest.TestCase):
    def test_no_order_or_generic_request_surface(self):
        # 退行: 発注/取消/登録/汎用リクエスト口や認証情報引数の追加で赤。
        public = {n for n in dir(KabuBoardClient) if not n.startswith("_")}
        self.assertEqual(public, {"fetch"})
        import inspect
        params = inspect.signature(KabuBoardClient.__init__).parameters
        self.assertEqual(list(params), ["self", "transport", "max_body_bytes"])
        self.assertEqual(
            list(inspect.signature(KabuBoardClient.fetch).parameters),
            ["self", "code"])


if __name__ == "__main__":
    unittest.main()
