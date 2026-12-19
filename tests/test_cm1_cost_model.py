"""CM-1: コストモデル M1 (片道コスト = max(tick×slippage_ticks, price×5.0bps) × cost_multiplier) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.backtester import CostModel  # noqa: E402
from daytrade_bot.config import (  # noqa: E402
    ONE_WAY_COST_FLOOR_RATE, CostConfig, _JPX_TICK_TABLE, tick_size,
)

FLOOR = Decimal("0.0005")


def _boundary_prices() -> list[Decimal]:
    """JPX 全価格帯の上限値とその直上 (+1円)。"""
    prices: list[Decimal] = []
    for upper, _t5, _oth in _JPX_TICK_TABLE:
        prices.append(upper)
        prices.append(upper + 1)
    return prices


class TestFloorConstant(unittest.TestCase):
    def test_constant_and_config_default(self):
        # 赤になる退行: 5.0bps 定数の値変更、または CostConfig が定数を参照しなくなった
        self.assertEqual(ONE_WAY_COST_FLOOR_RATE, FLOOR)
        self.assertEqual(CostConfig().one_way_cost_floor_rate, ONE_WAY_COST_FLOOR_RATE)


class TestBoundaryFloor(unittest.TestCase):
    def setUp(self):
        self.cm = CostModel()

    def test_topix500_all_boundaries_at_least_floor(self):
        # 赤になる退行: フロア (price×5bps) が外れ、TOPIX500 の細かい呼値でコストが過小になる
        for p in _boundary_prices():
            with self.subTest(price=p):
                cost = self.cm.one_way_cost(p, is_topix500=True)
                self.assertGreaterEqual(cost, p * FLOOR)
                expected = max(tick_size(p, is_topix500=True) * 2, p * FLOOR)
                self.assertEqual(cost, expected)


class TestFloorVsTick(unittest.TestCase):
    def setUp(self):
        self.cm = CostModel()

    def test_floor_dominates_price_800_topix500(self):
        # 赤になる退行: max ではなくティック基準のみ (0.2) に戻る、またはフロア計算の誤り
        self.assertEqual(self.cm.one_way_cost(Decimal("800"), is_topix500=True), Decimal("0.4"))

    def test_tick_dominates_price_1500(self):
        # 赤になる退行: フロアが効かないケースで従来値 (TOPIX500 1.0 / その他 2) からずれる
        self.assertEqual(self.cm.one_way_cost(Decimal("1500"), is_topix500=True), Decimal("1.0"))
        self.assertEqual(self.cm.one_way_cost(Decimal("1500")), Decimal("2"))

    def test_slippage_delegates_to_one_way_cost(self):
        # 赤になる退行: _slippage が one_way_cost (M1) を使わず旧式のまま残る
        p = Decimal("800")
        self.assertEqual(self.cm._slippage(p, is_topix500=True),
                         self.cm.one_way_cost(p, is_topix500=True))


class TestCostMultiplier(unittest.TestCase):
    def test_multiplier_doubles_including_floor(self):
        # 赤になる退行: cost_multiplier がティック分にしか掛からず、フロア分が2倍にならない
        cm1 = CostModel(CostConfig(cost_multiplier=Decimal("1")))
        cm2 = CostModel(CostConfig(cost_multiplier=Decimal("2")))
        for p, t5 in ((Decimal("800"), True), (Decimal("1500"), True),
                      (Decimal("1500"), False), (Decimal("4000"), False)):
            with self.subTest(price=p, is_topix500=t5):
                self.assertEqual(cm2.one_way_cost(p, is_topix500=t5),
                                 cm1.one_way_cost(p, is_topix500=t5) * 2)
        self.assertEqual(cm2.one_way_cost(Decimal("800"), is_topix500=True), Decimal("0.8"))


class TestMarketFillPrice(unittest.TestCase):
    def setUp(self):
        self.cm = CostModel()

    def test_fill_matches_one_way_cost_buy_and_sell(self):
        # 赤になる退行: market_fill_price が one_way_cost と異なる式で滑りを計算する
        for p, t5 in ((Decimal("800"), True), (Decimal("1500"), True),
                      (Decimal("1500"), False), (Decimal("4000"), False)):
            with self.subTest(price=p, is_topix500=t5):
                c = self.cm.one_way_cost(p, is_topix500=t5)
                self.assertEqual(self.cm.market_fill_price("buy", p, is_topix500=t5), p + c)
                self.assertEqual(self.cm.market_fill_price("sell", p, is_topix500=t5), p - c)


class TestOtherBand3001To10000(unittest.TestCase):
    def setUp(self):
        self.cm = CostModel()

    def test_other_cost_follows_max_formula_without_inflation(self):
        # 赤になる退行: max ではなく加算 (tick+floor) 等で「その他」銘柄の片道コストが過大になる
        for p in (Decimal("3001"), Decimal("4000"), Decimal("5000"),
                  Decimal("5001"), Decimal("8000"), Decimal("10000")):
            with self.subTest(price=p):
                tick_cost = tick_size(p) * 2
                floor_cost = p * FLOOR
                cost = self.cm.one_way_cost(p)
                self.assertEqual(cost, max(tick_cost, floor_cost))
                self.assertLess(cost, tick_cost + floor_cost)


if __name__ == "__main__":
    unittest.main()
