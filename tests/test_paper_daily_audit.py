import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal

from daytrade_bot.paper_daily_audit import (
    JST, PaperFillObservation, PositionSnapshot, build_paper_daily_audit,
)

DAY = date(2026, 12, 10)
D = Decimal


def at(h, m, s=0):
    return datetime(2026, 12, 10, h, m, s, tzinfo=JST)


def fill(oid="o1", side="buy", theo="1000", board="1010", symbol="A"):
    return PaperFillObservation(oid, symbol, side, 100, D(theo),
                                None if board is None else D(board), at(9, 30))


def snap(pos=None, h=15, m=23, s=5):
    return PositionSnapshot(at(h, m, s), pos or {})


class TestPaperDailyAudit(unittest.TestCase):
    def test_adverse_sign_buy_and_sell(self):
        # 退行: 売りの不利方向を取り違えると赤
        r = build_paper_daily_audit(DAY, [fill(), fill("o2", "sell", "1000", "990")], snap())
        self.assertEqual(r.verdict, "clean")
        self.assertEqual(r.mean_adverse_bps, D("100"))
        self.assertEqual(r.max_adverse_bps, D("100"))

    def test_favourable_is_negative_but_abs_kept(self):
        # 退行: 有利乖離を0へ潰すと赤
        r = build_paper_daily_audit(DAY, [fill(board="990")], snap())
        self.assertEqual(r.mean_adverse_bps, D("-100"))
        self.assertEqual(r.mean_abs_bps, D("100"))

    def test_no_fills_not_evaluated(self):
        # 退行: 約定0件で乖離0を捏造すると赤
        r = build_paper_daily_audit(DAY, [], snap())
        self.assertEqual((r.verdict, r.divergence_status, r.mean_adverse_bps),
                         ("clean", "not_evaluated", None))

    def test_missing_board_is_incomplete(self):
        # 退行: 実板欠落を無視して clean にすると赤
        r = build_paper_daily_audit(DAY, [fill(), fill("o2", board=None)], snap())
        self.assertEqual((r.verdict, r.board_missing_count, r.divergence_status),
                         ("incomplete", 1, "partial"))

    def test_special_quote_resolved_by_close(self):
        # 退行: 特別気配拘束→15:30解消をシステム残建玉と混同すると赤
        r = build_paper_daily_audit(DAY, [], snap({"A": 100}),
                                    snapshot_at_close=snap({}, 15, 30, 30),
                                    special_quote_symbols=["A"])
        self.assertEqual(r.verdict, "special_quote_resolved")
        self.assertEqual(r.residuals[0].classification, "special_quote_resolved_1530")
        self.assertEqual(r.residual_shares_1523, 100)

    def test_non_special_residual_violation_even_if_flat_at_close(self):
        # 退行: 引けで消えただけで通常残建玉を許すと赤
        r = build_paper_daily_audit(DAY, [], snap({"A": 100}),
                                    snapshot_at_close=snap({}, 15, 31))
        self.assertEqual(r.verdict, "violation")
        self.assertEqual(r.residuals[0].classification, "system_or_unknown_residual")

    def test_special_unresolved_and_no_evidence(self):
        # 退行: 引け後も残る／証拠なしを解消扱いにすると赤
        r = build_paper_daily_audit(DAY, [], snap({"A": 100}),
                                    snapshot_at_close=snap({"A": 100}, 15, 31),
                                    special_quote_symbols=["A"])
        self.assertEqual(r.residuals[0].classification, "special_quote_unresolved")
        r2 = build_paper_daily_audit(DAY, [], snap({"A": 100}), special_quote_symbols=["A"])
        self.assertEqual((r2.verdict, r2.residuals[0].classification),
                         ("violation", "no_close_evidence"))

    def test_violation_outranks_missing_board(self):
        # 退行: 残建玉違反が incomplete に隠れると赤
        r = build_paper_daily_audit(DAY, [fill(board=None)], snap({"A": 100}))
        self.assertEqual(r.verdict, "violation")

    def test_snapshot_time_and_timezone(self):
        # 退行: 15:23台でない証拠や tz 変換漏れを受け入れると赤
        with self.assertRaises(ValueError):
            build_paper_daily_audit(DAY, [], snap({}, 15, 24))
        utc = PositionSnapshot(datetime(2026, 12, 10, 6, 23, 5, tzinfo=timezone.utc), {})
        self.assertEqual(build_paper_daily_audit(DAY, [], utc).verdict, "clean")
        with self.assertRaises(ValueError):
            build_paper_daily_audit(DAY, [], snap({"A": 1}),
                                    snapshot_at_close=snap({}, 15, 29))

    def test_fail_closed_inputs(self):
        # 退行: 重複注文・別日約定・負建玉・空売り相当を通すと赤
        with self.assertRaises(ValueError):
            build_paper_daily_audit(DAY, [fill(), fill()], snap())
        other = PaperFillObservation("x", "A", "buy", 100, D(1000), D(1000),
                                     at(9, 30) + timedelta(days=1))
        with self.assertRaises(ValueError):
            build_paper_daily_audit(DAY, [other], snap())
        with self.assertRaises(ValueError):
            snap({"A": -100})
        with self.assertRaises(ValueError):
            fill(side="short")

    def test_zero_positions_ignored_sorted_residuals(self):
        # 退行: 0株を残建玉に数える／順序が非決定論的だと赤
        r = build_paper_daily_audit(DAY, [], snap({"B": 200, "A": 0, "C": 100}))
        self.assertEqual([x.symbol for x in r.residuals], ["B", "C"])


if __name__ == "__main__":
    unittest.main()
