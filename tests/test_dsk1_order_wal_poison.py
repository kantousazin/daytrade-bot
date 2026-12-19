"""DSK-1: OrderWal 書込失敗時の即時ストア毒化・部分書込連結防止・事前生成。

退行検知: 書込 I/O 例外後にインスタンスが生き続け、部分行へ次 JSON を
直結してメモリ上だけ正常に見える経路 (出典 2026-12-13 disk-wal 判定) を
再導入したら赤くなる。
"""
import errno
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from daytrade_bot.x2_order_wal import (
    REASON_STORE_POISONED,
    OrderRecord,
    OrderState,
    OrderWal,
    WalPoisonedError,
)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 20, 9, 0, tzinfo=JST)


class _PartialWriteWal(OrderWal):
    """最初の追記で半分だけ書いて ENOSPC を投げる WAL。"""

    def __init__(self, path):
        self.fail_writes = True
        super().__init__(path)

    def _write_line_bytes(self, data: bytes) -> None:
        if self.fail_writes:
            with self._path.open("ab") as fh:
                fh.write(data[: len(data) // 2])
                fh.flush()
            raise OSError(errno.ENOSPC, "No space left on device")
        return super()._write_line_bytes(data)


class TestDsk1Poison(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.path = Path(self._tmp.name) / "wal" / "orders.jsonl"

    def test_store_precreated_on_construction(self):
        wal = OrderWal(self.path)
        self.assertTrue(self.path.exists())
        self.assertEqual(self.path.read_bytes(), b"")
        self.assertFalse(wal.poisoned)
        # 再構築 (再読込) も空ファイルで正常に通る
        OrderWal(self.path)

    def test_partial_write_enospc_poisons_and_blocks(self):
        wal = _PartialWriteWal(self.path)
        with self.assertRaises(OSError):
            wal.record_intent("o1", "72030", "buy", 100, at=T0)
        # メモリ未更新
        with self.assertRaises(KeyError):
            wal.get("o1")
        self.assertTrue(wal.poisoned)
        self.assertIn("No space left", wal.poison_reason or "")
        # can_place_order は買い・売りとも fail-closed
        self.assertFalse(wal.can_place_order("72030", "buy"))
        self.assertFalse(wal.can_place_order("72030", "sell"))
        self.assertIn(REASON_STORE_POISONED, wal.blocking_reasons("72030", "buy"))
        # 以後の追記は1バイトも書かず拒否 (部分行への連結なし)
        before = self.path.read_bytes()
        wal.fail_writes = False
        # record_intent は入口の blocking_reasons で ValueError、
        # _append 直接経路は WalPoisonedError。どちらも書込ゼロで遮断
        with self.assertRaises(ValueError):
            wal.record_intent("o2", "72030", "buy", 100, at=T0)
        with self.assertRaises(WalPoisonedError):
            wal._append(OrderRecord("o9", "72030", "buy", 100, OrderState.INTENT, T0))
        self.assertEqual(self.path.read_bytes(), before)

    def test_fsync_failure_poisons_without_memory_update(self):
        wal = OrderWal(self.path)
        with mock.patch("os.fsync", side_effect=OSError(errno.EIO, "fsync failed")):
            with self.assertRaises(OSError):
                wal.record_intent("o1", "72030", "buy", 100, at=T0)
        self.assertTrue(wal.poisoned)
        with self.assertRaises(KeyError):
            wal.get("o1")
        before = self.path.read_bytes()
        with self.assertRaises(ValueError):
            wal.record_intent("o2", "72030", "buy", 100, at=T0)
        self.assertEqual(self.path.read_bytes(), before)

    def test_mark_unknown_failure_blocks_buying(self):
        wal = _PartialWriteWal(self.path)
        wal.fail_writes = False
        wal.record_intent("o1", "72030", "buy", 100, at=T0)
        wal.fail_writes = True
        with self.assertRaises(OSError):
            wal.mark_unknown("o1", at=T0 + timedelta(minutes=1))
        # 状態は INTENT のまま (メモリ未更新) だが毒化で買いは False
        self.assertEqual(wal.get("o1").state.value, "INTENT")
        self.assertFalse(wal.can_place_order("72030", "buy"))

    def test_truncated_jsonl_load_fails_closed(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(b'{"order_id": "o1", "sym')
        with self.assertRaises(ValueError):
            OrderWal(self.path)

    def test_normal_flow_still_works_after_change(self):
        wal = OrderWal(self.path)
        wal.record_intent("o1", "72030", "buy", 100, at=T0)
        wal.mark_open("o1", at=T0 + timedelta(minutes=1))
        wal.reconcile("o1", "FILLED", at=T0 + timedelta(minutes=2))
        self.assertTrue(wal.can_place_order("72030", "buy"))
        reloaded = OrderWal(self.path)
        self.assertEqual(reloaded.get("o1").state.value, "FILLED")
        self.assertFalse(reloaded.poisoned)


if __name__ == "__main__":
    unittest.main()
