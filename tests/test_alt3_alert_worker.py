"""ALT-3: 独立配送ワーカ・人間 ack CLI・上限付き再送。

回帰の狙い:
- bot 側オブジェクトが消えてもワーカが PENDING を配送完遂すること。
- TRANSPORT_ACCEPTED と HUMAN_ACKED が分離し、ack は CLI 明示のみで、
  再起動・再読込では暗黙に ack されないこと。
- TimeoutError 等の送信障害でワーカがハングせずバックオフすること。
- 未 ack 再通知が固定上限で止まり、単独宛先では
  NO_SECONDARY_CONFIGURED を記録して REMINDER_CAPPED になること、
  secondary 設定時のみ上限到達で昇格すること。
外部通信は一切行わない (全てモック / フェイク)。
"""
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.alt2_alert_outbox import (
    STATE_HUMAN_ACKED,
    STATE_PENDING,
    STATE_REMINDER_CAPPED,
    STATE_TRANSPORT_ACCEPTED,
    PersistentAlertOutbox,
)
from daytrade_bot.alt3_alert_worker import (
    BACKOFF_BASE_SECONDS,
    BACKOFF_MAX_SECONDS,
    EVENT_ESCALATED_TO_SECONDARY,
    EVENT_NO_SECONDARY_CONFIGURED,
    MAX_REMINDERS,
    REMINDER_INTERVAL_SECONDS,
    SMTP_TIMEOUT_SECONDS,
    AlertDeliveryWorker,
    SmtpConfig,
    SmtpTransport,
    ack_from_cli,
    backoff_seconds,
)

DAY = date(2026, 12, 10)
T0 = datetime(2026, 12, 10, 9, 0, tzinfo=timezone.utc)


class MockTransport:
    def __init__(self, errors=()):
        self.sent = []
        self._errors = list(errors)

    def send(self, text):
        if self._errors:
            raise self._errors.pop(0)
        self.sent.append(text)


