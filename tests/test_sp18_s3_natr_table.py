"""SP-18 S3: EIN-2 の NATR14 表組み立て (build_natr_table) の単体テスト (合成データのみ)。

合成在庫 (test_ein2_evaluation_inputs のヘルパー) は 2024-12-02〜12-18 の
13営業日しかなく、どの評価日でも prior が15営業日に届かない。正常系は
テスト側で 2024-11-18〜11-29 の10営業日分の日足とカレンダー行を書き足し、
凍結マニフェストを作り直してから使う (ヘルパー本体は変更しない)。
拡張後の 2024-12-09 は prior がちょうど15営業日 (11-18〜12-06) になる。
"""
from __future__ import annotations

import ast
from collections.abc import Callable, Mapping
from datetime import date, datetime
from decimal import Decimal
import inspect
import json
from pathlib import Path
import sys
import tempfile
import textwrap
import unittest
from unittest.mock import patch

_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from daytrade_bot import ein2_evaluation_inputs as ein2_mod
from daytrade_bot.ein1_aux_freeze import build_freeze_manifest
from daytrade_bot.ein2_evaluation_inputs import (
    CausalStage,
    CausalTimestamp,
    Ein2EvaluationInputBuilder,
)
from test_ein2_evaluation_inputs import (
    _TRADING_DAYS,
    _TRADING_DAYS_ISO,
    _build_synthetic_inventory,
    _inject_parsed_json,
    _make_builder,
    _write_json,
)

# 書き足す前置カレンダー (週末は HolDiv='0')。
_EXTRA_CALENDAR: tuple[tuple[str, str], ...] = (
    ("2024-11-18", "1"),
    ("2024-11-19", "1"),
    ("2024-11-20", "1"),
    ("2024-11-21", "1"),
    ("2024-11-22", "1"),
    ("2024-11-23", "0"),
    ("2024-11-24", "0"),
    ("2024-11-25", "1"),
    ("2024-11-26", "1"),
    ("2024-11-27", "1"),
    ("2024-11-28", "1"),
    ("2024-11-29", "1"),
    ("2024-11-30", "0"),
    ("2024-12-01", "0"),
)
_EXTRA_TRADING_DAYS_ISO: tuple[str, ...] = tuple(
    d for d, h in _EXTRA_CALENDAR if h == "1"
)
_FROZEN_AT = "2024-12-19T00:00:00Z"
_CODES: tuple[str, ...] = ("10010", "10020", "10030")
_EVAL_DAY = date(2024, 12, 9)
# 2024-12-09 の直前15営業日 = 11月の10営業日 + 12-02〜12-06。
_EXPECTED_PAST_DAYS: tuple[date, ...] = (
    tuple(date.fromisoformat(d) for d in _EXTRA_TRADING_DAYS_ISO)
    + _TRADING_DAYS[:5]
)


def _expected_flat_natr(idx: int) -> Decimal:
    """合成在庫の手計算 NATR14。

    H=1020+10i, L=990+10i, C=1005+10i が毎日一定なので
    TR = max(H-L=30, |H-C_prev|=15, |L-C_prev|=15) = 30 (14本とも)、
    ATR14 = 30、NATR14 = 30 / C_{d-1} = 30 / (1005+10i)。
    """
    return Decimal(30) / Decimal(1005 + 10 * idx)


def _extend_inventory_back(
    root: Path,
    *,
    absent: Mapping[str, set[str]] | None = None,
    overrides: Mapping[tuple[str, str], Mapping[str, object]] | None = None,
) -> dict:
    """11月の10営業日分のカレンダー行と日足を書き足し、凍結マニフェストを作り直す。"""
    cal_path = root / "data" / "raw" / "markets_calendar.json"
    cal = json.loads(cal_path.read_text(encoding="utf-8"))
    existing = {r["Date"] for r in cal["rows"]}
    prefix = [
        {"Date": d, "HolDiv": h} for d, h in _EXTRA_CALENDAR if d not in existing
    ]
    cal["rows"] = prefix + list(cal["rows"])
    _write_json(cal_path, cal)

    pit = json.loads((root / "data" / "pit_universe.json").read_text(encoding="utf-8"))
    union_codes = list(pit["union_codes"])
    absent_map = absent or {}
    override_map = overrides or {}
    for day_iso in _EXTRA_TRADING_DAYS_ISO:
        rows = []
        for idx, code in enumerate(union_codes):
            if code in absent_map.get(day_iso, set()):
                continue
            row: dict[str, object] = {
                "Date": day_iso,
                "Code": code,
                "O": 1000 + idx * 10,
                "H": 1020 + idx * 10,
                "L": 990 + idx * 10,
                "C": 1005 + idx * 10,
                "Vo": 50000,
                "AdjFactor": 1.0,
            }
            if (day_iso, code) in override_map:
                row.update(override_map[(day_iso, code)])
            rows.append(row)
        _write_json(root / "data" / "raw" / "daily_all" / f"{day_iso}.json", rows)
    return build_freeze_manifest(root, frozen_at=_FROZEN_AT)


