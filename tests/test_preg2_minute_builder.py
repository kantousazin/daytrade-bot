import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from daytrade_bot.preg2_minute_builder import (
    JST, BoardObservation, RealtimeMinuteBuilder,
)

DAY = date(2026, 12, 10)
D = Decimal


def at(h, m, s=0):
    return datetime(2026, 12, 10, h, m, s, tzinfo=JST)


def obs(h, m, s, price, cum, code="72030"):
    return BoardObservation(code, at(h, m, s), D(price), cum)


def builder(delay=timedelta(seconds=5)):
    return RealtimeMinuteBuilder(DAY, delay)


class TestRealtimeMinuteBuilder(unittest.TestCase):
    def test_ohlc_and_volume_delta(self):
        # 退行: 累積出来高をそのままバー出来高にすると赤
        b = builder()
        b.ingest(obs(9, 0, 10, "1000", 500))
        b.ingest(obs(9, 0, 40, "1010", 800))
        b.ingest(obs(9, 1, 5, "990", 900))
        bars = b.advance(at(9, 2, 5))
        self.assertEqual(len(bars), 2)
        self.assertEqual((bars[0].open, bars[0].high, bars[0].low, bars[0].close),
                         (D(1000), D(1010), D(1000), D(1010)))
        self.assertEqual(bars[0].volume, 800)
        self.assertEqual(bars[1].volume, 100)

    def test_watermark_delay_holds_bar(self):
        # 退行: 遅延なしで即確定すると赤
        b = builder(timedelta(seconds=30))
        b.ingest(obs(9, 0, 10, "1000", 100))
        self.assertEqual(b.advance(at(9, 1, 29)), ())
        self.assertEqual(len(b.advance(at(9, 1, 30))), 1)

    def test_late_observation_never_rewrites_finalized(self):
        b = builder()
        b.ingest(obs(9, 0, 10, "1000", 100))
        (bar,) = b.advance(at(9, 1, 5))
        r = b.ingest(obs(9, 0, 50, "2000", 999))
        self.assertEqual((r.accepted, r.reason), (False, "late_after_watermark"))
        self.assertEqual(b.finalized_bars, (bar,))
        self.assertEqual(b.dropped_counts["late_after_watermark"], 1)

    def test_late_for_minute_that_never_existed(self):
        # 退行: 確定済みバー集合だけで遅着判定すると、欠落分への遅着で
        # 過去バーが後から生えて赤
        b = builder()
        b.advance(at(9, 10))
        r = b.ingest(obs(9, 3, 0, "1000", 100))
        self.assertEqual(r.reason, "late_after_watermark")
        self.assertEqual(b.pending_count, 0)

    def test_session_boundaries(self):
        # 退行: 昼休み・プレクロージングにバーを作る/板寄せを落とすと赤
        b = builder(timedelta(0))
        self.assertEqual(b.ingest(obs(12, 0, 0, "1000", 100)).reason, "outside_session")
        self.assertTrue(b.ingest(obs(11, 30, 3, "1000", 100)).accepted)
        self.assertTrue(b.ingest(obs(15, 24, 59, "1010", 200)).accepted)
        self.assertEqual(b.ingest(obs(15, 27, 0, "1010", 200)).reason, "outside_session")
        self.assertTrue(b.ingest(obs(15, 30, 2, "1020", 350)).accepted)
        bars = b.advance(at(15, 31))
        self.assertEqual([x.start.strftime("%H:%M") for x in bars],
                         ["11:30", "15:24", "15:30"])
        self.assertEqual(bars[2].volume, 150)

    def test_no_trade_and_price_without_volume(self):
        b = builder()
        self.assertEqual(b.ingest(obs(9, 0, 1, "990", 0)).reason, "no_trade")
        self.assertTrue(b.ingest(obs(9, 0, 20, "1000", 100)).accepted)
        self.assertEqual(b.ingest(obs(9, 0, 30, "1000", 100)).reason, "no_trade")
        self.assertEqual(b.ingest(obs(9, 0, 40, "1050", 100)).reason,
                         "price_change_without_volume")
        (bar,) = b.advance(at(9, 1, 5))
        self.assertEqual((bar.open, bar.high, bar.volume), (D(1000), D(1000), 100))

    def test_regression_and_volume_decrease(self):
        b = builder()
        b.ingest(obs(9, 5, 0, "1000", 100))
        self.assertEqual(b.ingest(obs(9, 4, 0, "1000", 200)).reason,
                         "exchange_time_regression")
        self.assertEqual(b.ingest(obs(9, 6, 0, "1000", 50)).reason,
                         "cumulative_volume_decrease")

    def test_wrong_date_and_utc_conversion(self):
        b = builder()
        r = b.ingest(BoardObservation("72030", datetime(2026, 12, 11, 9, 0, tzinfo=JST),
                                      D(1000), 100))
        self.assertEqual(r.reason, "wrong_date")
        # 00:00 UTC = 09:00 JST
        r = b.ingest(BoardObservation("72030", datetime(2026, 12, 10, 0, 0, 10,
                                                         tzinfo=timezone.utc), D(1000), 100))
        self.assertTrue(r.accepted)
        self.assertEqual(r.bar_start, at(9, 0))

    def test_codes_independent_and_sorted_output(self):
        b = builder()
        b.ingest(obs(9, 0, 10, "1000", 100, code="83060"))
        b.ingest(obs(9, 0, 10, "2000", 50, code="67580"))
        bars = b.advance(at(9, 1, 5))
        self.assertEqual([x.code for x in bars], ["67580", "83060"])

    def test_advance_backwards_and_bad_inputs_fail_closed(self):
        b = builder()
        b.advance(at(9, 10))
        with self.assertRaises(ValueError):
            b.advance(at(9, 9))
        with self.assertRaises(ValueError):
            RealtimeMinuteBuilder(DAY, timedelta(seconds=-1))
        with self.assertRaises(ValueError):
            builder().ingest(BoardObservation("72030", datetime(2026, 12, 10, 9, 0),
                                              D(1000), 100))
        with self.assertRaises(ValueError):
            builder().ingest(BoardObservation("72030", at(9, 0), 1000.5, 100))
        with self.assertRaises(ValueError):
            builder().ingest(obs(9, 0, 0, "1000", -1))


if __name__ == "__main__":
    unittest.main()
