"""ALT-5: 寄前通知プリフライト・不通時 ENTRY_HALT ゲート・クリーンラン水増し防止。

回帰の狙い:
- 設定欠落/モック失敗下で NEW_BUY 拒否と決済系通過が同時に成り立つ。
- 通知障害では HARD_STOP にならない (決済優越)。
- カナリアは同日 1 回上限で、再起動 (別インスタンス) でも再送しない。
- 通知障害日・訓練日・プリフライト未実施日はクリーンラン不算入。
外部通信なし (transport はモック)。
"""
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.alt2_alert_outbox import PersistentAlertOutbox
from daytrade_bot.alt5_preflight_gate import (
    CHECK_CANARY,
    CHECK_CONFIG,
    Alt5PreflightGate,
    DayOutcome,
    count_clean_run_days,
)
from daytrade_bot.p5_safety_priority import KillLevel, OrderKind

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 10)
DAY2 = date(2026, 12, 11)
HOLIDAY = date(2026, 12, 12)


def at(day, h, m=0):
    return datetime(day.year, day.month, day.day, h, m, tzinfo=JST)


class FakeTransport:
    def __init__(self, fail=False):
        self.calls = []
        self.fail = fail

    def __call__(self, text):
        self.calls.append(text)
        if self.fail:
            raise OSError("mock smtp failure")


def ok():
    return True


def ng():
    return False


