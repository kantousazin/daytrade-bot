"""Thin gateway HTTP server tests (fakes/BytesIO only, no real sockets)."""
import io
import sys
from email.message import Message
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from daytrade_bot.p4_mode_guard import ExecutionMode
from daytrade_bot.thin_gateway import ThinGateway
from daytrade_bot.thin_gateway_http_adapter import ThinGatewayHttpAdapter
from daytrade_bot.thin_gateway_server import create_server, make_handler_class

class TestServer(unittest.TestCase):
    def _adapter(self, mode=ExecutionMode.SHADOW_PAPER,
                 reply=(200, {"X-A": "1"}, b"ok!")):
        calls = []
        def transport(req):
            calls.append(req)
            if isinstance(reply, Exception):
                raise reply
            return reply
        gw = ThinGateway(mode, 18080, transport=transport, max_body_bytes=16)
        return ThinGatewayHttpAdapter(gw, max_body_bytes=16), calls

    def _handler(self, adapter, method="GET", path="/kabusapi/orders",
                 headers=(), body=b""):
        cls = make_handler_class(adapter, request_timeout_seconds=5)
        h = cls.__new__(cls)
        h.command, h.path = method, path
        h.headers = Message()
        for k, v in headers:
            h.headers[k] = v
        h.rfile, h.wfile = io.BytesIO(body), io.BytesIO()
        h._headers_buffer, h.close_connection = [], False
        h.request_version = "HTTP/1.1"
        return h

    def test_relay_once_and_exact_framing_no_server_header(self):
        # Regression: adapter status/headers/body pass through once, connection
        # closes, and no Server/Date headers are added.
        a, calls = self._adapter()
        h = self._handler(a)
        h.do_GET()
        out = h.wfile.getvalue()
        self.assertEqual(len(calls), 1)
        self.assertTrue(out.startswith(b"HTTP/1.1 200"))
        self.assertIn(b"X-A: 1", out); self.assertIn(b"Content-Length: 3", out)
        self.assertIn(b"Connection: close", out); self.assertTrue(out.endswith(b"ok!"))
        self.assertNotIn(b"Server:", out); self.assertTrue(h.close_connection)

    def test_shadow_order_blocked_through_server(self):
        # Regression: server layer must not bypass P-4 shadow blocking.
        a, calls = self._adapter()
        h = self._handler(a, "POST", "/kabusapi/sendorder",
                          [("Content-Length", "2")], b"{}")
        h.do_POST()
        self.assertTrue(h.wfile.getvalue().startswith(b"HTTP/1.1 403"))
        self.assertEqual(calls, [])

    def test_transport_exception_single_502_unknown_no_retry(self):
        # Regression: uncertain upstream outcome is neither retried nor
        # reported as success/failure of the order itself.
        a, calls = self._adapter(ExecutionMode.LIVE, TimeoutError("x"))
        h = self._handler(a, "POST", "/kabusapi/sendorder",
                          [("Content-Length", "2")], b"{}")
        h.do_POST()
        out = h.wfile.getvalue()
        self.assertEqual(len(calls), 1)
        self.assertTrue(out.startswith(b"HTTP/1.1 502"))
        self.assertIn(b"upstream_outcome_unknown", out)

    def test_expect_100_rejected_without_downstream(self):
        # Regression: body is never invited before adapter validation.
        a, calls = self._adapter()
        h = self._handler(a, "POST", "/kabusapi/register",
                          [("Expect", "100-continue"), ("Content-Length", "2")], b"{}")
        self.assertFalse(h.handle_expect_100())
        self.assertTrue(h.wfile.getvalue().startswith(b"HTTP/1.1 417"))
        self.assertEqual((calls, h.rfile.tell()), ([], 0))

    def test_only_known_methods_and_head_body_suppressed(self):
        # Regression: unknown methods have no relay handler (stdlib 501);
        # HEAD keeps length without body even on unknown outcome.
        a, _ = self._adapter()
        cls = make_handler_class(a, request_timeout_seconds=5)
        for m in ("GET", "POST", "PUT", "DELETE", "HEAD"):
            self.assertTrue(hasattr(cls, "do_" + m))
        for m in ("PATCH", "OPTIONS", "CONNECT", "TRACE"):
            self.assertFalse(hasattr(cls, "do_" + m))
        a2, _ = self._adapter(ExecutionMode.LIVE, TimeoutError("x"))
        h = self._handler(a2, "HEAD")
        h.do_HEAD()
        out = h.wfile.getvalue()
        self.assertTrue(out.startswith(b"HTTP/1.1 502"))
        self.assertTrue(out.endswith(b"\r\n\r\n"))

    def test_create_server_explicit_bind_only(self):
        # Regression: wildcard/omitted-style binds and bad ports/timeouts
        # fail closed; a valid explicit address is passed through unchanged.
        a, _ = self._adapter()
        made = []
        def fake(address, handler):
            made.append((address, handler)); return "server"
        self.assertEqual(create_server(a, bind_host="127.0.0.1", bind_port=18090,
                                       request_timeout_seconds=5,
                                       server_class=fake), "server")
        self.assertEqual(made[0][0], ("127.0.0.1", 18090))
        self.assertEqual(made[0][1].timeout, 5.0)
        for host in ("0.0.0.0", "::", "*", "", " 127.0.0.1", "a b", None):
            with self.subTest(host=host), self.assertRaises(ValueError):
                create_server(a, bind_host=host, bind_port=18090,
                              request_timeout_seconds=5, server_class=fake)
        for port in (0, 65536, True, "18090"):
            with self.subTest(port=port), self.assertRaises(ValueError):
                create_server(a, bind_host="127.0.0.1", bind_port=port,
                              request_timeout_seconds=5, server_class=fake)
        for t in (0, -1, float("inf"), float("nan"), True, "5"):
            with self.subTest(t=t), self.assertRaises(ValueError):
                make_handler_class(a, request_timeout_seconds=t)
        with self.assertRaises(ValueError):
            make_handler_class(object(), request_timeout_seconds=5)
        self.assertEqual(len(made), 1)

if __name__ == "__main__":
    unittest.main()
