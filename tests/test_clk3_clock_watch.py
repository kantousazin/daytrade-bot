import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from daytrade_bot.clk3_clock_watch import ClockWatch

JST = timezone(timedelta(hours=9))
ANCHOR = datetime(2026, 12, 14, 8, 55, tzinfo=JST)
NS = 1_000_000_000


def watch(n=2):
    return ClockWatch(anchor_wall=ANCHOR, anchor_mono_ns=0,
                      required_consecutive_exchange=n)


def at(w, wall, mono_s, **kw):
    kw.setdefault("has_position", True)
    return w.observe(wall=wall, mono_ns=int(mono_s * NS), **kw)


class TestClk3(unittest.TestCase):
    def test_backward_step_halts_entry_but_exit_passes(self):
        # 退行検知: 建玉保有中の壁時計逆行で例外クラッシュ／決済遮断に戻る
        w = watch()
        at(w, ANCHOR + timedelta(hours=1), 3600)
        r = at(w, ANCHOR + timedelta(hours=1, seconds=-30), 3660)
        self.assertTrue(r.entry_halt); self.assertTrue(r.exit_allowed)
        self.assertTrue(r.safety_close_required)
        self.assertIn("clock_step_backward", r.events)

    def test_forward_jump_critical_and_latched(self):
        # 退行検知: 順方向ジャンプ見逃し、または次観測で信頼性喪失が消える
        w = watch()
        r = at(w, ANCHOR + timedelta(seconds=120), 60)
        self.assertIn("clock_step_forward", r.events)
        r = at(w, ANCHOR + timedelta(seconds=180), 120, has_position=False)
        self.assertTrue(r.clock_integrity_lost); self.assertTrue(r.entry_halt)
        self.assertFalse(r.safety_close_required)

    def test_wall_lag_monotonic_or_trigger_forced_close(self):
        # 退行検知: 実時刻15:20で壁時計15:17のとき強制決済を逃す
        # 緩慢な遅行として小刻みに進め、瞬間ステップにはしない
        w = watch()
        total = (datetime(2026, 12, 14, 15, 20, tzinfo=JST) - ANCHOR).seconds
        r = None
        for s in range(0, total + 1, 60):
            lag = timedelta(seconds=180 * s / total)
            r = at(w, ANCHOR + timedelta(seconds=s) - lag, s)
        self.assertEqual(r.monotonic_time.hour, 15)
        self.assertTrue(r.forced_close); self.assertTrue(r.entry_halt)
        self.assertTrue(r.exit_allowed); self.assertTrue(r.drift_warning)

    def test_vm_suspend_exchange_ratchet(self):
        # 退行検知: monotonicも止まったVM一時停止で下界ラチェットが発火しない
        w = watch(n=2)
        ts = datetime(2026, 12, 14, 15, 21, tzinfo=JST)
        r = at(w, ANCHOR + timedelta(hours=1), 3600, exchange_ts=ts)
        self.assertFalse(r.forced_close)  # 単発では発火しない
        r = at(w, ANCHOR + timedelta(hours=1, seconds=1), 3601, exchange_ts=ts)
        self.assertTrue(r.forced_close); self.assertTrue(r.entry_halt)
        # 当日でない時刻は連続観測に数えない
        w2 = watch(n=1)
        r = at(w2, ANCHOR + timedelta(hours=1), 3600,
               exchange_ts=ts + timedelta(days=1))
        self.assertFalse(r.forced_close)

    def test_probe_bounds_and_due(self):
        # 退行検知: probe Critical閾値の境界ずれ／5分周期の壁時計依存
        w = watch()
        r = at(w, ANCHOR + timedelta(seconds=300), 300,
               vm_ntp_bound_ms=Decimal("2000"), vm_pc_bound_ms=Decimal("5000"))
        self.assertFalse(r.clock_integrity_lost); self.assertFalse(r.probe_due)
        r = at(w, ANCHOR + timedelta(seconds=600), 600)
        self.assertTrue(r.probe_due)
        r = at(w, ANCHOR + timedelta(seconds=601), 601,
               vm_ntp_bound_ms=Decimal("2001"))
        self.assertTrue(r.entry_halt); self.assertTrue(r.exit_allowed)

    def test_drift_warning_alone_does_not_halt(self):
        # 退行検知: 累積ドリフト注意だけで売買停止（偽陽性）になる
        w = watch()
        r = None
        for s in range(0, 3601, 60):  # 1時間で1.5秒の緩慢ドリフト
            r = at(w, ANCHOR + timedelta(seconds=s, milliseconds=1500 * s / 3600), s)
        self.assertTrue(r.drift_warning); self.assertFalse(r.entry_halt)

    def test_deadlines_and_no_position_check(self):
        # 退行検知: 15:18/15:20/15:23 の通常発火境界ずれ
        w = watch()
        def go(h, m):
            t = datetime(2026, 12, 14, h, m, tzinfo=JST)
            return at(w, t, (t - ANCHOR).seconds)
        self.assertFalse(go(15, 17).entry_halt)
        r = go(15, 18); self.assertTrue(r.entry_halt); self.assertFalse(r.forced_close)
        r = go(15, 23); self.assertTrue(r.forced_close)
        self.assertTrue(r.no_position_check_due)

    def test_invalid_inputs(self):
        # 退行検知: naive時刻・不正型の素通り
        with self.assertRaises(ValueError):
            ClockWatch(anchor_wall=ANCHOR.replace(tzinfo=None), anchor_mono_ns=0,
                       required_consecutive_exchange=1)
        with self.assertRaises(ValueError):
            watch(n=0)
        with self.assertRaises(ValueError):
            at(watch(), ANCHOR, 0, vm_ntp_bound_ms=Decimal("-1"))


if __name__ == "__main__":
    unittest.main()
