import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.dep3_expectation_check import CheckResult
from daytrade_bot.dep4_skew_response import (
    CheckTiming as T, SkewState as S, advance_skew_state, decide_skew_response)
from daytrade_bot.p4_mode_guard import ExecutionMode as M

OK = CheckResult(True, (), "boot-1", 0)
def bad(*reasons, boot="boot-1"):
    return CheckResult(False, reasons, boot)
def decide(check, timing=T.INTRADAY_LOW_FREQUENCY, vm=M.LIVE, pos=False, orders=False):
    return decide_skew_response(check, timing, vm_mode=vm,
                                has_positions=pos, has_open_orders=orders)

class Dep4(unittest.TestCase):
    def test_ok_at_all_allowed_timings_only(self):
        # 退行検知: 注文ごとの照合機会や文字列タイミングを受け付ける
        for t in T:
            d = decide(OK, t, pos=True)
            self.assertIs(d.state, S.NORMAL); self.assertFalse(d.notify)
        with self.assertRaises(ValueError): decide(OK, "BEFORE_EACH_ORDER")
    def test_flat_mismatch_is_full_stop_at_all_timings(self):
        # 退行検知: 平らな不一致でも新規買いや自動中継を残す
        for t in T:
            d = decide(bad("deployment_hash_mismatch"), t)
            self.assertIs(d.state, S.FULL_STOP); self.assertTrue(d.notify)
            self.assertFalse(any((d.allow_new_buy, d.allow_cancel,
                                  d.allow_close_held, d.allow_order_query)))
    def test_same_upstream_exposure_close_only_then_full_stop(self):
        # 退行検知: 決済優越を潰す/平らになっても新規買い停止のまま残る
        for pos, orders in [(True, False), (False, True), (True, True)]:
            d = decide(bad("deployment_hash_mismatch", "python_minor_mismatch"),
                       pos=pos, orders=orders)
            self.assertIs(d.state, S.CLOSE_ONLY)
            self.assertFalse(d.allow_new_buy)
            self.assertTrue(all((d.allow_cancel, d.allow_close_held,
                                 d.allow_order_query, d.preserve_ledger, d.notify)))
            self.assertIs(advance_skew_state(
                d, has_positions=pos, has_open_orders=orders).state, S.CLOSE_ONLY)
            flat = advance_skew_state(d, has_positions=False, has_open_orders=False)
            self.assertIs(flat.state, S.FULL_STOP)
            self.assertEqual(flat.reasons, d.reasons)
    def test_unsafe_mismatches_go_manual_and_latch(self):
        # 退行検知: 向き先違い・影運用・無応答へ自動決済を送る/平らで勝手に解除
        cases = [bad("upstream_port_mismatch"),
                 bad("mode_mismatch"),  # VM実運用×ゲートウェイ影運用
                 bad("live_forbidden_in_phase_0_1"),
                 bad("transport_failure", boot=None),
                 bad("bad_response", boot=None),
                 bad("deployment_hash_mismatch", boot=None)]
        cases.append(None)  # VM影運用×ゲートウェイ実運用は下で別に作る
        for c in cases[:-1]:
            d = decide(c, pos=True)
            self.assertIs(d.state, S.MANUAL_INTERVENTION, c)
            self.assertTrue(d.manual_intervention and d.preserve_ledger and d.notify)
            self.assertFalse(any((d.allow_new_buy, d.allow_cancel,
                                  d.allow_close_held, d.allow_order_query)))
            self.assertIs(advance_skew_state(
                d, has_positions=False, has_open_orders=False).state,
                S.MANUAL_INTERVENTION)
        d = decide(bad("mode_mismatch"), vm=M.SHADOW_PAPER, pos=True)
        self.assertIs(d.state, S.MANUAL_INTERVENTION)
    def test_never_resend_or_change_quantity(self):
        for d in [decide(OK), decide(bad("deployment_hash_mismatch")),
                  decide(bad("deployment_hash_mismatch"), pos=True),
                  decide(bad("upstream_port_mismatch"), pos=True)]:
            self.assertFalse(d.may_resend); self.assertFalse(d.may_change_quantity)
    def test_invalid_inputs_fail_closed(self):
        for call in [lambda: decide(CheckResult(True, ("x",))),
                     lambda: decide(CheckResult(False, ())),
                     lambda: decide(OK, pos=1),
                     lambda: decide(OK, vm="LIVE"),
                     lambda: decide("ok"),
                     lambda: advance_skew_state("x", has_positions=False,
                                                has_open_orders=False)]:
            with self.assertRaises(ValueError): call()
if __name__ == "__main__": unittest.main()
