import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.imp4_execution_resilience import (  # noqa: E402
    FORCED_CLOSE,
    KEEP_HARD_STOP,
    KEEP_UNTIL_RECONCILED,
    NEW_BUY,
    RELEASE_EXPLICIT_REJECTION,
    STOP_EXIT,
    PessimisticLedger,
    QueuedIntent,
    RateControlledQueue,
)
from daytrade_bot.p4_mode_guard import ErrorActionTracker, KabuErrorInfo  # noqa: E402

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 10, 10, 0, 0, tzinfo=JST)
D = Decimal


def buy(oid, symbol, rvol, price="1000", at=T0):
    return QueuedIntent(oid, NEW_BUY, symbol, 100, at,
                        rvol=D(rvol), signal_price=D(price))


def exit_intent(oid, kind, symbol, at=T0):
    return QueuedIntent(oid, kind, symbol, 100, at)


def queue(max_per_second=5, reserve=2, deviation="50"):
    return RateControlledQueue(
        max_orders_per_second=max_per_second,
        exit_reserve_per_second=reserve,
        max_deviation_bps=D(deviation))


class TestRateControlledQueue(unittest.TestCase):
    def test_config_above_half_official_limit_rejected(self):
        # 退行: 公式10件/秒の半分を超える設定を許すと Pre-G2 の流量規約が壊れる
        with self.assertRaises(ValueError):
            queue(max_per_second=6, reserve=1)
        with self.assertRaises(ValueError):
            queue(max_per_second=5, reserve=5)

    def test_exits_overtake_earlier_buys_and_buys_are_rvol_ordered(self):
        # 退行: 先に入った買いが決済より先に出る／買いが RVOL 順でないと赤
        q = queue()
        q.enqueue(buy("b1", "11111", "1.5"))
        q.enqueue(buy("b2", "22222", "3.0"))
        q.enqueue(exit_intent("f1", FORCED_CLOSE, "33333"))
        q.enqueue(exit_intent("s1", STOP_EXIT, "44444"))
        out = q.dispatch(T0, {"11111": D("1000"), "22222": D("1000")})
        self.assertEqual([i.order_id for i in out.dispatched],
                         ["s1", "f1", "b2"])
        # 上限5・予約2なので買いは合計3件まで。b1 は予約枠へ食い込めない
        self.assertEqual(q.pending_count, 1)

    def test_buy_burst_cannot_consume_exit_reserve(self):
        # 退行: 買いバーストが秒間枠を使い切ると直後のストップ決済が送れない
        q = queue()
        prices = {}
        for n in range(5):
            symbol = f"1000{n}"
            prices[symbol] = D("1000")
            q.enqueue(buy(f"b{n}", symbol, str(5 - n)))
        first = q.dispatch(T0, prices)
        self.assertEqual(len(first.dispatched), 3)
        q.enqueue(exit_intent("s1", STOP_EXIT, "72030", at=T0))
        second = q.dispatch(T0, prices)
        self.assertEqual([i.order_id for i in second.dispatched], ["s1"])

    def test_sliding_window_releases_after_one_second(self):
        # 退行: 固定窓や無制限補充になると1秒内の送信数が上限を超える
        q = queue(max_per_second=2, reserve=1)
        q.enqueue(buy("b1", "11111", "2"))
        q.enqueue(buy("b2", "22222", "1"))
        prices = {"11111": D("1000"), "22222": D("1000")}
        self.assertEqual(len(q.dispatch(T0, prices).dispatched), 1)
        self.assertEqual(q.dispatch(T0 + timedelta(milliseconds=999), prices).dispatched, ())
        out = q.dispatch(T0 + timedelta(seconds=1), prices)
        self.assertEqual([i.order_id for i in out.dispatched], ["b2"])

    def test_deviation_over_limit_skipped_boundary_passes(self):
        # 退行: 乖離超過の古いシグナルを送る／境界ちょうどまで落とすと赤
        q = queue(deviation="50")  # 50bps = 1000円で5円
        q.enqueue(buy("ok", "11111", "1"))
        q.enqueue(buy("ng", "22222", "9"))
        out = q.dispatch(T0, {"11111": D("1005"), "22222": D("994")})
        self.assertEqual([i.order_id for i in out.dispatched], ["ok"])
        self.assertEqual([(s.intent.order_id, s.reason, s.deviation_bps) for s in out.skipped],
                         [("ng", "deviation_exceeded", D("60"))])
        self.assertEqual(q.pending_count, 0)

    def test_missing_current_price_fails_closed_without_mutation(self):
        # 退行: 現在価格なしで買いを送る／例外時にキューを半分消費すると赤
        q = queue()
        q.enqueue(buy("b1", "11111", "1"))
        with self.assertRaises(ValueError):
            q.dispatch(T0, {})
        self.assertEqual(q.pending_count, 1)
        self.assertEqual(len(q.dispatch(T0, {"11111": D("1000")}).dispatched), 1)

    def test_duplicate_exit_for_same_symbol_suppressed(self):
        # 退行: 同一建玉への決済が2本キューに入ると二重売りになる
        q = queue()
        self.assertTrue(q.enqueue(exit_intent("s1", STOP_EXIT, "72030")).queued)
        dup = q.enqueue(exit_intent("f1", FORCED_CLOSE, "72030"))
        self.assertEqual((dup.queued, dup.reason), (False, "duplicate_exit_suppressed"))

    def test_exit_cannot_carry_rvol_or_signal_price(self):
        # 退行: 決済に RVOL／乖離条件が付くと決済を遅らせる経路が生まれる
        with self.assertRaises(ValueError):
            QueuedIntent("s1", STOP_EXIT, "72030", 100, T0, rvol=D("1"))


