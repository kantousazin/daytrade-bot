"""P-3／P-5追補（OOD事前遮断ゲート＋断面 ENTRY_HALT）のテスト。

各テストは「どの退行で赤になるか」を docstring 先頭に明記する。
"""

import math
import unittest
from datetime import datetime, timedelta, timezone

from daytrade_bot.p3_ood_gate import (
    FEATURE_OPEN_GAP_RATE,
    FEATURE_ORB_RANGE_BPS,
    FEATURE_RVOL,
    FEATURE_VOLUME_CHANGE_RATE,
    FEATURE_VWAP_DEVIATION_RATE,
    KNOWN_FEATURES,
    REASON_ABOVE_UPPER,
    REASON_BELOW_LOWER,
    REASON_BOARD_ABNORMAL,
    REASON_MISSING_FEATURE,
    REASON_NON_FINITE,
    REASON_SUSPECTED_UNADJUSTED_GAP,
    REASON_UNKNOWN_FEATURE,
    FeatureBound,
    OodGate,
    freeze_feature_bounds,
    inspect_features,
    load_feature_bounds,
    write_feature_bounds,
)
from daytrade_bot.p5_safety_priority import KillLevel

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 10, 9, 0, tzinfo=JST)


def _samples(n=1000):
    # 0.1%分位=2番目付近、99.9%分位=末尾付近になる単調列。
    return {
        FEATURE_RVOL: [1.0 + i * 0.001 for i in range(n)],
        FEATURE_ORB_RANGE_BPS: [10.0 + i * 0.01 for i in range(n)],
        FEATURE_OPEN_GAP_RATE: [-0.01 + i * 0.00002 for i in range(n)],
        FEATURE_VWAP_DEVIATION_RATE: [i * 0.0001 for i in range(n)],
        FEATURE_VOLUME_CHANGE_RATE: [i * 0.001 for i in range(n)],
    }


def _bounds():
    return freeze_feature_bounds(_samples())


def _normal_values():
    return {
        FEATURE_RVOL: 1.5,
        FEATURE_ORB_RANGE_BPS: 15.0,
        FEATURE_OPEN_GAP_RATE: 0.0,
        FEATURE_VWAP_DEVIATION_RATE: 0.05,
        FEATURE_VOLUME_CHANGE_RATE: 0.5,
    }


class TestFreezeBounds(unittest.TestCase):
    def test_quantile_bounds_are_frozen_from_is_distribution(self):
        """退行検知: 分位境界が min/max 等へ退化すると赤になる。"""
        bounds = _bounds()
        rvol = bounds.bound_for(FEATURE_RVOL)
        # nearest-rank: 0.1% of 1000 -> rank 1 -> 1.0, 99.9% -> rank 999 -> 1.998
        self.assertAlmostEqual(rvol.lower, 1.0)
        self.assertAlmostEqual(rvol.upper, 1.998)

    def test_freeze_rejects_missing_or_nonfinite_samples(self):
        """退行検知: 欠落・NaN サンプルを黙って凍結すると赤になる。"""
        samples = _samples(10)
        del samples[FEATURE_RVOL]
        with self.assertRaises(ValueError):
            freeze_feature_bounds(samples)
        samples = _samples(10)
        samples[FEATURE_RVOL] = [1.0, math.nan]
        with self.assertRaises(ValueError):
            freeze_feature_bounds(samples)

    def test_bounds_json_roundtrip(self):
        """退行検知: feature_bounds.json の書出／読戻で境界が変わると赤になる。"""
        import tempfile
        from pathlib import Path

        bounds = _bounds()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "feature_bounds.json"
            write_feature_bounds(path, bounds)
            loaded = load_feature_bounds(path)
        self.assertEqual(bounds.to_dict(), loaded.to_dict())

    def test_write_fsyncs_file_before_replace_and_directory_after(self):
        """退行検知: 直接書き／fsyncなし置換へ戻ると凍結境界が切り詰め・未反映になりうるため赤。"""
        import os
        import tempfile
        from pathlib import Path
        from unittest import mock

        events = []
        real_replace = os.replace

        def recording_replace(src, dst):
            events.append("replace")
            return real_replace(src, dst)

        bounds = _bounds()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "feature_bounds.json"
            with mock.patch("daytrade_bot.p3_ood_gate.os.fsync",
                            side_effect=lambda fd: events.append("fsync")), \
                    mock.patch("daytrade_bot.p3_ood_gate.os.replace",
                               side_effect=recording_replace):
                write_feature_bounds(path, bounds)
            self.assertEqual(events, ["fsync", "replace", "fsync"])
            self.assertEqual(bounds.to_dict(), load_feature_bounds(path).to_dict())
            self.assertFalse((Path(td) / "feature_bounds.json.tmp").exists())

    def test_write_failure_leaves_existing_bounds_and_no_temp(self):
        """退行検知: 書き込み失敗で既存の凍結境界を壊す／一時ファイルを残すと赤。"""
        import tempfile
        from pathlib import Path
        from unittest import mock

        bounds = _bounds()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "feature_bounds.json"
            write_feature_bounds(path, bounds)
            before = path.read_text(encoding="utf-8")
            with mock.patch("daytrade_bot.p3_ood_gate.os.fsync",
                            side_effect=OSError("fsync failed")):
                with self.assertRaises(OSError):
                    write_feature_bounds(path, bounds)
            self.assertEqual(path.read_text(encoding="utf-8"), before)
            self.assertFalse((Path(td) / "feature_bounds.json.tmp").exists())

    def test_bound_outside_hard_limit_rejected(self):
        """退行検知: ハード上限を超える分位境界を許すと赤になる。"""
        with self.assertRaises(ValueError):
            FeatureBound(name=FEATURE_RVOL, lower=0.0, upper=200.0, hard_limit=100.0)


