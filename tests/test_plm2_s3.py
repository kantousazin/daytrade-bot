"""PLM-2 S3: UL/LL 封印表の供給経路 (EIN-2列射影→EIN-3受け渡し→ランナー被覆) の単体テスト (合成データのみ)。

data/・実データは読まない。各テストには「どの退行で赤になるか」を1行で明記する
(2026-11-11 ルール)。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ein2_evaluation_inputs import (  # noqa: E402
    _TRADING_DAYS_ISO,
    _build_synthetic_inventory,
    _make_builder,
    _make_window,
)
from test_ein3_official_day_input import _build, _expected  # noqa: E402
from test_ein3_official_runner import (  # noqa: E402
    LOCKED,
    MATH_CFG,
    _bars_flat_only,
    _build_days,
    _digests,
    _patch_load_day,
    formal_engine_cfg,
)
import importlib.util  # noqa: E402

from daytrade_bot.ein3_official_day_input import build_official_day_input  # noqa: E402
from daytrade_bot.replay import DayInput, validate_limit_flags_coverage  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ein3_official_runner_s3", ROOT / "ci" / "ein3_official_runner.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

D = date(2024, 12, 10)
D1, D2 = date(2024, 12, 10), date(2024, 12, 11)
A, B, C = "10010", "10020", "10030"
PMAX = Decimal("5000")


def _builder(root, **inventory_kwargs):
    manifest = _build_synthetic_inventory(root, **inventory_kwargs)
    union = tuple(json.loads(
        (root / "data/pit_universe.json").read_text(encoding="utf-8")
    )["union_codes"])
    window = _make_window(union)
    return _make_builder(root, manifest, minute_window=window)


class TestEin2LimitFlagsTable(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_table_projects_only_ul_ll(self):
        # 退行検知: 射影が他列 (OHLCV) へ依存したり "1"/0 の受理を落とすと赤になる
        builder = _builder(
            self.root,
            daily_overrides={
                (D.isoformat(), A): {"UL": "1", "LL": "0"},
                (D.isoformat(), B): {"UL": 0, "LL": 1},
                (D.isoformat(), C): {"UL": "0", "LL": "0"},
            },
        )
        table = builder.build_limit_flags_table(D, (A, B, C))
        self.assertEqual(table, {A: (1, 0), B: (0, 1), C: (0, 0)})

    def test_invalid_flag_value_rejected(self):
        # 退行検知: 値域外フラグ ("2") を黙って通す fail-open で赤になる
        builder = _builder(
            self.root,
            daily_overrides={
                (D.isoformat(), A): {"UL": "2", "LL": "0"},
                (D.isoformat(), B): {"UL": "0", "LL": "0"},
                (D.isoformat(), C): {"UL": "0", "LL": "0"},
            },
        )
        with self.assertRaises(ValueError):
            builder.build_limit_flags_table(D, (A, B, C))

    def test_missing_columns_rejected(self):
        # 退行検知: UL/LL 列欠落行を (0,0) と推測で埋めると赤になる
        builder = _builder(self.root)  # 合成行には UL/LL 列が無い
        with self.assertRaises(ValueError):
            builder.build_limit_flags_table(D, (A, B, C))

    def test_absent_row_only_for_untradable(self):
        # 退行検知: 行不在を一律に対象外へ落とす/一律に止める退行で赤になる
        builder = _builder(
            self.root,
            codes_roll2=(A, B),
            master_absent={"2024-12-13": {C}},
            daily_absent={
                day: {C} for day in _TRADING_DAYS_ISO if day >= D.isoformat()
            },
            daily_overrides={
                (D.isoformat(), A): {"UL": "1", "LL": "0"},
                (D.isoformat(), B): {"UL": "0", "LL": "0"},
            },
        )
        table = builder.build_limit_flags_table(D, (A, B, C), untradable_codes=(C,))
        self.assertEqual(table, {A: (1, 0), B: (0, 0)})
        with self.assertRaises(ValueError):
            builder.build_limit_flags_table(D, (A, B, C))


class TestEin3LimitFlagsPassThrough(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _call_with_table(self, inputs, window, table):
        calls = []

        def spy(_cache, code, d):
            calls.append((code, d))
            from test_ein2_evaluation_inputs import _make_bars
            return _make_bars(d)

        with patch("daytrade_bot.evaluation_window.load_day", side_effect=spy):
            try:
                out = build_official_day_input(
                    inputs, window=window, cache_dir=self.root, pmax=PMAX,
                    expected_digests=_expected(inputs), limit_flags_table=table)
            except ValueError as exc:
                return exc, calls
        return out, calls

    def test_table_reaches_day_input(self):
        # 退行検知: アダプタが封印表を DayInput へ渡し忘れると赤になる
        inputs, window = _build(self.root)
        registered = tuple(inputs.subuniverse.registered)
        table = {c: (0, 0) for c in registered}
        table[registered[0]] = (1, 0)
        out, _calls = self._call_with_table(inputs, window, table)
        self.assertIsInstance(out, DayInput)
        self.assertEqual(dict(out.limit_flags_by_code), table)

    def test_missing_key_rejected_before_io(self):
        # 退行検知: 被覆欠落を分足読込後に回す/素通しする退行で赤になる
        inputs, window = _build(self.root)
        registered = tuple(inputs.subuniverse.registered)
        table = {c: (0, 0) for c in registered[1:]}
        out, calls = self._call_with_table(inputs, window, table)
        self.assertIsInstance(out, ValueError)
        self.assertEqual(calls, [])

    def test_bad_value_rejected_before_io(self):
        # 退行検知: bool や 2 をフラグ値として受理する退行で赤になる
        inputs, window = _build(self.root)
        registered = tuple(inputs.subuniverse.registered)
        for bad in ((True, 0), (2, 0), (0, "1")):
            table = {c: (0, 0) for c in registered}
            table[registered[0]] = bad
            out, calls = self._call_with_table(inputs, window, table)
            self.assertIsInstance(out, ValueError, f"bad={bad!r}")
            self.assertEqual(calls, [])


class TestRunnerLimitFlags(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def _run(self, tables):
        inputs_seq, window = _build_days(self.root, (D1, D2), _bars_flat_only)
        expected = _digests(inputs_seq[0])
        with _patch_load_day(_bars_flat_only):
            return runner.run_official_replay(
                inputs_seq, window=window, cache_dir=self.root, pmax=PMAX,
                expected_digests=expected, engine_cfg=formal_engine_cfg(),
                math_cfg=MATH_CFG, locked=LOCKED,
                limit_flags_tables_by_date=tables)

    def _full_tables(self, inputs_seq=None):
        inputs_seq, _window = _build_days(self.root, (D1, D2), _bars_flat_only)
        return {
            inputs.evaluation_day: {
                c: (0, 0) for c in inputs.subuniverse.registered
            }
            for inputs in inputs_seq
        }

    def test_full_tables_run(self):
        # 退行検知: ランナーが封印表をアダプタへ伝播しない/被覆検証で誤停止すると赤になる
        result = self._run(self._full_tables())
        self.assertIsNotNone(result)

    def test_missing_day_table_rejected(self):
        # 退行検知: 一部日の表欠落を黙って従来挙動へ落とす退行で赤になる
        tables = self._full_tables()
        del tables[D2]
        with self.assertRaises(ValueError):
            self._run(tables)

    def test_missing_code_rejected(self):
        # 退行検知: 表の銘柄欠落が replay まで素通りする退行で赤になる
        tables = self._full_tables()
        tables[D1] = {c: v for c, v in tables[D1].items() if c != A}
        with self.assertRaises(ValueError):
            self._run(tables)


class TestCoverageExempt(unittest.TestCase):
    def test_exempt_codes_relax_coverage_only(self):
        # 退行検知: exempt が値域検証まで免除する/既定で被覆を緩める退行で赤になる
        day = DayInput(
            trading_date=D, bars_by_code={A: [], B: []},
            prev_closes={A: Decimal("1000"), B: Decimal("1000")},
            limit_flags_by_code={A: (0, 0)})
        validate_limit_flags_coverage(day, exempt_codes=(B,))
        with self.assertRaises(ValueError):
            validate_limit_flags_coverage(day)
        bad = DayInput(
            trading_date=D, bars_by_code={A: []},
            prev_closes={A: Decimal("1000")},
            limit_flags_by_code={A: (2, 0)})
        with self.assertRaises(ValueError):
            validate_limit_flags_coverage(bad, exempt_codes=(A,))


if __name__ == "__main__":
    unittest.main()
