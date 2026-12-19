"""EIN-5②: ci/oos_cli.py (実データ用OOS CLIの土台) の単体テスト。

合成データ・一時ディレクトリのみ。実在の data/ には触らない。
ci/ はパッケージでないので importlib で読み込む (test_ein3_official_runner と同方式)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import argparse
import ast
import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

CLI_PATH = ROOT / "ci" / "oos_cli.py"
_spec = importlib.util.spec_from_file_location("oos_cli", CLI_PATH)
cli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(cli)

DIGEST = "a" * 64


def _run_main(argv):
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(argv)
    return code, out.getvalue(), err.getvalue()


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as f:
        for r in records:
            f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")


class TestStatusEmptyRoot(unittest.TestCase):
    def test_status_returns_canonical_paths_and_creates_nothing(self):
        # 退行検知: 正規パス以外を返す／status の構築・読み取りで data/ やファイルを作ると赤。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            st = cli.ledger_status(str(root))
            self.assertEqual(st["project_root"], str(root))
            self.assertEqual(st["trial_ledger_path"],
                             str(root / "data" / "trial_ledger.jsonl"))
            self.assertEqual(st["oos_vault_path"],
                             str(root / "data" / "oos_vault.jsonl"))
            self.assertEqual(st["trial_records"], 0)
            self.assertEqual(st["oos_opens_total"], 0)
            self.assertFalse((root / "data").exists())
            self.assertEqual(list(root.iterdir()), [])

    def test_main_status_prints_json_and_creates_nothing(self):
        # 退行検知: main status が JSON を出さない／0 以外を返す／ファイルを作ると赤。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            code, out, _ = _run_main(["status", "--project-root", str(root)])
            self.assertEqual(code, 0)
            self.assertEqual(json.loads(out), cli.ledger_status(str(root)))
            self.assertFalse((root / "data").exists())

    def test_non_normalized_root_resolves_to_same_pair(self):
        # 退行検知: パス表記 (..) の違いで別の台帳・金庫の組になる (カウンタ実質リセット) と赤。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "sub").mkdir()
            a = cli.ledger_status(str(root))
            b = cli.ledger_status(str(root / "sub" / ".."))
            self.assertEqual(a, b)


class TestRejectsNonAbsoluteRoot(unittest.TestCase):
    def test_resolve_canonical_ledgers_rejects(self):
        # 退行検知: 相対・空・None を独自に緩めて cwd 依存の組を開くと赤。
        for bad in ("data", ".", "", "   ", None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    cli.resolve_canonical_ledgers(bad)
                with self.assertRaises(ValueError):
                    cli.ledger_status(bad)

    def test_main_returns_2_on_relative_or_empty(self):
        # 退行検知: main が相対・空パスを受理する／ValueError を 2 + stderr にしないと赤。
        for bad in ("data", ".", ""):
            with self.subTest(bad=bad):
                code, out, err = _run_main(["status", "--project-root", bad])
                self.assertEqual(code, 2)
                self.assertEqual(out, "")
                self.assertIn("oos_cli: error:", err)

    def test_main_requires_project_root(self):
        # 退行検知: --project-root 省略時 (None) に既定パスへ黙って落ちると赤。
        with self.assertRaises(SystemExit) as cm:
            _run_main(["status"])
        self.assertEqual(cm.exception.code, 2)


class TestNoPathOverrideArguments(unittest.TestCase):
    def test_vault_and_ledger_overrides_are_rejected(self):
        # 退行検知: --vault／--ledger 等のパス上書き引数が受理されると赤。
        with tempfile.TemporaryDirectory() as td:
            root = str(Path(td).resolve())
            for extra in (["--vault", "/tmp/x"], ["--ledger", "/tmp/x"],
                          ["--ledger-path", "/tmp/x"],
                          ["--vault-path", "/tmp/x"]):
                with self.subTest(extra=extra):
                    with self.assertRaises(SystemExit) as cm:
                        _run_main(["status", "--project-root", root, *extra])
                    self.assertEqual(cm.exception.code, 2)

    def test_parser_argument_inventory_is_fixed(self):
        # 退行検知: --project-root 以外の引数 (パス受け取りを含む) やサブコマンドが増えると赤。
        parser = cli.build_parser()
        top_opts, subparsers = set(), None
        for act in parser._actions:
            if isinstance(act, argparse._SubParsersAction):
                subparsers = act
            else:
                top_opts.update(act.option_strings or [act.dest])
        self.assertEqual(top_opts, {"-h", "--help"})
        self.assertIsNotNone(subparsers)
        self.assertEqual(set(subparsers.choices), {"status"})
        status_opts = set()
        for act in subparsers.choices["status"]._actions:
            # 位置引数も dest で数え、増えたら赤にする。
            status_opts.update(act.option_strings or [act.dest])
        self.assertEqual(status_opts, {"-h", "--help", "--project-root"})


class TestStatusCountsSyntheticLedgers(unittest.TestCase):
    def test_counts_match_synthetic_files_and_files_untouched(self):
        # 退行検知: 件数が台帳・金庫の内容と食い違う／status が台帳・金庫を書き換えると赤。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            ledger_path = root / "data" / "trial_ledger.jsonl"
            vault_path = root / "data" / "oos_vault.jsonl"
            unseal = {"kind": "oos_unseal", "dataset_digest": DIGEST,
                      "strategy_family": "orb", "open_index_total": 1,
                      "open_index_family": 1}
            _write_jsonl(ledger_path, [
                {"kind": "candidate_eval", "dataset_digest": DIGEST,
                 "counted": True, "stage": 1, "outcome": "completed"},
                {"kind": "candidate_eval", "dataset_digest": DIGEST,
                 "counted": True, "stage": 2, "outcome": "completed"},
                dict(unseal),
            ])
            _write_jsonl(vault_path, [dict(unseal)])
            before = (ledger_path.read_bytes(), vault_path.read_bytes())
            st = cli.ledger_status(str(root))
            self.assertEqual(st["trial_records"], 3)
            self.assertEqual(st["oos_opens_total"], 1)
            self.assertEqual(
                (ledger_path.read_bytes(), vault_path.read_bytes()), before)
            self.assertEqual(sorted(p.name for p in (root / "data").iterdir()),
                             ["oos_vault.jsonl", "trial_ledger.jsonl"])

    def test_oos_total_sums_across_digests(self):
        # 退行検知: 金庫の開封合計が digest 1種だけの件数になる／非 oos_unseal 行を数えると赤。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            _write_jsonl(root / "data" / "oos_vault.jsonl", [
                {"kind": "oos_unseal", "dataset_digest": DIGEST,
                 "strategy_family": "orb"},
                {"kind": "oos_unseal", "dataset_digest": "b" * 64,
                 "strategy_family": "orb"},
                {"kind": "oos_unseal", "dataset_digest": DIGEST,
                 "strategy_family": "natr"},
                {"kind": "other", "dataset_digest": DIGEST},
            ])
            st = cli.ledger_status(str(root))
            self.assertEqual(st["oos_opens_total"], 3)
            self.assertEqual(st["trial_records"], 0)
            self.assertFalse((root / "data" / "trial_ledger.jsonl").exists())

    def test_corrupt_vault_fails_closed(self):
        # 退行検知: 壊れた金庫 (末尾改行欠落) を黙って読み飛ばすと赤 (main は 2)。
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            vault_path = root / "data" / "oos_vault.jsonl"
            vault_path.parent.mkdir()
            vault_path.write_text('{"kind": "oos_unseal"}', encoding="utf-8")
            with self.assertRaises(ValueError):
                cli.ledger_status(str(root))
            code, _, err = _run_main(["status", "--project-root", str(root)])
            self.assertEqual(code, 2)
            self.assertIn("oos_cli: error:", err)


class TestNoOosOpeningPath(unittest.TestCase):
    FORBIDDEN = {"open_and_run_oos", "open_and_run_oos_full",
                 "open_and_run_oos_full_with_sp3",
                 "open_and_run_oos_full_with_diagnostics",
                 "_open", "_open_oos_record"}

    def test_cli_source_has_no_opening_references(self):
        # 退行検知: CLI が開封系関数 (open_and_run_oos*／_open) を import・参照・呼び出しすると赤。
        tree = ast.parse(CLI_PATH.read_text(encoding="utf-8"))
        hits = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute):
                name = node.attr
            elif isinstance(node, ast.Name):
                name = node.id
            elif isinstance(node, ast.alias):
                name = node.name
            else:
                continue
            if name in self.FORBIDDEN or name.startswith("open_and_run"):
                hits.append(name)
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
