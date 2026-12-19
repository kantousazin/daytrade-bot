"""CM-4 (シャドー層別集計＋逆照射トリガー) のテスト。

各テストは「どの退行で赤になるか」を docstring 先頭に明記する。
"""
import unittest
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal

from daytrade_bot.cm4_shadow_stratification import (
    RANGE_NORMAL, RANGE_SURGE, TIME_CLOSE, TIME_MORNING_CLOSE, TIME_OPENING,
    TIME_OTHER, VERDICT_NOT_EVALUATED, VERDICT_PASS, VERDICT_REVERSE,
    ShadowObservation, classify_range_band, classify_time_band,
    compute_cm4_report,
)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 10, 9, 5, tzinfo=JST)


def _obs(entry=time(10, 0), rng="10", exit_kind="FORCED_CLOSE",
         meas="5", m3="6"):
    return ShadowObservation(
        observed_at=T0, entry_time=entry,
        signal_bar_range_bps=Decimal(rng), exit_kind=exit_kind,
        measured_one_way_bps=Decimal(meas), m3_assumed_one_way_bps=Decimal(m3))


class TestClassify(unittest.TestCase):
    def test_time_bands_boundaries(self):
        """退行: 時刻帯境界 (開始含む・終了含まない) がずれると赤。"""
        self.assertEqual(classify_time_band(time(9, 0)), TIME_OPENING)
        self.assertEqual(classify_time_band(time(9, 14)), TIME_OPENING)
        self.assertEqual(classify_time_band(time(9, 15)), TIME_OTHER)
        self.assertEqual(classify_time_band(time(11, 15)), TIME_MORNING_CLOSE)
        self.assertEqual(classify_time_band(time(15, 15)), TIME_CLOSE)
        self.assertEqual(classify_time_band(time(15, 30)), TIME_OTHER)

    def test_range_band_threshold_50(self):
        """退行: 急伸閾値50bpsの境界 (>=) が > になると赤。"""
        self.assertEqual(classify_range_band(Decimal("50")), RANGE_SURGE)
        self.assertEqual(classify_range_band(Decimal("49.9")), RANGE_NORMAL)