class TestPessimisticLedger(unittest.TestCase):
    def test_buy_reserves_hard_cap_times_full_qty_before_send(self):
        # 退行: 想定価格でだけ拘束すると板抜け時に余力不足や二重拘束になる
        led = PessimisticLedger(D("150000"))
        self.assertTrue(led.reserve_buy("b1", "72030", 100, D("1010")).allowed)
        self.assertEqual(led.available_cash, D("49000"))
        self.assertEqual(led.reserved_cash, D("101000"))
        denied = led.reserve_buy("b2", "67580", 100, D("500"))
        self.assertEqual((denied.allowed, denied.reason), (False, "insufficient_cash"))

    def test_partial_buy_fill_refunds_unfilled_and_cap_difference(self):
        # 退行: IOC残数量やキャップ差額を拘束したままだと余力が不当に枯れる
        led = PessimisticLedger(D("200000"))
        led.reserve_buy("b1", "72030", 100, D("1010"))
        led.confirm_buy_fill("b1", 40, D("1000"))
        self.assertEqual(led.available_cash, D("160000"))
        self.assertEqual(led.holdings, {"72030": 40})
        self.assertEqual(led.reserved_cash, D("0"))

    def test_fill_above_hard_cap_rejected(self):
        # 退行: 拘束額を超える約定を黙って受けると現金が負へ滑る
        led = PessimisticLedger(D("200000"))
        led.reserve_buy("b1", "72030", 100, D("1010"))
        with self.assertRaises(ValueError):
            led.confirm_buy_fill("b1", 100, D("1011"))
        self.assertEqual(led.reserved_cash, D("101000"))

    def test_sell_proceeds_only_after_fill_and_shares_are_reserved(self):
        # 退行: 未約定の売却代金を先に使う／同じ株を2回売ると赤
        led = PessimisticLedger(D("0"), {"72030": 100})
        self.assertTrue(led.reserve_sell("s1", "72030", 100).allowed)
        self.assertEqual(led.available_cash, D("0"))
        self.assertEqual(led.reserve_sell("s2", "72030", 100).reason,
                         "insufficient_shares")
        led.confirm_sell_fill("s1", 60, D("990"))
        self.assertEqual(led.available_cash, D("59400"))
        self.assertEqual(led.available_shares("72030"), 0)  # 残40株も拘束のまま

    def test_c1_partial_sell_blocks_same_day_rebuy(self):
        # 退行: 部分売却後の再買付を許すと差金決済ガードをすり抜ける
        led = PessimisticLedger(D("500000"))
        led.reserve_buy("b1", "72030", 100, D("1000"))
        led.confirm_buy_fill("b1", 100, D("1000"))
        led.reserve_sell("s1", "72030", 100)
        led.confirm_sell_fill("s1", 10, D("1010"))
        denied = led.reserve_buy("b2", "72030", 100, D("1000"))
        self.assertEqual((denied.allowed, denied.reason),
                         (False, "c1_same_day_reentry"))
        self.assertEqual(led.exited_today, frozenset({"72030"}))

    def test_prior_holding_sell_does_not_create_c1_lock(self):
        # 退行: 前日保有の売却まで C-1 にすると risk_gate の定義と食い違う
        led = PessimisticLedger(D("0"), {"72030": 100})
        led.reserve_sell("s1", "72030", 100)
        led.confirm_sell_fill("s1", 100, D("1000"))
        self.assertEqual(led.exited_today, frozenset())
        self.assertTrue(led.reserve_buy("b1", "72030", 100, D("1000")).allowed)

    def test_oversell_is_denied(self):
        # 退行: 保有超の売り予約を許すと実質の空売りになる
        led = PessimisticLedger(D("0"), {"72030": 100})
        self.assertEqual(led.reserve_sell("s1", "72030", 200).reason,
                         "insufficient_shares")
        self.assertEqual(led.reserve_sell("s2", "67580", 100).reason,
                         "insufficient_shares")


