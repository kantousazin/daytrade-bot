"""EV-2: JPX制限値幅の残余値幅ガードのテスト。

各テストの docstring 先頭に「どの退行で赤になるか」を1行で記す。
"""
import inspect
import unittest
from decimal import Decimal

from daytrade_bot import price_limit_guard as g

D = Decimal


class TestOfficialTable(unittest.TestCase):
    def test_required_boundaries(self):
        # 退行検知: 公式表の帯境界 (699/700 等) がずれると赤になる
        cases = {
            "699": "100", "700": "150",
            "999": "150", "1000": "300",
            "2999": "500", "3000": "700",
            "4999": "700", "5000": "1000",
        }
        for price, limit in cases.items():
            self.assertEqual(g.daily_price_limit(D(price)), D(limit), price)

    def test_all_band_edges(self):
        # 退行検知: いずれかの価格帯の値幅・境界を取り違えると赤になる
        edges = [
            ("99", "30"), ("100", "50"), ("199", "50"), ("200", "80"),
            ("499", "80"), ("500", "100"), ("1499", "300"), ("1500", "400"),
            ("1999", "400"), ("2000", "500"), ("6999", "1000"),
            ("7000", "1500"), ("9999", "1500"), ("10000", "3000"),
            ("14999", "3000"), ("15000", "4000"), ("29999", "5000"),
            ("30000", "7000"), ("49999", "7000"), ("50000", "10000"),
            ("99999", "15000"), ("100000", "30000"), ("149999", "30000"),
            ("150000", "40000"), ("499999", "70000"), ("500000", "100000"),
            ("999999", "150000"), ("1000000", "300000"),
            ("4999999", "700000"), ("5000000", "1000000"),
            ("9999999", "1500000"), ("10000000", "3000000"),
            ("49999999", "7000000"), ("50000000", "10000000"),
            ("100000000", "10000000"),
        ]
        for price, limit in edges:
            self.assertEqual(g.daily_price_limit(D(price)), D(limit), price)

    def test_table_has_34_bands(self):
        # 退行検知: 公式表の価格帯が欠落・追加されると赤になる
        self.assertEqual(len(g.PRICE_LIMIT_TABLE), 34)


class TestLimits(unittest.TestCase):
    def test_upper_lower(self):
        # 退行検知: 上限/下限の加減算を取り違えると赤になる
        self.assertEqual(g.upper_limit(D("1000")), D("1300"))
        self.assertEqual(g.lower_limit(D("1000")), D("700"))
        self.assertEqual(g.upper_limit(D("699")), D("799"))

    def test_invalid_prev_close_fail_closed(self):
        # 退行検知: 欠損・不正な基準値段を黙って通す (fail-open) と赤になる
        for bad in (None, D("0"), D("-100"), D("NaN"), D("Infinity"), 1000, 1000.0):
            with self.assertRaises(ValueError, msg=repr(bad)):
                g.daily_price_limit(bad)


class TestGuard(unittest.TestCase):
    def test_remaining_exactly_1r_passes(self):
        # 退行検知: 境界 (残余 == 1R) を棄却側へ倒すと赤になる
        # prev_close=1000 -> UpperLimit=1300。P_ref=1200, stop=1100 -> R=100, 残余=100
        result = g.evaluate_entry(D("1000"), D("1200"), D("1100"))
        self.assertTrue(result.allowed)
        self.assertEqual(result.remaining, D("100"))
        self.assertEqual(result.risk_r, D("100"))

    def test_remaining_099r_rejected(self):
        # 退行検知: 残余 0.99R を通過させると赤になる
        # P_ref=1201, stop=1101 -> R=100, 残余=99
        result = g.evaluate_entry(D("1000"), D("1201"), D("1101"))
        self.assertFalse(result.allowed)
        self.assertEqual(result.reason, "insufficient_remaining_limit_width")
        self.assertFalse(g.allows_entry(D("1000"), D("1201"), D("1101")))

    def test_ample_remaining_passes(self):
        # 退行検知: 残余が十分な通常エントリーを棄却すると赤になる
        self.assertTrue(g.allows_entry(D("1000"), D("1050"), D("1000")))

    def test_nonpositive_r_rejected(self):
        # 退行検知: R<=0 (ストップが参照価格以上) を通すと赤になる
        for stop in ("1200", "1300"):
            with self.assertRaises(ValueError):
                g.evaluate_entry(D("1000"), D("1200"), D(stop))

    def test_no_lookahead_signature(self):
        # 退行検知: ガード関数が当日 High や当日フラグを受け取るようになると赤になる
        for fn in (g.evaluate_entry, g.allows_entry, g.upper_limit):
            params = list(inspect.signature(fn).parameters)
            for forbidden in ("high", "today_high", "ul_flag", "flag", "today"):
                self.assertNotIn(forbidden, params, fn.__name__)


class TestExceedances(unittest.TestCase):
    ROWS = [
        {"Date": "2026-01-05", "H": 1010, "C": 1000},
        {"Date": "2026-01-06", "H": 1290, "C": 1250},  # 上限1300以内
        {"Date": "2026-01-07", "H": 1700, "C": 1600},  # 前日終値1250->上限1550を超過
        {"Date": "2026-01-08", "H": 1900, "C": 1850},  # 前日終値1600->上限2000以内
    ]

    def test_counts_only_exceedance_days(self):
        # 退行検知: 標準幅超過日の数え間違い・先頭日の誤計上があると赤になる
        report = g.count_limit_exceedances(self.ROWS)
        self.assertEqual(report.total_days, 3)
        self.assertEqual(report.exceedance_count, 1)
        self.assertEqual(report.exceedance_dates, ("2026-01-07",))

    def test_same_day_close_does_not_change_limit(self):
        # 退行検知: 上限算出に当日終値 (先読み) を使うようになると赤になる
        rows = [dict(r) for r in self.ROWS]
        rows[1]["C"] = 99999  # 当日終値を毒入れしても 01-06 の上限判定は不変
        report = g.count_limit_exceedances(rows[:2])
        self.assertEqual(report.exceedance_count, 0)

    def test_missing_prev_close_skipped(self):
        # 退行検知: 前日終値欠損日を対象外にせず捏造すると赤になる
        rows = [
            {"Date": "2026-01-05", "H": 1010, "C": None},
            {"Date": "2026-01-06", "H": 99999, "C": 1250},
        ]
        report = g.count_limit_exceedances(rows)
        self.assertEqual(report.total_days, 0)
        self.assertEqual(report.exceedance_count, 0)


if __name__ == "__main__":
    unittest.main()
