"""Thin gateway startup wiring tests (fakes only, no real sockets)."""
import io
import sys
from email.message import Message
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from daytrade_bot.thin_gateway_startup import build_gateway_server, run_gateway

ENV = {
    "DAYTRADE_EXECUTION_MODE": "SHADOW_PAPER",
    "DAYTRADE_GATEWAY_BIND_HOST": "127.0.0.1",
    "DAYTRADE_GATEWAY_BIND_PORT": "18090",
    "DAYTRADE_GATEWAY_UPSTREAM_PORT": "18081",
    "DAYTRADE_GATEWAY_MAX_BODY_BYTES": "16",
    "DAYTRADE_GATEWAY_REQUEST_TIMEOUT_SECONDS": "5",
    "DAYTRADE_GATEWAY_UPSTREAM_TIMEOUT_SECONDS": "2.5",
}


class FakeServer:
    def __init__(self, address, handler, behaviour=None):
        self.address, self.handler, self.behaviour = address, handler, behaviour
        self.served = self.closed = 0

    def serve_forever(self):
        self.served += 1
        if self.behaviour is not None:
            raise self.behaviour

    def server_close(self):
        self.closed += 1


class TestStartup(unittest.TestCase):
    def _build(self, env=None, behaviour=None):
        self.factory_calls, self.requests, self.servers = [], [], []

        def factory(*, timeout_seconds, max_body_bytes):
            self.factory_calls.append((timeout_seconds, max_body_bytes))

            def transport(req):
                self.requests.append(req)
                return 200, {}, b"ok"
            return transport

        def server_class(address, handler):
            server = FakeServer(address, handler, behaviour)
            self.servers.append(server)
            return server

        self._factory, self._server_class = factory, server_class
        return build_gateway_server(dict(ENV) if env is None else env,
                                    transport_factory=factory,
                                    server_class=server_class)

    def _request(self, server, method, path, headers=(), body=b""):
        h = server.handler.__new__(server.handler)
        h.command, h.path = method, path
        h.headers = Message()
        for k, v in headers:
            h.headers[k] = v
        h.rfile, h.wfile = io.BytesIO(body), io.BytesIO()
        h._headers_buffer, h.close_connection = [], False
        h.request_version = "HTTP/1.1"
        getattr(h, "do_" + method)()
        return h.wfile.getvalue()

    def test_wiring_shadow_block_and_shared_limits(self):
        # Regression: startup must not bypass P-4 or let layers disagree
        # on mode, upstream port, timeouts, or the single body limit.
        server = self._build()
        self.assertEqual(server.address, ("127.0.0.1", 18090))
        self.assertEqual(server.handler.timeout, 5.0)
        self.assertEqual(self.factory_calls, [(2.5, 16)])
        self.assertEqual((server.served, server.closed), (0, 0))
        out = self._request(server, "POST", "/kabusapi/sendorder",
                            [("Content-Length", "2")], b"{}")
        self.assertTrue(out.startswith(b"HTTP/1.1 403"))
        self.assertEqual(self.requests, [])
        out = self._request(server, "POST", "/kabusapi/register",
                            [("Content-Length", "17")], b"x" * 17)
        self.assertTrue(out.startswith(b"HTTP/1.1 413"))
        self.assertEqual(self.requests, [])
        out = self._request(server, "GET", "/kabusapi/orders")
        self.assertTrue(out.startswith(b"HTTP/1.1 200"))
        self.assertEqual([(r.host, r.port) for r in self.requests],
                         [("localhost", 18081)])

    def test_missing_or_malformed_config_fails_before_server(self):
        # Regression: no production default may silently replace a
        # missing or malformed startup value.
        for key in ENV:
            env = dict(ENV); del env[key]
            with self.subTest(missing=key), self.assertRaises(ValueError):
                self._build(env)
            self.assertEqual(self.servers, [])
        bad = [
            ("DAYTRADE_GATEWAY_BIND_PORT", "18080"),
            ("DAYTRADE_GATEWAY_BIND_PORT", "18081"),
            ("DAYTRADE_GATEWAY_BIND_PORT", "+18090"),
            ("DAYTRADE_GATEWAY_UPSTREAM_PORT", "9999"),
            ("DAYTRADE_GATEWAY_MAX_BODY_BYTES", "0"),
            ("DAYTRADE_GATEWAY_MAX_BODY_BYTES", "16.0"),
            ("DAYTRADE_GATEWAY_REQUEST_TIMEOUT_SECONDS", "inf"),
            ("DAYTRADE_GATEWAY_UPSTREAM_TIMEOUT_SECONDS", "-1"),
            ("DAYTRADE_GATEWAY_BIND_HOST", "0.0.0.0"),
            ("DAYTRADE_GATEWAY_BIND_HOST", " 127.0.0.1"),
            ("DAYTRADE_EXECUTION_MODE", "PAPER"),
        ]
        for key, value in bad:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                self._build(dict(ENV, **{key: value}))
            self.assertEqual(self.servers, [])

    def test_run_interrupt_and_error_close_without_retry(self):
        # Regression: serving happens once; interrupt stops cleanly and
        # other errors propagate, with the server closed either way.
        self._build(behaviour=KeyboardInterrupt())
        run_gateway(dict(ENV), transport_factory=self._factory,
                    server_class=self._server_class)
        self.assertEqual((self.servers[-1].served, self.servers[-1].closed), (1, 1))
        self._build(behaviour=RuntimeError("boom"))
        with self.assertRaises(RuntimeError):
            run_gateway(dict(ENV), transport_factory=self._factory,
                        server_class=self._server_class)
        self.assertEqual((self.servers[-1].served, self.servers[-1].closed), (1, 1))


if __name__ == "__main__":
    unittest.main()
