"""Thin gateway HTTP adapter tests (no sockets, injected transport)."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from daytrade_bot.p4_mode_guard import ExecutionMode
from daytrade_bot.thin_gateway import ThinGateway
from daytrade_bot.thin_gateway_http_adapter import ThinGatewayHttpAdapter

class TestAdapter(unittest.TestCase):
    def _adapter(self, mode=ExecutionMode.SHADOW_PAPER, reply=(200, {"X-A":"1"}, b"ok!"), max_body=16):
        calls=[]
        def transport(req):
            calls.append(req)
            if isinstance(reply, Exception): raise reply
            return reply
        gw=ThinGateway(mode,18080,transport=transport,max_body_bytes=max_body)
        return ThinGatewayHttpAdapter(gw,max_body_bytes=max_body),calls

    def test_read_exact_body_and_response_framing(self):
        # Regression: declared bytes only are relayed; framing uses actual length + close.
        a,calls=self._adapter(); reads=[]
        r=a.handle("POST","/kabusapi/register",[("Content-Length","2"),("X-API-KEY","t")],
                   lambda n:(reads.append(n),b"{}")[1])
        self.assertEqual((reads,calls[0].body,r.status,r.body),([2],b"{}",200,b"ok!"))
        self.assertIn(("Content-Length","3"),r.headers); self.assertIn(("Connection","close"),r.headers)

    def test_shadow_order_still_blocked(self):
        # Regression: adapter must not bypass P-4 shadow blocking.
        a,calls=self._adapter()
        r=a.handle("POST","/kabusapi/sendorder",[("Content-Length","2")],lambda n:b"{}")
        self.assertEqual(r.status,403); self.assertEqual(calls,[])

    def test_duplicate_chunked_and_bad_length_no_downstream(self):
        # Regression: smuggling-prone headers fail closed before relay.
        a,calls=self._adapter()
        cases=[[("X-A","1"),("x-a","2")],[("Transfer-Encoding","chunked")],
               [("Content-Length","-1")],[("Content-Length","1.5")],[("Content-Length","")],
               [("Content-Length","+2")],[("Content-Length","2, 2")]]
        for h in cases:
            with self.subTest(h=h): self.assertEqual(a.handle("GET","/kabusapi/orders",h,lambda n:b"").status,400)
        self.assertEqual(calls,[])

    def test_oversize_413_without_reading(self):
        # Regression: oversize declared body must not be read into memory or relayed.
        a,calls=self._adapter(max_body=4); reads=[]
        r=a.handle("POST","/kabusapi/register",[("Content-Length","5")],lambda n:reads.append(n) or b"")
        self.assertEqual((r.status,reads,calls),(413,[],[]))

    def test_short_or_long_body_400(self):
        # Regression: truncated/overlong reads must not be relayed as if complete.
        a,calls=self._adapter()
        for body in (b"{",b"{}x","{}"):
            with self.subTest(body=body):
                self.assertEqual(a.handle("POST","/kabusapi/register",[("Content-Length","2")],lambda n,b=body:b).status,400)
        self.assertEqual(calls,[])

    def test_malformed_path_400_and_transport_error_propagates_once(self):
        # Regression: bad path is 400; uncertain transport failure is never retried/hidden.
        a,calls=self._adapter()
        self.assertEqual(a.handle("GET","http://evil/orders",[],lambda n:b"").status,400)
        self.assertEqual(calls,[])
        a2,calls2=self._adapter(mode=ExecutionMode.LIVE,reply=TimeoutError("x"))
        with self.assertRaises(TimeoutError):
            a2.handle("POST","/kabusapi/sendorder",[("Content-Length","2")],lambda n:b"{}")
        self.assertEqual(len(calls2),1)

    def test_head_suppresses_body_keeps_length_and_no_body_no_read(self):
        # Regression: HEAD keeps Content-Length without body; absent length reads nothing.
        a,_=self._adapter(); reads=[]
        r=a.handle("HEAD","/kabusapi/orders",[],lambda n:reads.append(n) or b"")
        self.assertEqual((r.body,reads),(b"",[])); self.assertIn(("Content-Length","3"),r.headers)

if __name__=="__main__": unittest.main()
