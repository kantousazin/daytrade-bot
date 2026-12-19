"""PLM-2 S6 封印検査の実効化 (許可リスト方式)。各テストに退行検知を1行明記。

裁定 (~/workspace/daytrade-bot-plm2-adjudication2-20261219/response.md MAJOR-3):
src/ と ci/ の全 .py を走査し、封印トークンの出現箇所 (ファイル:完全修飾名)
を許可表と双方向照合する (許可外出現も、許可表の陳腐化も赤)。同居関数は
回数まで完全一致。run_historical_replay 内のロック変数は許可メソッド呼び
出しとしてのみ使える。ASTで捕まらない汎用読み出しはフラグ反転不変テスト
(単一価格バーなし・4通り) で補う。件数上限テストは廃止。
"""
from __future__ import annotations

import ast
import sys
import unittest
from collections import Counter
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCAN_ROOTS = (ROOT / "src" / "daytrade_bot", ROOT / "ci")

TOKENS = {
    "limit_flags_by_code", "limit_prices_by_code", "limit_flags_table",
    "limit_flags_tables_by_date", "build_limit_flags_table",
    "_project_daily_limit_flags_map", "flags_from_days",
    "derive_execution_limit_prices", "_ExecutionLimitLock",
}

# 許可表: (相対ファイル, 完全修飾名) -> None (専用関数は回数不問・トークン
# 集合は完全一致) または {トークン: 回数} (同居関数は回数まで完全一致)
ALLOW: dict[tuple[str, str], set[str] | dict[str, int]] = {
    ("src/daytrade_bot/ca1_causal_audit.py", "<module>"): {"derive_execution_limit_prices","limit_flags_by_code","limit_prices_by_code"},
    ("src/daytrade_bot/ca1_causal_audit.py", "truncate_day_causal"): {
        "derive_execution_limit_prices": 1, "limit_flags_by_code": 2,
        "limit_prices_by_code": 1},
    ("src/daytrade_bot/ein2_evaluation_inputs.py",
     "Ein2EvaluationInputBuilder"): {"_project_daily_limit_flags_map","build_limit_flags_table"},
    ("src/daytrade_bot/ein2_evaluation_inputs.py",
     "Ein2EvaluationInputBuilder.build_limit_flags_table"): {"_project_daily_limit_flags_map"},
    ("src/daytrade_bot/ein3_official_day_input.py",
     "_validate_limit_flags_table"): {"limit_flags_table"},
    ("src/daytrade_bot/ein3_official_day_input.py",
     "build_official_day_input"): {
        "limit_flags_by_code": 5, "limit_flags_table": 3},
    ("src/daytrade_bot/plm3_price_limit_diagnostics.py", "<module>"): {"flags_from_days"},
    ("src/daytrade_bot/plm3_price_limit_diagnostics.py",
     "flags_from_days"): {"limit_flags_by_code"},
    ("src/daytrade_bot/plm3_price_limit_diagnostics.py",
     "run_stage1_sweep_with_plm3"): {"flags_from_days": 1},
    ("src/daytrade_bot/replay.py", "<module>"): {"_ExecutionLimitLock","derive_execution_limit_prices"},
    ("src/daytrade_bot/replay.py", "DayInput"): {"limit_flags_by_code","limit_prices_by_code"},
    ("src/daytrade_bot/replay.py", "_ExecutionLimitLock.__init__"): {"derive_execution_limit_prices","limit_flags_by_code"},
    ("src/daytrade_bot/replay.py", "_limit_flag_diagnostics"): {"derive_execution_limit_prices","limit_flags_by_code"},
    ("src/daytrade_bot/replay.py", "_validate_limit_flags_values"): {"limit_flags_by_code"},
    ("src/daytrade_bot/replay.py", "_validate_limit_prices_values"): {"limit_flags_by_code","limit_prices_by_code"},
    ("src/daytrade_bot/replay.py", "derive_execution_limit_prices"): {"limit_flags_by_code","limit_prices_by_code"},
    ("src/daytrade_bot/replay.py", "run_historical_replay"): {"_ExecutionLimitLock"},
    ("src/daytrade_bot/replay.py", "validate_limit_flags_coverage"): {"limit_flags_by_code"},
    ("ci/ein3_official_runner.py", "_replay_verified_inputs"): {
        "limit_flags_table": 1, "limit_flags_tables_by_date": 6},
    ("ci/ein3_official_runner.py", "_validate_limit_flags_tables_by_date"): {"limit_flags_tables_by_date"},
    ("ci/ein3_official_runner.py", "run_official_replay"): {
        "limit_flags_tables_by_date": 3},
    ("ci/ein3_official_runner.py", "run_official_replay_sequential"): {
        "limit_flags_tables_by_date": 3},
}

