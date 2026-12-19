"""ALT-2: 永続アウトボックス・冪等キー・秘匿レンダラ・緊急スロット。

回帰の狙い:
- 同一 idempotency_key の二重登録が新規レコードを作らないこと。
- ENOSPC / 読取専用相当の書込 OSError でも CRITICAL/HARD_STOP が
  事前割当緊急スロットへ退避し、売買はブロックされず (ゲート契約は
  新規買いのみ遮断・決済系は常時通過) であること。
- 外部文字列に秘密・銘柄コード・株数が入り込む経路が無いこと
  (入力欄自体が無く、定型文はホワイトリストのみ)。
- 前日以前の PENDING が翌日に大量リプレイされず STALE_EXPIRED へ
  落ちること。
実送信は行わない。
"""
import errno
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.alt2_alert_outbox import (
    SLOT_SIZE,
    STATE_HUMAN_ACKED,
    STATE_PENDING,
    STATE_REMINDER_CAPPED,
    STATE_STALE_EXPIRED,
    STATE_TRANSPORT_ACCEPTED,
    PersistentAlertOutbox,
    render_external,
    validate_secret_file,
)

D1 = date(2026, 12, 10)
D2 = date(2026, 12, 11)


def enospc_writer(line):
    raise OSError(errno.ENOSPC, "No space left on device")


