"""Paper daily audit journal: durable, non-replaceable, revalidated results."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import json
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from daytrade_bot.paper_daily_audit import (
    VERDICT_CLEAN, VERDICT_VIOLATION, PaperFillObservation, PositionSnapshot,
    build_paper_daily_audit)
from daytrade_bot.paper_daily_audit_journal import PaperDailyAuditJournal

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 11)


def audit(day=DAY, residual=False, fills=1):
    observations = [PaperFillObservation(
        order_id=f"o{i}", symbol="7203", side="buy", qty=100,
        theoretical_price=Decimal("1000"),
        board_reference_price=Decimal("1001.5"),
        at=datetime.combine(day, datetime.min.time(), JST) + timedelta(hours=10, minutes=i))
        for i in range(fills)]
    return build_paper_daily_audit(
        day, observations,
        PositionSnapshot(at=datetime(day.year, day.month, day.day, 15, 23, tzinfo=JST),
                         positions={"7203": 100} if residual else {}))


class TestJournal(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "audits.jsonl"
        self.journal = PaperDailyAuditJournal(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_round_trip_sorted_with_exact_decimals(self):
        # Regression: restart must recover audits exactly, not via float.
        later, earlier = audit(DAY + timedelta(days=3)), audit(DAY, residual=True)
        self.journal.record(later)
        self.journal.record(earlier)
        self.assertEqual(PaperDailyAuditJournal(self.path).audits(), (earlier, later))
        self.assertEqual(earlier.mean_adverse_bps, Decimal("15.0"))

    def test_missing_file_is_empty_and_zero_fills_round_trip(self):
        # Regression: no file means no days yet; unevaluated values stay None.
        self.assertEqual(self.journal.audits(), ())
        empty = audit(fills=0)
        self.journal.record(empty)
        self.assertEqual(self.journal.audits(), (empty,))

    def test_same_day_cannot_replace_violation_with_clean(self):
        # Regression: a bad day must not be overwritten by a later clean result.
        bad = audit(residual=True)
        self.assertEqual(bad.verdict, VERDICT_VIOLATION)
        self.journal.record(bad)
        with self.assertRaises(ValueError):
            self.journal.record(audit())
        self.assertEqual(self.journal.audits(), (bad,))

    def test_inconsistent_audit_refused_before_writing(self):
        # Regression: hand-built clean verdict over a residual must not persist.
        with self.assertRaises(ValueError):
            self.journal.record(replace(audit(residual=True), verdict=VERDICT_CLEAN))
        with self.assertRaises(ValueError):
            self.journal.record(replace(audit(), residual_shares_1523=100))
        self.assertFalse(self.path.exists())

    def test_tampered_and_corrupt_lines_fail_closed(self):
        # Regression: editing verdict on disk, or corruption, is not a clean day.
        self.journal.record(audit(residual=True))
        record = json.loads(self.path.read_text(encoding="utf-8"))
        record["verdict"] = VERDICT_CLEAN
        self.path.write_text(json.dumps(record) + "\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.journal.audits()
        for text in ("{broken\n", "\n", json.dumps({**record, "extra": 1}) + "\n"):
            self.path.write_text(text, encoding="utf-8")
            with self.assertRaises(ValueError):
                self.journal.audits()


if __name__ == "__main__":
    unittest.main()