def _setup(
    root: Path,
    *,
    extra_absent: Mapping[str, set[str]] | None = None,
    extra_overrides: Mapping[tuple[str, str], Mapping[str, object]] | None = None,
    **inventory_kwargs: object,
) -> tuple[Ein2EvaluationInputBuilder, dict]:
    _build_synthetic_inventory(root, **inventory_kwargs)  # type: ignore[arg-type]
    manifest = _extend_inventory_back(
        root, absent=extra_absent, overrides=extra_overrides
    )
    return _make_builder(root, manifest), manifest


def _rewrite_daily(
    root: Path, day_iso: str, mutate: Callable[[dict], None]
) -> None:
    path = root / "data" / "raw" / "daily_all" / f"{day_iso}.json"
    rows = json.loads(path.read_text(encoding="utf-8"))
    for row in rows:
        mutate(row)
    _write_json(path, rows)


class TestSp18S3NatrTable(unittest.TestCase):
    def test_flat_inventory_matches_hand_computed_natr(self) -> None:
        # 退行検知: TR/ATR の算出・遡り日数 (15営業日)・キー順・available_at の
        # いずれかが崩れる (14日遡り、当日混入、キー集合のずれ、PREOPEN 以外の
        # 時刻付与、日ごとの係数射影の重複/欠落取得) と赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, _ = _setup(Path(tmp))
            orig_project = builder._project_daily_adj_factor_map
            with patch.object(
                builder, "_project_daily_adj_factor_map", side_effect=orig_project
            ) as proj:
                table, past_days, available_at = builder.build_natr_table(
                    evaluation_day=_EVAL_DAY, codes=_CODES
                )
            self.assertEqual(list(table.keys()), list(_CODES))
            for idx, code in enumerate(_CODES):
                self.assertEqual(table[code], _expected_flat_natr(idx), code)
            self.assertEqual(past_days, _EXPECTED_PAST_DAYS)
            self.assertEqual(len(past_days), 15)
            self.assertTrue(all(p < _EVAL_DAY for p in past_days))
            self.assertEqual(list(available_at.keys()), list(_CODES))
            for ts in available_at.values():
                self.assertEqual(ts, CausalTimestamp.preopen(_EVAL_DAY))
                self.assertEqual(ts.stage, CausalStage.PREOPEN)
            # 過去日の係数射影は日ごとにちょうど1回、d より前の日だけ。
            projected_days = [c.args[0] for c in proj.call_args_list]
            self.assertEqual(projected_days, list(_EXPECTED_PAST_DAYS))

            # キー順は引数順に従う (並べ替え・集合化の退行検知)。
            reordered = ("10030", "10010")
            table2, _, avail2 = builder.build_natr_table(
                evaluation_day="2024-12-09", codes=reordered
            )
            self.assertEqual(list(table2.keys()), list(reordered))
            self.assertEqual(list(avail2.keys()), list(reordered))
            self.assertEqual(table2["10030"], _expected_flat_natr(2))
            self.assertEqual(table2["10010"], _expected_flat_natr(0))

    def test_poisoning_evaluation_day_and_later_does_not_change_table(self) -> None:
        # 退行検知: 当日以降の日足 (価格・AdjFactor) を読む経路が入ると、
        # 値が変わるか、当日以降ファイルのロード検知トラップで赤になる
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builder, _ = _setup(root)
            baseline, base_past, _ = builder.build_natr_table(
                evaluation_day=_EVAL_DAY, codes=_CODES
            )

            def poison(row: dict) -> None:
                row.update({"O": 3000, "H": 3300, "L": 2700, "C": 3100,
                            "AdjFactor": 0.5})

            for day_iso in _TRADING_DAYS_ISO:
                if day_iso >= _EVAL_DAY.isoformat():
                    _rewrite_daily(root, day_iso, poison)
            manifest = build_freeze_manifest(root, frozen_at=_FROZEN_AT)
            poisoned_builder = _make_builder(root, manifest)

            orig_loader = ein2_mod._load_json_strict

            def trap(path: Path, raw: bytes | None = None):
                if (
                    path.parent.name == "daily_all"
                    and path.stem >= _EVAL_DAY.isoformat()
                ):
                    raise AssertionError(
                        f"daily file on/after evaluation_day loaded: {path.stem}"
                    )
                return orig_loader(path, raw=raw)

            with patch.object(ein2_mod, "_load_json_strict", side_effect=trap):
                poisoned, poisoned_past, _ = poisoned_builder.build_natr_table(
                    evaluation_day=_EVAL_DAY, codes=_CODES
                )
            self.assertEqual(poisoned, baseline)
            self.assertEqual(poisoned_past, base_past)

    def test_evaluation_day_adj_factor_rewrite_does_not_change_table(self) -> None:
        # 退行検知: compute_cumulative_adj_scale (当日係数を含む) を流用する
        # 退行や当日 AdjFactor 射影を混ぜる退行で、値が変わって赤になる
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            builder, _ = _setup(root)
            baseline, _, _ = builder.build_natr_table(
                evaluation_day=_EVAL_DAY, codes=_CODES
            )

            def set_adj(row: dict) -> None:
                row["AdjFactor"] = 2.0

            _rewrite_daily(root, _EVAL_DAY.isoformat(), set_adj)
            manifest = build_freeze_manifest(root, frozen_at=_FROZEN_AT)
            rewritten_builder = _make_builder(root, manifest)
            # 書き換えが実際に効いていることの確認 (当日係数を含む累積スケールは 2 になる)。
            self.assertEqual(
                rewritten_builder.compute_cumulative_adj_scale(
                    "10010", past_day="2024-12-06", evaluation_day=_EVAL_DAY
                ),
                Decimal("2"),
            )
            rewritten, _, _ = rewritten_builder.build_natr_table(
                evaluation_day=_EVAL_DAY, codes=_CODES
            )
            self.assertEqual(rewritten, baseline)

    def test_split_inside_history_is_bridged(self) -> None:
        # 退行検知: 過去日 AdjFactor を DailyBar へ渡さない (既定1に頼る) 退行や
        # 調整済み価格を渡す二重ブリッジで、分割境界の TR が歪んで赤になる
        split_iso = "2024-12-04"
        # 10020 (idx=1): 分割日以降の生値は 2 倍 (O=2020, H=2060, L=2000, C=2030)。
        overrides: dict[tuple[str, str], dict[str, object]] = {}
        for day_iso in _TRADING_DAYS_ISO:
            if day_iso >= split_iso:
                overrides[(day_iso, "10020")] = {
                    "O": 2020, "H": 2060, "L": 2000, "C": 2030,
                    "AdjFactor": 2.0 if day_iso == split_iso else 1.0,
                }
        with tempfile.TemporaryDirectory() as tmp:
            builder, _ = _setup(Path(tmp), daily_overrides=overrides)
            table, _, _ = builder.build_natr_table(
                evaluation_day=_EVAL_DAY, codes=_CODES
            )
        # 手計算: ブリッジ後は分割前バーが ×2 され全14本の TR = 60、
        # 最終 prior 終値 2030 → NATR14 = 60 / 2030 (= 30 / 1015 と同値)。
        expected = Decimal(60) / Decimal(2030)
        self.assertEqual(table["10020"], expected)
        self.assertEqual(table["10020"], _expected_flat_natr(1))
        # ブリッジしなかった場合の手計算値 (TR: 30×11, 境界 |2060-1015|=1045, 60×2)。
        unbridged = Decimal(30 * 11 + 1045 + 60 * 2) / Decimal(14) / Decimal(2030)
        self.assertNotEqual(table["10020"], unbridged)
        # 他銘柄は無影響。
        self.assertEqual(table["10010"], _expected_flat_natr(0))
        self.assertEqual(table["10030"], _expected_flat_natr(2))

    def test_missing_bar_day_yields_none_only_for_that_code(self) -> None:
        # 退行検知: バー欠落日を補完する (前日値の流用・L+1 日前へ遡る) 退行や、
        # 欠落で他銘柄まで巻き込む退行、キー自体を落とす退行で赤になる
        # (a) 約定なし日 (Vo=0・O/H/L欠落、行は実在) を窓の途中に1日入れる。
        with tempfile.TemporaryDirectory() as tmp:
            builder, _ = _setup(
                Path(tmp),
                daily_overrides={
                    ("2024-12-04", "10020"): {"O": None, "H": None, "L": None,
                                              "Vo": 0},
                },
            )
            table, past_days, available_at = builder.build_natr_table(
                evaluation_day=_EVAL_DAY, codes=_CODES
            )
        self.assertEqual(list(table.keys()), list(_CODES))
        self.assertIsNone(table["10020"])
        self.assertEqual(table["10010"], _expected_flat_natr(0))
        self.assertEqual(table["10030"], _expected_flat_natr(2))
        self.assertEqual(past_days, _EXPECTED_PAST_DAYS)
        self.assertIn("10020", available_at)

        # (b) 窓先頭日の行不在 (EIN-1 上正当な先頭区間 absent)。中間の行不在は
        # EIN-1 ゲートが初期化時点で拒否するため、行不在は先頭日で作る。
        with tempfile.TemporaryDirectory() as tmp:
            builder, _ = _setup(
                Path(tmp), extra_absent={"2024-11-18": {"10030"}}
            )
            table, _, _ = builder.build_natr_table(
                evaluation_day=_EVAL_DAY, codes=_CODES
            )
        self.assertIsNone(table["10030"])
        self.assertEqual(table["10010"], _expected_flat_natr(0))
        self.assertEqual(table["10020"], _expected_flat_natr(1))

    def test_missing_adj_factor_for_present_bar_fails_closed(self) -> None:
        # 退行検知: バー実在なのに係数が射影に無い (code, day) を既定値1で通す退行で赤になる
        missing_day = date(2024, 12, 4)
        # (a) 射影が当該 (code, day) を返さない状況を作り、本ガード固有の ValueError を確認。
        with tempfile.TemporaryDirectory() as tmp:
            builder, manifest = _setup(Path(tmp))
            orig_project = builder._project_daily_adj_factor_map

            def dropping(day: date, *, extra_codes=()):
                projected = orig_project(day, extra_codes=extra_codes)
                if day == missing_day:
                    projected.pop("10020", None)
                return projected

            with patch.object(
                builder, "_project_daily_adj_factor_map", side_effect=dropping
            ):
                with self.assertRaisesRegex(
                    ValueError, r"missing AdjFactor for 10020 on 2024-12-04"
                ):
                    builder.build_natr_table(evaluation_day=_EVAL_DAY, codes=_CODES)

            # (b) 凍結 sha 照合後のパース結果から AdjFactor キーを落とすと、
            # 射影アクセサ自身の検証が先に ValueError で止める (fail-closed)。
            fresh = _make_builder(Path(tmp), manifest)

            def strip_adj(path: Path, data):
                if path.parent.name == "daily_all" and path.stem == "2024-12-04":
                    for row in data:
                        if row.get("Code") == "10020":
                            row.pop("AdjFactor", None)

            with _inject_parsed_json(strip_adj):
                with self.assertRaisesRegex(ValueError, "AdjFactor"):
                    fresh.build_natr_table(evaluation_day=_EVAL_DAY, codes=_CODES)

        # (c) ディスク上で AdjFactor キーを落とした在庫は EIN-1 ゲートが初期化時に拒否する。
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _setup(root)

            def drop_on_disk(row: dict) -> None:
                if row["Code"] == "10020":
                    row.pop("AdjFactor", None)

            _rewrite_daily(root, "2024-12-04", drop_on_disk)
            manifest = build_freeze_manifest(root, frozen_at=_FROZEN_AT)
            with self.assertRaisesRegex(ValueError, "EIN-1 prerequisite gate failed"):
                _make_builder(root, manifest)

    def test_calendar_head_shortfall_raises(self) -> None:
        # 退行検知: prior が15営業日に不足する日に短い履歴で黙って算出する
        # (或いは None で通す) 退行で赤になる (S3 の最小案は日全体停止)
        with tempfile.TemporaryDirectory() as tmp:
            builder, _ = _setup(Path(tmp))
            # 2024-12-06 の prior は14営業日。
            with self.assertRaisesRegex(
                ValueError, "insufficient calendar trading days"
            ):
                builder.build_natr_table(evaluation_day="2024-12-06", codes=_CODES)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root)
            builder = _make_builder(root, manifest)
            # 拡張なし在庫の最終営業日でも prior は12営業日しかない。
            with self.assertRaisesRegex(
                ValueError, "insufficient calendar trading days"
            ):
                builder.build_natr_table(evaluation_day="2024-12-18", codes=_CODES)

    def test_rejects_invalid_inputs(self) -> None:
        # 退行検知: 4文字コード・重複・空・窓外銘柄・非営業日・窓外日の検証が
        # 緩む退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, _ = _setup(Path(tmp))
            cases: list[tuple[object, object, str]] = [
                (_EVAL_DAY, ("1001",), "5-character"),
                (_EVAL_DAY, ("10010", "10010"), "duplicate"),
                (_EVAL_DAY, (), "non-empty"),
                (_EVAL_DAY, ("10010", "99990"), "missing NATR codes"),
                (_EVAL_DAY, "10010", "sequence"),
                ("2024-12-07", _CODES, "not a trading day"),
                ("2024-11-29", _CODES, "outside minute_window"),
                (datetime(2024, 12, 9, 8, 0), _CODES, "not datetime"),
            ]
            for eval_day, codes, pattern in cases:
                with self.subTest(eval_day=eval_day, codes=codes):
                    with self.assertRaisesRegex(ValueError, pattern):
                        builder.build_natr_table(
                            evaluation_day=eval_day,  # type: ignore[arg-type]
                            codes=codes,  # type: ignore[arg-type]
                        )

    def test_build_natr_table_never_calls_cumulative_adj_scale(self) -> None:
        # 退行検知: build_natr_table 内で当日係数を含む compute_cumulative_adj_scale を
        # 呼ぶ (参照する) 退行で赤になる。検出器自体の空振りは RVOL 側で確認する
        source = textwrap.dedent(
            inspect.getsource(Ein2EvaluationInputBuilder.build_natr_table)
        )
        method_tree = ast.parse(source)
        forbidden = "compute_cumulative_adj_scale"

        def references(tree: ast.AST) -> list[int]:
            hits: list[int] = []
            for node in ast.walk(tree):
                if isinstance(node, ast.Attribute) and node.attr == forbidden:
                    hits.append(node.lineno)
                elif isinstance(node, ast.Name) and node.id == forbidden:
                    hits.append(node.lineno)
                elif (
                    isinstance(node, ast.Constant)
                    and isinstance(node.value, str)
                    and node.value == forbidden
                ):
                    hits.append(node.lineno)
            return hits

        def calls(tree: ast.AST) -> list[int]:
            hits: list[int] = []
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                if (isinstance(func, ast.Attribute) and func.attr == forbidden) or (
                    isinstance(func, ast.Name) and func.id == forbidden
                ):
                    hits.append(node.lineno)
            return hits

        func_defs = [
            n for n in ast.walk(method_tree)
            if isinstance(n, ast.FunctionDef) and n.name == "build_natr_table"
        ]
        self.assertEqual(len(func_defs), 1)
        self.assertEqual(calls(method_tree), [])
        self.assertEqual(references(method_tree), [])

        # 検出器の健全性: RVOL 算出器には既存呼び出しがあり、検出できること。
        rvol_tree = ast.parse(
            textwrap.dedent(
                inspect.getsource(Ein2EvaluationInputBuilder.compute_rvol_for_new_codes)
            )
        )
        self.assertTrue(calls(rvol_tree))


if __name__ == "__main__":
    unittest.main()
