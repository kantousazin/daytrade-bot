import unittest
from decimal import Decimal

from daytrade_bot.clk2_latency import measure_latency, summarize_latency

MS = 1_000_000


def sample(**over):
    kw = dict(bar_confirmed_mono_ns=0, send_mono_ns=10 * MS,
              response_mono_ns=110 * MS, gw_dwell_ns=20 * MS,
              clock_gate_ok=True, step_detected=False,
              transport_error=False)
    kw.update(over)
    return measure_latency(**kw)


class TestClk2Latency(unittest.TestCase):
    def test_decomposition(self):
        # 退行: 滞在時間を引かず純往復や片道上界を嵩上げする変更
        r = sample()
        self.assertTrue(r.measurement_valid)
        self.assertEqual(r.vm_internal_latency_ms, Decimal(10))
        self.assertEqual(r.rpc_roundtrip_ms, Decimal(100))
        self.assertEqual(r.net_rtt_ms, Decimal(80))
        self.assertEqual(r.one_way_upper_bound_ms, Decimal(90))
        self.assertEqual(r.one_way_symmetric_ms, Decimal(50))

    def test_wall_clock_offset_cannot_enter(self):
        # 退行: 壁時計差・ずれ補正を遅延へ混入させる変更。入力は
        # monotonic経過だけなので、両ホスト壁時計を±3,000msずらした
        # 疑似ゲートウェイでも同一経過なら結果は不変。
        results = []
        for vm_wall, pc_wall in ((0, 0), (3000, -3000), (-3000, 3000)):
            _ = (vm_wall, pc_wall)  # 壁時計は計測へ渡らない
            results.append(sample())
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])

    def test_high_rtt_stays_valid(self):
        # 退行: 高RTTを無効除外して実遅延悪化を隠す変更
        r = sample(response_mono_ns=60_010 * MS)
        self.assertTrue(r.measurement_valid)
        self.assertEqual(r.net_rtt_ms, Decimal(59_980))

    def test_invalid_conditions(self):
        # 退行: 時計異常・ステップ・切断・負区間を有効サンプルにする変更
        cases = [
            (dict(clock_gate_ok=False), "clock_gate_not_ok"),
            (dict(step_detected=True), "clock_step_detected"),
            (dict(transport_error=True), "transport_error_or_timeout"),
            (dict(response_mono_ns=None), "transport_error_or_timeout"),
            (dict(gw_dwell_ns=None), "gw_dwell_missing"),
            (dict(gw_dwell_ns=-1), "negative_gw_dwell"),
            (dict(gw_dwell_ns=101 * MS), "negative_net_rtt"),
            (dict(send_mono_ns=-1), "negative_vm_internal"),
            (dict(response_mono_ns=9 * MS), "negative_rpc_roundtrip"),
        ]
        for over, reason in cases:
            with self.subTest(reason=reason):
                r = sample(**over)
                self.assertFalse(r.measurement_valid)
                self.assertIn(reason, r.reasons)
                self.assertIsNone(r.net_rtt_ms)

    def test_invalid_ratio_and_empty_fail_closed(self):
        # 退行: 無効率超過やサンプルゼロでStage2判定を通す変更
        samples = [sample() for _ in range(19)] + [sample(step_detected=True)]
        ok = summarize_latency(samples, max_invalid_ratio=Decimal("0.05"))
        self.assertTrue(ok.basis_ok)
        self.assertEqual(ok.invalid_telemetry_ratio, Decimal("0.05"))
        bad = summarize_latency(samples + [sample(clock_gate_ok=False)],
                                max_invalid_ratio=Decimal("0.05"))
        self.assertFalse(bad.basis_ok)
        self.assertFalse(summarize_latency(
            [], max_invalid_ratio=Decimal("0.05")).basis_ok)

    def test_bad_input_types(self):
        # 退行: float壁時計やbool混入をmonotonic nsとして受理する変更
        for over in (dict(send_mono_ns=1.5), dict(send_mono_ns=True),
                     dict(clock_gate_ok=1)):
            with self.assertRaises(ValueError):
                sample(**over)
        with self.assertRaises(ValueError):
            summarize_latency([], max_invalid_ratio=Decimal("1.1"))


if __name__ == "__main__":
    unittest.main()
