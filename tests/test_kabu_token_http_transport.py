"""kabu_token_http_transport tests (fake connection, no sockets).

Each test states the regression it catches in one line.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from unittest import mock

from daytrade_bot import kabu_token_http_transport as mod
from daytrade_bot.kabu_token_http_transport import GatewayTokenHttpTransport


class FakeResponse:
    def __init__(self, status=200, body=b'{"ResultCode":0,"Token":"t"}'):
        self.status, self._body = status, body
    def read(self, size=None):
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
        self.t = self.make()

    def make(self, **kw):
        base = dict(host="gateway.example", port=18090, timeout_seconds=2.5,
                    max_body_bytes=8)
        base.update(kw)
        return GatewayTokenHttpTransport(**base)

    def test_exact_request_no_api_key_and_bounded_read(self):
        # Regression: pre-issuance request must carry no X-API-KEY, one connection, read capped at max+1.
        body = b'{"APIPassword":"x"}'
        result = self.t("POST", "/kabusapi/token", body)
        self.assertEqual((result.status, len(result.body)), (200, 9))
        (c,) = FakeConn.instances
        self.assertEqual((c.host, c.port, c.timeout, c.closed),
                         ("gateway.example", 18090, 2.5, True))
        self.assertEqual(c.requests, [("POST", "/kabusapi/token", body, {
            "Accept": "application/json", "Content-Type": "application/json",
            "Connection": "close"})])

    def test_other_endpoints_and_methods_rejected_before_connection(self):
        # Regression: order/cancel/register/board endpoints must have no path through this transport.
        for method, path in [("POST", "/kabusapi/sendorder"),
                             ("PUT", "/kabusapi/cancelorder"),
                             ("PUT", "/kabusapi/register"),
                             ("GET", "/kabusapi/board/7203@1"),
                             ("GET", "/kabusapi/token"),
                             ("POST", "/kabusapi/token/")]:
            with self.assertRaises(ValueError):
                self.t(method, path, b"{}")
        self.assertEqual(FakeConn.instances, [])

    def test_body_shape_fail_closed(self):
        # Regression: empty or non-bytes password body must not reach the wire.
        for body in (None, b"", "{}"):
            with self.assertRaises(ValueError):
                self.t("POST", "/kabusapi/token", body)
        self.assertEqual(FakeConn.instances, [])

    def test_error_propagates_without_retry_and_closes(self):
        # Regression: implicit retry could re-issue after a lost response already invalidated the old token.
        FakeConn.error = OSError("boom")
        with self.assertRaises(OSError):
            self.t("POST", "/kabusapi/token", b"{}")
        self.assertEqual(len(FakeConn.instances), 1)
        self.assertTrue(FakeConn.instances[0].closed)

    def test_non200_returned_for_client_judgment(self):
        # Regression: status judgment belongs to the client; transport must not raise on 401.
        FakeConn.response = FakeResponse(status=401, body=b"{}")
        self.assertEqual(self.t("POST", "/kabusapi/token", b"{}").status, 401)

    def test_constructor_validation(self):
        # Regression: no production defaults; wildcard host/bad port/bad timeout fail closed.
        for kw in [dict(host="0.0.0.0"), dict(host="http://x"), dict(port=0),
                   dict(port=True), dict(timeout_seconds=0),
                   dict(timeout_seconds=float("inf")), dict(max_body_bytes=0)]:
            with self.assertRaises(ValueError):
                self.make(**kw)


if __name__ == "__main__":
    unittest.main()
