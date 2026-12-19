import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.ot6_paper_telemetry import (
    COND_BOARD, COND_COST, COND_LATENCY, COND_MISS, GUARD_MISS, PARTIAL_EXPIRED,
    VERDICT_NOT_EVALUATED, VERDICT_PASS, VERDICT_RETURN_STAGE2,
    BoardSnapshot, EntryFillState, EntryObservation, ExecutionTelemetryLogger,
    ExitFillState, ExitObservation, LatencyBreakdown, evaluate_stage2_return,
    load_registry, validate_registry, weighted_average_price,
)

JST = timezone(timedelta(hours=9))
DAYS = [date(2026, 12, 14), date(2026, 12, 15), date(2026, 12, 16)]
ASSUMED = Decimal("10")


def latency(day=DAYS[0], total=1.0):
    t = datetime(day.year, day.month, day.day, 9, 16, tzinfo=JST)
    step = timedelta(seconds=total / 4)
    return LatencyBreakdown(t, t + step, t + 2 * step, t + 3 * step, t + 4 * step,
                            queue_wait_seconds=Decimal("0.1"))


def entry(i=0, *, ask="1000.5", ask_qty=1000, qty=100, total=1.0, **kw):
    day = DAYS[i % 3]
    return EntryObservation(
        symbol=f"{1000 + i}", day=day, order_qty=qty,
        reference_price=Decimal("1000"),
        board=BoardSnapshot(Decimal(ask), ask_qty, Decimal("999.5"), 1000),
        latency=latency(day, total), **kw)


def exit_obs(i=0, *, bid="999.5", **kw):
    day = DAYS[i % 3]
    return ExitObservation(
        symbol=f"{1000 + i}", day=day, qty=100, reference_price=Decimal("1000"),
        board=BoardSnapshot(Decimal("1000.5"), 1000, Decimal(bid), 1000),
        latency=latency(day), **kw)


def many(n=30, **kw):
    return [entry(i, **kw) for i in range(n)]


