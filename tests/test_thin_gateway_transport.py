"""Thin gateway HTTP transport tests (fake connection, no network)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from unittest import mock
from daytrade_bot import thin_gateway_transport as mod
from daytrade_bot.thin_gateway import UpstreamRequest
from daytrade_bot.thin_gateway_transport import LocalhostHttpTransport


class FakeResponse:
    def __init__(self, status=200, headers=(("Content-Type", "application/json"),), body=b"ok"):
        self.status, self._headers, self._body = status, list(headers), body
        self.read_sizes = []
    def read(self, size=None):
        self.read_sizes.append(size)
        return self._body if size is None else self._body[:size]
    def getheaders(self):
        return self._headers


class FakeConn:
    instances = []
    response = FakeResponse()
    error = None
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


def req(**kw):
    base = dict(host="localhost", port=18080, method="GET",
                path="/kabusapi/board/7203@1", headers={"X-API-KEY": "t"}, body=b"")
    base.update(kw)
    return UpstreamRequest(**base)


class TestTransport(unittest.TestCase):
    def setUp(self):
        FakeConn.instances, FakeConn.response, FakeConn.error = [], FakeResponse(), None
        patcher = mock.patch.object(mod.http.client, "HTTPConnection", FakeConn)
        patcher.start(); self.addCleanup(patcher.stop)
        self.t = LocalhostHttpTransport(timeout_seconds=2.5, max_body_bytes=8)

    def test_single_request_and_close(self):
        # Regression: one connection/request with explicit timeout, closed after.
        self.assertEqual(self.t(req()), (200, {"Content-Type": "application/json"}, b"ok"))
        (c,) = FakeConn.instances
        self.assertEqual((c.host, c.port, c.timeout, c.closed), ("localhost", 18080, 2.5, True))
        self.assertEqual(c.requests, [("GET", "/kabusapi/board/7203@1", b"", {"X-API-KEY": "t"})])

    def test_non_localhost_or_port_never_connects(self):
        # Regression: direct calls must not bypass the localhost/port pinning.
        for bad in (req(host="127.0.0.1"), req(host="example.com"), req(port=80), req(port=True)):
            with self.assertRaises(ValueError):
                self.t(bad)
        self.assertEqual(FakeConn.instances, [])

    def test_oversize_body_read_bounded_and_rejected(self):
        # Regression: body read must stop at max+1, not buffer unbounded upstream data.
        FakeConn.response = FakeResponse(body=b"x" * 100)
        with self.assertRaises(ValueError):
            self.t(req())
        self.assertEqual(FakeConn.response.read_sizes, [9])
        self.assertTrue(FakeConn.instances[0].closed)

    def test_duplicate_response_headers_rejected(self):
        # Regression: case-variant duplicates must not silently pick a winner.
        FakeConn.response = FakeResponse(headers=(("X-A", "1"), ("x-a", "2")))
        with self.assertRaises(ValueError):
            self.t(req())

    def test_error_propagates_without_retry_and_closes(self):
        # Regression: unknown-outcome errors must not be resent by the transport.
        FakeConn.error = TimeoutError("boom")
        with self.assertRaises(TimeoutError):
            self.t(req(method="POST", path="/kabusapi/sendorder", body=b"{}"))
        self.assertEqual(len(FakeConn.instances), 1)
        self.assertEqual(len(FakeConn.instances[0].requests), 1)
        self.assertTrue(FakeConn.instances[0].closed)

    def test_explicit_config_validated(self):
        # Regression: no invented timeout/cap defaults; invalid values fail closed.
        for kw in (dict(timeout_seconds=0, max_body_bytes=8),
                   dict(timeout_seconds=float("inf"), max_body_bytes=8),
                   dict(timeout_seconds=True, max_body_bytes=8),
                   dict(timeout_seconds=1, max_body_bytes=0),
                   dict(timeout_seconds=1, max_body_bytes=True)):
            with self.assertRaises(ValueError):
                LocalhostHttpTransport(**kw)


if __name__ == "__main__":
    unittest.main()
