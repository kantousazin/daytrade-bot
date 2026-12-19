"""TOK-3 テスト: 401復旧順序・単一フライト・決済優越・HARD_AUTH_HALT。

各テストは退行検知用: 仕様が緩むと失敗する。
合成データのみ・実送信なし。
"""
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.tok3_recovery_orchestrator import (  # noqa: E402
    BoardQuote,
    ReconcileResult,
    ReconciledOrder,
    ReconciledPosition,
    RecoveryOrchestrator,
    RecoveryState,
)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 19, 10, 0, tzinfo=JST)


class FakeClock:
    def __init__(self, now=T0):
        self.now = now

    def __call__(self):
        return self.now


def make_orchestrator(*, clock=None, cooldown=timedelta(seconds=30),
                      reauth_result=2, reauth_error=None, reconcile_result=None,
                      board_age=timedelta(seconds=10), board_generation=None):
    clock = clock or FakeClock()
    calls = {"reauth": 0, "cancel": [], "exit": [], "buy": []}
    if reconcile_result is None:
        reconcile_result = ReconcileResult()

    def reauth():
        calls["reauth"] += 1
        if reauth_error is not None:
            raise reauth_error
        return reauth_result

    def fetch_board(symbol, generation):
        gen = board_generation if board_generation is not None else generation
        return BoardQuote(symbol=symbol, generation=gen,
                          observed_at=clock.now + board_age)

    orch = RecoveryOrchestrator(
        reauth=reauth,
        reconcile=lambda gen: reconcile_result,
        cancel_order=lambda oid: calls["cancel"].append(oid),
        fetch_board=fetch_board,
        place_exit_sell=lambda sym, qty, board: (
            calls["exit"].append((sym, qty)), f"exit-{sym}")[1],
        clock=clock, cooldown=cooldown)
    return orch, calls, clock


