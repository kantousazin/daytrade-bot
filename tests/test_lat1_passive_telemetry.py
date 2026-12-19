"""LAT-1 受動計測のテスト。各テストは退行検知対象をコメントで明示する。"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.lat1_passive_telemetry import (
    DisconnectInterval,
    PassiveLatencyRecorder,
    QueueSnapshot,
    ReceiveObservation,
    ResourceSample,
    append_summaries_jsonl,
    ttl_exceedance_report,
)

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 21)
T0 = datetime(2026, 12, 21, 9, 0, 0, tzinfo=JST)


def _receive(**kw):
    base = dict(day=DAY, host="vm", received_at=T0 + timedelta(seconds=10),
                source_ts=T0)
    base.update(kw)
    return ReceiveObservation(**base)


class TestReceiveObservation(unittest.TestCase):
    def test_latency_from_source_ts(self):
        # 退行検知: 受信遅延は source_ts との差分で確定する
        self.assertEqual(_receive().receive_latency_seconds, Decimal("10"))
        self.assertFalse(_receive().via_rest_fallback)

    def test_rest_fallback_is_labelled(self):
        # 退行検知: source_ts が取れない場合は REST 代替として明示区分が付く
        obs = ReceiveObservation(day=DAY, host="gateway", received_at=T0,
                                  rest_round_trip_seconds=Decimal("1.25"))
        self.assertEqual(obs.receive_latency_seconds, Decimal("1.25"))
        self.assertTrue(obs.via_rest_fallback)

    def test_neither_source_nor_rest_is_rejected(self):
        # 退行検知: 遅延の根拠が無い観測を捏造して記録しない
        with self.assertRaises(ValueError):
            ReceiveObservation(day=DAY, host="vm", received_at=T0)

    def test_future_source_and_bad_values_rejected(self):
        # 退行検知: 未来の source_ts／float／負値は fail-closed
        with self.assertRaises(ValueError):
            _receive(source_ts=T0 + timedelta(seconds=20))
        with self.assertRaises(ValueError):
            _receive(rest_round_trip_seconds=1.5)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            _receive(processing_seconds=Decimal("-1"))

    def test_naive_datetime_and_unknown_host_rejected(self):
        # 退行検知: tz-naive 時刻と未知ホストは fail-closed
        with self.assertRaises(ValueError):
            _receive(received_at=datetime(2026, 12, 21, 9, 0, 10))
        with self.assertRaises(ValueError):
            _receive(host="windows")


class TestQueueAndDisconnect(unittest.TestCase):
    def test_oldest_wait_and_empty_queue(self):
        # 退行検知: 最古待ちは観測時刻との差分、空キューは 0
        snap = QueueSnapshot(day=DAY, observed_at=T0 + timedelta(seconds=30),
                             depth=3, oldest_enqueued_at=T0)
        self.assertEqual(snap.oldest_wait_seconds, Decimal("30"))
        empty = QueueSnapshot(day=DAY, observed_at=T0, depth=0)
        self.assertEqual(empty.oldest_wait_seconds, Decimal("0"))

    def test_queue_inconsistent_shapes_rejected(self):
        # 退行検知: 空なのに最古がある／滞留があるのに最古が無い形は拒否
        with self.assertRaises(ValueError):
            QueueSnapshot(day=DAY, observed_at=T0, depth=0, oldest_enqueued_at=T0)
        with self.assertRaises(ValueError):
            QueueSnapshot(day=DAY, observed_at=T0, depth=2)

    def test_disconnect_open_interval_has_no_duration(self):
        # 退行検知: 継続中の切断は時間を捏造せず件数だけ数える
        rec = PassiveLatencyRecorder()
        rec.record_disconnect(DisconnectInterval(day=DAY, started_at=T0))
        rec.record_disconnect(DisconnectInterval(
            day=DAY, started_at=T0, ended_at=T0 + timedelta(seconds=45)))
        s = rec.daily_summary(DAY)
        self.assertEqual(s["disconnect_count"], 2)
        self.assertEqual(s["disconnect_open_count"], 1)
        self.assertEqual(s["disconnect_total_seconds"], Decimal("45"))


class TestRecorderSummary(unittest.TestCase):
    def test_daily_summary_maxima_and_stale(self):
        # 退行検知: 日内最大（受信／処理／滞留／最古待ち）と stale 棄却数が集計される
        rec = PassiveLatencyRecorder()
        rec.record_receive(_receive(processing_seconds=Decimal("0.5")))
        rec.record_receive(ReceiveObservation(
            day=DAY, host="gateway", received_at=T0 + timedelta(seconds=3),
            rest_round_trip_seconds=Decimal("2"), processing_seconds=Decimal("1.5")))
        rec.record_queue(QueueSnapshot(day=DAY, observed_at=T0 + timedelta(seconds=30),
                                       depth=3, oldest_enqueued_at=T0))
        rec.record_resource(ResourceSample(day=DAY, host="vm", observed_at=T0,
                                           cpu_percent=Decimal("80"),
                                           disk_write_wait_percent=Decimal("5")))
        rec.record_resource(ResourceSample(day=DAY, host="gateway", observed_at=T0,
                                           cpu_percent=Decimal("40"),
                                           disk_write_wait_percent=Decimal("12")))
        rec.record_stale_rejections(DAY, 4)
        rec.record_stale_rejections(DAY, 3)
        s = rec.daily_summary(DAY)
        self.assertEqual(s["max_receive_latency_seconds"], Decimal("10"))
        self.assertEqual(s["max_processing_seconds"], Decimal("1.5"))
        self.assertEqual(s["max_queue_depth"], 3)
        self.assertEqual(s["max_oldest_wait_seconds"], Decimal("30"))
        self.assertEqual(s["rest_fallback_count"], 1)
        self.assertEqual(s["stale_rejection_count"], 7)
        self.assertEqual(s["resource_max"]["vm"]["cpu_percent"], Decimal("80"))
        self.assertEqual(s["resource_max"]["gateway"]["disk_write_wait_percent"], Decimal("12"))

    def test_empty_day_summary_does_not_fabricate(self):
        # 退行検知: 観測ゼロの日は最大値を捏造せず None で返す
        s = PassiveLatencyRecorder().daily_summary(DAY)
        self.assertIsNone(s["max_receive_latency_seconds"])
        self.assertIsNone(s["max_oldest_wait_seconds"])
        self.assertEqual(s["stale_rejection_count"], 0)

    def test_resource_percent_bounds(self):
        # 退行検知: 100超の資源率は fail-closed
        with self.assertRaises(ValueError):
            ResourceSample(day=DAY, host="vm", observed_at=T0,
                           cpu_percent=Decimal("101"),
                           disk_write_wait_percent=Decimal("0"))


class TestTtlReport(unittest.TestCase):
    def _summaries(self):
        rec = PassiveLatencyRecorder()
        rec.record_receive(_receive(processing_seconds=Decimal("5")))
        rec.record_queue(QueueSnapshot(day=DAY, observed_at=T0 + timedelta(seconds=30),
                                       depth=1, oldest_enqueued_at=T0))
        return rec.summaries()

    def test_ttl_unset_is_not_evaluated(self):
        # 退行検知: TTL本番値が未確定の間は超過日数を捏造しない
        r = ttl_exceedance_report(self._summaries(), ttl_seconds=None)
        self.assertEqual(r["verdict"], "not_evaluated")
        self.assertIsNone(r["exceedance_days"])

    def test_ttl_exceedance_counts_days(self):
        # 退行検知: 処理遅延か最古待ちの日内最大が TTL を超えた日を数える
        r = ttl_exceedance_report(self._summaries(), ttl_seconds=Decimal("10"))
        self.assertEqual(r["exceedance_days"], 1)  # 最古待ち30秒が超過
        r2 = ttl_exceedance_report(self._summaries(), ttl_seconds=Decimal("60"))
        self.assertEqual(r2["exceedance_days"], 0)


class TestAppendJsonl(unittest.TestCase):
    def test_append_and_unterminated_refusal(self):
        # 退行検知: 追記は生値を保持し、改行終端でない既存ファイルへは追記しない
        rec = PassiveLatencyRecorder()
        rec.record_receive(_receive())
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "lat1.jsonl"
            self.assertEqual(append_summaries_jsonl(path, rec.summaries()), 1)
            text = path.read_text(encoding="utf-8")
            self.assertIn('"max_receive_latency_seconds": "10.0"', text)
            path.write_text(text.rstrip("\n"), encoding="utf-8")
            with self.assertRaises(ValueError):
                append_summaries_jsonl(path, rec.summaries())


if __name__ == "__main__":
    unittest.main()
