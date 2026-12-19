"""kabu_board_cycle (読み取り専用の板 1 サイクル: 取得→P-3 検査) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
ネットワーク・口座・認証情報には触れない (transport は全て偽物)。
"""
from __future__ import annotations

import ast
import dataclasses
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import kabu_board_cycle  # noqa: E402
from daytrade_bot.kabu_board_client import (  # noqa: E402
    BoardHttpResponse,
    KabuBoardClient,
    KabuBoardClientError,
)
from daytrade_bot.kabu_board_cycle import (  # noqa: E402
    BoardCycleResult,
    fetch_and_validate_board,
)
from daytrade_bot.p3_board_guard import (  # noqa: E402
    SPECIAL_QUOTE,
    SPREAD_TOO_WIDE,
    STALE_TIMESTAMP,
    BoardGuardConfig,
)

SYM = "7203"
JST = timezone(timedelta(hours=9))
# 板の最新取引所時刻は Buy1.Time = 09:30:02 JST。
BOARD_TS = datetime(2026, 12, 10, 9, 30, 2, tzinfo=JST)
NOW = BOARD_TS + timedelta(seconds=10)
# 1001/999 → スプレッド 20bps。
LOOSE = BoardGuardConfig(max_age_seconds=60, max_spread_bps=Decimal("100"))
TIGHT_SPREAD = BoardGuardConfig(max_age_seconds=60, max_spread_bps=Decimal("10"))


