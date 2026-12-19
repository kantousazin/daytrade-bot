"""ALT-4: 既存ハートビート配線・相互死活監視・営業日カナリア。

回帰の狙い:
- 場中に bot が強制終了 (ハートビート途絶) したらワーカ側から CRITICAL。
- ワーカ異常では ENTRY_HALT (新規買いのみ) で決済系は常時通過。
- 休場日・建玉0正常停止では誤報 0 件。
- 持ち越し・結果不明が残る場外停止では CRITICAL。
- カナリア/引け後要約は営業日だけ同日1回。
外部通信なし。
"""
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.alt2_alert_outbox import PersistentAlertOutbox
from daytrade_bot.alt4_heartbeat_wiring import (
    SINGLE_HOST_DETECTION_LIMIT,
    Alt4HeartbeatWiring,
)

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 10)       # 営業日として注入
HOLIDAY = date(2026, 12, 12)   # 注入しない = 休場日


def at(day, h, m=0, s=0):
    return datetime(day.year, day.month, day.day, h, m, s, tzinfo=JST)


class TestAlt4(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name
        self.box = PersistentAlertOutbox(self.dir)
        self.w = Alt4HeartbeatWiring(self.box, trading_days={DAY}, timeout_seconds=180.0)

    def tearDown(self):
        self._tmp.cleanup()

    def test_bot_killed_in_session_enqueues_critical(self):
        # Regression: 場中 bot 強制終了 = linux ハートビート途絶で CRITICAL。
        self.w.heartbeat("linux", at(DAY, 9, 0))
        self.w.heartbeat("windows", at(DAY, 9, 0))
        self.w.heartbeat("windows", at(DAY, 9, 10))
        report = self.w.evaluate(at(DAY, 9, 10))
        self.assertIn(f"alt4-bot-stale-{DAY}", report.enqueued_keys)
        rec = self.box.get(f"alt4-bot-stale-{DAY}")
        self.assertEqual(rec.severity, "CRITICAL")

    def test_worker_stale_entry_halt_but_exits_pass(self):
        # Regression: ワーカ異常は ENTRY_HALT のみ、決済系は常時通過。
        self.w.heartbeat("linux", at(DAY, 9, 0))
        self.w.heartbeat("windows", at(DAY, 9, 0))
        self.w.heartbeat("linux", at(DAY, 9, 10))
        report = self.w.evaluate(at(DAY, 9, 10))
        self.assertTrue(report.entry_halt)
        self.assertTrue(report.exit_like_allowed)
        self.assertIn(f"alt4-worker-stale-{DAY}", report.enqueued_keys)

    def test_healthy_in_session_no_alerts(self):
        self.w.heartbeat("linux", at(DAY, 9, 9))
        self.w.heartbeat("windows", at(DAY, 9, 9))
        report = self.w.evaluate(at(DAY, 9, 10))
        self.assertEqual(report.enqueued_keys, ())
        self.assertFalse(report.entry_halt)

    def test_holiday_no_false_alarm(self):
        # Regression: 休場日はハートビートが無くても誤報しない。
        report = self.w.evaluate(at(HOLIDAY, 10, 0))
        self.assertEqual(report.enqueued_keys, ())
        self.assertIn("non_trading_day", report.suppressed)

    def test_clean_shutdown_flat_no_false_alarm(self):
        # Regression: 建玉0正常停止マーカーがあれば場外でも誤報しない。
        self.w.record_clean_shutdown(DAY, open_positions=0, unknown_outcomes=0)
        report = self.w.evaluate(at(DAY, 20, 0))
        self.assertEqual(report.enqueued_keys, ())
        self.assertIn("clean_shutdown_flat", report.suppressed)

    def test_clean_shutdown_marker_rejects_residual(self):
        with self.assertRaises(ValueError):
            self.w.record_clean_shutdown(DAY, open_positions=1, unknown_outcomes=0)

    def test_carryover_after_hours_still_critical(self):
        # Regression: 持ち越し残存の場外停止はマーカーがあっても CRITICAL。
        self.w.record_clean_shutdown(DAY, open_positions=0, unknown_outcomes=0)
        report = self.w.evaluate(at(DAY, 20, 0), open_positions=2)
        self.assertIn(f"alt4-carryover-{DAY}", report.enqueued_keys)
        self.assertEqual(self.box.get(f"alt4-carryover-{DAY}").severity, "CRITICAL")

    def test_unknown_after_hours_still_critical_on_holiday(self):
        report = self.w.evaluate(at(HOLIDAY, 20, 0), unknown_outcomes=1)
        self.assertIn(f"alt4-unknown-{HOLIDAY}", report.enqueued_keys)

    def test_canary_once_per_trading_day(self):
        # Regression: 寄前カナリアは営業日に1回だけ (再評価で重複しない)。
        self.w.heartbeat("linux", at(DAY, 8, 30))
        self.w.heartbeat("windows", at(DAY, 8, 30))
        r1 = self.w.evaluate(at(DAY, 8, 35))
        r2 = self.w.evaluate(at(DAY, 8, 40))
        self.assertTrue(r1.canary_sent)
        self.assertFalse(r2.canary_sent)
        self.assertIsNotNone(self.box.get(f"alt4-canary-{DAY}"))

    def test_canary_not_on_holiday(self):
        report = self.w.evaluate(at(HOLIDAY, 8, 35))
        self.assertFalse(report.canary_sent)
        self.assertIsNone(self.box.get(f"alt4-canary-{HOLIDAY}"))

    def test_eod_summary_once(self):
        r1 = self.w.evaluate(at(DAY, 15, 40))
        r2 = self.w.evaluate(at(DAY, 16, 0))
        self.assertTrue(r1.eod_summary_sent)
        self.assertFalse(r2.eod_summary_sent)

    def test_single_host_limit_documented_and_naive_rejected(self):
        self.assertIn("undetectable", SINGLE_HOST_DETECTION_LIMIT)
        with self.assertRaises(ValueError):
            self.w.evaluate(datetime(2026, 12, 10, 9, 0))  # naive
        with self.assertRaises(ValueError):
            Alt4HeartbeatWiring(self.box, trading_days={"2026-12-10"})


if __name__ == "__main__":
    unittest.main()
