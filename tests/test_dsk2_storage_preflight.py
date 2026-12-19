"""DSK-2 tests: storage adapter + pure preflight extension."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import errno
import hashlib
import os
import tempfile
import unittest
from unittest import mock

from daytrade_bot.dsk2_storage_preflight import (
    MIN_FREE_BYTES_PROVISIONAL, PROBE_EACCES, PROBE_ENOSPC, PROBE_ERROR,
    PROBE_NOT_RUN, PROBE_OK, REASON_FREE_BELOW_MINIMUM, REASON_FREE_UNKNOWN,
    REASON_ORDER, REASON_PROBE_EACCES, REASON_PROBE_ENOSPC,
    REASON_PROBE_FAILED, REASON_PROBE_NOT_RUN,
    ShutilStorageProbeAdapter, StorageEntryHaltLatch, StorageObservation,
    evaluate_storage_preflight,
)

BIG = MIN_FREE_BYTES_PROVISIONAL * 4


def _obs(free=BIG, status=PROBE_OK):
    return StorageObservation(free_bytes=free, probe_status=status)


class TestPureEvaluation(unittest.TestCase):
    def test_ok_passes_and_thresholds_provisional(self):
        # Regression: healthy storage must not latch, and thresholds must stay marked PROVISIONAL.
        r = evaluate_storage_preflight(_obs())
        self.assertFalse(r.entry_halt_latched)
        self.assertEqual(r.reason_codes, ())
        self.assertTrue(r.thresholds_provisional)

    def test_below_minimum_latches(self):
        # Regression: free space below the provisional minimum must latch ENTRY_HALT.
        r = evaluate_storage_preflight(_obs(free=MIN_FREE_BYTES_PROVISIONAL - 1))
        self.assertTrue(r.entry_halt_latched)
        self.assertEqual(r.reason_codes, (REASON_FREE_BELOW_MINIMUM,))

    def test_exact_minimum_passes(self):
        # Regression: exactly at the minimum is sufficient (boundary is inclusive).
        r = evaluate_storage_preflight(_obs(free=MIN_FREE_BYTES_PROVISIONAL))
        self.assertFalse(r.entry_halt_latched)

    def test_unknown_free_latches(self):
        # Regression: unmeasurable free space must fail closed, not pass.
        r = evaluate_storage_preflight(_obs(free=None))
        self.assertEqual(r.reason_codes, (REASON_FREE_UNKNOWN,))

    def test_probe_statuses_map_to_fixed_reasons(self):
        # Regression: ENOSPC/EACCES/other/not-run probe outcomes map to their fixed codes.
        self.assertEqual(evaluate_storage_preflight(_obs(status=PROBE_ENOSPC)).reason_codes, (REASON_PROBE_ENOSPC,))
        self.assertEqual(evaluate_storage_preflight(_obs(status=PROBE_EACCES)).reason_codes, (REASON_PROBE_EACCES,))
        self.assertEqual(evaluate_storage_preflight(_obs(status=PROBE_ERROR)).reason_codes, (REASON_PROBE_FAILED,))
        self.assertEqual(evaluate_storage_preflight(_obs(status=PROBE_NOT_RUN)).reason_codes, (REASON_PROBE_NOT_RUN,))

    def test_reason_order_is_fixed(self):
        # Regression: reason codes follow REASON_ORDER regardless of which checks fired.
        r = evaluate_storage_preflight(_obs(free=None, status=PROBE_ENOSPC))
        self.assertEqual(r.reason_codes, (REASON_FREE_UNKNOWN, REASON_PROBE_ENOSPC))
        self.assertEqual(r.reason_codes, tuple(c for c in REASON_ORDER if c in r.reason_codes))

    def test_purity_determinism(self):
        # Regression: the evaluation is pure; identical inputs give equal results.
        self.assertEqual(evaluate_storage_preflight(_obs(free=1, status=PROBE_ERROR)),
                         evaluate_storage_preflight(_obs(free=1, status=PROBE_ERROR)))

    def test_invalid_inputs_fail_closed(self):
        # Regression: negative free bytes / unknown probe status / bad threshold are rejected.
        with self.assertRaises(ValueError):
            _obs(free=-1)
        with self.assertRaises(ValueError):
            _obs(status="weird")
        with self.assertRaises(ValueError):
            evaluate_storage_preflight(_obs(), min_free_bytes=0)


class TestAdapter(unittest.TestCase):
    def test_real_adapter_probe_leaves_no_contamination(self):
        # Regression: the probe must not modify the production WAL nor leave files behind.
        with tempfile.TemporaryDirectory() as d:
            wal = Path(d) / "order.wal"
            wal.write_bytes(b'{"seq":1}\n')
            before = hashlib.sha256(wal.read_bytes()).hexdigest()
            obs = ShutilStorageProbeAdapter(d).measure()
            self.assertEqual(obs.probe_status, PROBE_OK)
            self.assertIsNotNone(obs.free_bytes)
            self.assertGreater(obs.free_bytes, 0)
            self.assertEqual(hashlib.sha256(wal.read_bytes()).hexdigest(), before)
            self.assertEqual(sorted(os.listdir(d)), ["order.wal"])

    def test_adapter_enospc_mock(self):
        # Regression: an ENOSPC probe failure surfaces as the enospc status, never as ok.
        with tempfile.TemporaryDirectory() as d:
            with mock.patch("daytrade_bot.dsk2_storage_preflight.tempfile.mkstemp",
                            side_effect=OSError(errno.ENOSPC, "no space")):
                obs = ShutilStorageProbeAdapter(d).measure()
            self.assertEqual(obs.probe_status, PROBE_ENOSPC)
            self.assertEqual(os.listdir(d), [])

    def test_adapter_eacces_mock(self):
        # Regression: an EACCES probe failure surfaces as the eacces status.
        with tempfile.TemporaryDirectory() as d:
            with mock.patch("daytrade_bot.dsk2_storage_preflight.tempfile.mkstemp",
                            side_effect=OSError(errno.EACCES, "denied")):
                obs = ShutilStorageProbeAdapter(d).measure()
            self.assertEqual(obs.probe_status, PROBE_EACCES)

    def test_adapter_fsync_failure_maps_to_error_and_cleans_up(self):
        # Regression: a mid-probe fsync failure is an error status and the probe file is removed.
        with tempfile.TemporaryDirectory() as d:
            with mock.patch("daytrade_bot.dsk2_storage_preflight.os.fsync",
                            side_effect=OSError(errno.EIO, "io")):
                obs = ShutilStorageProbeAdapter(d).measure()
            self.assertEqual(obs.probe_status, PROBE_ERROR)
            self.assertEqual(os.listdir(d), [])


class TestLatch(unittest.TestCase):
    def test_latch_is_monotonic_and_exit_always_allowed(self):
        # Regression: once latched, a later healthy result never clears it; exits stay allowed.
        latch = StorageEntryHaltLatch()
        self.assertTrue(latch.can_place_new_buy())
        latch.apply(evaluate_storage_preflight(_obs(free=0)))
        self.assertTrue(latch.latched)
        self.assertFalse(latch.can_place_new_buy())
        self.assertTrue(latch.can_place_exit())
        latch.apply(evaluate_storage_preflight(_obs()))
        self.assertTrue(latch.latched)
        self.assertEqual(latch.reason_codes, (REASON_FREE_BELOW_MINIMUM,))


if __name__ == "__main__":
    unittest.main()
