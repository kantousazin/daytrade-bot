"""kabu_board_http_transport tests (fake connection, no sockets).

Each test states the regression it catches in one line.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from unittest import mock

from daytrade_bot import kabu_board_http_transport as mod
from daytrade_bot.kabu_board_client import KabuBoardClient, KabuBoardClientError
from daytrade_bot.kabu_board_http_transport import GatewayBoardHttpTransport

PATH = "/kabusapi/board/7203@1"


class FakeResponse:
    def __init__(self, status=200, body=b"{}"):
        self.status, self._body, self.read_sizes = status, body, []
    def read(self, size=None):
        self.read_sizes.append(size)
        return self._body if size is None else self._body[:size]


class FakeConn:
    instances, response, error = [], FakeResponse(), None
    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.requests, self.closed = [], False
        FakeConn.instances.append(self)
    def request(self, method, path, body=None, headers=None):
        self.requests.append((method, path, body, headers))
        if FakeConn.error is not None:
            raise FakeConn.error
    def getresponse(self):
        return FakeConn.response
    def close(self):
        self.closed = True


class TestTransport(unittest.TestCase):
    def setUp(self):
        FakeConn.instances, FakeConn.response, FakeConn.error = [], FakeResponse(), None
        patcher = mock.patch.object(mod.http.client, "HTTPConnection", FakeConn)
        patcher.start(); self.addCleanup(patcher.stop)
        self.tokens = iter(["token-one", "token-two"])
        self.provider_calls = 0
        def provider():
            self.provider_calls += 1
            return next(self.tokens)
        self.provider = provider
        self.t = self.make()

    def make(self, **kw):
        base = dict(host="gateway.example", port=18090, timeout_seconds=2.5,
                    max_body_bytes=8, token_provider=self.provider)
        base.update(kw)
        return GatewayBoardHttpTransport(**base)

    def test_single_exact_request_and_close(self):
        # Regression: destination/timeout/header/body/read bound must stay explicit and exact.
        result = self.t("GET", PATH)
        self.assertEqual((result.status, result.body), (200, b"{}"))
        (c,) = FakeConn.instances
        self.assertEqual((c.host, c.port, c.timeout, c.closed),
                         ("gateway.example", 18090, 2.5, True))
        self.assertEqual(c.requests, [("GET", PATH, None, {
            "X-API-KEY": "token-one", "Accept": "application/json",
            "Connection": "close"})])
        self.assertEqual(FakeConn.response.read_sizes, [9])

    def test_token_provider_called_per_request_for_rotation(self):
        # Regression: a cached token would survive kabu logout/reissue.
        self.t("GET", PATH); self.t("GET", PATH)
        self.assertEqual(self.provider_calls, 2)
        self.assertEqual([c.requests[0][3]["X-API-KEY"] for c in FakeConn.instances],
                         ["token-one", "token-two"])

    def test_invalid_constructor_values(self):
        # Regression: schemes, wildcards and invented/invalid limits must fail before use.
        bad = [dict(host=h) for h in ("", " host", "http://h", "h/p", "u@h", "h:1x",
                                      "0.0.0.0", "::", "[::1]", "bad_host", "h?x")]
        bad += [dict(port=p) for p in (0, 65536, True, 1.5)]
        bad += [dict(timeout_seconds=v) for v in (0, -1, float("inf"), True, "1")]
        bad += [dict(max_body_bytes=v) for v in (0, -1, True, 1.5)]
        bad += [dict(token_provider="token")]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.make(**kw)
        self.assertEqual(FakeConn.instances, [])

    def test_ip_literals_accepted_without_resolution(self):
        # Regression: private gateway IPv4/IPv6 literals must remain usable.
        for host in ("127.0.0.1", "100.64.0.1", "::1"):
            self.assertIn(host, repr(self.make(host=host)))

    def test_forbidden_methods_and_paths_never_get_token_or_connect(self):
        # Regression: this read transport must not become a generic/order request surface.
        cases = [("POST", PATH), ("get", PATH), ("GET", "/kabusapi/sendorder"),
                 ("GET", "/kabusapi/cancelorder"), ("GET", "/kabusapi/register"),
                 ("GET", "/kabusapi/token"), ("GET", PATH + "?x=1"),
                 ("GET", "/kabusapi/board/7203@3"), ("GET", "/kabusapi/board/299a@1"),
                 ("GET", "/kabusapi/board/%37%32%30%33@1"), ("GET", None)]
        for method, path in cases:
            with self.subTest(method=method, path=path), self.assertRaises(ValueError):
                self.t(method, path)
        self.assertEqual((self.provider_calls, FakeConn.instances), (0, []))

    def test_invalid_token_never_connects_or_leaks(self):
        # Regression: header injection/blank tokens must fail without echoing the value.
        for token in ("", " x", "x ", "bad\r\nInjected: 1", "bad\x00", None):
            t = self.make(token_provider=lambda token=token: token)
            with self.assertRaises(ValueError) as caught:
                t("GET", PATH)
            if isinstance(token, str) and token.strip():
                self.assertNotIn(token, str(caught.exception))
        self.assertEqual(FakeConn.instances, [])

    def test_non200_and_oversize_returned_for_client_to_judge(self):
        # Regression: transport must not retry, truncate silently, or duplicate client policy.
        FakeConn.response = FakeResponse(status=429, body=b"x" * 100)
        result = self.t("GET", PATH)
        self.assertEqual((result.status, result.body), (429, b"x" * 9))
        self.assertEqual(len(FakeConn.instances), 1)

    def test_client_rejects_non200_through_transport(self):
        # Regression: wiring must preserve KabuBoardClient's single status decision.
        FakeConn.response = FakeResponse(status=401, body=b"upstream-detail")
        with self.assertRaises(KabuBoardClientError) as caught:
            KabuBoardClient(self.t, max_body_bytes=8).fetch("7203")
        self.assertNotIn("upstream-detail", str(caught.exception))

    def test_exception_propagates_once_and_closes(self):
        # Regression: a failed board read must not be retried or fabricated.
        FakeConn.error = TimeoutError("slow")
        with self.assertRaises(TimeoutError):
            self.t("GET", PATH)
        self.assertEqual(len(FakeConn.instances), 1)
        self.assertTrue(FakeConn.instances[0].closed)

    def test_repr_and_surface_are_safe(self):
        # Regression: no token storage/repr and no order-like public methods.
        self.assertNotIn("token-one", repr(self.t))
        for name in ("submit", "order", "cancel", "register", "request", "issue_token"):
            self.assertFalse(hasattr(self.t, name), name)


if __name__ == "__main__":
    unittest.main()
