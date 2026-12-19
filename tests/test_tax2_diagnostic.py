"""TAX-2 非接続診断の境界固定。実口座・実発注・実データには触れない。"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import textwrap
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot.tax2_diagnostic import (  # noqa: E402
    DATA_COST_DEDUCTION_NOTE, ROUNDING_NOTE, TaxDiagnosticConfig,
    TaxPnlEntry, build_tax_diagnostic)

D = Decimal
TARGET = "tax2_diagnostic"
TAX2_PATH = ROOT / "src" / "daytrade_bot" / "tax2_diagnostic.py"


def mentions_tax2(source):
    """Import名・ImportFromのmodule/alias名・文字列定数に対象名があれば真。

    文字列定数も見るため importlib.import_module / __import__ 等の動的
    import の文字列も拾う（文字列を組み立てて隠す形までは検知しない）。
    """
    tree = ast.parse(source)
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""] + [a.name for a in node.names]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            names = [node.value]
        if any(TARGET in name for name in names):
            return True
    return False


def tax2_offenders():
    """ROOT/src と ROOT/ci 配下を再帰走査し、検知したファイルの相対パス。"""
    offenders = []
    for base in (ROOT / "src", ROOT / "ci"):
        for path in sorted(base.rglob("*.py")):
            if path.resolve() == TAX2_PATH.resolve():
                continue
            if mentions_tax2(path.read_text(encoding="utf-8")):
                offenders.append(str(path.relative_to(ROOT)))
    return offenders


# 有無比較用の固定スクリプト。mode は argv[1]（"present"/"blocked"）。
# 出力は結果だけの決定論的JSON1行で、mode 名など mode 依存値は含めない。
# G1 入力は tests/test_tax1_threshold_freeze.py の g1() と同じ固定値で、
# 開封記録は手作りの Mapping（実OOS開封ではない）。
PRESENCE_SCRIPT = textwrap.dedent('''
    import importlib
    import json
    import sys

    mode = sys.argv[1]
    BLOCKED = "daytrade_bot.tax2_diagnostic"

    class _BlockTax2:
        def find_spec(self, name, path=None, target=None):
            if name == BLOCKED or name.startswith(BLOCKED + "."):
                raise ImportError("blocked for presence test: " + name)
            return None

    if mode == "blocked":
        sys.meta_path.insert(0, _BlockTax2())
        try:
            importlib.import_module(BLOCKED)
        except ImportError:
            pass
        else:
            sys.exit("tax2_diagnostic import was not blocked")
        if BLOCKED in sys.modules:
            sys.exit("tax2_diagnostic leaked into sys.modules")
    elif mode == "present":
        importlib.import_module(BLOCKED)
    else:
        sys.exit("unknown mode: " + mode)

    from datetime import datetime, timedelta
    from decimal import Decimal as D

    from daytrade_bot.g1_runner import LayerMetrics, evaluate_g1
    from daytrade_bot.stage_diagnostics import (
        FeatureRequirement, filter_ranked_candidates)
    from daytrade_bot.strategy_orb import MinuteBar

    def metrics(**kw):
        v = dict(round_trips=150, net_profit=D("1"), profit_factor=D("1.25"),
                 max_drawdown=D("79999"), win_rate=D("0.5"),
                 ambiguous_ratio=D("0.15"), trimmed_net_profit=D("1"),
                 top_symbol_contribution=D("0.2"),
                 net_excluding_top3_days=D("1"))
        v.update(kw)
        return LayerMetrics(**v)

    report = evaluate_g1(
        capital_c2=D("1000000"), oos=metrics(),
        oos_cost2x=metrics(profit_factor=D("1.10")),
        sensitivity=None,
        oos_open_record={
            "kind": "oos_unseal", "strategy_family": "orb",
            "open_index_total": 1, "open_index_family": 1,
            "opened_at": "2026-12-16T00:00:00+09:00",
            "dataset_digest": "a" * 64, "aux_dataset_digest": "b" * 64,
            "rolls_digest": "c" * 64,
            "evaluator_hash": "e", "rule_spec_hash": "r",
            "candidate_id": None},
        evaluator_hash="e", rule_spec_hash="r",
        dataset_digest="a" * 64, aux_dataset_digest="b" * 64,
        rolls_digest="c" * 64)

    def bars(n):
        t0 = datetime(2026, 1, 5, 9, 0)
        return [MinuteBar(t0 + timedelta(minutes=i), D("100"), D("101"),
                          D("99"), D("100"), 1000) for i in range(n)]

    kept, excluded = filter_ranked_candidates(
        ["11111", "22222", "33333"],
        {"11111": bars(3), "22222": bars(1), "33333": bars(2)},
        [FeatureRequirement("opening_range", 2)])

    print(json.dumps({
        "g1": report.to_dict(),
        "ranking": {"kept": list(kept), "excluded": dict(excluded)},
    }, sort_keys=True, ensure_ascii=False, default=str))
''')


def run_presence_script(mode):
    env = dict(os.environ)
    env["PYTHONPATH"] = str(ROOT / "src")
    return subprocess.run(
        [sys.executable, "-c", PRESENCE_SCRIPT, mode], cwd=str(ROOT),
        env=env, capture_output=True, text=True, timeout=120)


def entry(year, pnl, segment="oos", month=6):
    return TaxPnlEntry(date(year, month, 15), segment, D(pnl))


class TestTax2Diagnostic(unittest.TestCase):
    def test_profit_and_loss_years_and_data_cost(self):
        # 退行: 赤字年に課税する、勝ち分だけへ課税する、データ費を落とすと赤
        report = build_tax_diagnostic(
            [entry(2025, "120000"), entry(2025, "-20000", month=7),
             entry(2026, "-50000")], data_cost_months=2)
        self.assertEqual([y.tax_yen for y in report.years],
                         [D("20315.00000"), D("0")])
        self.assertEqual(report.after_tax_pnl_yen, D("29685.00000"))
        self.assertEqual(report.data_cost_yen, D("14300"))
        self.assertEqual(report.final_take_home_yen, D("15385.00000"))
        self.assertEqual(report.warnings, ())

    def test_year_crossing_has_no_carryover(self):
        # 退行: 前年損失を翌年利益へ繰り越して税を減らすと赤
        report = build_tax_diagnostic(
            [entry(2025, "-50000"), entry(2026, "100000")],
            data_cost_months=0)
        self.assertEqual(report.tax_yen, D("20315.00000"))

    def test_segment_approximation_is_separate_from_main_tax(self):
        # 退行: 区画独立近似を主指標の暦年通算税額へ混ぜると赤
        report = build_tax_diagnostic(
            [entry(2026, "100000", "is"), entry(2026, "-100000", "oos")],
            data_cost_months=0)
        self.assertEqual(report.tax_yen, D("0"))
        self.assertEqual(
            {s.segment_id: s.approximate_tax_yen
             for s in report.segment_approximations},
            {"is": D("20315.00000"), "oos": D("0")})
        self.assertTrue(any("実税額ではない" in n for n in report.notes))

    def test_2027_loss_still_warns_and_config_cost_is_used(self):
        # 退行: 2027年以降の未確認警告を黒字時だけにする、費用設定を無視すると赤
        report = build_tax_diagnostic(
            [entry(2027, "-1")], data_cost_months=3,
            config=TaxDiagnosticConfig(D("100")))
        self.assertEqual(len(report.warnings), 1)
        self.assertIn("未確認", report.warnings[0])
        self.assertFalse(report.years[0].rate_confirmed)
        self.assertEqual(report.final_take_home_yen, D("-301"))

    def test_unconfirmed_old_year_and_bad_inputs_fail_closed(self):
        # 退行: 未確認年・非有限値・月数不正を推測して通すと赤
        with self.assertRaises(ValueError):
            entry(2023, "1")
        with self.assertRaises(ValueError):
            TaxPnlEntry(date(2026, 1, 1), "oos", D("NaN"))
        with self.assertRaises(ValueError):
            build_tax_diagnostic([], data_cost_months=-1)

    def test_notes_disclose_rounding_and_data_cost_deduction(self):
        # 退行: 無丸め近似の注記・データ費用を課税所得から控除しない注記を
        # 既定 notes から落とすと赤
        report = build_tax_diagnostic([entry(2026, "1")], data_cost_months=1)
        self.assertIn(ROUNDING_NOTE, report.notes)
        self.assertIn(DATA_COST_DEDUCTION_NOTE, report.notes)
        self.assertIn("丸め", ROUNDING_NOTE)
        self.assertIn("控除していない", DATA_COST_DEDUCTION_NOTE)

    def test_no_source_module_imports_tax_diagnostic(self):
        # 退行: src/ 配下（再帰）・ci/ 配下のどこかから税診断を import
        # （相対・パッケージ経由・動的文字列を含む）すると赤
        self.assertEqual(tax2_offenders(), [])

    def test_detector_catches_import_forms(self):
        # 退行: 検知器が from-import の alias 名・動的 import 文字列を
        # 見逃す、または無関係な import を誤検知すると赤
        caught = [
            "from . import tax2_diagnostic",
            "from daytrade_bot import tax2_diagnostic",
            "from .tax2_diagnostic import build_tax_diagnostic",
            "import daytrade_bot.tax2_diagnostic",
            'import importlib; '
            'importlib.import_module("daytrade_bot.tax2_diagnostic")',
            '__import__("daytrade_bot.tax2_diagnostic")',
        ]
        for snippet in caught:
            with self.subTest(snippet=snippet):
                self.assertTrue(mentions_tax2(snippet))
        clean = [
            "from . import g1_runner",
            "import daytrade_bot.g1_runner",
            'label = "tax diagnostic report"',
        ]
        for snippet in clean:
            with self.subTest(snippet=snippet):
                self.assertFalse(mentions_tax2(snippet))

    def test_g1_and_ranking_unchanged_with_or_without_tax_module(self):
        # 退行: G1判定または候補ランキング除外の結果が tax2_diagnostic の
        # import 可否で変わる（税診断へ依存・接続する）と赤
        # このテストが示すのは「固定入力の evaluate_g1 判定と
        # filter_ranked_candidates の除外結果が tax2_diagnostic の有無で
        # 不変」までである。他経路・他入力を含む全経路の非接続は、
        # test_no_source_module_imports_tax_diagnostic の静的走査と合わせて
        # 担保するもので、本テスト単独の証明ではない。
        results = {}
        for mode in ("present", "blocked"):
            proc = run_presence_script(mode)
            self.assertEqual(proc.returncode, 0,
                             f"{mode} failed:\n{proc.stderr}")
            results[mode] = proc.stdout
        self.assertTrue(results["present"].strip())
        self.assertEqual(results["present"], results["blocked"])


if __name__ == "__main__":
    unittest.main()
