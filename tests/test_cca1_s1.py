"""CCA-1 S1: ExRT 射影アクセサ _project_daily_ex_rt_map の単体テスト (合成データのみ)。

data/・実データは読まない。各テストには「どの退行で赤になるか」を1行で明記する
(2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ein2_evaluation_inputs import (  # noqa: E402
    _build_synthetic_inventory,
    _make_builder,
)

D = date(2024, 12, 10)
A, B, C = "10010", "10020", "10030"


def _builder(root, **kwargs):
    manifest = _build_synthetic_inventory(root, **kwargs)
    return _make_builder(root, manifest)


def _all_ex_rt(value_by_code):
    return {
        (D.isoformat(), code): {"ExRT": value}
        for code, value in value_by_code.items()
    }


class _TrackingRow(dict):
    """get/__contains__ で触れたキーを記録する行 (他列不参照のスパイ)。"""

    def __init__(self, raw):
        super().__init__(raw)
        self.accessed: set[str] = set()

    def get(self, key, default=None):
        self.accessed.add(key)
        return super().get(key, default)

    def __contains__(self, key):
        self.accessed.add(key)
        return super().__contains__(key)


class TestCca1S1ExRtProjection(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def test_values_normalized_and_null_kept(self):
        # 退行検知: "1"/2 の int 正規化や null=None 保持 (CAなし) を落とすと赤になる
        # CCA-1 S4 以降、int 形式は EIN-1 監査ゲートで invalid になるため、
        # 在庫は正常形式で作り、射影パーサへは行注入で int を渡す
        builder = _builder(
            self.root,
            daily_overrides=_all_ex_rt({A: "1", B: "1", C: None}),
        )
        builder._load_frozen_json = lambda path: [
            {"Date": D.isoformat(), "Code": A, "ExRT": "1"},
            {"Date": D.isoformat(), "Code": B, "ExRT": 2},
            {"Date": D.isoformat(), "Code": C, "ExRT": None},
        ]
        projected = builder._project_daily_ex_rt_map(D)
        self.assertEqual(projected, {A: 1, B: 2, C: None})

    def test_string_three_accepted(self):
        # 退行検知: 未観測の "3" を推測で拒否する fail-closed 過剰で赤になる
        builder = _builder(
            self.root,
            daily_overrides=_all_ex_rt({A: "3", B: "1", C: None}),
        )
        self.assertEqual(builder._project_daily_ex_rt_map(D)[A], 3)

    def test_invalid_values_rejected(self):
        # 退行検知: "0"/"4"/float/bool/空文字を黙って通す fail-open で赤になる
        # CCA-1 S4 以降、不正形式は EIN-1 監査ゲートでも止まるため、在庫は
        # 正常形式で作り、射影パーサへは行注入で不正値を渡す (ゲートと別層)
        for bad in ("0", "4", 1.5, True, "", 0, 4):
            with self.subTest(bad=bad):
                builder = _builder(
                    self.root / f"case{abs(hash((str(bad), type(bad).__name__)))}",
                    daily_overrides=_all_ex_rt({A: "1", B: "1", C: None}),
                )
                builder._load_frozen_json = lambda path, bad=bad: [
                    {"Date": D.isoformat(), "Code": A, "ExRT": bad},
                    {"Date": D.isoformat(), "Code": B, "ExRT": "1"},
                    {"Date": D.isoformat(), "Code": C, "ExRT": None},
                ]
                with self.assertRaises(ValueError):
                    builder._project_daily_ex_rt_map(D)

    def test_missing_column_rejected(self):
        # 退行検知: ExRT 列欠落を null (CAなし) と推測で埋めると赤になる
        # (S2 以降の合成行は ExRT 列を常備するため、列無し行を直接注入する)
        builder = _builder(
            self.root,
            daily_overrides=_all_ex_rt({A: "1", B: None, C: None}),
        )
        rows = [
            {"Date": D.isoformat(), "Code": A},
            {"Date": D.isoformat(), "Code": B},
            {"Date": D.isoformat(), "Code": C},
        ]
        builder._load_frozen_json = lambda path: rows
        with self.assertRaises(ValueError):
            builder._project_daily_ex_rt_map(D)

    def test_absent_row_distinguished_from_null(self):
        # 退行検知: 行不在 (欠損) を None で埋め Null と混同すると赤になる
        builder = _builder(
            self.root,
            daily_overrides=_all_ex_rt({A: "1", B: None, C: None}),
        )
        rows = [
            {"Date": D.isoformat(), "Code": A, "ExRT": "1"},
            {"Date": D.isoformat(), "Code": B, "ExRT": None},
        ]
        builder._load_frozen_json = lambda path: rows
        projected = builder._project_daily_ex_rt_map(D)
        self.assertEqual(projected, {A: 1, B: None})
        self.assertNotIn(C, projected)

    def test_only_three_columns_accessed(self):
        # 退行検知: 射影が O/H/L/C/Vo/AdjFactor 等の他列へ依存すると赤になる
        builder = _builder(
            self.root,
            daily_overrides=_all_ex_rt({A: "1", B: None, C: "2"}),
        )
        rows = [
            _TrackingRow({"Date": D.isoformat(), "Code": A, "ExRT": "1",
                          "O": 1, "H": 1, "L": 1, "C": 1, "Vo": 1,
                          "AdjFactor": 9, "UL": "1", "LL": "1"}),
            _TrackingRow({"Date": D.isoformat(), "Code": B, "ExRT": None,
                          "O": 1, "AdjFactor": 9}),
            _TrackingRow({"Date": D.isoformat(), "Code": C, "ExRT": "2",
                          "O": 1, "AdjFactor": 9}),
        ]
        builder._load_frozen_json = lambda path: rows
        projected = builder._project_daily_ex_rt_map(D)
        self.assertEqual(projected, {A: 1, B: None, C: 2})
        for row in rows:
            self.assertLessEqual(row.accessed, {"Date", "Code", "ExRT"})

    def test_cache_returns_copy(self):
        # 退行検知: キャッシュ dict をそのまま返し呼び出し側の変更が汚染すると赤になる
        builder = _builder(
            self.root,
            daily_overrides=_all_ex_rt({A: "1", B: None, C: None}),
        )
        first = builder._project_daily_ex_rt_map(D)
        first[A] = 99
        self.assertEqual(builder._project_daily_ex_rt_map(D)[A], 1)

    def test_date_mismatch_rejected(self):
        # 退行検知: 別日の行を当日分として取り込む未来/過去参照で赤になる
        builder = _builder(
            self.root,
            daily_overrides=_all_ex_rt({A: "1", B: None, C: None}),
        )
        rows = [
            {"Date": "2024-12-11", "Code": A, "ExRT": "1"},
            {"Date": D.isoformat(), "Code": B, "ExRT": None},
            {"Date": D.isoformat(), "Code": C, "ExRT": None},
        ]
        builder._load_frozen_json = lambda path: rows
        with self.assertRaises(ValueError):
            builder._project_daily_ex_rt_map(D)


if __name__ == "__main__":
    unittest.main()
