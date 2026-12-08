"""C-1 差金決済ガード (risk_gate / Paper) のテスト。

各テスト冒頭のコメントが「どの退行で赤になるか」。
根拠: 三菱UFJ eスマート証券 公式取引ルール §12 (VERIFY.md ⑥)。
プロジェクト方針: 同一銘柄への同日再エントリーは禁止を既定とする。
"""
import sys
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.backtester import Bar
from daytrade_bot.blacklist import Blacklist
from daytrade_bot.config import RiskConfig
from daytrade_bot.paper import LivePaperAdapter
from daytrade_bot.risk_gate import AccountState, OrderIntent, RiskGate

BL = Blacklist(codes=frozenset({"9984"}), source="test")
NOW = datetime(2026, 12, 7, 10, 0)


def gate():
    return RiskGate(RiskConfig(equity=Decimal("500000")), blacklist=BL)


def intent(**kw):
    base = dict(symbol="7203", side="buy", qty=100,
                ref_price=Decimal("2000"), stop_price=Decimal("1975"))
    base.update(kw)
    return OrderIntent(**base)


def exit_sell(**kw):
    base = dict(symbol="7203", side="sell", qty=100,
                ref_price=Decimal("2000"), stop_price=None, is_exit=True)
    base.update(kw)
    return OrderIntent(**base)


class TestRiskGateC1(unittest.TestCase):
    def test_reentry_buy_after_round_trip_rejected(self):
        # 退行: 往復完了 (買い→売り) 後の同日再買いが C-1 ガードをすり抜けたら赤
        state = AccountState(exited_today=frozenset({"7203"}))
        d = gate().check(intent(), state, NOW)
        self.assertFalse(d.allowed)
        self.assertIn("C-1", d.reasons[0])
        self.assertIn("same-day re-entry", d.reasons[0])

    def test_additional_buy_while_holding_allowed(self):
        # 退行: 未決済の建て増し買いまで C-1 で塞ぐようになったら赤
        d = gate().check(intent(), AccountState(exited_today=frozenset()), NOW)
        self.assertTrue(d.allowed, d.reasons)

    def test_buy_of_other_symbol_after_exit_allowed(self):
        # 退行: 売却代金での別銘柄の同日買付 (差金決済の対象外) まで塞いだら赤
        state = AccountState(exited_today=frozenset({"7203"}))
        d = gate().check(intent(symbol="6758"), state, NOW)
        self.assertTrue(d.allowed, d.reasons)

    def test_buyback_after_prior_day_holding_sale_allowed(self):
        # 退行: 前日保有分の売却後の買戻し (exited_today に載らない) まで塞いだら赤
        # 前日保有の売却は往復完了ではないため exited_today は空のまま買戻しが通る
        state = AccountState(exited_today=frozenset())
        d = gate().check(intent(), state, NOW)
        self.assertTrue(d.allowed, d.reasons)

    def test_missing_exited_today_state_rejected(self):
        # 退行: exited_today の渡し忘れで C-1 ガードが無言で無効化されたら赤
        d = gate().check(intent(), AccountState(), NOW)
        self.assertFalse(d.allowed)
        self.assertIn("C-1", d.reasons[0])
        d2 = gate().check(intent(), AccountState(exited_today="7203"), NOW)  # type: ignore[arg-type]
        self.assertFalse(d2.allowed)

    def test_kill_switch_reason_takes_precedence_over_c1(self):
        # 退行: キルスイッチ発動中に C-1 理由だけが返り停止状態が隠れたら赤
        g = gate()
        g.engage_kill("test")
        state = AccountState(exited_today=frozenset({"7203"}))
        d = g.check(intent(), state, NOW)
        self.assertFalse(d.allowed)
        self.assertTrue(d.kill_switch_engaged)

    def test_exit_sell_not_blocked_by_c1(self):
        # 退行: 決済売り自体が C-1 ガードで塞がれ、逃げられなくなったら赤
        state = AccountState(exited_today=frozenset({"7203"}))
        d = gate().check(exit_sell(), state, NOW)
        self.assertTrue(d.allowed, d.reasons)