class TestAlt5(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.box = PersistentAlertOutbox(self._tmp.name)
        self.transport = FakeTransport()

    def tearDown(self):
        self._tmp.cleanup()

    def gate(self, **kw):
        kw.setdefault("transport", self.transport)
        kw.setdefault("config_probe", ok)
        kw.setdefault("permission_probe", ok)
        kw.setdefault("slot_probe", ok)
        kw.setdefault("worker_probe", ok)
        return Alt5PreflightGate(self.box, trading_days={DAY, DAY2}, **kw)

    def test_all_ok_passes_and_canary_sent_once(self):
        # Regression: 全プローブ正常なら合格しカナリアは 1 回だけ送る。
        g = self.gate()
        r = g.run_preflight(at(DAY, 8, 40))
        self.assertTrue(r.passed)
        self.assertFalse(r.entry_halt)
        self.assertTrue(r.canary_sent)
        self.assertTrue(r.clean_run_counted)
        self.assertEqual(len(self.transport.calls), 1)
        self.assertTrue(r.allows(OrderKind.NEW_BUY))

    def test_config_missing_entry_halt_new_buy_only(self):
        # Regression: 設定欠落では NEW_BUY のみ拒否し決済系は全て通過。
        g = self.gate(config_probe=None)
        r = g.run_preflight(at(DAY, 8, 40))
        self.assertTrue(r.entry_halt)
        self.assertIn(CHECK_CONFIG, r.failed_checks)
        self.assertFalse(r.allows(OrderKind.NEW_BUY))
        self.assertTrue(r.allows(OrderKind.EXIT_SELL))
        self.assertTrue(r.allows(OrderKind.ESCALATION_SELL))
        self.assertTrue(r.allows(OrderKind.CANCEL))
        self.assertFalse(r.hard_stop)
        self.assertIs(g.kill_switch.level, KillLevel.ENTRY_HALT)
        self.assertFalse(r.clean_run_counted)
        self.assertEqual(len(self.transport.calls), 0)  # 前段不通では送信しない

    def test_each_probe_failure_halts(self):
        # Regression: 権限/スロットfsync/ワーカ死活の各モック失敗でも遮断。
        for kw in ({"permission_probe": ng}, {"slot_probe": ng}, {"worker_probe": ng}):
            with self.subTest(**kw):
                box = PersistentAlertOutbox(tempfile.mkdtemp())
                probes = dict(config_probe=ok, permission_probe=ok,
                              slot_probe=ok, worker_probe=ok)
                probes.update(kw)
                g = Alt5PreflightGate(box, trading_days={DAY},
                                      transport=FakeTransport(), **probes)
                r = g.run_preflight(at(DAY, 8, 40))
                self.assertTrue(r.entry_halt)
                self.assertFalse(r.allows(OrderKind.NEW_BUY))
                self.assertTrue(r.allows(OrderKind.EXIT_SELL))

    def test_probe_exception_is_unreachable_not_crash(self):
        # Regression: プローブ例外は伝播せず不通として fail-closed。
        def boom():
            raise RuntimeError("probe died")
        g = self.gate(worker_probe=boom)
        r = g.run_preflight(at(DAY, 8, 40))
        self.assertTrue(r.entry_halt)

    def test_canary_transport_failure_halts_without_hard_stop(self):
        # Regression: カナリア送信失敗は ENTRY_HALT のみ (HARD_STOP 禁止)。
        self.transport.fail = True
        g = self.gate()
        r = g.run_preflight(at(DAY, 8, 40))
        self.assertTrue(r.entry_halt)
        self.assertIn(CHECK_CANARY, r.failed_checks)
        self.assertFalse(r.hard_stop)
        rec = self.box.get(f"alt5-preflight-failed-{DAY}")
        self.assertEqual(rec.reason_code, "alert_channel_unavailable")

    def test_duplicate_canary_suppressed_same_day_and_across_restart(self):
        # Regression: 同日再実行・別インスタンス (再起動) でも再送しない。
        g = self.gate()
        g.run_preflight(at(DAY, 8, 40))
        r2 = g.run_preflight(at(DAY, 8, 45))
        self.assertTrue(r2.canary_noop)
        g2 = self.gate()  # 同じアウトボックス = 再起動後の別プロセス相当
        r3 = g2.run_preflight(at(DAY, 8, 48))
        self.assertTrue(r3.canary_noop)
        self.assertEqual(len(self.transport.calls), 1)

    def test_canary_sent_again_next_trading_day(self):
        g = self.gate()
        g.run_preflight(at(DAY, 8, 40))
        g.run_preflight(at(DAY2, 8, 40))
        self.assertEqual(len(self.transport.calls), 2)

    def test_non_trading_day_no_canary_no_halt(self):
        g = self.gate()
        r = g.run_preflight(at(HOLIDAY, 8, 40))
        self.assertFalse(r.entry_halt)
        self.assertEqual(len(self.transport.calls), 0)

    def test_gate_blocks_new_buy_before_preflight_exits_pass(self):
        # Regression: プリフライト未実施の営業日は新規買い fail-closed。
        g = self.gate()
        self.assertFalse(g.gate(at(DAY, 8, 30), OrderKind.NEW_BUY))
        self.assertTrue(g.gate(at(DAY, 8, 30), OrderKind.EXIT_SELL))
        g.run_preflight(at(DAY, 8, 40))
        self.assertTrue(g.gate(at(DAY, 8, 45), OrderKind.NEW_BUY))

    def test_drill_day_excluded_from_clean_run(self):
        g = self.gate()
        r = g.run_preflight(at(DAY, 8, 40), is_drill=True)
        self.assertTrue(r.passed)
        self.assertFalse(r.clean_run_counted)
        self.assertEqual(g.clean_run_days(), ())

    def test_clean_run_counts_only_healthy_days(self):
        g = self.gate()
        g.run_preflight(at(DAY, 8, 40))
        self.assertEqual(g.clean_run_days(), (DAY,))
        outcomes = [
            DayOutcome(DAY, True, False, False),
            DayOutcome(DAY2, True, True, False),   # 通知障害日
            DayOutcome(HOLIDAY, True, False, True),  # 訓練日
        ]
        self.assertEqual(count_clean_run_days(outcomes), (DAY,))
        with self.assertRaises(ValueError):  # 二重計上は fail-closed
            count_clean_run_days(outcomes + [DayOutcome(DAY, True, False, False)])

    def test_after_deadline_and_naive_now_rejected(self):
        g = self.gate()
        with self.assertRaises(ValueError):
            g.run_preflight(at(DAY, 8, 51))
        with self.assertRaises(ValueError):
            g.run_preflight(datetime(2026, 12, 10, 8, 40))


if __name__ == "__main__":
    unittest.main()