class TestWorker(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def make_box(self):
        box = PersistentAlertOutbox(self.dir)
        box.enqueue(idempotency_key="k1", severity="CRITICAL",
                    reason_code="overnight_carryover", trading_day=DAY)
        return box

    def make_worker(self, box, primary=None, secondary=None):
        return AlertDeliveryWorker(box, self.dir, primary or MockTransport(), secondary)

    def test_delivers_after_bot_object_gone(self):
        # Regression: 登録側 (bot) オブジェクトを破棄しても、永続化された
        # PENDING を別ワーカが読み直して配送完遂する。
        box = self.make_box()
        del box
        box2 = PersistentAlertOutbox(self.dir)
        primary = MockTransport()
        worker = self.make_worker(box2, primary)
        report = worker.poll_once(T0)
        self.assertEqual((report.attempted, report.accepted), (1, 1))
        self.assertEqual(box2.get("k1").state, STATE_TRANSPORT_ACCEPTED)
        self.assertEqual(len(primary.sent), 1)
        # 送信受付は人間 ack ではない。
        self.assertNotEqual(box2.get("k1").state, STATE_HUMAN_ACKED)

    def test_timeout_does_not_hang_and_backs_off(self):
        # Regression: TimeoutError は失敗として記録され、バックオフ中は
        # 再試行せず、期限後に再試行して成功する (ハングしない)。
        box = self.make_box()
        primary = MockTransport(errors=[TimeoutError("timed out")])
        worker = self.make_worker(box, primary)
        report = worker.poll_once(T0)
        self.assertEqual((report.failed, report.accepted), (1, 0))
        self.assertEqual(box.get("k1").state, STATE_PENDING)
        report2 = worker.poll_once(T0 + timedelta(seconds=BACKOFF_BASE_SECONDS - 1))
        self.assertEqual(report2.skipped_not_due, 1)
        report3 = worker.poll_once(T0 + timedelta(seconds=BACKOFF_BASE_SECONDS))
        self.assertEqual(report3.accepted, 1)

    def test_backoff_progression_capped(self):
        # Regression: バックオフは指数増加し固定上限で頭打ちになる。
        self.assertEqual(backoff_seconds(1), BACKOFF_BASE_SECONDS)
        self.assertEqual(backoff_seconds(2), BACKOFF_BASE_SECONDS * 2)
        self.assertEqual(backoff_seconds(99), BACKOFF_MAX_SECONDS)
        with self.assertRaises(ValueError):
            backoff_seconds(0)

    def _accept(self, worker, box):
        worker.poll_once(T0)
        self.assertEqual(box.get("k1").state, STATE_TRANSPORT_ACCEPTED)

    def test_unacked_reminders_cap_without_secondary(self):
        # Regression: 単独宛先では再通知が上限で止まり、
        # NO_SECONDARY_CONFIGURED を記録して REMINDER_CAPPED になる。
        box = self.make_box()
        primary = MockTransport()
        worker = self.make_worker(box, primary)
        self._accept(worker, box)
        now = T0
        for _ in range(MAX_REMINDERS):
            now += timedelta(seconds=REMINDER_INTERVAL_SECONDS)
            worker.poll_once(now)
        self.assertEqual(len(primary.sent), 1 + MAX_REMINDERS)
        now += timedelta(seconds=REMINDER_INTERVAL_SECONDS)
        report = worker.poll_once(now)
        self.assertEqual(report.capped, 1)
        self.assertEqual(box.get("k1").state, STATE_REMINDER_CAPPED)
        kinds = [e["kind"] for e in worker.events]
        self.assertIn(EVENT_NO_SECONDARY_CONFIGURED, kinds)
        # 上限後はもう送らない。
        now += timedelta(seconds=REMINDER_INTERVAL_SECONDS * 3)
        worker.poll_once(now)
        self.assertEqual(len(primary.sent), 1 + MAX_REMINDERS)

    def test_ack_via_cli_stops_reminders(self):
        # Regression: CLI 明示 ack で再通知が止まる。
        box = self.make_box()
        primary = MockTransport()
        worker = self.make_worker(box, primary)
        self._accept(worker, box)
        worker.ack_via_cli("k1", T0, via_cli=True)
        self.assertEqual(box.get("k1").state, STATE_HUMAN_ACKED)
        worker.poll_once(T0 + timedelta(seconds=REMINDER_INTERVAL_SECONDS * 5))
        self.assertEqual(len(primary.sent), 1)

    def test_ack_requires_cli_and_valid_state(self):
        # Regression: CLI 明示でない ack・未受付 ack は fail-closed で拒否。
        box = self.make_box()
        worker = self.make_worker(box)
        with self.assertRaises(ValueError):
            worker.ack_via_cli("k1", T0, via_cli=False)
        with self.assertRaises(ValueError):  # まだ PENDING (未受付)
            worker.ack_via_cli("k1", T0, via_cli=True)
        with self.assertRaises(ValueError):
            worker.ack_via_cli("unknown", T0, via_cli=True)

    def test_ack_from_cli_entrypoint(self):
        # Regression: ローカル CLI エントリが別プロセス相当の再読込でも
        # 明示 ack だけを行う。
        box = self.make_box()
        worker = self.make_worker(box)
        self._accept(worker, box)
        ack_from_cli(self.dir, self.dir, "k1", now=T0)
        box2 = PersistentAlertOutbox(self.dir)
        self.assertEqual(box2.get("k1").state, STATE_HUMAN_ACKED)

    def test_secondary_escalation_only_at_cap(self):
        # Regression: secondary は上限到達前には使われず、上限で昇格し、
        # secondary 側でも上限で REMINDER_CAPPED になる。
        box = self.make_box()
        primary, secondary = MockTransport(), MockTransport()
        worker = self.make_worker(box, primary, secondary)
        self._accept(worker, box)
        now = T0
        for _ in range(MAX_REMINDERS):
            now += timedelta(seconds=REMINDER_INTERVAL_SECONDS)
            worker.poll_once(now)
        self.assertEqual(secondary.sent, [])
        now += timedelta(seconds=REMINDER_INTERVAL_SECONDS)
        report = worker.poll_once(now)
        self.assertEqual(report.escalated, 1)
        self.assertEqual(len(secondary.sent), 1)
        kinds = [e["kind"] for e in worker.events]
        self.assertIn(EVENT_ESCALATED_TO_SECONDARY, kinds)
        for _ in range(MAX_REMINDERS - 1):
            now += timedelta(seconds=REMINDER_INTERVAL_SECONDS)
            worker.poll_once(now)
        now += timedelta(seconds=REMINDER_INTERVAL_SECONDS)
        worker.poll_once(now)
        self.assertEqual(box.get("k1").state, STATE_REMINDER_CAPPED)

    def test_restart_does_not_implicitly_ack(self):
        # Regression: ワーカ再起動 (状態再読込) では ack されず、
        # 未 ack のまま再通知が継続する。
        box = self.make_box()
        primary = MockTransport()
        worker = self.make_worker(box, primary)
        self._accept(worker, box)
        worker2 = self.make_worker(box, primary)
        self.assertEqual(box.get("k1").state, STATE_TRANSPORT_ACCEPTED)
        worker2.poll_once(T0 + timedelta(seconds=REMINDER_INTERVAL_SECONDS))
        self.assertEqual(len(primary.sent), 2)
        self.assertEqual(box.get("k1").state, STATE_TRANSPORT_ACCEPTED)

    def test_naive_now_rejected(self):
        # Regression: 時刻は aware 必須 (決定論・fail-closed)。
        box = self.make_box()
        worker = self.make_worker(box)
        with self.assertRaises(ValueError):
            worker.poll_once(datetime(2026, 12, 10, 9, 0))


class FakeSMTP:
    instances = []

    def __init__(self, host, port, timeout=None):
        self.host, self.port, self.timeout = host, port, timeout
        self.messages = []
        FakeSMTP.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def starttls(self):
        pass

    def send_message(self, msg):
        self.messages.append(msg)


class TestSmtpTransport(unittest.TestCase):
    def test_explicit_timeout_passed_to_smtplib(self):
        # Regression: smtplib へ明示 timeout (固定定数) が渡り、接続先・
        # 宛先は本人設定の値だけが使われる。実ネットワークには出ない。
        FakeSMTP.instances = []
        cfg = SmtpConfig(host="smtp.example.invalid", port=587,
                         sender="bot@example.invalid", recipient="human@example.invalid")
        transport = SmtpTransport(cfg, smtp_factory=FakeSMTP)
        transport.send("ALERT RB-CARRYOVER first_action=CHECK_POSITIONS day=2026-12-10 action_required")
        self.assertEqual(len(FakeSMTP.instances), 1)
        fake = FakeSMTP.instances[0]
        self.assertEqual(fake.timeout, SMTP_TIMEOUT_SECONDS)
        self.assertEqual((fake.host, fake.port), ("smtp.example.invalid", 587))
        self.assertEqual(len(fake.messages), 1)

    def test_config_values_required_no_defaults(self):
        # Regression: 接続先・宛先の値が無い設定は fail-closed で拒否
        # (コード内に宛先の既定値を置かない)。
        with self.assertRaises(ValueError):
            SmtpConfig(host="", port=587, sender="a@b", recipient="c@d")
        with self.assertRaises(ValueError):
            SmtpConfig(host="h", port=0, sender="a@b", recipient="c@d")


if __name__ == "__main__":
    unittest.main()
