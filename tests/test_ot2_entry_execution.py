"""OT-2 エントリー執行前提の仕様凍結と欠落バー跨ぎギャップ診断のテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import ast
import copy
import json
import sys
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.ot2_entry_execution import (
    ENTRY_MODEL_ID,
    REJECTED_ENTRY_MODELS,
    BarInput,
    SignalObservation,
    diagnose_entry_gaps,
    expected_next_bar_time,
    registry_as_dict,
    report_as_dict,
    validate_entry_model,
    validate_registry,
)

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_FILE = ROOT / "ot2_entry_execution_registry.json"
SRC = ROOT / "src" / "daytrade_bot" / "ot2_entry_execution.py"
D = Decimal


def _dt(h: int, m: int) -> datetime:
    return datetime(2025, 6, 2, h, m)


def _bar(h: int, m: int, o: str, c: str, v: int = 1000) -> BarInput:
    return BarInput(ts=_dt(h, m), open=D(o), close=D(c), volume=v)


def _obs(signal_hm, bars, code="72030") -> SignalObservation:
    return SignalObservation(code=code, signal_ts=_dt(*signal_hm), bars=tuple(bars))


class RegistryTests(unittest.TestCase):
    def test_registry_file_matches_code(self):
        # 赤になる退行: 台帳JSONとコード上の凍結仕様の乖離
        data = json.loads(REGISTRY_FILE.read_text(encoding="utf-8"))
        self.assertEqual(data, registry_as_dict())
        self.assertEqual(validate_registry(data), registry_as_dict())

    def test_registry_rejects_tampered_values(self):
        # 赤になる退行: 凍結モデル・不採用リスト・診断の非接続規約の改変が素通りする
        base = registry_as_dict()
        for mutate in (
            lambda d: d["entry_model"].update(model_id="limit_touch_fill"),
            lambda d: d["entry_model"].update(fill_price="signal_bar_close"),
            lambda d: d.update(rejected_models=[]),
            lambda d: d["diagnostics"].update(parameter_feedback=True),
            lambda d: d["diagnostics"].update(oos_input_allowed=True),
            lambda d: d.update(extra={}),
        ):
            data = copy.deepcopy(base)
            mutate(data)
            with self.assertRaises(ValueError):
                validate_registry(data)

    def test_validate_entry_model_only_accepts_frozen(self):
        # 赤になる退行: 指値・不成・IOC等の検証不能モデルがバックテスト前提として採用される
        self.assertEqual(validate_entry_model(ENTRY_MODEL_ID), ENTRY_MODEL_ID)
        for bad in REJECTED_ENTRY_MODELS + ("market_signal_close", ""):
            with self.assertRaises(ValueError):
                validate_entry_model(bad)


class ExpectedNextTests(unittest.TestCase):
    def test_session_boundaries(self):
        # 赤になる退行: 11:30→12:30・15:24→15:30 の境界が通常の+1分に化けて欠落判定が狂う
        self.assertEqual(expected_next_bar_time(_dt(9, 0)), _dt(9, 1))
        self.assertEqual(expected_next_bar_time(_dt(11, 30)), _dt(12, 30))
        self.assertEqual(expected_next_bar_time(_dt(12, 30)), _dt(12, 31))
        self.assertEqual(expected_next_bar_time(_dt(15, 24)), _dt(15, 30))
        self.assertIsNone(expected_next_bar_time(_dt(15, 30)))


class TimezoneAwareTests(unittest.TestCase):
    def test_tz_aware_bars_across_missing_minutes(self):
        # 赤になる退行: 実データ (tz-aware JST) で期待時刻が naive 化し比較で落ちる/欠落を誤判定する
        from zoneinfo import ZoneInfo
        jst = ZoneInfo("Asia/Tokyo")

        def adt(h: int, m: int) -> datetime:
            return datetime(2025, 6, 2, h, m, tzinfo=jst)

        bars = (
            BarInput(ts=adt(9, 15), open=D("1000"), close=D("1010"), volume=1000),
            BarInput(ts=adt(9, 18), open=D("1005"), close=D("1006"), volume=1000),
        )
        obs = SignalObservation(code="72030", signal_ts=adt(9, 15), bars=bars)
        r = diagnose_entry_gaps([obs])
        self.assertEqual(r.missing_next_bar_count, 1)
        self.assertEqual(r.max_skipped_expected_bars, 2)
        self.assertEqual(expected_next_bar_time(adt(11, 30)), adt(12, 30))


class GapDiagnosticTests(unittest.TestCase):
    def test_immediate_next_bar_no_missing(self):
        # 赤になる退行: 連続バーのギャップ計算がシグナルバー自身のopen等にずれる
        obs = _obs((9, 15), [_bar(9, 15, "1000", "1010"), _bar(9, 16, "1015", "1020")])
        r = diagnose_entry_gaps([obs])
        self.assertEqual(r.status, "evaluated")
        self.assertEqual(r.evaluated_count, 1)
        self.assertEqual(r.missing_next_bar_count, 0)
        self.assertEqual(r.missing_next_bar_rate, D("0"))
        self.assertEqual(r.gap.mean_gap, D("5"))  # 1015 - 1010
        self.assertEqual(r.gap.positive_count, 1)

    def test_missing_bar_gap_counts_skipped(self):
        # 赤になる退行: 出来高ゼロ欠落を跨いだ約定が「直後1分」と誤集計される
        obs = _obs((9, 15), [_bar(9, 15, "1000", "1010"), _bar(9, 18, "1005", "1006")])
        r = diagnose_entry_gaps([obs])
        self.assertEqual(r.missing_next_bar_count, 1)
        self.assertEqual(r.missing_next_bar_rate, D("1"))
        self.assertEqual(r.max_skipped_expected_bars, 2)  # 09:16, 09:17
        self.assertEqual(r.gap.mean_gap, D("-5"))

    def test_lunch_break_is_not_missing(self):
        # 赤になる退行: 昼休み跨ぎ (11:30→12:30) が欠落として誤検出される
        obs = _obs((11, 30), [_bar(11, 30, "1000", "1000"), _bar(12, 30, "1002", "1003")])
        r = diagnose_entry_gaps([obs])
        self.assertEqual(r.missing_next_bar_count, 0)
        self.assertEqual(r.gap.mean_gap, D("2"))

    def test_no_next_bar_separated_from_denominator(self):
        # 赤になる退行: 当日中に次バーが無い観測が黙って捨てられ分母が狂う
        obs = _obs((15, 30), [_bar(15, 30, "1000", "1000")])
        r = diagnose_entry_gaps([obs])
        self.assertEqual(r.no_next_bar_count, 1)
        self.assertEqual(r.evaluated_count, 0)
        self.assertIsNone(r.missing_next_bar_rate)
        self.assertIsNone(r.gap.mean_gap)

    def test_empty_input_not_evaluated(self):
        # 赤になる退行: 観測0件で比率・平均が捏造される
        r = diagnose_entry_gaps([])
        self.assertEqual(r.status, "not_evaluated")
        self.assertEqual(r.gap.count, 0)
        self.assertIsNone(r.gap.p50_gap_bps)

    def test_quantiles_and_bps(self):
        # 赤になる退行: 四分位 (nearest-rank) や bps 換算がずれる
        obs_list = []
        for i, nxt_open in enumerate(("1010", "1020", "1030", "1040")):
            obs_list.append(_obs((9, 15), [
                _bar(9, 15, "1000", "1000"), _bar(9, 16, nxt_open, "1000"),
            ], code=f"100{i}0"))
        r = diagnose_entry_gaps(obs_list)
        self.assertEqual(r.gap.count, 4)
        self.assertEqual(r.gap.min_gap, D("10"))
        self.assertEqual(r.gap.max_gap, D("40"))
        self.assertEqual(r.gap.mean_gap, D("25"))
        self.assertEqual(r.gap.p50_gap, D("20"))  # nearest-rank ceil(0.5*4)=2nd
        self.assertEqual(r.gap.p90_gap, D("40"))
        self.assertEqual(r.gap.mean_gap_bps, D("250"))  # 25/1000*10000

    def test_report_as_dict_is_json_serializable(self):
        # 赤になる退行: Pre-G2基準値として記録する dict に Decimal が残り保存できない
        obs = _obs((9, 15), [_bar(9, 15, "1000", "1010"), _bar(9, 16, "1015", "1020")])
        d = report_as_dict(diagnose_entry_gaps([obs]))
        json.dumps(d)
        self.assertEqual(d["gap"]["mean_gap"], "5")


class InputValidationTests(unittest.TestCase):
    def test_signal_bar_must_exist(self):
        # 赤になる退行: バー列に無いシグナル時刻が黙って処理され未来参照が混入する
        with self.assertRaises(ValueError):
            _obs((9, 15), [_bar(9, 16, "1000", "1000")])

    def test_duplicate_and_cross_day_bars_rejected(self):
        # 赤になる退行: 重複バー・日跨ぎバーの混入でギャップ統計が汚染される
        with self.assertRaises(ValueError):
            _obs((9, 15), [_bar(9, 15, "1000", "1000"), _bar(9, 15, "1000", "1000")])
        other_day = BarInput(ts=datetime(2025, 6, 3, 9, 16), open=D("1"), close=D("1"), volume=1)
        with self.assertRaises(ValueError):
            SignalObservation(code="72030", signal_ts=_dt(9, 15),
                              bars=(_bar(9, 15, "1000", "1000"), other_day))

    def test_module_does_not_import_execution_modules(self):
        # 赤になる退行: 診断モジュールが執行系へ接続され診断結果が執行を変え始める
        tree = ast.parse(SRC.read_text(encoding="utf-8"))
        imported = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
            elif isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
        forbidden = {"daytrade_bot.replay", "daytrade_bot.risk_gate",
                     "daytrade_bot.paper", "daytrade_bot.strategy_orb",
                     "daytrade_bot.broker_kabu"}
        self.assertFalse(imported & forbidden, imported & forbidden)


if __name__ == "__main__":
    unittest.main()
