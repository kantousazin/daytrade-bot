import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.dep1_deployment_manifest import build_deployment_manifest
from daytrade_bot.dep2_gateway_self_report import (
    SELF_REPORT_PATH, GatewaySelfReport)
from daytrade_bot.p4_mode_guard import ExecutionMode


class TestDep2GatewaySelfReport(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        self.manifest = build_deployment_manifest(self.root, ["app.py"])
        self.kwargs = dict(
            boot_id="boot-20261215-1", mode=ExecutionMode.SHADOW_PAPER,
            upstream_port=18081, max_body_bytes=4096,
            request_timeout_seconds=5, upstream_timeout_seconds=2.5,
            python_version=(3, 12, 7))
        self.report = GatewaySelfReport(self.manifest, **self.kwargs)

    def tearDown(self):
        self.tmp.cleanup()

    def test_exact_get_returns_only_fixed_nonsecret_fields(self):
        # 退行: 秘密・パス・環境値の混入、または照合項目の脱落
        response = self.report.handle("GET", SELF_REPORT_PATH)
        self.assertEqual(response.status, 200)
        self.assertEqual(json.loads(response.body), {
            "boot_id": "boot-20261215-1",
            "deployment_set_hash": self.manifest.set_hash,
            "max_body_bytes": 4096, "mode": "SHADOW_PAPER",
            "python_version": [3, 12, 7],
            "request_timeout_seconds": 5.0, "upstream_port": 18081,
            "upstream_timeout_seconds": 2.5})
        self.assertNotIn(str(self.root).encode(), response.body)

    def test_disk_rewrite_after_startup_does_not_change_report(self):
        # 退行: 要求のたびにディスクを読み直し、稼働中版でない値を申告する
        before = self.report.handle("GET", SELF_REPORT_PATH)
        (self.root / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
        self.assertEqual(self.report.handle("GET", SELF_REPORT_PATH), before)

    def test_namespace_variants_are_rejected_not_relayed(self):
        # 退行: 符号化・大小・ドット区間等の変種が上流中継へ漏れる
        paths = [
            "/__daytrade_gateway__", "/__daytrade_gateway__/other",
            SELF_REPORT_PATH + "/", SELF_REPORT_PATH + "?x=1",
            "/__daytrade_gateway__%2Fself-report",
            "/__daytrade_gateway__%252Fself-report",
            "/__DAYTRADE_GATEWAY__/self-report",
            "/x/../__daytrade_gateway__/self-report",
            "//__daytrade_gateway__//self-report",
            "/__daytrade_gateway__\\self-report",
        ]
        for path in paths:
            with self.subTest(path=path):
                response = self.report.handle("GET", path)
                self.assertIsNotNone(response)
                self.assertEqual(response.status, 404)

    def test_other_methods_on_exact_path_are_rejected(self):
        # 退行: 読み取り専用口へ書込系メソッドを通す、または上流へ回す
        for method in ("POST", "PUT", "DELETE", "HEAD", "get", None):
            with self.subTest(method=method):
                self.assertEqual(
                    self.report.handle(method, SELF_REPORT_PATH).status, 405)

    def test_outside_namespace_is_left_to_existing_relay(self):
        # 退行: 似た接頭辞や通常APIまで自己申告口が横取りする
        for path in ("/orders", "/__daytrade_gateway__x/self-report",
                     "/kabusapi/board/7203@1"):
            with self.subTest(path=path):
                self.assertIsNone(self.report.handle("GET", path))

    def test_invalid_fixed_configuration_is_rejected(self):
        # 退行: 不正な版・向き先・上限・タイムアウトを起動時に固定してしまう
        cases = [
            dict(boot_id=""), dict(boot_id="a/b"), dict(mode="LIVE"),
            dict(upstream_port=18080.0), dict(upstream_port=9999),
            dict(max_body_bytes=0), dict(max_body_bytes=True),
            dict(request_timeout_seconds=float("inf")),
            dict(upstream_timeout_seconds=0),
            dict(python_version=(3, 12)), dict(python_version=(3, 12, True)),
        ]
        for change in cases:
            with self.subTest(change=change):
                with self.assertRaises(ValueError):
                    GatewaySelfReport(
                        self.manifest, **{**self.kwargs, **change})


if __name__ == "__main__":
    unittest.main()
