"""Watchdog cycle tests: fresh-only evaluation, no replay, fail-closed handoff."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from daytrade_bot.p5_safety_priority import KillLevel, KillSwitch
from daytrade_bot.watchdog import Watchdog, WatchdogConfig, WatchdogObservation
from daytrade_bot.watchdog_cycle import (
    STATUS_EVALUATED, STATUS_SKIPPED_DUPLICATE, WatchdogCycle)
from daytrade_bot.watchdog_handoff import (
    WatchdogHandoffError, publish_observation, read_result)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 11, 9, 30, tzinfo=JST)

def obs(at=T0, connected=True):
    return WatchdogObservation(observed_at=at, connected=connected,
        last_heartbeat_at=at, wal_intent_ids=(), open_orders=())

class TestCycle(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        d = Path(self.tmp.name)
        self.op, self.rp = d / "obs.json", d / "res.json"
        self.ks = KillSwitch()
        self.wd = Watchdog(WatchdogConfig(5.0, 60.0, 30.0), self.ks)
    def tearDown(self):
        self.tmp.cleanup()
    def cycle(self):
        return WatchdogCycle(self.wd, self.op, self.rp)

    def test_fresh_observation_evaluated_and_published_same_sequence(self):
        # Regression: result sequence must identify the observation it judged.
        publish_observation(self.op, 3, obs())
        out = self.cycle().run_once(now=T0, max_age_seconds=30)
        self.assertEqual((out.status, out.sequence), (STATUS_EVALUATED, 3))
        env = read_result(self.rp)
        self.assertEqual((env.sequence, env.result), (3, out.result))

    def test_duplicate_not_reevaluated_even_after_restart(self):
        # Regression: restart must recover last sequence from result file, not replay.
        publish_observation(self.op, 3, obs())
        c = self.cycle(); c.run_once(now=T0, max_age_seconds=30)
        before = self.rp.read_bytes()
        for cyc in (c, self.cycle()):
            out = cyc.run_once(now=T0, max_age_seconds=30)
            self.assertEqual((out.status, out.result), (STATUS_SKIPPED_DUPLICATE, None))
        self.assertEqual(self.rp.read_bytes(), before)

    def test_fault_trips_existing_kill_switch(self):
        # Regression: wiring must use Watchdog actuation, not merely copy files.
        publish_observation(self.op, 1, obs(connected=False))
        out = self.cycle().run_once(now=T0, max_age_seconds=30)
        self.assertEqual(out.result.tripped_level, KillLevel.ENTRY_HALT)
        self.assertEqual(self.ks.level, KillLevel.ENTRY_HALT)

    def test_stale_and_missing_publish_nothing(self):
        # Regression: stale/missing observation must never yield a healthy result.
        with self.assertRaises(WatchdogHandoffError):
            self.cycle().run_once(now=T0, max_age_seconds=30)
        publish_observation(self.op, 1, obs())
        with self.assertRaises(WatchdogHandoffError):
            self.cycle().run_once(now=T0 + timedelta(seconds=31), max_age_seconds=30)
        self.assertFalse(self.rp.exists())
        self.assertEqual(self.ks.level, KillLevel.NONE)

    def test_corrupt_existing_result_fails_closed_at_start(self):
        # Regression: corrupt result is not 'nothing processed yet'.
        self.rp.write_text("{broken", encoding="utf-8")
        with self.assertRaises(WatchdogHandoffError):
            self.cycle()

    def test_same_path_refused_and_newer_sequence_advances(self):
        # Regression: result must not overwrite observation; newer seq still flows.
        with self.assertRaises(WatchdogHandoffError):
            WatchdogCycle(self.wd, self.op, self.op)
        publish_observation(self.op, 1, obs())
        c = self.cycle(); c.run_once(now=T0, max_age_seconds=30)
        t1 = T0 + timedelta(seconds=5)
        publish_observation(self.op, 2, obs(t1))
        self.assertEqual(c.run_once(now=t1, max_age_seconds=30).sequence, 2)
        self.assertEqual(c.last_sequence, 2)

if __name__ == "__main__":
    unittest.main()
