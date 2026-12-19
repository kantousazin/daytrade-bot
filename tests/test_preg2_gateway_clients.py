import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import FALLBACK_CODES, Blacklist
from daytrade_bot.preg2_gateway_clients import build_preg2_gateway_clients
from daytrade_bot.preg2_rate_limits import INFO, RateLimitedError
from daytrade_bot.preg2_registration import StartupRegistration

BL = Blacklist(codes=FALLBACK_CODES, source="fallback")
T0 = datetime(2026, 12, 11, 9, 0, tzinfo=timezone(timedelta(hours=9)))
BOARD = json.dumps({
    "Symbol": "7203", "Exchange": 1, "CurrentPrice": 1000,
    "CurrentPriceTime": "2026-12-11T09:00:00+09:00",
    "CurrentPriceStatus": 1, "TradingVolume": 12300,
    "Sell1": {"Time": "2026-12-11T09:00:01+09:00", "Sign": "0101",
              "Price": 1001, "Qty": 300},
    "Buy1": {"Time": "2026-12-11T09:00:02+09:00", "Sign": "0101",
             "Price": 999, "Qty": 500},
}).encode()


class FakeResponse:
    def __init__(self, body):
        self.status, self._body = 200, body

    def read(self, size=None):
        return self._body if size is None else self._body[:size]


class FakeConn:
    instances = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.requests, self.closed = [], False
        FakeConn.instances.append(self)

    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path, body, headers or {}))

    def getresponse(self):
        path = self.requests[0][1]
        if path == "/kabusapi/token":
            return FakeResponse(json.dumps(
                {"ResultCode": 0, "Token": "fake-test-token"}).encode())
        if path == "/kabusapi/unregister/all":
            return FakeResponse(b'{"RegistList":[]}')
        if path == "/kabusapi/register":
            return FakeResponse(json.dumps({"RegistList": [
                {"Symbol": c, "Exchange": 1} for c in ("6758", "7203")]}).encode())
        return FakeResponse(BOARD)

    def close(self):
        self.closed = True


def paths():
    return [c.requests[0][1] for c in FakeConn.instances]


class TestGatewayClients(unittest.TestCase):
    def setUp(self):
        FakeConn.instances = []
        patcher = mock.patch("http.client.HTTPConnection", FakeConn)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.password_calls = self.clock_calls = 0

    def build(self, registration=None, **kw):
        def password():
            self.password_calls += 1
            return "fake-test-password"

        def clock():
            self.clock_calls += 1
            return T0

        args = dict(host="gateway.example", port=18090, timeout_seconds=2.5,
                    token_max_body_bytes=4096,
                    registration_max_body_bytes=4096,
                    board_max_body_bytes=8192, info_per_second=2,
                    wallet_per_second=1, password_provider=password,
                    clock=clock)
        args.update(kw)
        return build_preg2_gateway_clients(
            registration or StartupRegistration(("7203", "6758"), BL), **args)

    def test_construction_touches_nothing(self):
        # 退行: 構築だけで接続・パスワード取得・時計読みが起きると赤
        self.build()
        self.assertEqual((FakeConn.instances, self.password_calls,
                          self.clock_calls), ([], 0, 0))

    def test_board_before_ready_never_connects(self):
        # 退行: 板クライアントが登録ガードを迂回しREADY前に接続すると赤
        clients = self.build()
        with self.assertRaises(ValueError):
            clients.board_client.fetch("7203")
        self.assertEqual((FakeConn.instances, self.password_calls), ([], 0))

    def test_one_token_shared_by_registration_and_board(self):
        # 退行: クライアント別にトークン発行し旧トークンを無効化すると赤
        clients = self.build()
        self.assertTrue(clients.run_startup_registration().ready)
        self.assertEqual(clients.board_client.fetch("7203").snapshot.code, "7203")
        clients.board_client.fetch("7203")
        self.assertEqual(paths().count("/kabusapi/token"), 1)
        self.assertEqual(self.password_calls, 1)
        keys = [c.requests[0][3]["X-API-KEY"] for c in FakeConn.instances
                if c.requests[0][1] != "/kabusapi/token"]
        self.assertEqual(keys, ["fake-test-token"] * 4)
        self.assertTrue(all((c.host, c.port, c.timeout, c.closed) ==
                            ("gateway.example", 18090, 2.5, True)
                            for c in FakeConn.instances))

    def test_shared_limiter_is_the_one_board_consumes(self):
        # 退行: 公開リミッタと板用リミッタが別物で合計上限を超えられると赤
        clients = self.build(info_per_second=1)
        clients.run_startup_registration()
        clients.board_client.fetch("7203")
        before = len(FakeConn.instances)
        with self.assertRaises(RateLimitedError):
            clients.board_client.fetch("7203")
        self.assertEqual(len(FakeConn.instances), before)
        self.assertFalse(clients.read_limiter.acquire(INFO, T0).allowed)

    def test_unregistered_target_refused_after_ready(self):
        # 退行: READY後でも対象外GETが上流へ届き自動登録されると赤
        clients = self.build()
        clients.run_startup_registration()
        before = len(FakeConn.instances)
        with self.assertRaises(ValueError):
            clients.board_client.fetch("8306")
        self.assertEqual(len(FakeConn.instances), before)

    def test_invalid_inputs_fail_at_build_without_connection(self):
        # 退行: 型不正や流量天井超過を実接続時まで先送りすると赤
        cases = [dict(registration=object()), dict(password_provider="x"),
                 dict(clock=T0), dict(info_per_second=6), dict(port=0)]
        for kw in cases:
            registration = kw.pop("registration", None)
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.build(registration, **kw)
        self.assertEqual(FakeConn.instances, [])


if __name__ == "__main__":
    unittest.main()
