from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.preg2_minute_builder import MinuteBar  # noqa: E402
from daytrade_bot.preg2_realtime_bar_journal import RealtimeBarJournal  # noqa: E402

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 11)


def bar(code="7203", hour=9, minute=0, close="100.5", volume=300):
    return MinuteBar(code, datetime(2026, 12, 11, hour, minute, tzinfo=JST),
                     Decimal("100"), Decimal("101"), Decimal("99.5"),
                     Decimal(close), volume, 2)


class RealtimeBarJournalTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp_path = Path(tmp.name)

    def test_roundtrip_sorted_and_decimal_exact(self):
        # 退行: 再起動後に確定バーが失われる／価格が浮動小数で丸まる
        tmp_path = self.tmp_path
        j = RealtimeBarJournal(tmp_path / "bars.jsonl", DAY)
        self.assertEqual(j.bars(), ())
        j.record_finalized([bar(minute=1), bar()])
        j.record_finalized([])
        self.assertEqual(RealtimeBarJournal(tmp_path / "bars.jsonl", DAY).bars(),
                         (bar(), bar(minute=1)))

    def test_duplicate_rejected_without_replacing(self):
        # 退行: 確定バーを後から別値で差し替えられる
        j = RealtimeBarJournal(self.tmp_path / "b.jsonl", DAY)
        j.record_finalized([bar()])
        with self.assertRaises(ValueError):
            j.record_finalized([bar(close="100.9")])
        with self.assertRaises(ValueError):
            j.record_finalized([bar(minute=2), bar(minute=2)])
        self.assertEqual(j.bars(), (bar(),))

    def test_invalid_batch_writes_nothing(self):
        # 退行: 場外・別日・出来高0のバーや、不正バッチの部分書き込みが残る
        p = self.tmp_path / "b.jsonl"
        j = RealtimeBarJournal(p, DAY)
        for bad in (bar(hour=12, minute=0), bar(volume=0),
                    MinuteBar("7203", datetime(2026, 12, 10, 9, 0, tzinfo=JST),
                              Decimal(1), Decimal(1), Decimal(1), Decimal(1), 1, 1)):
            with self.assertRaises(ValueError):
                j.record_finalized([bar(), bad])
        self.assertFalse(p.exists())

    def test_corrupt_and_wrong_date_fail_closed(self):
        # 退行: 破損・別日ジャーナルを空や当日分として照合へ渡す
        p = self.tmp_path / "b.jsonl"
        RealtimeBarJournal(p, DAY).record_finalized([bar()])
        with self.assertRaises(ValueError):
            RealtimeBarJournal(p, date(2026, 12, 14)).bars()
        p.write_text(p.read_text() + "{broken\n")
        with self.assertRaises(ValueError):
            RealtimeBarJournal(p, DAY).bars()

    def test_tampered_ohlc_rejected(self):
        # 退行: 書き換えた不整合OHLCを読み戻しで素通しする
        p = self.tmp_path / "b.jsonl"
        RealtimeBarJournal(p, DAY).record_finalized([bar()])
        p.write_text(p.read_text().replace('"high": "101"', '"high": "100.1"'))
        with self.assertRaises(ValueError):
            RealtimeBarJournal(p, DAY).bars()


if __name__ == "__main__":
    unittest.main()