class TestTok3(unittest.TestCase):
    def test_filled_unknown_is_not_reordered_and_exit_once(self):
        # 退行検知: 401後に実は約定済みだった注文を再発注すると二重発注になる
        rec = ReconcileResult(
            orders=(ReconciledOrder(order_id="o1", symbol="72030", side="buy",
                                    qty=100, filled_qty=100),),
            positions=(ReconciledPosition(symbol="72030", qty=100),))
        orch, calls, clock = make_orchestrator(reconcile_result=rec)
        clock.now = T0 + timedelta(seconds=31)
        res = orch.on_auth_failure(failed_generation=1,
                                   has_positions_or_unreconciled=True,
                                   unknown_order_ids=("o1",))
        self.assertEqual(res.reconciled_filled_order_ids, ["o1"])
        self.assertEqual(calls["buy"], [])
        self.assertEqual(calls["exit"], [("72030", 100)])
        self.assertEqual(res.final_state, RecoveryState.DAY_STOP)
        self.assertFalse(orch.allows_new_buy())

    def test_stale_old_generation_board_refused(self):
        # 退行検知: 旧世代の板で決済発注してはならない
        rec = ReconcileResult(positions=(ReconciledPosition(symbol="72030", qty=100),))
        orch, calls, clock = make_orchestrator(reconcile_result=rec, board_generation=1)
        clock.now = T0 + timedelta(seconds=31)
        res = orch.on_auth_failure(failed_generation=1,
                                   has_positions_or_unreconciled=True)
        self.assertEqual(res.refused_exit_symbols, ["72030"])
        self.assertEqual(calls["exit"], [])

    def test_external_order_halts_without_additional_reauth(self):
        # 退行検知: 外部未知注文で追加発行・決済発注してはならない
        rec = ReconcileResult(
            orders=(ReconciledOrder(order_id="x1", symbol="72030", side="buy",
                                    qty=100, is_external=True),),
            positions=(ReconciledPosition(symbol="72030", qty=100),))
        orch, calls, clock = make_orchestrator(reconcile_result=rec)
        clock.now = T0 + timedelta(seconds=31)
        res = orch.on_auth_failure(failed_generation=1,
                                   has_positions_or_unreconciled=True)
        self.assertEqual(res.final_state, RecoveryState.HARD_AUTH_HALT)
        self.assertEqual(calls["reauth"], 1)
        self.assertEqual(calls["exit"], [])
        res2 = orch.on_auth_failure(failed_generation=2,
                                    has_positions_or_unreconciled=True)
        self.assertEqual(res2.final_state, RecoveryState.HARD_AUTH_HALT)
        self.assertEqual(calls["reauth"], 1)

    def test_new_generation_re401_halts_no_additional_issue(self):
        orch, calls, clock = make_orchestrator()
        res = orch.on_new_generation_auth_failure(generation=2)
        self.assertEqual(res.final_state, RecoveryState.HARD_AUTH_HALT)
        self.assertEqual(calls["reauth"], 0)

    def test_reauth_failure_halts(self):
        orch, calls, clock = make_orchestrator(reauth_error=RuntimeError("boom"))
        clock.now = T0 + timedelta(seconds=31)
        res = orch.on_auth_failure(failed_generation=1,
                                   has_positions_or_unreconciled=True)
        self.assertEqual(res.final_state, RecoveryState.HARD_AUTH_HALT)
        self.assertEqual(res.halt_reason, "reauth_failed")
        self.assertEqual(calls["exit"], [])

    def test_no_positions_no_reauth(self):
        # 退行検知: 保有・未突合が無いのに緊急再認証を発行してはならない
        orch, calls, clock = make_orchestrator()
        clock.now = T0 + timedelta(seconds=3600)
        res = orch.on_auth_failure(failed_generation=1,
                                   has_positions_or_unreconciled=False)
        self.assertEqual(calls["reauth"], 0)
        self.assertEqual(res.final_state, RecoveryState.DAY_STOP)
        self.assertFalse(orch.allows_new_buy())

    def test_cooldown_blocks_reauth(self):
        # 退行検知: 前回再認証試行からクールダウン未経過の再試行は発行しない
        orch, calls, clock = make_orchestrator()
        res1 = orch.on_auth_failure(failed_generation=1,
                                    has_positions_or_unreconciled=True)
        self.assertEqual(calls["reauth"], 1)
        self.assertEqual(res1.final_state, RecoveryState.DAY_STOP)
        res2 = orch.on_auth_failure(failed_generation=2,
                                    has_positions_or_unreconciled=True)
        self.assertTrue(res2.waiting_cooldown)
        self.assertEqual(calls["reauth"], 1)
        self.assertEqual(res2.final_state, RecoveryState.CLOSE_ONLY)

    def test_single_flight_concurrent_same_generation(self):
        # 退行検知: 同一旧世代の並行401で再認証が複数回発行されてはならない
        rec = ReconcileResult()
        orch, calls, clock = make_orchestrator(reconcile_result=rec)
        clock.now = T0 + timedelta(seconds=31)
        results = []

        def run():
            results.append(orch.on_auth_failure(
                failed_generation=1, has_positions_or_unreconciled=True))

        threads = [threading.Thread(target=run) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(calls["reauth"], 1)
        self.assertEqual(len(results), 4)
        self.assertTrue(all(r.final_state == RecoveryState.DAY_STOP for r in results))

    def test_open_new_buy_cancelled_exit_sell_not_cancelled(self):
        rec = ReconcileResult(orders=(
            ReconciledOrder(order_id="b1", symbol="72030", side="buy", qty=100,
                            is_open=True, is_new_entry=True),
            ReconciledOrder(order_id="s1", symbol="83060", side="sell", qty=100,
                            is_open=True, is_new_entry=False),
        ))
        orch, calls, clock = make_orchestrator(reconcile_result=rec)
        clock.now = T0 + timedelta(seconds=31)
        res = orch.on_auth_failure(failed_generation=1,
                                   has_positions_or_unreconciled=True)
        self.assertEqual(res.cancelled_order_ids, ["b1"])
        self.assertEqual(calls["cancel"], ["b1"])

    def test_generation_not_advanced_halts(self):
        orch, calls, clock = make_orchestrator(reauth_result=1)
        clock.now = T0 + timedelta(seconds=31)
        res = orch.on_auth_failure(failed_generation=1,
                                   has_positions_or_unreconciled=True)
        self.assertEqual(res.final_state, RecoveryState.HARD_AUTH_HALT)
        self.assertEqual(res.halt_reason, "generation_not_advanced")

    def test_allows_new_buy_before_failure(self):
        orch, calls, clock = make_orchestrator()
        self.assertTrue(orch.allows_new_buy())

    def test_reconcile_failure_halts(self):
        clock = FakeClock()
        calls = {"reauth": 0}

        def reauth():
            calls["reauth"] += 1
            return 2

        def bad_reconcile(gen):
            raise RuntimeError("down")

        orch = RecoveryOrchestrator(
            reauth=reauth, reconcile=bad_reconcile,
            cancel_order=lambda oid: None,
            fetch_board=lambda s, g: BoardQuote(s, g, clock.now),
            place_exit_sell=lambda s, q, b: "x",
            clock=clock, cooldown=timedelta(0))
        res = orch.on_auth_failure(failed_generation=1,
                                   has_positions_or_unreconciled=True)
        self.assertEqual(res.final_state, RecoveryState.HARD_AUTH_HALT)
        self.assertEqual(res.halt_reason, "reconcile_failed")


if __name__ == "__main__":
    unittest.main()
