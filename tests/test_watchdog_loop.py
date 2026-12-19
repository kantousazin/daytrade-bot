"""Watchdog loop tests: config-bound period, fail-closed, clean stop."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from daytrade_bot.p5_safety_priority import KillLevel, KillSwitch
from daytrade_bot.watchdog import Watchdog, WatchdogConfig, WatchdogObservation
from daytrade_bot.watchdog_cycle import WatchdogCycle
from daytrade_bot.watchdog_handoff import WatchdogHandoffError, publish_observation
from daytrade_bot.watchdog_loop import (
    STOP_MAX_CYCLES, STOP_REQUESTED, WatchdogLoopError, run_watchdog_loop)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 11, 9, 30, tzinfo=JST)

def obs(at):
    return WatchdogObservation(observed_at=at, connected=True,
        last_heartbeat_at=at, wal_intent_ids=(), open_orders=())

class TestLoop(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.op, self.rp = d / "obs.json", d / "res.json"
        self.ks = KillSwitch()
        self.wd = Watchdog(WatchdogConfig(5.0, 60.0, 30.0), self.ks)
        self.cycle = WatchdogCycle(self.wd, self.op, self.rp)
        self.now = T0
        self.sleeps = []
    def tearDown(self):
        self.tmp.cleanup()
    def clock(self):
        return self.now
    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += timedelta(seconds=seconds)
    def drive(self, **kw):
        kw.setdefault("clock", self.clock); kw.setdefault("sleep", self.sleep)
        kw.setdefault("should_stop", lambda: False)
        kw.setdefault("max_age_seconds", 30)
        return run_watchdog_loop(self.cycle, **kw)

    def test_period_is_config_poll_interval_and_new_sequences_flow(self):
        # Regression: driver period must equal the bound Watchdog advertises.
        publish_observation(self.op, 1, obs(T0))
        seq = [1]
        def sleep_and_publish(seconds):
            self.sleep(seconds); seq[0] += 1
            publish_observation(self.op, seq[0], obs(self.now))
        out = self.drive(sleep=sleep_and_publish, max_cycles=3)
        self.assertEqual(self.sleeps, [5.0, 5.0])  # no sleep after final cycle
        self.assertEqual((out.cycles, out.evaluated, out.skipped_duplicate,
                          out.stop_reason), (3, 3, 0, STOP_MAX_CYCLES))
        self.assertEqual(self.cycle.last_sequence, 3)

    def test_work_time_deducted_and_duplicate_counted_not_reevaluated(self):
        # Regression: period = work + sleep; same observation is not rejudged.
        publish_observation(self.op, 1, obs(T0))
        calls = [0]
        def clock():
            calls[0] += 1
            if calls[0] == 2:  # end of first cycle: 2s of work
                self.now += timedelta(seconds=2)
            return self.now
        out = self.drive(clock=clock, max_cycles=2)
        self.assertEqual(self.sleeps, [3.0])
        self.assertEqual((out.evaluated, out.skipped_duplicate), (1, 1))

    def test_stop_before_first_and_after_cycle(self):
        # Regression: stop request must not run an extra cycle or sleep.
        out = self.drive(should_stop=lambda: True)
        self.assertEqual((out.cycles, out.stop_reason), (0, STOP_REQUESTED))
        publish_observation(self.op, 1, obs(T0))
        seen = []
        out = self.drive(should_stop=lambda: bool(seen),
                       on_outcome=seen.append)
        self.assertEqual((out.cycles, out.stop_reason, self.sleeps),
                         (1, STOP_REQUESTED, []))

    def test_stale_observation_propagates_not_healthy_loop(self):
        # Regression: missing fresh observation must stop the loop, not spin.
        publish_observation(self.op, 1, obs(T0))
        with self.assertRaises(WatchdogHandoffError):
            self.drive(max_age_seconds=4)  # next cycle at +5s is stale
        self.assertEqual(self.ks.level, KillLevel.NONE)

    def test_cycle_overrun_and_clock_regression_fail_closed(self):
        # Regression: latency bound must not be claimed after an overrun.
        publish_observation(self.op, 1, obs(T0))
        calls = [0]
        def slow():
            calls[0] += 1
            if calls[0] == 2:
                self.now += timedelta(seconds=6)
            return self.now
        with self.assertRaises(WatchdogLoopError):
            self.drive(clock=slow, max_cycles=2)
        times = iter([T0 + timedelta(seconds=10), T0])
        with self.assertRaises(WatchdogLoopError):
            self.drive(clock=lambda: next(times), max_cycles=1)

    def test_invalid_arguments_refused(self):
        # Regression: no default interval/age may sneak in via bad arguments.
        for kw in ({"max_age_seconds": 0}, {"max_age_seconds": True},
                   {"max_cycles": 0}, {"max_cycles": 1.5},
                   {"clock": None}, {"on_outcome": 3}):
            with self.assertRaises(WatchdogLoopError):
                self.drive(**kw)
        with self.assertRaises(WatchdogLoopError):
            run_watchdog_loop(object(), clock=self.clock, sleep=self.sleep,
                              should_stop=lambda: False, max_age_seconds=30)

if __name__ == "__main__":
    unittest.main()
