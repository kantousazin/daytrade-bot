from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.preg2_durable_minute_bars import DurableMinuteBars  # noqa: E402
from daytrade_bot.preg2_minute_builder import (  # noqa: E402
    JST, BoardObservation, MinuteBar, RealtimeMinuteBuilder,
)
from daytrade_bot.preg2_realtime_bar_journal import RealtimeBarJournal  # noqa: E402

DAY = date(2026, 12, 11)
D = Decimal


def at(h, m, s=0):
    return datetime(2026, 12, 11, h, m, s, tzinfo=JST)


def obs(h, m, s, price, cum, code="72030"):
    return BoardObservation(code, at(h, m, s), D(price), cum)


def builder():
    return RealtimeMinuteBuilder(DAY, timedelta(seconds=5))


class DurableMinuteBarsTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "bars.jsonl"

    def journal(self, day=DAY):
        return RealtimeBarJournal(self.path, day)

    def test_advance_records_exactly_finalized_bars_once(self):
        # 退行: 確定バーを記録せずに返す／再advance・flushで二重記録すると赤
        b, j = builder(), self.journal()
        d = DurableMinuteBars(b, j)
        d.ingest(obs(9, 0, 10, "1000", 100))
        d.ingest(obs(9, 0, 10, "2000", 50, code="67580"))
        d.ingest(obs(9, 1, 10, "1010", 150))
        bars = d.advance(at(9, 1, 5))
        self.assertEqual(len(bars), 2)
        self.assertEqual(set(self.journal().bars()), set(bars))
        self.assertEqual(d.advance(at(9, 1, 30)), ())
        self.assertEqual(d.flush(), ())
        (late,) = d.advance(at(9, 2, 5))
        self.assertEqual(set(self.journal().bars()), set(bars) | {late})
        self.assertEqual(len(self.path.read_text().splitlines()), 3)

    def test_failure_before_write_propagates_and_later_flush_recovers(self):
        # 退行: 記録失敗を握りつぶす／失敗した確定バーが後のflushで失われると赤
        b, j = builder(), self.journal()
        d = DurableMinuteBars(b, j)
        d.ingest(obs(9, 0, 10, "1000", 100))

        def fail(bars):
            raise OSError("disk full")
        j.record_finalized = fail
        with self.assertRaises(OSError):
            d.advance(at(9, 1, 5))
        self.assertFalse(self.path.exists())
        del j.record_finalized
        recovered = d.flush()
        self.assertEqual(recovered, b.finalized_bars)
        self.assertEqual(self.journal().bars(), recovered)

    def test_failure_after_write_is_recognised_without_duplicate(self):
        # 退行: 書けた後のfsync例外で次flushが重複拒否に当たる／二重記録すると赤
        b, j = builder(), self.journal()
        d = DurableMinuteBars(b, j)
        d.ingest(obs(9, 0, 10, "1000", 100))
        real = j.record_finalized

        def write_then_fail(bars):
            real(bars)
            raise OSError("fsync failed")
        j.record_finalized = write_then_fail
        with self.assertRaises(OSError):
            d.advance(at(9, 1, 5))
        del j.record_finalized
        self.assertEqual(d.flush(), ())
        self.assertEqual(self.journal().bars(), b.finalized_bars)
        self.assertEqual(len(self.path.read_text().splitlines()), 1)

    def test_unrecorded_bars_block_watermark(self):
        # 退行: 未記録バーを残したまま次のバーを確定させる（ウォーターマーク前進）と赤
        b, j = builder(), self.journal()
        d = DurableMinuteBars(b, j)
        d.ingest(obs(9, 0, 10, "1000", 100))

        def fail(bars):
            raise OSError("disk full")
        j.record_finalized = fail
        with self.assertRaises(OSError):
            d.advance(at(9, 1, 5))
        d.ingest(obs(9, 1, 10, "1010", 150))
        with self.assertRaises(OSError):
            d.advance(at(9, 2, 5))
        self.assertEqual(len(b.finalized_bars), 1)
        self.assertEqual(b.pending_count, 1)
        # ウォーターマークが進んでいなければ 09:01 の観測は遅着扱いにならない
        self.assertTrue(d.ingest(obs(9, 1, 50, "1020", 200)).accepted)

    def test_fresh_builder_with_nonempty_journal_refused(self):
        # 退行: 再起動後の新ビルダーで既存ジャーナルを黙って再開すると赤
        d = DurableMinuteBars(builder(), self.journal())
        d.ingest(obs(9, 0, 10, "1000", 100))
        d.advance(at(9, 1, 5))
        with self.assertRaises(ValueError):
            DurableMinuteBars(builder(), self.journal())

    def test_same_key_differing_bar_refused_on_sync(self):
        # 退行: 同一キーで値の違うジャーナルバーを記録済みとみなすと赤
        b = builder()
        b.ingest(obs(9, 0, 10, "1000", 100))
        (mine,) = b.advance(at(9, 1, 5))
        other = MinuteBar(mine.code, mine.start, mine.open, mine.high, mine.low,
                          mine.close, mine.volume + 1, mine.observation_count)
        self.journal().record_finalized([other])
        with self.assertRaises(ValueError):
            DurableMinuteBars(b, self.journal())
        # 構築後に食い違いが生じた場合も同期時に拒否する
        self.path.unlink()
        d = DurableMinuteBars(b, self.journal())
        self.journal().record_finalized([other])
        with self.assertRaises(ValueError):
            d.flush()

    def test_date_mismatch_and_wrong_types_refused(self):
        # 退行: 別日のジャーナルや型違いの部品を受け付けると赤
        with self.assertRaises(ValueError):
            DurableMinuteBars(builder(), self.journal(date(2026, 12, 14)))
        with self.assertRaises(ValueError):
            DurableMinuteBars(object(), self.journal())
        with self.assertRaises(ValueError):
            DurableMinuteBars(builder(), object())

    def test_nothing_finalized_creates_no_file(self):
        # 退行: 確定バーが無いのに空ファイルを作る／空記録を呼ぶと赤
        d = DurableMinuteBars(builder(), self.journal())
        d.ingest(obs(9, 0, 10, "1000", 100))
        self.assertEqual(d.flush(), ())
        self.assertEqual(d.advance(at(9, 0, 30)), ())
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
