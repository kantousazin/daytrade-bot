import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.preg2_reconciliation_state import (
    ReconciliationStateStore, recorded_reconcile)

JST = timezone(timedelta(hours=9))
D1, D2 = date(2026, 12, 10), date(2026, 12, 11)


def at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=JST)


class TestReconciliationState(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sub" / "journal.jsonl"
        self.store = ReconciliationStateStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_missing_is_empty_and_roundtrip_survives_restart(self):
        # 退行: 再起動で完了日を失い照合をやり直す／欠落を破損扱いする
        self.assertEqual(self.store.completed_dates(), ())
        self.store.record_completed(D2, completed_at=at(D2, 17))
        self.store.record_completed(D1, completed_at=at(D2, 17, 5))
        self.assertEqual(ReconciliationStateStore(self.path).completed_dates(),
                         (D1, D2))

    def test_duplicate_and_early_or_naive_claims_rejected(self):
        # 退行: 二重記録や17:00前の完了主張を通し未照合日を完了扱いする
        self.store.record_completed(D1, completed_at=at(D1, 17))
        with self.assertRaises(ValueError):
            self.store.record_completed(D1, completed_at=at(D1, 18))
        with self.assertRaises(ValueError):
            self.store.record_completed(D2, completed_at=at(D2, 16, 59))
        with self.assertRaises(ValueError):
            self.store.record_completed(
                D2, completed_at=datetime(2026, 12, 11, 17))
        self.assertEqual(self.store.completed_dates(), (D1,))

    def test_corrupt_journal_fails_closed_on_read_and_append(self):
        # 退行: 破損・未知キーを読み飛ばし完了状態を黙って欠落させる
        self.path.parent.mkdir(parents=True)
        for bad in ('{"schema_version": 1,',  # 途中切れ
                    json.dumps({"schema_version": 1, "type": "reconciled",
                                "business_date": "2026-12-10",
                                "completed_at": at(D1, 17).isoformat(),
                                "extra": 1}),
                    '{"schema_version":1,"schema_version":1,"type":"reconciled",'
                    '"business_date":"2026-12-10",'
                    f'"completed_at":"{at(D1, 17).isoformat()}"}}',
                    ""):
            self.path.write_text(bad + "\n", encoding="utf-8")
            with self.assertRaises(ValueError):
                self.store.completed_dates()
            with self.assertRaises(ValueError):
                self.store.record_completed(D2, completed_at=at(D2, 17))

    def test_recorded_reconcile_records_only_after_success(self):
        # 退行: 照合例外でも完了記録し、その日を二度と照合しない
        def boom(day):
            raise RuntimeError("fetch failed")
        run = recorded_reconcile(self.store, boom, now=lambda: at(D1, 17))
        with self.assertRaises(RuntimeError):
            run(D1)
        self.assertEqual(self.store.completed_dates(), ())
        seen = []
        recorded_reconcile(self.store, seen.append, now=lambda: at(D1, 17))(D1)
        self.assertEqual(seen, [D1])
        self.assertEqual(self.store.completed_dates(), (D1,))

    def test_bad_inputs_rejected(self):
        # 退行: datetimeや文字列パスを黙って受け日付境界をずらす
        with self.assertRaises(ValueError):
            ReconciliationStateStore("journal.jsonl")
        with self.assertRaises(ValueError):
            self.store.record_completed(at(D1, 17), completed_at=at(D1, 17))
        with self.assertRaises(ValueError):
            recorded_reconcile(self.store, None, now=lambda: at(D1, 17))


if __name__ == "__main__":
    unittest.main()
