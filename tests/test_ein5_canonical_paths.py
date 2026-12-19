"""EIN-5② 先行整備: 正規の (試行台帳, OOS金庫) パス入口のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
一時ディレクトリのみを使い、実データ・実台帳・実金庫には触れない。
"""
from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.g1_runner import (  # noqa: E402
    OOS_VAULT_RELATIVE_PATH, OosVault, canonical_oos_ledgers,
    default_oos_vault_path,
)
from daytrade_bot.trial_ledger import (  # noqa: E402
    TRIAL_LEDGER_RELATIVE_PATH, TrialLedger,
)


class CanonicalVaultPathTest(unittest.TestCase):
    def test_relative_path_constant(self):
        # 退行検知: 金庫の正規相対パスが data/oos_vault.jsonl から変わる・絶対化すると赤。
        self.assertEqual(OOS_VAULT_RELATIVE_PATH, Path("data/oos_vault.jsonl"))
        self.assertFalse(OOS_VAULT_RELATIVE_PATH.is_absolute())
        self.assertNotEqual(OOS_VAULT_RELATIVE_PATH, TRIAL_LEDGER_RELATIVE_PATH)

    def test_default_oos_vault_path_and_for_project(self):
        # 退行検知: default_oos_vault_path／OosVault.for_project が root 配下の正規パスを返さなくなる、または構築時にファイルを作ると赤。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            expected = root / "data" / "oos_vault.jsonl"
            self.assertEqual(default_oos_vault_path(root), expected)
            vault = OosVault.for_project(root)
            self.assertIsInstance(vault, OosVault)
            self.assertEqual(vault.ledger_path, expected)
            self.assertFalse((root / "data").exists())

    def test_default_oos_vault_path_rejects_empty(self):
        # 退行検知: default_oos_vault_path が None／空文字列／空白を黙って cwd 基準に解決すると赤。
        for bad in (None, "", "   "):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    default_oos_vault_path(bad)
                with self.assertRaises(ValueError):
                    OosVault.for_project(bad)


class CanonicalOosLedgersTest(unittest.TestCase):
    def test_returns_canonical_pair_without_creating_files(self):
        # 退行検知: 組が resolved root 配下の正規2パスでない・両者が同一パス・構築だけでファイルやディレクトリを作ると赤。
        with tempfile.TemporaryDirectory() as tmp:
            resolved = Path(tmp).resolve()
            ledger, vault = canonical_oos_ledgers(Path(tmp))
            self.assertIsInstance(ledger, TrialLedger)
            self.assertIsInstance(vault, OosVault)
            self.assertEqual(ledger.ledger_path,
                             resolved / "data" / "trial_ledger.jsonl")
            self.assertEqual(vault.ledger_path,
                             resolved / "data" / "oos_vault.jsonl")
            self.assertNotEqual(ledger.ledger_path, vault.ledger_path)
            self.assertFalse(ledger.ledger_path.exists())
            self.assertFalse(vault.ledger_path.exists())
            self.assertFalse((resolved / "data").exists())

    def test_root_is_resolved(self):
        # 退行検知: 絶対パス中の ".." 等を resolve() せずに使い、表記違いで別パスの組を返すと赤。
        with tempfile.TemporaryDirectory() as tmp:
            resolved = Path(tmp).resolve()
            (resolved / "sub").mkdir()
            noisy = Path(tmp) / "sub" / ".."
            ledger, vault = canonical_oos_ledgers(noisy)
            self.assertEqual(ledger.ledger_path,
                             resolved / TRIAL_LEDGER_RELATIVE_PATH)
            self.assertEqual(vault.ledger_path,
                             resolved / OOS_VAULT_RELATIVE_PATH)

    def test_same_pair_regardless_of_cwd(self):
        # 退行検知: 同じ絶対 project_root でも cwd によって返る組が変わる (cwd 依存の解決が混入する) と赤。
        original_cwd = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp).resolve()
            root = base / "project"
            cwd_a = base / "elsewhere_a"
            cwd_b = base / "elsewhere_b" / "nested"
            root.mkdir()
            cwd_a.mkdir()
            cwd_b.mkdir(parents=True)
            try:
                os.chdir(cwd_a)
                ledger_a, vault_a = canonical_oos_ledgers(root)
                os.chdir(cwd_b)
                ledger_b, vault_b = canonical_oos_ledgers(root)
            finally:
                os.chdir(original_cwd)
            self.assertEqual(ledger_a.ledger_path, ledger_b.ledger_path)
            self.assertEqual(vault_a.ledger_path, vault_b.ledger_path)
            self.assertEqual(ledger_a.ledger_path,
                             root / TRIAL_LEDGER_RELATIVE_PATH)
            self.assertEqual(vault_a.ledger_path,
                             root / OOS_VAULT_RELATIVE_PATH)
            self.assertFalse((cwd_a / "data").exists())
            self.assertFalse((cwd_b / "data").exists())
        self.assertEqual(os.getcwd(), original_cwd)

    def test_rejects_none_empty_and_relative(self):
        # 退行検知: None／空文字列／相対パス (Path("")・Path(".") を含む) を cwd 基準で受け入れ、fail-closed で拒否しなくなると赤。
        bad_inputs = (None, "", "   ", "relative/root", ".",
                      Path(""), Path("."), Path("relative/root"),
                      Path("..") / "x")
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    canonical_oos_ledgers(bad)

    def test_rejects_non_path_types(self):
        # 退行検知: 文字列・パス以外 (int・bytes) が ValueError 以外 (TypeError 等) で落ちる、または通ると赤。
        for bad in (123, b"/tmp/x"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    canonical_oos_ledgers(bad)


if __name__ == "__main__":
    unittest.main()
