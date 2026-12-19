"""DSK-3 tests: staged capacity guard, exit-only ballast, no unrecorded orders."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import os
import tempfile
import unittest

from daytrade_bot.dsk3_capacity_guard import (
    BALLAST_FILENAME, CapacityGuard, CapacityLevel, CapacityThresholds,
    EmergencyBallast, classify_capacity, execute_recorded_order,
)

T = CapacityThresholds(bulk_shed_free_bytes=1000, entry_halt_free_bytes=500,
                       exit_critical_free_bytes=100)
BIG = 10_000


class TestThresholdsAndClassify(unittest.TestCase):
    def test_monotonicity_enforced_and_provisional_forced(self):
        # Regression: BULK_SHED > ENTRY_HALT > EXIT_CRITICAL > 0 must hold and
        # thresholds must stay marked PROVISIONAL until Pre-G2 measurement.
        with self.assertRaises(ValueError):
            CapacityThresholds(bulk_shed_free_bytes=500, entry_halt_free_bytes=500,
                               exit_critical_free_bytes=100)
        with self.assertRaises(ValueError):
            CapacityThresholds(bulk_shed_free_bytes=1000, entry_halt_free_bytes=500,
                               exit_critical_free_bytes=0)
        with self.assertRaises(ValueError):
            CapacityThresholds(thresholds_provisional=False)
        self.assertTrue(T.thresholds_provisional)

    def test_classify_boundaries(self):
        # Regression: boundary bytes belong to the less severe level.
        self.assertIs(classify_capacity(1000, T), CapacityLevel.NORMAL)
        self.assertIs(classify_capacity(999, T), CapacityLevel.BULK_SHED)
        self.assertIs(classify_capacity(500, T), CapacityLevel.BULK_SHED)
        self.assertIs(classify_capacity(499, T), CapacityLevel.ENTRY_HALT)
        self.assertIs(classify_capacity(100, T), CapacityLevel.ENTRY_HALT)
        self.assertIs(classify_capacity(99, T), CapacityLevel.EXIT_CRITICAL)
        self.assertIs(classify_capacity(0, T), CapacityLevel.EXIT_CRITICAL)

    def test_unknown_free_fails_closed(self):
        # Regression: unmeasurable free space must not pass as healthy.
        self.assertIs(classify_capacity(None, T), CapacityLevel.EXIT_CRITICAL)
        with self.assertRaises(ValueError):
            classify_capacity(-1, T)


class TestGuardProgression(unittest.TestCase):
    def test_water_level_scenario(self):
        # Regression: as free space falls, bulk writes shed first, then new
        # buys halt, while exits/cancels/reconciliation keep passing.
        g = CapacityGuard(T)
        self.assertTrue(g.can_write_bulk())
        self.assertTrue(g.can_place_new_buy())
        g.apply(999)  # BULK_SHED
        self.assertFalse(g.can_write_bulk())
        self.assertTrue(g.can_place_new_buy())
        self.assertTrue(g.can_place_exit())
        g.apply(499)  # ENTRY_HALT
        self.assertFalse(g.can_place_new_buy())
        self.assertTrue(g.can_place_exit())
        self.assertTrue(g.can_cancel())
        self.assertTrue(g.can_reconcile())
        g.apply(99)  # EXIT_CRITICAL
        self.assertFalse(g.can_place_new_buy())
        self.assertTrue(g.can_place_exit())

    def test_level_is_monotonic(self):
        # Regression: a later healthy reading never lowers the latched level.
        g = CapacityGuard(T)
        g.apply(50)
        self.assertIs(g.level, CapacityLevel.EXIT_CRITICAL)
        g.apply(BIG)
        self.assertIs(g.level, CapacityLevel.EXIT_CRITICAL)
        self.assertFalse(g.can_place_new_buy())


class _Recorder:
    def __init__(self, fail=False):
        self.calls = 0
        self.fail = fail

    def __call__(self):
        self.calls += 1
        if self.fail:
            raise OSError(28, "No space left on device")
        return object()


class TestBallast(unittest.TestCase):
    def _ballast(self, d):
        b = EmergencyBallast(d, size_bytes=4096)
        b.ensure_created()
        return b

    def test_create_fixed_size_and_idempotent(self):
        # Regression: ballast is pre-allocated at the fixed size in the WAL dir.
        with tempfile.TemporaryDirectory() as d:
            b = self._ballast(d)
            self.assertEqual((Path(d) / BALLAST_FILENAME).stat().st_size, 4096)
            b.ensure_created()  # same size: no error
            with self.assertRaises(ValueError):
                EmergencyBallast(d, size_bytes=8192).ensure_created()

    def test_release_happy_path_exit_only(self):
        # Regression: release fires for exit work at EXIT_CRITICAL with a position.
        with tempfile.TemporaryDirectory() as d:
            b = self._ballast(d)
            r = b.release(has_position=True, purpose="exit_sell",
                          level=CapacityLevel.EXIT_CRITICAL,
                          detected_before_write=True, store_poisoned=False)
            self.assertTrue(r.released)
            self.assertFalse((Path(d) / BALLAST_FILENAME).exists())
            self.assertTrue(b.released)

    def test_release_never_for_new_buy_or_without_position(self):
        # Regression: ballast must never be spent to enable a new buy, nor
        # when there is nothing to settle.
        with tempfile.TemporaryDirectory() as d:
            b = self._ballast(d)
            r = b.release(has_position=True, purpose="new_buy",
                          level=CapacityLevel.EXIT_CRITICAL,
                          detected_before_write=True, store_poisoned=False)
            self.assertFalse(r.released)
            r = b.release(has_position=False, purpose="exit_sell",
                          level=CapacityLevel.EXIT_CRITICAL,
                          detected_before_write=True, store_poisoned=False)
            self.assertFalse(r.released)
            self.assertTrue((Path(d) / BALLAST_FILENAME).exists())

    def test_release_blocked_when_poisoned_or_after_write(self):
        # Regression: a poisoned store / post-failure detection never releases
        # the ballast for a re-append to the same store.
        with tempfile.TemporaryDirectory() as d:
            b = self._ballast(d)
            r = b.release(has_position=True, purpose="exit_sell",
                          level=CapacityLevel.EXIT_CRITICAL,
                          detected_before_write=True, store_poisoned=True)
            self.assertFalse(r.released)
            self.assertEqual(r.reason, "store_poisoned")
            r = b.release(has_position=True, purpose="exit_sell",
                          level=CapacityLevel.EXIT_CRITICAL,
                          detected_before_write=False, store_poisoned=False)
            self.assertFalse(r.released)
            self.assertTrue((Path(d) / BALLAST_FILENAME).exists())

    def test_release_at_most_once_and_level_required(self):
        # Regression: release fires at most once and only at EXIT_CRITICAL.
        with tempfile.TemporaryDirectory() as d:
            b = self._ballast(d)
            r = b.release(has_position=True, purpose="exit_sell",
                          level=CapacityLevel.ENTRY_HALT,
                          detected_before_write=True, store_poisoned=False)
            self.assertFalse(r.released)
            self.assertTrue(b.release(has_position=True, purpose="cancel",
                                      level=CapacityLevel.EXIT_CRITICAL,
                                      detected_before_write=True,
                                      store_poisoned=False).released)
            r = b.release(has_position=True, purpose="exit_sell",
                          level=CapacityLevel.EXIT_CRITICAL,
                          detected_before_write=True, store_poisoned=False)
            self.assertFalse(r.released)
            self.assertEqual(r.reason, "already_released")


class TestRecordedExecution(unittest.TestCase):
    def test_record_then_place(self):
        # Regression: a successful INTENT record is followed by exactly one place.
        g = CapacityGuard(T)
        rec, place = _Recorder(), _Recorder()
        r = execute_recorded_order(kind="exit_sell", guard=g,
                                   record_intent=rec, place_order=place)
        self.assertEqual(r.status, "placed")
        self.assertEqual((rec.calls, place.calls), (1, 1))

    def test_new_buy_blocked_at_entry_halt_records_nothing(self):
        # Regression: at ENTRY_HALT a new buy is blocked before any record/place.
        g = CapacityGuard(T)
        g.apply(499)
        rec, place = _Recorder(), _Recorder()
        r = execute_recorded_order(kind="new_buy", guard=g,
                                   record_intent=rec, place_order=place)
        self.assertEqual(r.status, "blocked")
        self.assertEqual((rec.calls, place.calls), (0, 0))

    def test_record_failure_means_zero_unrecorded_sells_and_hard_stop(self):
        # Regression: if INTENT persistence fails, the sell order is sent
        # zero times and the guard latches HARD_STOP + manual handover.
        g = CapacityGuard(T)
        rec, place = _Recorder(fail=True), _Recorder()
        r = execute_recorded_order(kind="exit_sell", guard=g,
                                   record_intent=rec, place_order=place,
                                   has_position=True)
        self.assertEqual(r.status, "hard_stop")
        self.assertEqual(place.calls, 0)
        self.assertTrue(g.hard_stop)
        self.assertTrue(g.manual_handover_required)
        self.assertFalse(g.can_place_exit())

    def test_exit_critical_releases_ballast_before_recording(self):
        # Regression: at EXIT_CRITICAL the ballast is released pre-write and
        # the exit then records and places normally.
        with tempfile.TemporaryDirectory() as d:
            b = EmergencyBallast(d, size_bytes=4096)
            b.ensure_created()
            g = CapacityGuard(T)
            g.apply(50)
            rec, place = _Recorder(), _Recorder()
            r = execute_recorded_order(kind="exit_sell", guard=g,
                                       record_intent=rec, place_order=place,
                                       ballast=b, has_position=True)
            self.assertEqual(r.status, "placed")
            self.assertTrue(r.ballast_released)
            self.assertEqual((rec.calls, place.calls), (1, 1))

    def test_poisoned_store_no_release_no_record_no_place(self):
        # Regression: even with ballast available, a poisoned store gets zero
        # re-appends and zero orders; the outcome is HARD_STOP.
        with tempfile.TemporaryDirectory() as d:
            b = EmergencyBallast(d, size_bytes=4096)
            b.ensure_created()
            g = CapacityGuard(T)
            g.apply(50)
            rec, place = _Recorder(), _Recorder()
            r = execute_recorded_order(kind="exit_sell", guard=g,
                                       record_intent=rec, place_order=place,
                                       ballast=b, has_position=True,
                                       store_poisoned=True)
            self.assertEqual(r.status, "hard_stop")
            self.assertEqual((rec.calls, place.calls), (0, 0))
            self.assertTrue((Path(d) / BALLAST_FILENAME).exists())
            self.assertTrue(g.hard_stop)


if __name__ == "__main__":
    unittest.main()