class TestInspectFeatures(unittest.TestCase):
    def test_normal_symbol_passes(self):
        """退行検知: 正常銘柄まで No-Go にすると赤になる。"""
        verdict = inspect_features("72030", _normal_values(), _bounds())
        self.assertTrue(verdict.ok)
        self.assertEqual(verdict.reasons, ())

    def test_single_ood_symbol_is_no_go_only_for_that_symbol(self):
        """退行検知: 単一銘柄の OOD が他銘柄へ波及／逆に素通りすると赤になる。"""
        gate = OodGate(_bounds())
        bad = _normal_values()
        bad[FEATURE_RVOL] = 50.0
        bad_verdict = gate.check_symbol("99999", bad)
        good_verdict = gate.check_symbol("72030", _normal_values())
        self.assertFalse(bad_verdict.ok)
        self.assertIn(REASON_ABOVE_UPPER, bad_verdict.reasons)
        self.assertTrue(good_verdict.ok)
        self.assertTrue(gate.entry_allowed())  # 単一銘柄では ENTRY_HALT しない

    def test_nan_and_missing_are_fail_closed(self):
        """退行検知: NaN／欠落特徴量が素通りすると赤になる。"""
        values = _normal_values()
        values[FEATURE_ORB_RANGE_BPS] = math.inf
        verdict = inspect_features("72030", values, _bounds())
        self.assertFalse(verdict.ok)
        self.assertIn(REASON_NON_FINITE, verdict.reasons)
        values = _normal_values()
        del values[FEATURE_VOLUME_CHANGE_RATE]
        verdict = inspect_features("72030", values, _bounds())
        self.assertIn(REASON_MISSING_FEATURE, verdict.reasons)

    def test_extreme_gap_flagged_as_suspected_unadjusted_split(self):
        """退行検知: 分割未調整疑いの極端ギャップが通常 OOD と区別できないと赤になる。"""
        values = _normal_values()
        values[FEATURE_OPEN_GAP_RATE] = 0.5  # ハード上限 0.30 超
        verdict = inspect_features("72030", values, _bounds())
        self.assertIn(REASON_SUSPECTED_UNADJUSTED_GAP, verdict.reasons)

    def test_below_lower_and_unknown_feature(self):
        """退行検知: 下限割れ・未知特徴量の混入を見逃すと赤になる。"""
        values = _normal_values()
        values[FEATURE_RVOL] = 0.5
        verdict = inspect_features("72030", values, _bounds())
        self.assertIn(REASON_BELOW_LOWER, verdict.reasons)
        values = _normal_values()
        values["mystery_feature"] = 1.0
        verdict = inspect_features("72030", values, _bounds())
        self.assertIn(REASON_UNKNOWN_FEATURE, verdict.reasons)

    def test_board_abnormal_marks_no_go(self):
        """退行検知: BBO異常銘柄が特徴量正常だけで通過すると赤になる。"""
        verdict = inspect_features("72030", _normal_values(), _bounds(), board_abnormal=True)
        self.assertFalse(verdict.ok)
        self.assertIn(REASON_BOARD_ABNORMAL, verdict.reasons)


class TestCrossSection(unittest.TestCase):
    def _verdicts(self, gate, abnormal_count, total=10):
        verdicts = []
        for i in range(total):
            values = _normal_values()
            if i < abnormal_count:
                values[FEATURE_RVOL] = 50.0
            verdicts.append(gate.check_symbol(f"{10000 + i}", values))
        return verdicts

    def test_ratio_at_threshold_triggers_entry_halt_but_exits_pass(self):
        """退行検知: 断面30%異常で ENTRY_HALT せず／決済まで止めると赤になる。"""
        gate = OodGate(_bounds())
        result = gate.observe_cross_section(T0, self._verdicts(gate, 3))
        self.assertTrue(result.entry_halt_triggered)
        self.assertEqual(gate.kill_switch.level, KillLevel.ENTRY_HALT)
        self.assertFalse(gate.entry_allowed())
        self.assertTrue(gate.exit_allowed())  # 決済優越

    def test_ratio_below_threshold_does_not_halt(self):
        """退行検知: 断面20%の異常で誤って全体停止すると赤になる。"""
        gate = OodGate(_bounds())
        result = gate.observe_cross_section(T0, self._verdicts(gate, 2))
        self.assertFalse(result.entry_halt_triggered)
        self.assertTrue(gate.entry_allowed())

    def test_timestamp_stagnation_three_bars_triggers_halt(self):
        """退行検知: タイムスタンプ停滞3バーで発火しないと赤になる。"""
        gate = OodGate(_bounds())
        verdicts = self._verdicts(gate, 0)
        gate.observe_cross_section(T0, verdicts)
        gate.observe_cross_section(T0, verdicts)
        result = gate.observe_cross_section(T0, verdicts)
        self.assertTrue(result.entry_halt_triggered)
        self.assertIn("timestamp_stagnation", result.trigger_reasons)
        self.assertTrue(gate.exit_allowed())

    def test_empty_cross_section_is_not_evaluated(self):
        """退行検知: 有効銘柄0件で比率を捏造し発火すると赤になる。"""
        gate = OodGate(_bounds())
        result = gate.observe_cross_section(T0, [])
        self.assertFalse(result.evaluated)
        self.assertIsNone(result.abnormal_ratio)
        self.assertFalse(result.entry_halt_triggered)


if __name__ == "__main__":
    unittest.main()
