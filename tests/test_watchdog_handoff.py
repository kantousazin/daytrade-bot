"""Watchdog file handoff tests: atomicity, monotonic sequence, fail-closed reads."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone

from daytrade_bot.p5_safety_priority import KillLevel
from daytrade_bot.watchdog import WatchdogObservation, WatchdogResult
from daytrade_bot.watchdog_handoff import (
    WatchdogHandoffError, publish_observation, publish_result,
    read_observation, read_result, require_fresh)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 11, 9, 30, tzinfo=JST)

def obs(at=T0):
    return WatchdogObservation(observed_at=at, connected=True,
        last_heartbeat_at=at, wal_intent_ids=(), open_orders=())

def result():
    return WatchdogResult(observed_at=T0, reason_codes=(),
        tripped_level=KillLevel.NONE, switch_level=KillLevel.NONE,
        orphan_order_ids=(), delayed_order_ids=(), heartbeat_age_seconds=0.0,
        detection_latency_bound_seconds=5.0)

class TestHandoff(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "obs.json"
    def tearDown(self):
        self.tmp.cleanup()

    def test_observation_round_trip_no_temp_left(self):
        # Regression: transport must preserve validated observation and leave no partial temp.
        publish_observation(self.p, 1, obs())
        env = read_observation(self.p)
        self.assertEqual((env.sequence, env.observation), (1, obs()))
        self.assertEqual([x.name for x in self.p.parent.iterdir()], ["obs.json"])

    def test_result_round_trip_and_schema_not_interchangeable(self):
        # Regression: a result file read as observation must not become a healthy observation.
        publish_result(self.p, 0, result())
        self.assertEqual(read_result(self.p).result, result())
        with self.assertRaises(WatchdogHandoffError):
            read_observation(self.p)

    def test_sequence_equality_and_regression_refused(self):
        # Regression: replayed/old writer must not replace newer observation.
        publish_observation(self.p, 2, obs())
        for seq in (2, 1):
            with self.assertRaises(WatchdogHandoffError):
                publish_observation(self.p, seq, obs(T0 + timedelta(seconds=1)))
        self.assertEqual(read_observation(self.p).sequence, 2)

    def test_corrupt_existing_not_overwritten(self):
        # Regression: corruption evidence must not be silently erased by next publish.
        self.p.write_text("{broken", encoding="utf-8")
        with self.assertRaises(WatchdogHandoffError):
            publish_observation(self.p, 1, obs())
        self.assertEqual(self.p.read_text(encoding="utf-8"), "{broken")

    def test_missing_corrupt_unknown_key_fail_closed(self):
        # Regression: missing/corrupt handoff is never None or healthy.
        with self.assertRaises(WatchdogHandoffError):
            read_observation(self.p)
        self.p.write_text("[]", encoding="utf-8")
        with self.assertRaises(WatchdogHandoffError):
            read_observation(self.p)
        publish_path = Path(self.tmp.name) / "ok.json"
        publish_observation(publish_path, 1, obs())
        data = json.loads(publish_path.read_text()); data["extra"] = 1
        publish_path.write_text(json.dumps(data))
        with self.assertRaises(WatchdogHandoffError):
            read_observation(publish_path)

    def test_bool_sequence_rejected(self):
        # Regression: True == 1 must not pass as sequence 1.
        with self.assertRaises(WatchdogHandoffError):
            publish_observation(self.p, True, obs())

    def test_freshness_boundary_stale_future_naive(self):
        # Regression: exact max age passes, older/future/naive must fail closed.
        publish_observation(self.p, 1, obs())
        env = read_observation(self.p)
        self.assertIs(require_fresh(env, now=T0 + timedelta(seconds=30), max_age_seconds=30), env)
        with self.assertRaises(WatchdogHandoffError):
            require_fresh(env, now=T0 + timedelta(seconds=31), max_age_seconds=30)
        with self.assertRaises(WatchdogHandoffError):
            require_fresh(env, now=T0 - timedelta(seconds=1), max_age_seconds=30)
        with self.assertRaises(WatchdogHandoffError):
            require_fresh(env, now=datetime(2026, 12, 11, 9, 30), max_age_seconds=30)

if __name__ == "__main__":
    unittest.main()