def _body(symbol: str = SYM, sell_sign: str = "0101") -> bytes:
    return json.dumps({
        "Symbol": symbol,
        "Exchange": 1,
        "CurrentPrice": 1000,
        "CurrentPriceTime": "2026-12-10T09:30:00+09:00",
        "CurrentPriceStatus": 1,
        "TradingVolume": 12300,
        "Sell1": {"Time": "2026-12-10T09:30:01+09:00", "Sign": sell_sign,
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


def _ok(body: bytes) -> BoardHttpResponse:
    return BoardHttpResponse(status=200, body=body)


def _client(response=None, exc=None, cls=KabuBoardClient):
    t = FakeTransport(response, exc)
    return cls(t, max_body_bytes=4096), t


class HappyPathTest(unittest.TestCase):
    def test_single_get_board_unmodified_verdict_ok(self):
        # 退行: パス/呼び出し回数の変化、board の加工、正常板の誤判定で赤。
        client, t = _client(_ok(_body()))
        expected_board = KabuBoardClient(
            FakeTransport(_ok(_body())), max_body_bytes=4096).fetch(SYM)
        result = fetch_and_validate_board(client, SYM, now=NOW, config=LOOSE)
        self.assertIsInstance(result, BoardCycleResult)
        self.assertEqual(t.calls, [("GET", "/kabusapi/board/7203@1")])
        self.assertEqual(result.board, expected_board)
        self.assertTrue(result.verdict.ok)
        self.assertEqual(result.verdict.reasons, ())
        self.assertEqual(result.verdict.code, SYM)
        self.assertEqual(result.verdict.spread_bps, Decimal("20"))
        with self.assertRaises(dataclasses.FrozenInstanceError):
            result.verdict = None  # type: ignore[misc]


class InvalidBoardReportedTest(unittest.TestCase):
    def test_special_quote_returned_not_dropped(self):
        # 退行: 異常板 (特別気配) を捨てる/例外化/補完すると赤。
        client, t = _client(_ok(_body(sell_sign="0102")))
        result = fetch_and_validate_board(client, SYM, now=NOW, config=LOOSE)
        self.assertFalse(result.verdict.ok)
        self.assertEqual(result.verdict.reasons, (SPECIAL_QUOTE,))
        self.assertTrue(result.board.snapshot.special_quote)
        self.assertEqual(len(t.calls), 1)

    def test_stale_relative_to_explicit_now(self):
        # 退行: 呼び出し側 now を無視 (壁時計参照等) すると赤。
        client, t = _client(_ok(_body()))
        later = BOARD_TS + timedelta(seconds=61)
        result = fetch_and_validate_board(client, SYM, now=later, config=LOOSE)
        self.assertFalse(result.verdict.ok)
        self.assertEqual(result.verdict.reasons, (STALE_TIMESTAMP,))
        self.assertEqual(len(t.calls), 1)


class ExplicitConfigTest(unittest.TestCase):
    def test_config_flips_spread_and_age_outcome(self):
        # 退行: 渡した config を無視し validate_board の既定値に頼ると赤。
        client, _ = _client(_ok(_body()))
        self.assertTrue(
            fetch_and_validate_board(client, SYM, now=NOW, config=LOOSE)
            .verdict.ok)
        client, _ = _client(_ok(_body()))
        tight = fetch_and_validate_board(
            client, SYM, now=NOW, config=TIGHT_SPREAD).verdict
        self.assertEqual(tight.reasons, (SPREAD_TOO_WIDE,))
        # 既定 (60秒) なら通る 10秒の年齢を、明示の 5秒上限で stale にする。
        client, _ = _client(_ok(_body()))
        short_age = BoardGuardConfig(
            max_age_seconds=5, max_spread_bps=Decimal("100"))
        aged = fetch_and_validate_board(
            client, SYM, now=NOW, config=short_age).verdict
        self.assertEqual(aged.reasons, (STALE_TIMESTAMP,))

    def test_config_is_required_keyword(self):
        # 退行: config に既定値を持たせる/位置引数化すると赤。
        client, t = _client(_ok(_body()))
        with self.assertRaises(TypeError):
            fetch_and_validate_board(client, SYM, now=NOW)  # type: ignore
        with self.assertRaises(TypeError):
            fetch_and_validate_board(client, SYM, NOW, LOOSE)  # type: ignore
        self.assertEqual(t.calls, [])


class CallerInputValidationTest(unittest.TestCase):
    def test_naive_now_rejected_before_fetch(self):
        # 退行: naive now を受理、または検証前に transport を呼ぶと赤。
        client, t = _client(_ok(_body()))
        for bad in (BOARD_TS.replace(tzinfo=None), None, "2026-12-10T09:30:12",
                    BOARD_TS.timestamp()):
            with self.subTest(now=bad):
                with self.assertRaises(ValueError):
                    fetch_and_validate_board(client, SYM, now=bad, config=LOOSE)
        self.assertEqual(t.calls, [])

    def test_wrong_config_type_rejected_before_fetch(self):
        # 退行: config の型検証漏れ (dict や None を素通し) で赤。
        client, t = _client(_ok(_body()))
        for bad in (None, {"max_age_seconds": 60}, object()):
            with self.subTest(config=bad):
                with self.assertRaises(ValueError):
                    fetch_and_validate_board(client, SYM, now=NOW, config=bad)
        self.assertEqual(t.calls, [])

    def test_non_client_rejected_before_fetch(self):
        # 退行: fetch を持つだけの偽クライアント等を受理すると赤。
        t = FakeTransport(_ok(_body()))

        class LookAlike:
            def fetch(self, code):
                return t("GET", f"/kabusapi/board/{code}@1")

        for bad in (LookAlike(), None, t):
            with self.subTest(client=type(bad).__name__):
                with self.assertRaises(ValueError):
                    fetch_and_validate_board(bad, SYM, now=NOW, config=LOOSE)
        self.assertEqual(t.calls, [])


class FetchFailurePropagationTest(unittest.TestCase):
    def test_transport_exception_propagates_single_call(self):
        # 退行: transport 例外の握り潰し/包み直し/リトライ/捏造 verdict で赤。
        boom = ConnectionError("down")
        client, t = _client(exc=boom)
        with self.assertRaises(ConnectionError) as cm:
            fetch_and_validate_board(client, SYM, now=NOW, config=LOOSE)
        self.assertIs(cm.exception, boom)
        self.assertEqual(len(t.calls), 1)

    def test_non_200_client_error_propagates(self):
        # 退行: 非200の KabuBoardClientError を握り潰す/リトライすると赤。
        client, t = _client(BoardHttpResponse(503, b"x"))
        with self.assertRaises(KabuBoardClientError):
            fetch_and_validate_board(client, SYM, now=NOW, config=LOOSE)
        self.assertEqual(len(t.calls), 1)

    def test_invalid_code_raises_before_transport(self):
        # 退行: 不正コードが transport まで届く (クライアント検証の迂回) と赤。
        for bad in ("720", "7203a", "299a", None):
            with self.subTest(code=bad):
                client, t = _client(_ok(_body()))
                with self.assertRaises(ValueError):
                    fetch_and_validate_board(client, bad, now=NOW, config=LOOSE)
                self.assertEqual(t.calls, [])


class _WrongCodeClient(KabuBoardClient):
    """テスト専用: 取得後に snapshot.code を別銘柄へすり替える。"""

    __slots__ = ()

    def fetch(self, code):
        board = super().fetch(code)
        return dataclasses.replace(
            board, snapshot=dataclasses.replace(board.snapshot, code="6758"))


class CodeMismatchTest(unittest.TestCase):
    def test_snapshot_code_mismatch_raises(self):
        # 退行: 別銘柄の板に対して verdict を返すと赤。
        client, t = _client(_ok(_body()), cls=_WrongCodeClient)
        with self.assertRaises(ValueError) as cm:
            fetch_and_validate_board(client, SYM, now=NOW, config=LOOSE)
        self.assertIn("mismatch", str(cm.exception))
        self.assertEqual(len(t.calls), 1)


class ReadOnlySurfaceTest(unittest.TestCase):
    FORBIDDEN = ("submit", "order", "cancel", "regist", "request", "send",
                 "post", "put", "delete")

    def test_no_order_or_generic_request_surface(self):
        # 退行: 発注/取消/登録/汎用リクエスト口の追加で赤。
        public = {n for n in dir(kabu_board_cycle) if not n.startswith("_")}
        for name in public:
            obj = getattr(kabu_board_cycle, name)
            if callable(obj):
                for word in self.FORBIDDEN:
                    self.assertNotIn(word, name.lower(), name)
        self.assertEqual(
            set(kabu_board_cycle.__all__),
            {"BoardCycleResult", "fetch_and_validate_board"})
        fields = [f.name for f in dataclasses.fields(BoardCycleResult)]
        self.assertEqual(fields, ["board", "verdict"])

    def test_no_network_sleep_broker_or_paper_imports(self):
        # 退行: ネットワーク/time/broker/paper 系モジュールの import 追加で赤。
        source = Path(kabu_board_cycle.__file__).read_text(encoding="utf-8")
        imported: set[str] = set()
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
        self.assertEqual(imported, {
            "__future__", "dataclasses", "datetime",
            "daytrade_bot.kabu_board_client",
            "daytrade_bot.kabu_board_parser",
            "daytrade_bot.p3_board_guard",
        })


if __name__ == "__main__":
    unittest.main()