class TestOutbox(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = self._tmp.name

    def tearDown(self):
        self._tmp.cleanup()

    def make(self, **kw):
        return PersistentAlertOutbox(self.dir, **kw)

    def enqueue(self, box, key="k1", sev="CRITICAL", reason="overnight_carryover", day=D1):
        return box.enqueue(idempotency_key=key, severity=sev, reason_code=reason,
                           trading_day=day)

    def test_emergency_slots_preallocated(self):
        # Regression: 起動時に固定長スロットファイルが事前割当される。
        box = self.make(emergency_slots=4)
        p = Path(self.dir) / "emergency_slots.bin"
        self.assertEqual(p.stat().st_size, 4 * SLOT_SIZE)
        self.assertEqual(box.emergency_slot_count, 4)
        self.assertIsNone(box.read_emergency_slot(0))

    def test_enqueue_and_duplicate_is_unique(self):
        # Regression: UNIQUE(idempotency_key) で二重登録が新規行を作らない。
        box = self.make()
        r1 = self.enqueue(box)
        r2 = self.enqueue(box)
        self.assertFalse(r1.duplicate)
        self.assertTrue(r2.duplicate)
        self.assertIs(r1.record, r2.record)
        lines = (Path(self.dir) / "outbox.jsonl").read_text().strip().splitlines()
        self.assertEqual(len(lines), 1)
        # 再起動 (再読込) 後も重複しない。
        box2 = self.make()
        self.assertTrue(self.enqueue(box2).duplicate)

    def test_state_transitions_and_terminal_lock(self):
        # Regression: 状態遷移は許可表どおりで、終端からは戻らない。
        box = self.make()
        self.enqueue(box)
        box.transition("k1", STATE_TRANSPORT_ACCEPTED)
        box.transition("k1", STATE_HUMAN_ACKED)
        self.assertEqual(box.get("k1").state, STATE_HUMAN_ACKED)
        with self.assertRaises(ValueError):
            box.transition("k1", STATE_PENDING)
        with self.assertRaises(ValueError):
            box.transition("missing", STATE_PENDING)
        self.enqueue(box, key="k2")
        box.transition("k2", STATE_REMINDER_CAPPED)
        with self.assertRaises(ValueError):
            box.transition("k2", STATE_TRANSPORT_ACCEPTED)

    def test_enospc_falls_back_to_emergency_slot(self):
        # Regression: ENOSPC でも CRITICAL は事前割当スロットへ退避し、
        # 呼び出しは例外なく返り、ゲートは新規買いのみ遮断・決済は通過。
        box = self.make(primary_writer=enospc_writer)
        res = self.enqueue(box)
        self.assertTrue(res.fell_back_to_emergency)
        self.assertTrue(res.entry_halt_recommended)
        self.assertEqual(res.record.storage, "emergency_slot")
        saved = box.read_emergency_slot(res.record.slot_index)
        self.assertEqual(saved["idempotency_key"], "k1")
        gate = PersistentAlertOutbox.gate_decision(write_failed=True)
        self.assertFalse(gate.new_buy_allowed)
        self.assertTrue(gate.exit_like_allowed)
        # 同一キーの再登録はスロットへも二重に書かない。
        res2 = self.enqueue(box)
        self.assertTrue(res2.duplicate)

    def test_enospc_non_emergency_does_not_use_slot(self):
        # Regression: WARN は緊急スロットを消費せず、遮断推奨のみ返す。
        box = self.make(primary_writer=enospc_writer)
        res = self.enqueue(box, sev="WARN", reason="generic_critical")
        self.assertFalse(res.fell_back_to_emergency)
        self.assertTrue(res.entry_halt_recommended)
        self.assertIsNone(box.read_emergency_slot(0))

    def test_readonly_primary_also_falls_back(self):
        # Regression: 読取専用相当の EROFS でも同じ退避経路になる。
        def erofs(line):
            raise OSError(errno.EROFS, "Read-only file system")
        box = self.make(primary_writer=erofs)
        res = self.enqueue(box, sev="HARD_STOP", reason="hard_stop")
        self.assertTrue(res.fell_back_to_emergency)
        self.assertEqual(box.write_failures, 1)

    def test_renderer_whitelist_and_no_sensitive_fields(self):
        # Regression: 定型文は runbook/初動/営業日のみで、秘密・銘柄・数量の
        # 入力経路自体が無い (extra は全て拒否)。
        text = render_external("CRITICAL", "overnight_carryover", D1)
        self.assertIn("RB-CARRYOVER", text)
        self.assertIn("CHECK_POSITIONS", text)
        self.assertIn("2026-12-10", text)
        self.assertNotIn("72030", text)
        for extra in ({"symbol": "72030"}, {"qty": 100}, {"secret": "x"},
                      {"detail": repr(RuntimeError("boom"))}):
            with self.assertRaises(ValueError):
                render_external("CRITICAL", "overnight_carryover", D1, **extra)
        with self.assertRaises(ValueError):
            render_external("CRITICAL", "unknown_reason", D1)
        box = self.make()
        with self.assertRaises(ValueError):
            box.enqueue(idempotency_key="kx", severity="CRITICAL",
                        reason_code="overnight_carryover", trading_day=D1,
                        symbol="72030")

    def test_stale_records_expire_instead_of_replay(self):
        # Regression: 前日の PENDING は翌日 claim で配送されず失効する。
        box = self.make()
        self.enqueue(box, key="old", day=D1)
        self.enqueue(box, key="new", day=D2)
        claim = box.claim_for_delivery(D2)
        self.assertEqual([r.idempotency_key for r in claim], ["new"])
        self.assertEqual(box.get("old").state, STATE_STALE_EXPIRED)
        # 再読込後も失効が永続している。
        box2 = self.make()
        self.assertEqual(box2.get("old").state, STATE_STALE_EXPIRED)
        self.assertEqual(box2.claim_for_delivery(D2)[0].idempotency_key, "new")

    def test_secret_file_mode_validation(self):
        # Regression: シークレットファイルは 0600 ちょうどだけを通す。
        p = Path(self.dir) / "secret.txt"
        p.write_text("dummy")
        os.chmod(p, 0o644)
        with self.assertRaises(ValueError):
            validate_secret_file(p)
        os.chmod(p, 0o600)
        self.assertTrue(validate_secret_file(p))
        with self.assertRaises(FileNotFoundError):
            validate_secret_file(Path(self.dir) / "missing")

    def test_destination_whitelist(self):
        # Regression: 宛先は静的リスト以外を拒否する (値はコードに置かない)。
        with self.assertRaises(ValueError):
            self.make(destination="someone@example.invalid")
        self.assertEqual(self.make(destination="secondary_local").destination,
                         "secondary_local")

    def test_invalid_inputs_fail_closed(self):
        box = self.make()
        with self.assertRaises(ValueError):
            self.enqueue(box, key="")
        with self.assertRaises(ValueError):
            self.enqueue(box, sev="FATAL")
        with self.assertRaises(ValueError):
            self.enqueue(box, reason="not_whitelisted")


if __name__ == "__main__":
    unittest.main()