class TestErrorRecovery(unittest.TestCase):
    def setUp(self):
        self.led = PessimisticLedger(D("200000"))
        self.led.reserve_buy("b1", "72030", 100, D("1000"))
        self.tracker = ErrorActionTracker()

    def test_timeout_keeps_reservation_and_blocks_symbol(self):
        # 退行: 通信不定で拘束を解く／同一銘柄へ重ねると二重発注になる
        out = self.led.apply_error(
            "b1", KabuErrorInfo(timed_out=True), self.tracker)
        self.assertEqual(out.reservation_action, KEEP_UNTIL_RECONCILED)
        self.assertFalse(out.decision.may_resend)
        self.assertFalse(out.decision.may_change_quantity)
        self.assertEqual(self.led.reserved_cash, D("100000"))
        self.assertEqual(self.led.unknown_order_ids, frozenset({"b1"}))
        self.assertEqual(self.led.reserve_buy("b2", "72030", 100, D("500")).reason,
                         "symbol_unknown_unresolved")
        # 突合で取消が確定して初めて拘束が戻る
        self.led.cancel_buy_confirmed("b1")
        self.assertEqual(self.led.available_cash, D("200000"))

    def test_explicit_business_rejection_releases_and_locks_new_buys(self):
        # 退行: 明示拒否でも拘束を残す／拒否銘柄へ買い直すと赤
        out = self.led.apply_error(
            "b1",
            KabuErrorInfo(http_status=400, error_code="INSUFFICIENT_FUNDS"),
            self.tracker)
        self.assertEqual(out.reservation_action, RELEASE_EXPLICIT_REJECTION)
        self.assertEqual(self.led.available_cash, D("200000"))
        self.assertEqual(self.led.reserve_buy("b2", "72030", 100, D("500")).reason,
                         "symbol_locked_for_new_buys")

    def test_invariant_violation_hard_stops_and_keeps_reservation(self):
        # 退行: 信用系パラメータ拒否を通常エラーとして流すと現物限定が崩れる
        out = self.led.apply_error(
            "b1",
            KabuErrorInfo(http_status=400, error_code="CASH_MARGIN_VIOLATION"),
            self.tracker)
        self.assertEqual(out.reservation_action, KEEP_HARD_STOP)
        self.assertTrue(self.led.hard_stop)
        self.assertEqual(self.led.reserved_cash, D("100000"))
        self.assertEqual(self.led.reserve_buy("b2", "67580", 100, D("500")).reason,
                         "hard_stop")

    def test_error_symbol_mismatch_fails_closed(self):
        # 退行: 別銘柄のエラーで予約を操作すると台帳が取り違える
        with self.assertRaises(ValueError):
            self.led.apply_error(
                "b1", KabuErrorInfo(timed_out=True, symbol="67580"), self.tracker)
        self.assertEqual(self.led.reserved_cash, D("100000"))


if __name__ == "__main__":
    unittest.main()
