"""C-1 差金決済ロック WAL 永続化・復元のテスト。各コメントが退行条件。"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import Blacklist
from daytrade_bot.c1_settlement_wal import (
    REASON_LOCKED, REASON_NOT_RESTORED, BrokerOrder, C1Guard,
    C1SettlementWal, Fill)
from daytrade_bot.config import RiskConfig
from daytrade_bot.risk_gate import AccountState, OrderIntent, RiskGate

JST = timezone(timedelta(hours=9))
D = "2026-12-10"


def t(h, m=0, day=10):
    return datetime(2026, 12, day, h, m, tzinfo=JST)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = Path(self.dir.name) / "c1.jsonl"
        self.wal = C1SettlementWal(self.path)

    def tearDown(self):
        self.dir.cleanup()


class TestJournal(Base):
    def test_buy_then_partial_sell_locks(self):
        # 退行: 部分売却でロックしなくなったら赤
        self.wal.record_fill(D, Fill("f1", "7203", "buy", 200, t(9, 30)))
        self.wal.record_fill(D, Fill("f2", "7203", "sell", 100, t(10)))
        self.assertEqual(self.wal.state(D).exited_today, frozenset({"7203"}))

    def test_prior_holding_sale_then_buyback_not_locked_until_sale(self):
        # 退行: 前日保有の売却→買戻しまで塞ぐ、またはその後の売却で
        # ロックしなくなったら赤
        self.wal.record_fill(D, Fill("f1", "7203", "sell", 100, t(9, 30)))
        self.wal.record_fill(D, Fill("f2", "7203", "buy", 100, t(10)))
        self.assertEqual(self.wal.state(D).exited_today, frozenset())
        self.wal.record_fill(D, Fill("f3", "7203", "sell", 100, t(11)))
        self.assertEqual(self.wal.state(D).exited_today, frozenset({"7203"}))

    def test_intent_only_does_not_lock(self):
        # 退行: 未約定の意図でロックしたら赤
        self.wal.record_intent(D, "i1", "7203", "buy", t(9, 30))
        self.wal.record_intent(D, "i2", "7203", "sell", t(10))
        st = self.wal.state(D)
        self.assertEqual(st.exited_today, frozenset())
        self.assertEqual(st.intent_ids, frozenset({"i1", "i2"}))

    def test_restart_replay_and_date_isolation(self):
        # 退行: 再起動でロックが消える／前日のロックが漏れたら赤
        self.wal.record_fill("2026-12-09", Fill("f0", "6758", "buy", 100, t(9, 30, 9)))
        self.wal.record_fill("2026-12-09", Fill("f9", "6758", "sell", 100, t(10, 0, 9)))
        self.wal.record_fill(D, Fill("f1", "7203", "buy", 100, t(9, 30)))
        self.wal.record_fill(D, Fill("f2", "7203", "sell", 100, t(10)))
        again = C1SettlementWal(self.path)
        self.assertEqual(again.state(D).exited_today, frozenset({"7203"}))

    def test_fail_closed_inputs(self):
        # 退行: 破損・未知キー・naive・不正数量・重複意図を黙って通したら赤
        with self.assertRaises(ValueError):
            Fill("f", "7203", "buy", 0, t(9))
        with self.assertRaises(ValueError):
            Fill("f", "7203", "buy", 100, datetime(2026, 12, 10, 9))
        self.wal.record_intent(D, "i1", "7203", "buy", t(9, 30))
        with self.assertRaises(ValueError):
            self.wal.record_intent(D, "i1", "6758", "buy", t(9, 31))
        with self.assertRaises(ValueError):
            self.wal.record_fill(D, Fill("f1", "7203", "buy", 100, t(9, 30, 9)))
        self.path.write_text(self.path.read_text() + "{broken\n")
        with self.assertRaises(ValueError):
            C1SettlementWal(self.path)

    def test_unknown_key_rejected(self):
        # 退行: 未知キー入りレコードを再生で通したら赤
        rec = {"schema_version": 1, "type": "intent", "trade_date": D,
               "intent_id": "i1", "symbol": "7203", "side": "buy",
               "at": t(9, 30).isoformat(), "extra": 1}
        self.path.write_text(json.dumps(rec) + "\n")
        with self.assertRaises(ValueError):
            C1SettlementWal(self.path)


class TestGuard(Base):
    def test_unrestored_blocks_buy_allows_sell(self):
        # 退行: 復元前に買いを通す／決済売りまで塞いだら赤
        g = C1Guard(self.wal, D)
        d = g.check("7203", "buy")
        self.assertFalse(d.allowed); self.assertEqual(d.reason_code, REASON_NOT_RESTORED)
        self.assertTrue(g.check("7203", "sell").allowed)

    def test_missing_history_is_not_empty(self):
        # 退行: 履歴欠落を空とみなして復元済みにしたら赤
        g = C1Guard(self.wal, D)
        for pos, orders in ((None, []), ([], None)):
            with self.assertRaises(ValueError):
                g.restore(pos, orders)
        self.assertFalse(g.restored)

    def test_explicit_empty_restoration_clean(self):
        # 退行: 明示的に空の履歴でも買いを塞ぎ続けたら赤
        g = C1Guard(self.wal, D)
        g.restore([], [])
        self.assertTrue(g.check("7203", "buy").allowed)

    def test_broker_only_fills_lock_and_are_reported(self):
        # 退行: ジャーナルに無いブローカー約定でロックしない／乖離を
        # 報告しなくなったら赤
        g = C1Guard(self.wal, D)
        r = g.restore([], [BrokerOrder("o1", "7203", "buy", 100, t(9, 30)),
                           BrokerOrder("o2", "7203", "sell", 100, t(10))])
        self.assertEqual(r.exited_today, frozenset({"7203"}))
        self.assertEqual(r.broker_fills_missing_from_journal, ("o1", "o2"))
        d = g.check("7203", "buy")
        self.assertFalse(d.allowed); self.assertEqual(d.reason_code, REASON_LOCKED)
        self.assertTrue(g.check("6758", "buy").allowed)
        self.assertTrue(g.check("7203", "sell").allowed)

    def test_unfilled_broker_orders_do_not_lock(self):
        # 退行: 取消・未約定注文を取引として数えたら赤
        g = C1Guard(self.wal, D)
        g.restore([], [BrokerOrder("o1", "7203", "buy", 0, t(9, 30)),
                       BrokerOrder("o2", "7203", "sell", 0, t(10))])
        self.assertTrue(g.check("7203", "buy").allowed)

    def test_journal_only_fill_reported_and_kept(self):
        # 退行: ブローカー履歴に無いジャーナル約定を捨てて緩めたら赤
        self.wal.record_fill(D, Fill("f1", "7203", "buy", 100, t(9, 30)))
        self.wal.record_fill(D, Fill("f2", "7203", "sell", 100, t(10)))
        g = C1Guard(self.wal, D)
        r = g.restore([], [])
        self.assertEqual(r.journal_fills_missing_from_broker, ("f1", "f2"))
        self.assertFalse(g.check("7203", "buy").allowed)

    def test_sale_after_restore_of_broker_buy_locks(self):
        # 退行: ブローカー側だけにあった買付の、復元後の売却で
        # ロックしなくなったら赤
        g = C1Guard(self.wal, D)
        g.restore([], [BrokerOrder("o1", "7203", "buy", 100, t(9, 30))])
        self.wal.record_fill(D, Fill("f2", "7203", "sell", 100, t(10)))
        self.assertFalse(g.check("7203", "buy").allowed)

    def test_exited_today_feeds_risk_gate(self):
        # 退行: 復元結果が risk_gate の C-1 ガードにそのまま使えなくなったら赤
        g = C1Guard(self.wal, D)
        r = g.restore([], [BrokerOrder("o1", "7203", "buy", 100, t(9, 30)),
                           BrokerOrder("o2", "7203", "sell", 100, t(10))])
        gate = RiskGate(RiskConfig(equity=Decimal("500000")),
                        blacklist=Blacklist(codes=frozenset({"9984"}), source="t"))
        d = gate.check(OrderIntent("7203", "buy", 100, Decimal("2000"),
                                   Decimal("1975")),
                       AccountState(exited_today=r.exited_today),
                       datetime(2026, 12, 10, 11))
        self.assertFalse(d.allowed)

    def test_no_network_or_subprocess(self):
        # 退行: 実接続コードが混入したら赤
        src = (Path(__file__).resolve().parents[1] / "src/daytrade_bot"
               / "c1_settlement_wal.py").read_text()
        for bad in ("import socket", "import subprocess", "urllib", "requests"):
            self.assertNotIn(bad, src)


if __name__ == "__main__":
    unittest.main()
