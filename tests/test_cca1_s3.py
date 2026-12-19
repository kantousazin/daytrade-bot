"""CCA-1 S3: DayInput.ex_rt_by_code＋CA-1欄分類＋EIN-3受け渡しの単体テスト (合成データのみ)。

裁定 `~/workspace/daytrade-bot-cca1-adjudication-20261219/response.md` D5/D6。
data/・実データは読まない。各テストには「どの退行で赤になるか」を1行で明記する。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ca1_causal_audit import _A, _B, _avail, _jst, _s2_day  # noqa: E402
from test_ein3_official_day_input import _build, _call, _inject  # noqa: E402
from daytrade_bot.ca1_causal_audit import truncate_day_causal  # noqa: E402
from daytrade_bot.replay import DayInput  # noqa: E402


class TestDayInputField(unittest.TestCase):
    def test_default_is_empty(self):
        # 退行: 既定が空でなくなり従来の手作り DayInput の挙動が変わると赤
        day = _s2_day()
        self.assertEqual(dict(day.ex_rt_by_code), {})


class TestCa1Classification(unittest.TestCase):
    def test_truncate_retains_ex_rt(self):
        # 退行: ex_rt_by_code が未分類で切断が止まる、または切断で落ちると赤
        day = replace(_s2_day(), ex_rt_by_code={_A: 1, _B: None})
        cut = truncate_day_causal(day, _jst(9, 30), rvol_available_at=_avail())
        self.assertEqual(dict(cut.ex_rt_by_code), {_A: 1, _B: None})
        self.assertEqual(dict(day.ex_rt_by_code), {_A: 1, _B: None})


class TestEin3Handoff(unittest.TestCase):
    def test_official_path_passes_ex_rt(self):
        # 退行: EIN-3 が ex_rt を DayInput へ渡さなくなると赤
        with tempfile.TemporaryDirectory() as td:
            inputs, window = _build(Path(td))
            out, _calls = _call(inputs, window, Path(td))
            self.assertIsInstance(out, DayInput, f"rejected: {out!r}")
            self.assertEqual(dict(out.ex_rt_by_code), dict(inputs.ex_rt))

    def test_coverage_rejected_before_io(self):
        # 退行: ex_rt の欠落・余剰・不正値が分足アクセス前に止まらなくなると赤
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            inputs, window = _build(root)
            some = sorted(inputs.ex_rt)[0]
            cases = {
                "missing": {c: v for c, v in inputs.ex_rt.items() if c != some},
                "extra": {**inputs.ex_rt, "99990": None},
                "zero": {**inputs.ex_rt, some: 0},
                "bool": {**inputs.ex_rt, some: True},
                "str": {**inputs.ex_rt, some: "1"},
            }
            for name, bad in cases.items():
                with self.subTest(case=name):
                    out, calls = _call(_inject(inputs, ex_rt=bad), window, root)
                    self.assertIsInstance(out, ValueError, f"not rejected: {out!r}")
                    self.assertRegex(str(out), "ex_rt")
                    self.assertEqual(calls, [], "minute file accessed before validation")


if __name__ == "__main__":
    unittest.main()
