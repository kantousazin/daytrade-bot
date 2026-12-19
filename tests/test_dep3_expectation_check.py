import json, sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.dep3_expectation_check import ExpectedGateway, check_gateway
from daytrade_bot.dep2_gateway_self_report import SELF_REPORT_PATH
from daytrade_bot.p4_mode_guard import ExecutionMode as M

H = "a" * 64
def exp(**kw):
    d = dict(deployment_set_hash=H, vm_mode=M.SHADOW_PAPER, phase=1,
             upstream_port=18081, max_body_bytes=1000,
             request_timeout_seconds=5.0, upstream_timeout_seconds=3.0,
             vm_timeout_seconds=10.0, vm_python_version=(3, 12, 3))
    d.update(kw); return ExpectedGateway(**d)
def body(**kw):
    d = dict(boot_id="boot-1", deployment_set_hash=H, max_body_bytes=1000,
             mode="SHADOW_PAPER", python_version=[3, 12, 10],
             request_timeout_seconds=5.0, upstream_port=18081,
             upstream_timeout_seconds=3.0)
    d.update(kw); return json.dumps(d).encode()
def fetch_of(b, status=200, calls=None):
    def f(method, path):
        if calls is not None: calls.append((method, path))
        return status, b
    return f

class Dep3(unittest.TestCase):
    def test_ok_patch_diff_and_only_one_get(self):
        # 退行検知: 照合が発注系プローブを足す/パッチ差で落とす
        calls = []
        r = check_gateway(exp(), fetch_of(body(), calls=calls))
        self.assertTrue(r.ok); self.assertEqual(r.python_patch_difference, 7)
        self.assertEqual(calls, [("GET", SELF_REPORT_PATH)])
    def test_all_mode_combinations(self):
        # 退行検知: 片側LIVEやフェーズ0-1の両側LIVEを通す
        for vm, gw, phase, ok in [
                (M.SHADOW_PAPER, "SHADOW_PAPER", 1, True),
                (M.SHADOW_PAPER, "LIVE", 1, False),
                (M.LIVE, "SHADOW_PAPER", 1, False),
                (M.LIVE, "LIVE", 0, False), (M.LIVE, "LIVE", 1, False),
                (M.SHADOW_PAPER, "LIVE", 2, False),
                (M.LIVE, "SHADOW_PAPER", 2, False)]:
            r = check_gateway(exp(vm_mode=vm, phase=phase), fetch_of(body(mode=gw)))
            self.assertEqual(r.ok, ok, (vm, gw, phase, r))
    def test_each_field_mismatch(self):
        cases = [dict(deployment_set_hash="b"*64), dict(upstream_port=18080),
                 dict(max_body_bytes=999), dict(request_timeout_seconds=4.0),
                 dict(upstream_timeout_seconds=2.0),
                 dict(python_version=[3, 11, 9])]
        for c in cases:
            self.assertFalse(check_gateway(exp(), fetch_of(body(**c))).ok, c)
    def test_vm_timeout_must_be_longer(self):
        r = check_gateway(exp(vm_timeout_seconds=3.0), fetch_of(body()))
        self.assertIn("vm_timeout_not_longer_than_upstream", r.reasons)
    def test_transport_and_bad_responses_fail_closed(self):
        def boom(m, p): raise OSError("x")
        self.assertFalse(check_gateway(exp(), boom).ok)
        for b, s in [(body(), 500), (b"not json", 200), (b"{}", 200),
                     (body(extra=1), 200), (body(upstream_port=True), 200),
                     (body(mode="UNKNOWN"), 200), (body(boot_id="../x"), 200)]:
            self.assertFalse(check_gateway(exp(), fetch_of(b, s)).ok)
    def test_expected_requires_explicit_valid_values(self):
        for kw in [dict(phase=4), dict(vm_timeout_seconds=0),
                   dict(deployment_set_hash="x"), dict(vm_python_version=(3, 12))]:
            with self.assertRaises(ValueError): exp(**kw)
if __name__ == "__main__": unittest.main()