class TestReport(unittest.TestCase):
    def test_empty_not_evaluated(self):
        """退行: 0件で平均や合否を捏造すると赤。"""
        r = compute_cm4_report([])
        self.assertEqual(r.verdict, VERDICT_NOT_EVALUATED)
        self.assertIsNone(r.overall.mean_measured_bps)
        self.assertFalse(r.overall.trigger)

    def test_overall_trigger_when_measured_exceeds_m3(self):
        """退行: 全体平均超過で逆照射が発動しなくなると赤。"""
        r = compute_cm4_report([_obs(meas="10", m3="6")])
        self.assertEqual(r.verdict, VERDICT_REVERSE)
        self.assertIn("overall:all", r.triggered_layers)

    def test_opening_layer_trigger_even_if_overall_passes(self):
        """退行: 主要層 (寄付き15分) 拡張トリガーが全体判定に埋没すると赤。"""
        obs = [_obs(entry=time(9, 5), meas="20", m3="6"),
               _obs(entry=time(10, 0), meas="1", m3="6"),
               _obs(entry=time(10, 30), meas="1", m3="6")]
        r = compute_cm4_report(obs)
        # 全体平均 22/3=7.33 > 6 でも発動するが、層単独でも発動すること
        row = [x for x in r.time_band_rows if x.key == TIME_OPENING][0]
        self.assertTrue(row.trigger)
        self.assertIn("time_band:opening_15m", r.triggered_layers)

    def test_opening_layer_trigger_isolated(self):
        """退行: 全体が下回るのに主要層超過を見逃すと赤。"""
        obs = [_obs(entry=time(9, 5), meas="20", m3="6")]
        obs += [_obs(entry=time(10, 0), meas="0", m3="10") for _ in range(9)]
        r = compute_cm4_report(obs)
        self.assertFalse(r.overall.trigger)  # 全体平均2 < 全体想定9.6
        self.assertEqual(r.verdict, VERDICT_REVERSE)
        self.assertIn("time_band:opening_15m", r.triggered_layers)

    def test_surge_layer_trigger_isolated(self):
        """退行: 急伸バー層の超過で発動しなくなると赤。"""
        obs = [_obs(rng="80", meas="20", m3="6")]
        obs += [_obs(rng="10", meas="0", m3="10") for _ in range(9)]
        r = compute_cm4_report(obs)
        self.assertIn("range_band:surge_ge50bps", r.triggered_layers)
        self.assertEqual(r.verdict, VERDICT_REVERSE)

    def test_non_major_layer_does_not_trigger(self):
        """退行: 非主要層 (通常時刻帯/通常値幅) の超過だけで差し戻すと赤。"""
        obs = [_obs(entry=time(10, 0), rng="10", meas="7", m3="6")]
        obs += [_obs(entry=time(10, 30), rng="10", meas="0", m3="10") for _ in range(9)]
        r = compute_cm4_report(obs)
        row = [x for x in r.time_band_rows if x.key == TIME_OTHER][0]
        self.assertFalse(row.trigger)
        self.assertEqual(r.verdict, VERDICT_PASS)

    def test_no_relaxation_when_measured_below(self):
        """退行: 実測が下回った場合にコスト緩和を許可すると赤 (片方向規約)。"""
        r = compute_cm4_report([_obs(meas="1", m3="6")])
        self.assertEqual(r.verdict, VERDICT_PASS)
        self.assertFalse(r.cost_relaxation_allowed)
        self.assertEqual(r.overall.mean_m3_assumed_bps, Decimal("6"))

    def test_exit_kind_axis_rows(self):
        """退行: 決済種別軸の集計行が欠落/混線すると赤。"""
        obs = [_obs(exit_kind="STOP_LOSS", meas="8", m3="6"),
               _obs(exit_kind="FORCED_CLOSE", meas="4", m3="6")]
        r = compute_cm4_report(obs)
        keys = {x.key: x for x in r.exit_kind_rows}
        self.assertEqual(keys["STOP_LOSS"].mean_measured_bps, Decimal("8"))
        self.assertEqual(keys["FORCED_CLOSE"].n, 1)
        # 決済種別軸は集計専用で単独トリガーにならない
        self.assertFalse(keys["STOP_LOSS"].trigger)

    def test_zero_rows_present_for_empty_layers(self):
        """退行: 0件層の行を落として層の欠落を隠すと赤。"""
        r = compute_cm4_report([_obs()])
        row = [x for x in r.time_band_rows if x.key == TIME_CLOSE][0]
        self.assertEqual(row.n, 0)
        self.assertIsNone(row.mean_measured_bps)


class TestFailClosed(unittest.TestCase):
    def test_naive_datetime_rejected(self):
        """退行: naive datetime を受理すると赤。"""
        with self.assertRaises(ValueError):
            ShadowObservation(observed_at=datetime(2026, 12, 10, 9, 5),
                              entry_time=time(9, 5),
                              signal_bar_range_bps=Decimal("10"),
                              exit_kind="X", measured_one_way_bps=Decimal("1"),
                              m3_assumed_one_way_bps=Decimal("1"))

    def test_negative_and_nonfinite_cost_rejected(self):
        """退行: 負値/NaNコストを受理すると赤。"""
        with self.assertRaises(ValueError):
            _obs(meas="-1")
        with self.assertRaises(ValueError):
            _obs(meas="NaN")

    def test_empty_exit_kind_rejected(self):
        """退行: 空の決済種別を受理すると赤。"""
        with self.assertRaises(ValueError):
            _obs(exit_kind="  ")


if __name__ == "__main__":
    unittest.main()