# 許可表へ誤って足してはならないモジュール (実在も同時に確認する)
FORBIDDEN_MODULES = [
    "strategy_orb", "price_limit_guard", "imp1_filter", "natr_filter",
    "portfolio_heat", "risk_gate", "universe", "pit_universe",
    "subuniverse_selector", "range_window", "sc1_alpha_stop", "g1_runner",
    "intraday_breadth", "sector_cluster",
]
FORBIDDEN_REPLAY_FUNCTIONS = [
    "_opening_range", "heat_reject_reason", "lock_sizing_from_is",
]


def scan_source(text: str) -> Counter:
    """ソース文字列から (完全修飾名, トークン) の出現回数を数える。"""
    tree = ast.parse(text)
    occ: Counter = Counter()

    def token_of(node) -> str | None:
        name = None
        if isinstance(node, ast.Attribute):
            name = node.attr
        elif isinstance(node, ast.Name):
            name = node.id
        elif isinstance(node, ast.keyword):
            name = node.arg
        elif isinstance(node, ast.arg):
            name = node.arg
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef,
                               ast.ClassDef)):
            name = node.name
        elif isinstance(node, ast.alias):
            name = node.name.split(".")[-1]
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            name = node.value
        return name if name in TOKENS else None

    def visit(node, stack):
        tok = token_of(node)
        if tok is not None:
            occ[(".".join(stack) if stack else "<module>", tok)] += 1
        ns = stack + ([node.name] if isinstance(
            node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
            else [])
        for child in ast.iter_child_nodes(node):
            visit(child, ns)

    visit(tree, [])
    return occ


def scan_tree() -> dict[str, Counter]:
    out: dict[str, Counter] = {}
    for root in SCAN_ROOTS:
        for path in sorted(root.rglob("*.py")):
            rel = path.relative_to(ROOT).as_posix()
            out[rel] = scan_source(path.read_text())
    return out


def check_allowlist(scanned: dict[str, Counter]) -> list[str]:
    """許可表との双方向照合。違反文字列のリストを返す (空=合格)。"""
    violations: list[str] = []
    seen: set[tuple[str, str]] = set()
    for rel, occ in scanned.items():
        by_qual: dict[str, Counter] = {}
        for (qual, tok), n in occ.items():
            by_qual.setdefault(qual, Counter())[tok] = n
        for qual, counts in by_qual.items():
            key = (rel, qual)
            seen.add(key)
            if key not in ALLOW:
                violations.append(f"unlisted occurrence: {rel}:{qual} "
                                  f"{dict(counts)}")
                continue
            expected = ALLOW[key]
            if isinstance(expected, set):
                if set(counts) != expected:
                    violations.append(f"token set mismatch: {rel}:{qual} "
                                      f"{sorted(counts)} != {sorted(expected)}")
                continue  # 専用関数は回数不問・トークン集合は完全一致
            if dict(counts) != expected:
                violations.append(f"count mismatch: {rel}:{qual} "
                                  f"{dict(counts)} != {expected}")
    for key in ALLOW:
        if key not in seen:
            violations.append(f"stale allowlist entry: {key[0]}:{key[1]}")
    return violations


class TestSealAstAllowlist(unittest.TestCase):
    def test_tree_matches_allowlist_both_ways(self):
        # 退行: 許可外の封印参照追加/許可表の陳腐化を見逃すと赤
        self.assertEqual(check_allowlist(scan_tree()), [])

    def test_forbidden_modules_exist_and_stay_clean(self):
        # 退行: 禁止モジュール一覧が実在しない名前で形骸化/参照混入すると赤
        scanned = scan_tree()
        src = ROOT / "src" / "daytrade_bot"
        for stem in FORBIDDEN_MODULES:
            self.assertTrue((src / f"{stem}.py").exists(), stem)
        u2 = sorted(p.name for p in src.glob("ucap2_*.py"))
        self.assertTrue(u2, "ucap2_* must exist")
        for rel, occ in scanned.items():
            stem = Path(rel).stem
            if stem in FORBIDDEN_MODULES or stem.startswith("ucap2_"):
                self.assertEqual(sum(occ.values()), 0, rel)

    def test_forbidden_replay_functions_exist_and_stay_clean(self):
        # 退行: replayの意思決定関数が封印参照を持ち込むと赤
        text = (ROOT / "src/daytrade_bot/replay.py").read_text()
        tree = ast.parse(text)
        names = {n.name for n in ast.walk(tree)
                 if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
        scanned = scan_tree()["src/daytrade_bot/replay.py"]
        for fname in FORBIDDEN_REPLAY_FUNCTIONS:
            self.assertIn(fname, names)
            toks = [t for (q, t) in scanned if q == fname]
            self.assertEqual(toks, [], fname)

    def test_plm3_import_only_from_itself(self):
        # 退行: plm3診断モジュールを他モジュールがimportし合否へ接続すると赤
        for root in SCAN_ROOTS:
            for path in sorted(root.rglob("*.py")):
                if path.name == "plm3_price_limit_diagnostics.py":
                    continue
                tree = ast.parse(path.read_text())
                for node in ast.walk(tree):
                    mods = []
                    if isinstance(node, ast.Import):
                        mods = [a.name for a in node.names]
                    elif isinstance(node, ast.ImportFrom):
                        mods = [node.module or ""]
                    for m in mods:
                        self.assertNotIn("plm3_price_limit_diagnostics", m,
                                         str(path))

    def test_lock_variable_only_used_via_allowed_methods(self):
        # 退行: run_historical_replayがロックを許可メソッド以外で使うと赤
        text = (ROOT / "src/daytrade_bot/replay.py").read_text()
        tree = ast.parse(text)
        func = next(n for n in ast.walk(tree)
                    if isinstance(n, ast.FunctionDef)
                    and n.name == "run_historical_replay")
        parents = {}
        for node in ast.walk(func):
            for child in ast.iter_child_nodes(node):
                parents[child] = node
        var = None
        for node in ast.walk(func):
            if (isinstance(node, ast.Assign)
                    and isinstance(node.value, ast.Call)
                    and isinstance(node.value.func, ast.Name)
                    and node.value.func.id == "_ExecutionLimitLock"):
                var = node.targets[0].id
        self.assertIsNotNone(var)
        counts: Counter = Counter()
        for node in ast.walk(func):
            if isinstance(node, ast.Name) and node.id == var:
                parent = parents.get(node)
                if isinstance(parent, ast.Attribute) and parent.value is node:
                    counts[parent.attr] += 1
                elif isinstance(parent, ast.Assign) and node in parent.targets:
                    pass  # 生成代入の代入先のみ許可
                else:
                    self.fail(f"lock variable used outside allowed methods: "
                              f"line {node.lineno}")
        self.assertEqual(dict(counts),
                         {"is_up_locked": 1, "is_down_locked": 3})


class TestSealDetectionPower(unittest.TestCase):
    def test_synthetic_violation_in_decision_function_detected(self):
        # 退行: 意思決定関数への封印参照追加を検査が検知できないと赤
        src = ("def heat_reject_reason(day):\n"
               "    return day.limit_flags_by_code\n")
        scanned = {"src/daytrade_bot/replay.py": scan_source(src)}
        self.assertTrue(check_allowlist(scanned))

    def test_synthetic_getattr_string_reference_detected(self):
        # 退行: getattr文字列経由の封印参照を検査が検知できないと赤
        src = ("def sneaky(day):\n"
               "    return getattr(day, 'limit_prices_by_code')\n")
        scanned = {"src/daytrade_bot/replay.py": scan_source(src)}
        self.assertTrue(check_allowlist(scanned))

    def test_synthetic_exact_count_mismatch_detected(self):
        # 退行: 同居関数の封印参照回数の増減を検査が検知できないと赤
        src = ("def build_official_day_input(limit_flags_table=None):\n"
               "    return limit_flags_table\n")
        scanned = {"src/daytrade_bot/ein3_official_day_input.py":
                   scan_source(src)}
        violations = check_allowlist(scanned)
        self.assertTrue(any("count mismatch" in v for v in violations),
                        violations)


JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
CODE = "11111"


def _bar(hh, mm, o, h, l, c, v=100):
    return MinuteBar(ts=datetime.combine(DAY1, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def _day(flags):
    bars = []
    base = datetime.combine(DAY1, time(9, 0), tzinfo=JST)
    for i in range(15):  # 単一価格バーなし (open/high/low/close は全て相異なる)
        bars.append(MinuteBar(ts=base + timedelta(minutes=i),
                              open=Decimal("1000"), high=Decimal("1010"),
                              low=Decimal("990"), close=Decimal("1005"),
                              volume=100))
    bars += [_bar(9, 15, 1015, 1025, 1012, 1020, 200),
             _bar(9, 16, 1030, 1035, 1028, 1032),
             _bar(15, 20, 1040, 1042, 1038, 1040)]
    return DayInput(trading_date=DAY1, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")},
                    limit_flags_by_code=flags)


def _run(day):
    return run_historical_replay(
        [day],
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None))


class TestFlagFlipInvariance(unittest.TestCase):
    def test_flag_flip_invariance_without_single_price_bars(self):
        # 退行: 単一価格バーなしの日でフラグ反転が意思決定/執行を変えると赤
        base = _run(_day({CODE: (0, 0)}))
        self.assertEqual(len(base.trades), 1)  # 検証が空振りでないこと
        for flags in [(0, 1), (1, 0), (1, 1)]:
            res = _run(_day({CODE: flags}))
            self.assertEqual(res.trades, base.trades, flags)
            self.assertEqual(res.events, base.events, flags)
            self.assertEqual(dict(res.rejected_counts),
                             dict(base.rejected_counts), flags)
            self.assertEqual(res.subuniverse_shortage_days,
                             base.subuniverse_shortage_days, flags)


if __name__ == "__main__":
    unittest.main()
