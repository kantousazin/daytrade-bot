"""Regression tests for shadow gateway path normalization."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from daytrade_bot.p4_mode_guard import ExecutionMode, gateway_guard

class TestGatewayHardening(unittest.TestCase):
    def _call(self, mode, method, path):
        calls=[]
        def downstream():
            calls.append(1); return 200, {"ok": True}
        return gateway_guard(mode, method, path, downstream), calls

    def test_variants_blocked(self):
        # Regression: query/fragment/encoding/backslash/case/trailing variants must not leak shadow orders.
        paths=["/kabusapi/sendorder?x=1","/kabusapi/sendorder#x","/kabusapi/%73endorder","/kabusapi%2Fsendorder",r"\kabusapi\sendorder","/KABUSAPI/SENDORDER","/kabusapi/sendorder/","/kabusapi/%2573endorder"]
        for p in paths:
            with self.subTest(p=p):
                r,calls=self._call(ExecutionMode.SHADOW_PAPER,"POST",p)
                self.assertEqual(r.status,403); self.assertEqual(calls,[])

    def test_any_method_and_extra_segment_blocked(self):
        # Regression: alternate methods or segments after sendorder/cancelorder must not bypass the block.
        for method,path in [("GET","/kabusapi/sendorder"),("DELETE","/kabusapi/sendorder"),("POST","/kabusapi/sendorder/extra"),("PUT","/kabusapi/cancelorder/extra"),("POST","/kabusapi/cancelorder?x=1")]:
            with self.subTest(method=method,path=path):
                r,calls=self._call(ExecutionMode.SHADOW_PAPER,method,path)
                self.assertEqual(r.status,403); self.assertEqual(calls,[])

    def test_malformed_fails_closed(self):
        # Regression: malformed method/path must never be forwarded downstream.
        for method,path in [("","/kabusapi/orders"),("GE T","/kabusapi/orders"),(None,"/kabusapi/orders"),("GET",""),("GET","/"),("GET",None),("GET","/kabusapi/or ders"),("GET","/kabusapi/orders%00")]:
            calls=[]
            with self.subTest(method=method,path=path), self.assertRaises(ValueError):
                gateway_guard(ExecutionMode.SHADOW_PAPER,method,path,lambda: calls.append(1) or (200,{}))
            self.assertEqual(calls,[])

    def test_shadow_read_and_live_pass(self):
        # Regression: hardening must not block shadow reads or well-formed LIVE requests.
        r,calls=self._call(ExecutionMode.SHADOW_PAPER,"GET","/kabusapi/orders?product=1")
        self.assertEqual((r.status,len(calls)),(200,1))
        r,calls=self._call(ExecutionMode.LIVE,"POST","/kabusapi/sendorder")
        self.assertEqual((r.status,len(calls)),(200,1))

if __name__=="__main__":
    unittest.main()
