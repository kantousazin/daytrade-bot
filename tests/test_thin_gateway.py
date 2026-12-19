"""Thin gateway relay core tests (injected transport, no network)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from daytrade_bot.p4_mode_guard import ExecutionMode
from daytrade_bot.thin_gateway import ThinGateway


class TestThinGateway(unittest.TestCase):
    def _gw(self, mode=ExecutionMode.SHADOW_PAPER, port=18080, reply=(200, {}, b"ok"), max_body=1024):
        calls = []
        def transport(req):
            calls.append(req)
            if isinstance(reply, Exception):
                raise reply
            return reply
        return ThinGateway(mode, port, transport=transport, max_body_bytes=max_body), calls

    def test_read_relayed_to_fixed_localhost_port(self):
        # Regression: relay must target only fixed localhost + chosen kabu port, query intact.
        gw, calls = self._gw(port=18081)
        r = gw.relay("GET", "/kabusapi/board/7203@1?addinfo=true")
        self.assertEqual((r.status, r.body, r.downstream_called), (200, b"ok", True))
        self.assertEqual((calls[0].host, calls[0].port), ("localhost", 18081))
        self.assertEqual(calls[0].path, "/kabusapi/board/7203@1?addinfo=true")

    def test_shadow_order_blocked_without_transport(self):
        # Regression: shadow orders (incl. encoded) must never reach transport.
        gw, calls = self._gw()
        for m, p in [("POST", "/kabusapi/sendorder"), ("PUT", "/kabusapi/%63ancelorder")]:
            r = gw.relay(m, p, body=b"{}")
            self.assertEqual((r.status, r.downstream_called), (403, False))
        self.assertEqual(calls, [])

    def test_bad_port_and_config_refused(self):
        # Regression: arbitrary upstream ports / invented defaults must be refused.
        for port in (80, 18082, True, "18080"):
            with self.subTest(port=port), self.assertRaises(ValueError):
                ThinGateway(ExecutionMode.SHADOW_PAPER, port, transport=lambda r: (200, {}, b""), max_body_bytes=10)
        with self.assertRaises(ValueError):
            ThinGateway(ExecutionMode.SHADOW_PAPER, 18080, transport=lambda r: (200, {}, b""), max_body_bytes=0)

    def test_absolute_and_malformed_paths_refused(self):
        # Regression: absolute/protocol-relative/fragment paths must not be relayed (SSRF/smuggling).
        gw, calls = self._gw()
        for p in ("http://evil/kabusapi/orders", "//evil/orders", "/kabusapi/orders#x",
                  "kabusapi/orders", "/kabusapi/or ders", "/kabusapi/orders\r\nX: y", ""):
            with self.subTest(p=p), self.assertRaises(ValueError):
                gw.relay("GET", p)
        self.assertEqual(calls, [])

    def test_headers_hop_by_hop_stripped_and_injection_refused(self):
        # Regression: Host/Content-Length must not be forwarded; CRLF/duplicate headers fail closed.
        gw, calls = self._gw(reply=(200, {"Content-Length": "999", "X-A": "1"}, b"ok"))
        r = gw.relay("GET", "/kabusapi/orders", {"Host": "evil", "Content-Length": "5", "X-API-KEY": "t"})
        self.assertEqual(dict(calls[0].headers), {"X-API-KEY": "t"})
        self.assertEqual(dict(r.headers), {"X-A": "1"})
        for h in ({"X-A": "1\r\nInjected: 2"}, {"X-A": "1", "x-a": "2"}, {"Bad Name": "1"}):
            with self.subTest(h=h), self.assertRaises(ValueError):
                gw.relay("GET", "/kabusapi/orders", h)
        self.assertEqual(len(calls), 1)

    def test_transport_called_once_and_exception_propagates(self):
        # Regression: uncertain transport failure must never be retried by the gateway.
        gw, calls = self._gw(mode=ExecutionMode.LIVE, reply=TimeoutError("x"))
        with self.assertRaises(TimeoutError):
            gw.relay("POST", "/kabusapi/sendorder", body=b"{}")
        self.assertEqual(len(calls), 1)

    def test_body_limits_and_bad_upstream(self):
        # Regression: oversize request/response and malformed upstream status fail closed.
        gw, calls = self._gw(max_body=4)
        with self.assertRaises(ValueError):
            gw.relay("POST", "/kabusapi/register", body=b"12345")
        self.assertEqual(calls, [])
        gw2, _ = self._gw(reply=(200, {}, b"12345"), max_body=4)
        with self.assertRaises(ValueError):
            gw2.relay("GET", "/kabusapi/orders")
        gw3, _ = self._gw(reply=(999, {}, b""))
        with self.assertRaises(ValueError):
            gw3.relay("GET", "/kabusapi/orders")


if __name__ == "__main__":
    unittest.main()
