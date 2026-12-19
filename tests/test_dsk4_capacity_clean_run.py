"""DSK-4 テスト。各テストは完了条件の退行検知用。"""
import hashlib
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.dsk4_capacity_clean_run import (  # noqa: E402
    DISQUALIFYING_KINDS,
    MEASUREMENT_ITEMS,
    RECOVERY_STEPS,
    CapacityAnomalyKind,
    CapacityAnomalyLedger,
    CapacityAnomalyRecord,
    CapacityDaySummary,
    CorruptedEvidence,
    PreG2MeasurementChecklist,
    assert_can_proceed_to_g2,
    count_clean_run_days,
    hash_preserved_bytes,
    validate_recovery_steps,
)

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 21)
DAY2 = date(2026, 12, 22)


def rec(kind, day=DAY, **kw):
    return CapacityAnomalyRecord(
        trading_day=day,
        occurred_at=datetime(day.year, day.month, day.day, 10, 0, tzinfo=JST),
        kind=kind, **kw)


class TestCleanRunExclusions(unittest.TestCase):
    def test_all_four_kinds_are_disqualifying(self):
        # 退行検知: 除外4項目のいずれかが対象から外れたら検出
        self.assertEqual(DISQUALIFYING_KINDS, frozenset(CapacityAnomalyKind))
        self.assertEqual(len(CapacityAnomalyKind), 4)

    def test_each_kind_disqualifies_even_without_loss_or_external(self):
        # 完了条件: 4項目はいずれも無損失・外部起因でも不算入
        for kind in CapacityAnomalyKind:
            for kw in ({}, {"had_loss": False}, {"external_cause": True}):
                s = CapacityDaySummary(trading_day=DAY, anomaly_kinds=(kind,), **kw)
                self.assertFalse(s.clean_run_counted, (kind, kw))
                self.assertEqual(count_clean_run_days([s]), ())

    def test_clean_day_counted_sorted_and_duplicate_rejected(self):
        a = CapacityDaySummary(trading_day=DAY2)
        b = CapacityDaySummary(trading_day=DAY)
        self.assertEqual(count_clean_run_days([a, b]), (DAY, DAY2))
        with self.assertRaises(ValueError):
            count_clean_run_days([b, CapacityDaySummary(trading_day=DAY)])

    def test_no_retroactive_relaxation_via_flags(self):
        # 退行検知: 遡及緩和禁止 — フラグで算入へ戻せる経路ができたら検出
        s = CapacityDaySummary(trading_day=DAY,
                               anomaly_kinds=(CapacityAnomalyKind.BULK_SHED,),
                               had_loss=False, external_cause=True)
        self.assertFalse(s.clean_run_counted)
        with self.assertRaises(Exception):
            s.anomaly_kinds = ()  # frozen: 緩和方向の書換え不可


class TestRecordAndLedger(unittest.TestCase):
    def test_secret_and_unknown_fields_rejected(self):
        base = rec(CapacityAnomalyKind.BULK_SHED, store_id="order_wal").to_dict()
        for bad in ({"token": "x"}, {"account_id": "1"}, {"memo": "x"}):
            with self.assertRaises(ValueError):
                CapacityAnomalyRecord.from_dict(dict(base, **bad))

    def test_roundtrip_and_persistence(self):
        r = rec(CapacityAnomalyKind.WRITE_FAILURE_OR_POISONED, store_id="order_wal")
        self.assertEqual(CapacityAnomalyRecord.from_dict(r.to_dict()), r)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "dsk4.jsonl"
            ledger = CapacityAnomalyLedger(path)
            ledger.record(r)
            self.assertFalse(ledger.is_clean_run_day(DAY))
            self.assertTrue(ledger.is_clean_run_day(DAY2))
            self.assertFalse(CapacityAnomalyLedger(path).is_clean_run_day(DAY))

    def test_invalid_inputs_fail_closed(self):
        with self.assertRaises(ValueError):
            rec(CapacityAnomalyKind.BULK_SHED, store_id="  ")
        with self.assertRaises(ValueError):
            CapacityAnomalyRecord(trading_day=DAY, occurred_at=datetime(2026, 12, 21, 10, 0),
                                  kind=CapacityAnomalyKind.BULK_SHED)


class TestEvidenceAndRecovery(unittest.TestCase):
    def test_evidence_hash_matches_sha256_and_size(self):
        # 完了条件: 破損原本のハッシュ保全が実バイト列と一致すること
        data = b'{"intent":1}\n{"partial'
        ev = hash_preserved_bytes(DAY, "order_wal", data)
        self.assertEqual(ev.sha256, hashlib.sha256(data).hexdigest())
        self.assertEqual(ev.byte_size, len(data))

    def test_evidence_validation_fail_closed(self):
        with self.assertRaises(ValueError):
            CorruptedEvidence(trading_day=DAY, store_id="order_wal", sha256="zz", byte_size=1)
        with self.assertRaises(ValueError):
            hash_preserved_bytes(DAY, "order_wal", "not-bytes")

    def test_recovery_steps_fixed_order_only(self):
        # 完了条件: 手動復旧は固定順の全ステップ完了時のみ可
        self.assertTrue(validate_recovery_steps(RECOVERY_STEPS))
        with self.assertRaises(ValueError):
            validate_recovery_steps(RECOVERY_STEPS[:-1])  # 未完了
        with self.assertRaises(ValueError):
            validate_recovery_steps(tuple(reversed(RECOVERY_STEPS)))  # 順序違い
        with self.assertRaises(ValueError):
            validate_recovery_steps(RECOVERY_STEPS + ("extra",))


class TestPreG2MeasurementGate(unittest.TestCase):
    def test_incomplete_measurement_blocks_g2(self):
        # 完了条件: 実測未完了では G2 へ進めないこと
        self.assertEqual(len(MEASUREMENT_ITEMS), 4)
        empty = PreG2MeasurementChecklist()
        self.assertFalse(empty.can_proceed_to_g2)
        self.assertEqual(empty.missing_items, MEASUREMENT_ITEMS)
        with self.assertRaises(ValueError):
            assert_can_proceed_to_g2(empty)
        partial = PreG2MeasurementChecklist(host_os_fs=True, fcntl_available=True)
        with self.assertRaises(ValueError):
            assert_can_proceed_to_g2(partial)

    def test_complete_measurement_allows_g2_gate(self):
        full = PreG2MeasurementChecklist(host_os_fs=True, fcntl_available=True,
                                         daily_write_bytes=True, ballast_real_behavior=True)
        self.assertTrue(full.is_complete)
        self.assertTrue(assert_can_proceed_to_g2(full))


if __name__ == "__main__":
    unittest.main()