class TestPaperC1(unittest.TestCase):
    def setUp(self):
        self.paper = LivePaperAdapter()

    def test_reentry_buy_after_full_close_rejected(self):
        # 退行: Paper で買い→全量売りの後に再買い submit が通ったら赤
        self.paper.submit(intent())
        self.paper.submit(exit_sell())
        self.assertIn("7203", self.paper.exited_today)
        with self.assertRaises(ValueError):
            self.paper.submit(intent())

    def test_partial_sell_blocks_reentry_buy(self):
        # 退行: 部分売却後の再買付 (買い→部分売り→買い) が C-1 をすり抜けたら赤
        # (agy レビュー BLOCKER: 差金決済は全量売却でなくても成立しうる)
        self.paper.submit(intent(qty=200))
        self.paper.submit(exit_sell(qty=100))
        self.assertIn("7203", self.paper.exited_today)
        with self.assertRaises(ValueError):
            self.paper.submit(intent())

    def test_additional_buy_without_sell_allowed(self):
        # 退行: 売りを挟まない建て増し (買い→買い) まで C-1 で塞いだら赤
        self.paper.submit(intent(qty=100))
        self.paper.submit(intent(qty=100))  # 例外なし
        self.assertEqual(self.paper.positions(), {"7203": 200})

    def test_oversell_rejected(self):
        # 退行: 保有を超える売りで qty が負 (空売り/ドテン) になったら赤
        self.paper.submit(intent(qty=100))
        with self.assertRaises(ValueError):
            self.paper.submit(exit_sell(qty=200))
        self.assertEqual(self.paper.positions(), {"7203": 100})

    def test_invalid_side_and_qty_rejected(self):
        # 退行: 不正 side / qty<=0 (符号反転含む) がガードを回避したら赤
        with self.assertRaises(ValueError):
            self.paper.submit(intent(side="BUY"))
        with self.assertRaises(ValueError):
            self.paper.submit(exit_sell(qty=-100))
        self.assertEqual(self.paper.positions(), {})

    def test_reset_day_with_pending_limit_rejected(self):
        # 退行: 未約定の買い指値が残ったまま reset_day でき、翌日に約定したら赤
        self.paper.submit(intent(limit_price=Decimal("1900")))
        with self.assertRaises(ValueError):
            self.paper.reset_day()

    def test_sell_limit_fill_cancels_earlier_buy_limit_same_bar(self):
        # 退行: 買い指値→売り指値の順で同一バー処理したとき買い指値が残留したら赤
        self.paper.submit(intent())
        buy_id = self.paper.submit(intent(limit_price=Decimal("1800")))
        sell_id = self.paper.submit(exit_sell(limit_price=Decimal("2000")))
        bar = Bar(open=Decimal("2000"), high=Decimal("2050"),
                  low=Decimal("1950"), close=Decimal("2020"))
        filled = self.paper.on_bar("7203", bar)
        self.assertIn(sell_id, filled)
        self.assertNotIn(buy_id, filled)
        self.assertIn(buy_id, self.paper.cancelled_order_ids)
        self.assertEqual(self.paper.positions(), {})

    def test_other_symbol_limit_unaffected_by_cancel(self):
        # 退行: 銘柄Aの売却で銘柄Bの買い指値まで巻き添え取消になったら赤
        self.paper.submit(intent())
        self.paper.submit(intent(symbol="6758", limit_price=Decimal("1800")))
        self.paper.submit(exit_sell())
        bar = Bar(open=Decimal("1800"), high=Decimal("1850"),
                  low=Decimal("1700"), close=Decimal("1800"))
        filled = self.paper.on_bar("6758", bar)
        self.assertEqual(len(filled), 1)
        self.assertEqual(self.paper.positions().get("6758"), 100)

    def test_other_symbol_buy_after_close_allowed(self):
        # 退行: 別銘柄の買いまで Paper の C-1 ガードで塞いだら赤
        self.paper.submit(intent())
        self.paper.submit(exit_sell())
        self.paper.submit(intent(symbol="6758"))  # 例外なし

    def test_reset_day_allows_buy_again(self):
        # 退行: 日次リセット後も exited_today が残り、翌日の買いが塞がれたら赤
        self.paper.submit(intent())
        self.paper.submit(exit_sell())
        self.paper.reset_day()
        self.assertEqual(self.paper.exited_today, frozenset())
        self.paper.submit(intent())  # 例外なし

    def test_reset_day_with_open_position_rejected(self):
        # 退行: 建玉が残ったまま日次リセットでき、記録だけ消えるようになったら赤
        self.paper.submit(intent())
        with self.assertRaises(ValueError):
            self.paper.reset_day()

    def test_pending_limit_buy_cancelled_after_close(self):
        # 退行: 往復完了後に残っていた買い指値が on_bar で約定し再エントリーになったら赤
        # 買い指値を先に置き (未約定)、成行で建てて全量決済した後にバーを流す
        limit_id = self.paper.submit(intent(limit_price=Decimal("1900")))
        self.paper.submit(intent())
        self.paper.submit(exit_sell())
        bar = Bar(open=Decimal("1800"), high=Decimal("1850"),
                  low=Decimal("1700"), close=Decimal("1800"))
        filled = self.paper.on_bar("7203", bar)
        self.assertNotIn(limit_id, filled)
        self.assertIn(limit_id, self.paper.cancelled_order_ids)
        self.assertEqual(self.paper.positions(), {})


if __name__ == "__main__":
    unittest.main()
