import sys, unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.g3_section_a import (
    G3DayRecord, G3RoundTrip, evaluate_g3_section_a)

D = Decimal
START = date(2026, 1, 1)

def days(n=40):
    return tuple(START + timedelta(days=i) for i in range(n))

def records(ds, down=12, operated=None, missing=()):
    return [G3DayRecord(d, True if operated is None else d in operated,
                        None if d in missing else i < down)
            for i, d in enumerate(ds)]

def spread(ds, counts, pnl=D("100")):
    trips, i = [], 0
    for code, n in counts:
        for _ in range(n):
            trips.append(G3RoundTrip(ds[i % len(ds)], code, pnl)); i += 1
    return trips

def passing(ds=None):
    ds = ds or days()
    return ds, records(ds), spread(ds, [(f"C{j}", 10) for j in range(10)])

class TestG3SectionA(unittest.TestCase):
    def test_passes_at_coverage_boundary(self):
        # 退行検知: 40日・100往復・TOPIX下落ちょうど30%を落とすと赤
        v = evaluate_g3_section_a(*passing())
        self.assertTrue(v.passed, v.reasons)
        self.assertEqual((v.operating_days, v.round_trips, v.topix_down_days),
                         (40, 100, 12))

    def test_below_days_and_round_trips(self):
        # 退行検知: 39営業日や99往復で合格にすると赤
        ds = days(39)
        v = evaluate_g3_section_a(ds, records(ds),
                                  spread(ds, [(f"C{j}", 10) for j in range(10)])[:99])
        self.assertIn("operating_days_below_40", v.reasons)
        self.assertIn("round_trips_below_100", v.reasons)

    def test_single_symbol_30_percent_boundary(self):
        # 退行検知: 寄与30.0%ちょうどを落とす/31%を通すと赤
        ds = days()
        ok = evaluate_g3_section_a(ds, records(ds), spread(
            ds, [("A", 30), ("B", 25), ("C", 25), ("E", 20)]))
        self.assertTrue(ok.passed, ok.reasons)
        bad = evaluate_g3_section_a(ds, records(ds), spread(
            ds, [("A", 31), ("B", 25), ("C", 24), ("E", 20)]))
        self.assertIn("single_symbol_contribution_above_30_percent", bad.reasons)
        self.assertNotIn("net_profit_without_top_symbol_not_positive", bad.reasons)

    def test_top_symbol_and_top_3_days_exclusions(self):
        # 退行検知: 最上位銘柄/上位3営業日を除くと赤字でも通すと赤
        ds = days()
        trips = [G3RoundTrip(ds[i % 3], "A", D("1000")) for i in range(10)]
        trips += [G3RoundTrip(ds[3 + i % 37], f"C{i % 9}", D("-10"))
                  for i in range(90)]
        v = evaluate_g3_section_a(ds, records(ds), trips)
        self.assertIn("net_profit_without_top_symbol_not_positive", v.reasons)
        self.assertIn("net_profit_without_top_3_days_not_positive", v.reasons)
        self.assertEqual(set(v.excluded_top_days), set(ds[:3]))

    def test_topix_coverage_and_missing_evidence(self):
        # 退行検知: 下落日30%未満や証拠欠落を合格にすると赤
        ds, _, trips = passing()
        low = evaluate_g3_section_a(ds, records(ds, down=11), trips)
        self.assertIn("topix_down_coverage_below_30_percent", low.reasons)
        missing = evaluate_g3_section_a(
            ds, records(ds, down=13, missing=(ds[39],)), trips)
        self.assertIn("topix_down_evidence_missing", missing.reasons)
        self.assertFalse(missing.passed)

    def test_nonpositive_total_never_passes(self):
        # 退行検知: 全体純利益0以下で寄与率を定義して通すと赤
        ds = days()
        v = evaluate_g3_section_a(ds, records(ds),
                                  spread(ds, [(f"C{j}", 10) for j in range(10)],
                                         pnl=D("0")))
        self.assertIn("total_net_profit_not_positive", v.reasons)
        self.assertFalse(v.passed)

    def test_non_operated_days_not_counted(self):
        # 退行検知: 非稼働日を40営業日やTOPIX分母に数えると赤
        ds = days(41)
        recs = records(ds, down=12, operated=set(ds[:40]))
        trips = spread(ds[:40], [(f"C{j}", 10) for j in range(10)])
        v = evaluate_g3_section_a(ds, recs, trips)
        self.assertTrue(v.passed, v.reasons)
        self.assertEqual(v.operating_days, 40)

    def test_invalid_inputs_fail_closed(self):
        # 退行検知: 記録欠落・重複・非稼働日の取引を黙って受けると赤
        ds, recs, trips = passing()
        with self.assertRaises(ValueError):
            evaluate_g3_section_a(ds, recs[:-1], trips)
        with self.assertRaises(ValueError):
            evaluate_g3_section_a(ds, recs + recs[:1], trips)
        with self.assertRaises(ValueError):
            evaluate_g3_section_a(
                ds, records(ds, operated=set(ds[1:])), trips)
        with self.assertRaises(ValueError):
            G3RoundTrip(ds[0], "A", D("NaN"))

if __name__ == "__main__":
    unittest.main()
