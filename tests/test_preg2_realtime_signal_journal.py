import json
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from daytrade_bot.preg2_daily_reconciliation import SignalKey
from daytrade_bot.preg2_realtime_signal_journal import RealtimeSignalJournal

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 11)


def sig(code="7203", hour=9, minute=5, kind="entry", second=0, us=0):
    return SignalKey(code, datetime(2026, 12, 11, hour, minute, second, us, tzinfo=JST), kind)


class RealtimeSignalJournalTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.path = Path(self._tmp.name) / "signals.jsonl"
        self.j = RealtimeSignalJournal(self.path, DAY)

    def tearDown(self):
        self._tmp.cleanup()

    def test_roundtrip_sorted_exact(self):
        # 退行: 再起動後に記録済みシグナルが失われる／時刻が丸められる・JST正規化されない
        odd = sig(hour=10, minute=1, second=7, us=123456)
        utc = SignalKey("6758", datetime(2026, 12, 11, 0, 30, tzinfo=timezone.utc), "exit")
        self.j.record([odd, sig(code="9984")])
        self.j.record([utc, sig(kind="exit"), sig()])
        got = RealtimeSignalJournal(self.path, DAY).signals()
        self.assertEqual(got, (sig(), sig(kind="exit"), sig(code="9984"), utc, odd))
        self.assertEqual(got[3].at.utcoffset(), timedelta(hours=9))
        self.assertEqual(got[4].at.microsecond, 123456)

    def test_duplicates_rejected_file_unchanged(self):
        # 退行: 同一シグナルを再記録・二重計上できる（クラッシュ後の再試行を含む）
        self.j.record([sig()])
        before = self.path.read_bytes()
        for batch in ([sig(minute=6), sig(minute=6)], [sig(minute=7), sig()]):
            with self.subTest(batch=batch), self.assertRaises(ValueError):
                self.j.record(batch)
        self.assertEqual(self.path.read_bytes(), before)

    def test_invalid_batch_writes_nothing(self):
        # 退行: 別日・非SignalKey・str バッチで同バッチ内の有効シグナルが部分書き込みされる
        other_day = SignalKey("7203", datetime(2026, 12, 10, 9, 5, tzinfo=JST), "entry")
        late_utc = SignalKey("7203", datetime(2026, 12, 11, 15, 0, tzinfo=timezone.utc), "entry")
        for batch in ([sig(), other_day], [sig(), late_utc], [sig(), ("7203", "x", "entry")],
                      "7203", b"7203", None):
            with self.subTest(batch=batch), self.assertRaises(ValueError):
                self.j.record(batch)
        self.assertFalse(self.path.exists())

    def test_missing_reads_empty_and_empty_batch_creates_nothing(self):
        # 退行: 空バッチで空ファイルが作られる／欠落ファイルで例外になる
        self.assertEqual(self.j.signals(), ())
        self.j.record([])
        self.j.record(iter(()))
        self.assertFalse(self.path.exists())

    def test_corrupt_file_fails_closed(self):
        # 退行: 破損・改ざん・別日のジャーナルを照合入力として素通しする
        self.j.record([sig()])
        good = self.path.read_text(encoding="utf-8").rstrip("\n")
        rec = json.loads(good)

        def mutate(**kw):
            return json.dumps({**rec, **kw})
        variants = {
            "blank": good + "\n\n",
            "bad_json": good + "\n{broken\n",
            "dup_key": good[:-1] + ', "kind": "exit"}\n',
            "unknown_key": mutate(extra=1) + "\n",
            "missing_key": json.dumps({k: v for k, v in rec.items() if k != "kind"}) + "\n",
            "bool_schema": mutate(schema_version=True) + "\n",
            "wrong_type": mutate(type="finalized_bar") + "\n",
            "wrong_date": mutate(business_date="2026-12-10") + "\n",
            "naive_at": mutate(at="2026-12-11T09:05:00") + "\n",
            "nonstr_at": mutate(at=1) + "\n",
            "wrong_date_at": mutate(at="2026-12-10T09:05:00+09:00") + "\n",
            "blank_code": mutate(code=" ") + "\n",
            "nonstr_kind": mutate(kind=1) + "\n",
            "dup_signal": good + "\n" + good + "\n",
        }
        for name, text in variants.items():
            with self.subTest(name):
                self.path.write_text(text, encoding="utf-8")
                with self.assertRaises(ValueError):
                    self.j.signals()

    def test_constructor_validation(self):
        # 退行: str パスや datetime の対象日を黙って受け入れる
        with self.assertRaises(ValueError):
            RealtimeSignalJournal(str(self.path), DAY)
        with self.assertRaises(ValueError):
            RealtimeSignalJournal(self.path, datetime(2026, 12, 11, tzinfo=JST))


if __name__ == "__main__":
    unittest.main()
