import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.dep1_deployment_manifest import (
    build_deployment_manifest, verify_deployment)


class TestDep1DeploymentManifest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.write("pkg/__init__.py", "")
        self.write("pkg/core.py", "import json\nVALUE = 1\n")
        self.write("pkg/app.py", "from .core import VALUE\n")
        self.paths = ["pkg/__init__.py", "pkg/core.py", "pkg/app.py"]

    def tearDown(self):
        self.tmp.cleanup()

    def write(self, relative, text):
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text if isinstance(text, bytes) else text.encode())

    def test_same_bytes_and_any_input_order_give_same_hash(self):
        # 退行: 列挙順で版ハッシュが変わると同じ配置が不一致になる
        first = build_deployment_manifest(self.root, self.paths)
        second = build_deployment_manifest(self.root, reversed(self.paths))
        self.assertEqual(first, second)
        verify_deployment(self.root, first)

    def test_missing_extra_and_bytecode_cache_are_rejected(self):
        # 退行: 余剰コードや古いバイトコード入りの展開先を合格させる
        manifest = build_deployment_manifest(self.root, self.paths)
        self.write("pkg/__pycache__/core.pyc", b"cache")
        with self.assertRaisesRegex(ValueError, "file set mismatch"):
            verify_deployment(self.root, manifest)
        (self.root / "pkg/__pycache__/core.pyc").unlink()
        (self.root / "pkg/app.py").unlink()
        with self.assertRaisesRegex(ValueError, "file set mismatch"):
            verify_deployment(self.root, manifest)

    def test_changed_bytes_are_rejected(self):
        # 退行: 同じファイル名のまま中身だけ差し替わった配置を通す
        manifest = build_deployment_manifest(self.root, self.paths)
        self.write("pkg/core.py", "import json\nVALUE = 2\n")
        with self.assertRaisesRegex(ValueError, "bytes do not match"):
            verify_deployment(self.root, manifest)

    def test_bom_and_crlf_are_rejected(self):
        # 退行: 転送時の符号化・改行変換を版の同一性へ黙って混ぜる
        for data in (b"\xef\xbb\xbfVALUE = 1\n", b"VALUE = 1\r\n"):
            with self.subTest(data=data):
                self.write("pkg/core.py", data)
                with self.assertRaises(ValueError):
                    build_deployment_manifest(self.root, self.paths)

    def test_external_and_undeployed_imports_are_rejected(self):
        # 退行: 実機環境依存の外部依存や配置漏れモジュールを持ち込む
        for text in ("import requests\n", "from .missing import x\n",
                     "from other import x\n"):
            with self.subTest(text=text):
                self.write("pkg/app.py", text)
                with self.assertRaisesRegex(ValueError, "outside deployment"):
                    build_deployment_manifest(self.root, self.paths)

    def test_unsafe_duplicate_and_empty_path_sets_are_rejected(self):
        # 退行: 配置ルート外のファイルや重複をマニフェストへ入れる
        for paths in ([], ["../x.py"], ["/x.py"], ["pkg\\core.py"],
                      ["pkg/core.py", "pkg/core.py"], ["pkg/core.txt"]):
            with self.subTest(paths=paths):
                with self.assertRaises(ValueError):
                    build_deployment_manifest(self.root, paths)


if __name__ == "__main__":
    unittest.main()
