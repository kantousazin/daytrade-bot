"""preg2_registration_http_transport tests (fake connection, no sockets).

Each test states the regression it catches in one line.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from unittest import mock

from daytrade_bot import preg2_registration_http_transport as mod
from daytrade_bot.preg2_registration_http_transport import (
    GatewayRegistrationHttpTransport,
)


class FakeResponse:
    def __init__(self, status=200, body=b'{"RegistList":[]}'):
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
        self.provider_calls = 0
        def provider():
            self.provider_calls += 1
            return "token-one"
        self.provider = provider
        self.t = self.make()

    def make(self, **kw):
        base = dict(host="gateway.example", port=18090, timeout_seconds=2.5,
                    max_body_bytes=8, token_provider=self.provider)
        base.update(kw)
        return GatewayRegistrationHttpTransport(**base)

    def test_unregister_exact_request_and_bounded_read(self):
        # Regression: unregister/all must stay bodyless, one connection, read capped at max+1.
        result = self.t("PUT", "/kabusapi/unregister/all", None)
        self.assertEqual(result.status, 200)
        self.assertEqual(len(result.body), 9)
        (c,) = FakeConn.instances
        self.assertEqual((c.host, c.port, c.timeout, c.closed),
                         ("gateway.example", 18090, 2.5, True))
        self.assertEqual(c.requests, [("PUT", "/kabusapi/unregister/all", None, {
            "X-API-KEY": "token-one", "Accept": "application/json",
            "Connection": "close"})])

    def test_register_passes_body_verbatim_with_content_type(self):
        # Regression: register body must not be reinterpreted or rewritten by transport.
        body = b'{"Symbols":[{"Symbol":"7203","Exchange":1}]}'
        self.t("PUT", "/kabusapi/register", body)
        (c,) = FakeConn.instances
        self.assertEqual(c.requests[0][2], body)
        self.assertEqual(c.requests[0][3]["Content-Type"], "application/json")

    def test_other_endpoints_and_methods_rejected_before_token(self):
        # Regression: order/cancel/token endpoints must have no path through this transport.
        for method, path, body in [
                ("POST", "/kabusapi/sendorder", b"{}"),
                ("PUT", "/kabusapi/cancelorder", b"{}"),
                ("POST", "/kabusapi/token", b"{}"),
                ("GET", "/kabusapi/register", None),
                ("PUT", "/kabusapi/register/", b"{}"),
                ("PUT", "/kabusapi/unregister", b"{}")]:
            with self.assertRaises(ValueError):
                self.t(method, path, body)
        self.assertEqual(FakeConn.instances, [])
        self.assertEqual(self.provider_calls, 0)

    def test_body_shape_fail_closed(self):
        # Regression: bodyless register or body-carrying unregister must not reach the wire.
        for path, body in [("/kabusapi/unregister/all", b"{}"),
                           ("/kabusapi/register", None),
                           ("/kabusapi/register", b""),
                           ("/kabusapi/register", "{}")]:
            with self.assertRaises(ValueError):
                self.t("PUT", path, body)
        self.assertEqual(FakeConn.instances, [])

    def test_error_propagates_without_retry_and_closes(self):
        # Regression: implicit retry would break restart-from-unregister/all discipline.
        FakeConn.error = OSError("boom")
        with self.assertRaises(OSError):
            self.t("PUT", "/kabusapi/register", b"{}")
        self.assertEqual(len(FakeConn.instances), 1)
        self.assertTrue(FakeConn.instances[0].closed)

    def test_non200_returned_for_client_judgment(self):
        # Regression: status judgment belongs to the client; transport must not raise on 401.
        FakeConn.response = FakeResponse(status=401, body=b"{}")
        self.assertEqual(self.t("PUT", "/kabusapi/unregister/all", None).status, 401)

    def test_constructor_and_token_validation(self):
        # Regression: no production defaults; wildcard host/bad port/blank token fail closed.
        for kw in [dict(host="0.0.0.0"), dict(host="http://x"), dict(port=0),
                   dict(port=True), dict(timeout_seconds=0),
                   dict(timeout_seconds=float("inf")), dict(max_body_bytes=0),
                   dict(token_provider="x")]:
            with self.assertRaises(ValueError):
                self.make(**kw)
        bad = self.make(token_provider=lambda: " bad\n")
        with self.assertRaises(ValueError) as ctx:
            bad("PUT", "/kabusapi/unregister/all", None)
        self.assertNotIn("bad", str(ctx.exception))
        self.assertNotIn("token", repr(self.t).split("max_body_bytes")[1])


if __name__ == "__main__":
    unittest.main()