class TestOt6(unittest.TestCase):
    def test_slippage_signs_and_spread(self):
        # Regression: entry/exit slippage adverse-positive sign flip
        self.assertEqual(entry().live_open_slippage_bps, Decimal("5.0000"))
        self.assertEqual(exit_obs().live_exit_slippage_bps, Decimal("5.0000"))
        self.assertGreater(entry().board.effective_spread_bps, 0)

    def test_latency_stages(self):
        # Regression: latency breakdown stages lost or total mismatched
        lat = latency(total=2.0)
        self.assertEqual(lat.total_seconds, Decimal("2.0"))
        self.assertEqual(lat.detection_seconds + lat.signal_seconds
                         + lat.send_seconds + lat.api_response_seconds, Decimal("2.0"))
        self.assertEqual(lat.queue_wait_seconds, Decimal("0.1"))

    def test_latency_ordering_and_naive_fail_closed(self):
        # Regression: out-of-order or naive timestamps accepted
        t = datetime(2026, 12, 14, 9, 16, tzinfo=JST)
        with self.assertRaises(ValueError):
            LatencyBreakdown(t, t - timedelta(seconds=1), t, t, t)
        naive = t.replace(tzinfo=None)
        with self.assertRaises(ValueError):
            LatencyBreakdown(naive, naive, naive, naive, naive)

    def test_board_validation(self):
        # Regression: crossed book or unordered depth accepted
        with self.assertRaises(ValueError):
            BoardSnapshot(Decimal("999"), 100, Decimal("1000"), 100)
        with self.assertRaises(ValueError):
            BoardSnapshot(Decimal("1001"), 100, Decimal("1000"), 100,
                          ask_levels=((Decimal("1002"), 100), (Decimal("1001"), 100)))

    def test_outcome_consistency(self):
        # Regression: guard miss with fills / partial full fill accepted
        with self.assertRaises(ValueError):
            entry(outcome=GUARD_MISS, filled_qty=100)
        with self.assertRaises(ValueError):
            entry(outcome=PARTIAL_EXPIRED, filled_qty=100)
        with self.assertRaises(ValueError):
            entry(shadow_market_pnl=Decimal("1"))

    def test_logger_jsonl(self):
        # Regression: telemetry not automatically recorded / JSONL unparseable
        log = ExecutionTelemetryLogger()
        log.record_entry(entry())
        log.record_exit(exit_obs())
        rows = [json.loads(x) for x in log.to_jsonl().splitlines()]
        self.assertEqual([r["kind"] for r in rows], ["entry", "exit"])
        self.assertIn("live_open_slippage_bps", rows[0])
        self.assertIn("live_exit_slippage_bps", rows[1])
        with tempfile.TemporaryDirectory() as d:
            p = log.write_jsonl(Path(d) / "t.jsonl")
            self.assertEqual(len(p.read_text(encoding="utf-8").splitlines()), 2)

    def test_entry_partial_no_chase(self):
        # Regression: IOC residual re-order path reappears
        s = EntryFillState("7203", DAYS[0], 300, 100)
        self.assertEqual((s.confirmed_position_qty, s.expired_residual_qty), (100, 200))
        self.assertFalse(s.chase_allowed)
        with self.assertRaises(ValueError):
            s.request_residual_reorder()

    def test_weighted_average(self):
        # Regression: split fills averaged unweighted
        self.assertEqual(weighted_average_price(
            [(Decimal("1000"), 100), (Decimal("1010"), 300)]), Decimal("1007.5"))
        with self.assertRaises(ValueError):
            weighted_average_price([])

    def test_exit_residual_only(self):
        # Regression: escalation carries filled shares or allows overfill
        s = ExitFillState(300)
        s.record_fill(100)
        self.assertEqual(s.escalation_qty, 200)
        with self.assertRaises(ValueError):
            s.record_fill(300)
        s.record_fill(200)
        self.assertEqual(s.escalation_qty, 0)

    def test_not_evaluated_below_signals(self):
        # Regression: small-sample noise triggers Stage2 return
        r = evaluate_stage2_return(many(29, ask="1100"), [], stage2_assumed_one_way_bps=ASSUMED)
        self.assertEqual(r.verdict, VERDICT_NOT_EVALUATED)
        self.assertEqual(r.triggered, ())

    def test_not_evaluated_below_days(self):
        # Regression: single-day sample judged as structural
        obs = [entry(0) for _ in range(30)]
        r = evaluate_stage2_return(obs, [], stage2_assumed_one_way_bps=ASSUMED)
        self.assertEqual(r.verdict, VERDICT_NOT_EVALUATED)

    def test_pass_never_relaxes_cost(self):
        # Regression: better-than-assumed measurements relax backtest costs
        r = evaluate_stage2_return(many(), [exit_obs(i) for i in range(30)],
                                   stage2_assumed_one_way_bps=ASSUMED)
        self.assertEqual(r.verdict, VERDICT_PASS)
        self.assertFalse(r.cost_relaxation_allowed)

    def test_condition1_entry_cost(self):
        # Regression: entry friction above assumed one-way cost passes
        r = evaluate_stage2_return(many(ask="1002"), [], stage2_assumed_one_way_bps=ASSUMED)
        self.assertEqual(r.verdict, VERDICT_RETURN_STAGE2)
        self.assertIn(COND_COST, r.triggered)
        self.assertEqual(r.cost_exceeded_sides, ("entry",))

    def test_condition1_exit_cost(self):
        # Regression: exit-side friction ignored (entry-only gate)
        r = evaluate_stage2_return(many(), [exit_obs(i, bid="998") for i in range(30)],
                                   stage2_assumed_one_way_bps=ASSUMED)
        self.assertIn(COND_COST, r.triggered)
        self.assertEqual(r.cost_exceeded_sides, ("exit",))

    def test_condition2_board_depth(self):
        # Regression: board exceedance above 10% passes
        obs = many(26) + [entry(26 + i, ask_qty=50) for i in range(4)]
        r = evaluate_stage2_return(obs, [], stage2_assumed_one_way_bps=ASSUMED)
        self.assertIn(COND_BOARD, r.triggered)

    def test_condition3_miss_rate(self):
        # Regression: guard miss rate above OT-5 1% frame passes
        obs = many(29) + [entry(29, outcome=GUARD_MISS)]
        r = evaluate_stage2_return(obs, [], stage2_assumed_one_way_bps=ASSUMED)
        self.assertIn(COND_MISS, r.triggered)

    def test_condition3_adverse_selection(self):
        # Regression: missed group outperforming filled group ignored
        obs = [entry(i, filled_pnl=Decimal("100")) for i in range(99)]
        obs.append(entry(99, outcome=GUARD_MISS, shadow_market_pnl=Decimal("500")))
        r = evaluate_stage2_return(obs, [], stage2_assumed_one_way_bps=ASSUMED)
        self.assertEqual(r.guard_miss_rate, Decimal("0.01"))
        self.assertIn(COND_MISS, r.triggered)

    def test_condition4_latency_with_cost(self):
        # Regression: structural latency not flagged for pipeline repair first
        r = evaluate_stage2_return(many(ask="1002", total=4.0), [],
                                   stage2_assumed_one_way_bps=ASSUMED)
        self.assertIn(COND_LATENCY, r.triggered)
        self.assertTrue(r.pipeline_repair_first)

    def test_latency_alone_does_not_return(self):
        # Regression: latency alone rewrites backtest without cost breakage
        r = evaluate_stage2_return(many(total=4.0), [], stage2_assumed_one_way_bps=ASSUMED)
        self.assertEqual(r.verdict, VERDICT_PASS)
        self.assertGreater(r.latency_p90_seconds, Decimal("3"))

    def test_registry(self):
        # Regression: preregistered thresholds drift from module constants
        data = load_registry()
        self.assertEqual(data["task"], "OT-6")
        bad = dict(data, guard_miss_rate_limit="0.05")
        with self.assertRaises(ValueError):
            validate_registry(bad)
        with self.assertRaises(ValueError):
            validate_registry(dict(data, cost_relaxation_allowed=True))


if __name__ == "__main__":
    unittest.main()
