"""RG-1 内部 A/D 比の単体テスト。各テストは退行検知対象を明記する."""
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from daytrade_bot.intraday_breadth import compute_intraday_breadth, classify_breadth
from daytrade_bot.strategy_orb import MinuteBar

JST = ZoneInfo("Asia/Tokyo")
DAY = datetime(2026, 12, 4, 9, 0, tzinfo=JST)


def bar(minute_offset, o, c):
    ts = DAY + timedelta(minutes=minute_offset)
    return MinuteBar(ts=ts, open=Decimal(str(o)), high=Decimal(str(max(o, c))),
                     low=Decimal(str(min(o, c))), close=Decimal(str(c)), volume=1000)


class TestIntradayBreadth(unittest.TestCase):
    def test_basic_up_down_flat(self):
        # 退行検知: up/down/flat の分類と ratio=(up)/(eligible) が壊れる
        bars = {
            "A": [bar(0, 100, 101), bar(1, 101, 102)],
            "B": [bar(0, 100, 99), bar(1, 99, 98)],
            "C": [bar(0, 100, 100), bar(1, 100, 100)],
        }
        snap = compute_intraday_breadth(bars, ["A", "B", "C"], DAY + timedelta(minutes=2))
        self.assertEqual((snap.eligible, snap.up, snap.down, snap.flat), (3, 1, 1, 1))
        self.assertEqual(snap.breadth_ratio, Decimal(1) / Decimal(3))
        self.assertEqual(snap.layer, "deteriorating")

    def test_bar_at_exact_t_not_used(self):
        # 退行検知: t ちょうどの未確定バーを使う先読みが混入する
        bars = {"A": [bar(0, 100, 100), bar(5, 100, 200)]}
        snap = compute_intraday_breadth(bars, ["A"], DAY + timedelta(minutes=5))
        self.assertEqual(snap.up, 0)
        self.assertEqual(snap.flat, 1)

    def test_future_mutation_invariance(self):
        # 退行検知: t 以降のバーを変えても結果が変わる = 先読み
        base = {"A": [bar(0, 100, 101), bar(1, 101, 103)], "B": [bar(0, 50, 49)]}
        mutated = {"A": [bar(0, 100, 101), bar(1, 101, 103), bar(9, 103, 1)],
                   "B": [bar(0, 50, 49), bar(9, 49, 999)]}
        at = DAY + timedelta(minutes=2)
        self.assertEqual(compute_intraday_breadth(base, ["A", "B"], at),
                         compute_intraday_breadth(mutated, ["A", "B"], at))

    def test_unopened_code_excluded_even_if_later_open_known(self):
        # 退行検知: 未寄付き銘柄を事後始値で分母に入れる先読みが混入する
        bars = {"A": [bar(0, 100, 101)], "B": [bar(10, 100, 200)]}
        snap = compute_intraday_breadth(bars, ["A", "B"], DAY + timedelta(minutes=2))
        self.assertEqual(snap.eligible, 1)
        self.assertEqual(snap.up, 1)

    def test_open_ref_is_first_bar_open_not_later(self):
        # 退行検知: 始値参照が当日の最初の実在バーでなくなる
        bars = {"A": [bar(3, 100, 90), bar(4, 90, 95)]}  # 寄付き遅延: 初バー09:03
        snap = compute_intraday_breadth(bars, ["A"], DAY + timedelta(minutes=5))
        self.assertEqual(snap.down, 1)  # 95 < 100 (初バー始値)

    def test_non_universe_and_duplicates_ignored(self):
        # 退行検知: ユニバース外混入や重複コードの二重数えが起きる
        bars = {"A": [bar(0, 100, 101)], "X": [bar(0, 100, 1)]}
        snap = compute_intraday_breadth(bars, ["A", "A"], DAY + timedelta(minutes=1))
        self.assertEqual(snap.eligible, 1)

    def test_empty_is_not_evaluated(self):
        # 退行検知: eligible=0 で ratio=0 を捏造する
        snap = compute_intraday_breadth({}, ["A"], DAY + timedelta(minutes=1))
        self.assertIsNone(snap.breadth_ratio)
        self.assertEqual(snap.layer, "not_evaluated")

    def test_layer_bands(self):
        # 退行検知: 固定帯 0.40/0.60 の境界がずれる
        self.assertEqual(classify_breadth(Decimal("0.39")), "deteriorating")
        self.assertEqual(classify_breadth(Decimal("0.40")), "neutral")
        self.assertEqual(classify_breadth(Decimal("0.60")), "neutral")
        self.assertEqual(classify_breadth(Decimal("0.61")), "improving")
        self.assertEqual(classify_breadth(None), "not_evaluated")


if __name__ == "__main__":
    unittest.main()
