"""CCA-2: replay 持ち越し _Position の寄前CA変換のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
仕様の正は daytrade-bot-improve/2026-12-13-carryover-ca.md 論点2/3。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, ExitReason, G1MathConfig, LockedSizingParams,
    _Position, _convert_carryover_position_ca, run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
DAY2 = date(2026, 12, 2)
CODE = "11111"


def make_position(qty: int = 100, exec_price: str = "1023",
                  cost_total: str = "102300") -> _Position:
    return _Position(
        code=CODE, qty=qty,
        entry_time=datetime.combine(DAY1, time(9, 16), tzinfo=JST),
        entry_ref=Decimal("1030"), entry_exec_price=Decimal(exec_price),
        stop_price=Decimal("1000"), tp_price=Decimal("1100"),
        entry_commission=Decimal("0"),
        entry_cost_total=Decimal(cost_total))


class TestConvertCarryoverCA(unittest.TestCase):
    def test_split_1_to_2_doubles_qty_halves_prices_cost_unchanged(self):
        # 退行: 分割跨ぎで株数・価格を変換せず架空損失を出すと赤
        pos = make_position()
        info = _convert_carryover_position_ca(pos, Decimal("0.5"), 1)
        self.assertEqual(pos.qty, 200)
        self.assertEqual(pos.entry_exec_price, Decimal("511.5"))
        self.assertEqual(pos.entry_ref, Decimal("515"))
        self.assertEqual(pos.stop_price, Decimal("500"))
        self.assertEqual(pos.tp_price, Decimal("550"))
        self.assertEqual(pos.entry_cost_total, Decimal("102300"))
        self.assertEqual(info["category"], "ex_rt_1")
        self.assertFalse(info["sub_lot"])
        self.assertFalse(info["liquidate"])

    def test_split_1_to_3_snap_absorbs_jquants_rounding(self):
        # 退行: AdjFactor=0.333333 の6桁丸めで 300株が 299株に欠落すると赤
        pos = make_position()
        _convert_carryover_position_ca(pos, Decimal("0.333333"), 1)
        self.assertEqual(pos.qty, 300)
        self.assertEqual(pos.ca_fractional_shares, Decimal("0"))

    def test_split_1_to_1_5_snap(self):
        # 退行: 0.666667 で 149.999925 を切り捨てて 149株にすると赤
        pos = make_position()
        info = _convert_carryover_position_ca(pos, Decimal("0.666667"), 1)
        self.assertEqual(pos.qty, 150)
        self.assertTrue(info["sub_lot"])  # 150株は単元未満50株を含む

    def test_merge_2_to_1_no_fictitious_profit(self):
        # 退行: 併合跨ぎで価格を据え置き誤利確・架空利益を出すと赤
        pos = make_position()
        info = _convert_carryover_position_ca(pos, Decimal("2"), 2)
        self.assertEqual(pos.qty, 50)
        self.assertEqual(pos.entry_exec_price, Decimal("2046"))
        self.assertEqual(pos.stop_price, Decimal("2000"))
        self.assertEqual(pos.entry_cost_total, Decimal("102300"))
        self.assertTrue(info["sub_lot"])

    def test_merge_3_to_1_fraction_zero_valued_cost_fully_retained(self):
        # 退行: 端数0.333株を現金評価したり原価から落とすと赤
        pos = make_position()
        info = _convert_carryover_position_ca(pos, Decimal("3"), 2)
        self.assertEqual(pos.qty, 33)
        self.assertGreater(pos.ca_fractional_shares, Decimal("0"))
        self.assertEqual(pos.entry_cost_total, Decimal("102300"))
        # 端数分の原価は残株の取得単価へ残留する (総原価 = 単価 x 33)
        self.assertEqual(pos.entry_exec_price * 33, Decimal("102300"))
        self.assertGreater(info["fractional_reference_yen"], Decimal("0"))

    def test_ex_rt_3_no_qty_increase(self):
        # 退行: ライツイシューで AdjFactor 変換して架空株数を増やすと赤
        pos = make_position()
        info = _convert_carryover_position_ca(pos, Decimal("0.5"), 3)
        self.assertEqual(pos.qty, 100)
        self.assertEqual(pos.entry_exec_price, Decimal("1023"))
        self.assertEqual(pos.stop_price, Decimal("1000"))
        self.assertEqual(info["category"], "ex_rt_3_rights")

    def test_adj_without_ex_rt_is_fail_closed(self):
        # 退行: AdjFactor!=1 で ExRT 欠落を 1.0 素通りすると赤
        with self.assertRaises(ValueError):
            _convert_carryover_position_ca(make_position(), Decimal("0.5"), None)

    def test_unknown_ex_rt_values_are_fail_closed(self):
        # 退行: 未知値・文字列・float・bool の ExRT を素通りすると赤
        for bad in (4, 0, "1", 1.0, True):
            with self.assertRaises(ValueError, msg=f"ex_rt={bad!r}"):
                _convert_carryover_position_ca(make_position(), Decimal("0.5"), bad)

    def test_no_ca_day_is_noop(self):
        # 退行: 非CA日の持ち越しまで変換して通常損益がずれると赤
        pos = make_position()
        self.assertIsNone(_convert_carryover_position_ca(pos, Decimal("1"), None))
        self.assertIsNone(_convert_carryover_position_ca(pos, Decimal("1"), 1))
        self.assertEqual(pos.qty, 100)

    def test_qty_rounds_to_zero_liquidates(self):
        # 退行: 200→1併合で 0.5株を保持し続けると赤
        pos = make_position()
        info = _convert_carryover_position_ca(pos, Decimal("200"), 2)
        self.assertTrue(info["liquidate"])


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def range_bars(day: date) -> list[MinuteBar]:
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(15)]


def carryover_days(day2_kwargs: dict, day2_open: int = 1005):
    """DAY1 に張り付きで持ち越し、DAY2 寄付きバーで繰越決済される2日分。"""
    bars_day1 = (range_bars(DAY1)
                 + [bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 200),
                    bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                    bar(DAY1, 9, 20, 700, 700, 700, 700)])
    day1 = DayInput(trading_date=DAY1, bars_by_code={CODE: bars_day1},
                    prev_closes={CODE: Decimal("1000")})
    day2 = DayInput(trading_date=DAY2,
                    bars_by_code={CODE: [bar(DAY2, 9, 0, day2_open,
                                             day2_open + 3, day2_open - 3,
                                             day2_open)]},
                    prev_closes={CODE: Decimal("1000")}, **day2_kwargs)
    return [day1, day2]


def run(days):
    return run_historical_replay(
        days,
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None,
                                apply_ev1_guards=True))


class TestCarryoverCAIntegration(unittest.TestCase):
    def test_split_carryover_qty_doubles_and_pnl_undistorted(self):
        # 退行: 分割日に持ち越し玉が無調整で架空損失になると赤
        base = run(carryover_days({}))
        ca = run(carryover_days(
            {"adj_factors": {CODE: Decimal("0.5")},
             "ex_rt_by_code": {CODE: 1}}, day2_open=503))
        self.assertEqual(len(base.trades), 1)
        self.assertEqual(len(ca.trades), 1)
        self.assertEqual(ca.trades[0].qty, base.trades[0].qty * 2)
        self.assertEqual(ca.trades[0].entry_exec_price,
                         base.trades[0].entry_exec_price / 2)
        self.assertEqual(ca.ca_carryover_counts.get("ex_rt_1"), 1)
        self.assertEqual(ca.ca_carryover_pnl.get("ex_rt_1"),
                         ca.trades[0].net_pnl)

    def test_ex_rt_3_carryover_closes_at_raw_open_below_stop(self):
        # 退行: ExRT=3 で権利落ち前ストップ価格で約定させると赤
        res = run(carryover_days(
            {"adj_factors": {CODE: Decimal("0.5")},
             "ex_rt_by_code": {CODE: 3}}, day2_open=600))
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_ref, Decimal("600"))  # 生値 open (stop=1000 でない)
        self.assertEqual(res.ca_carryover_counts.get("ex_rt_3_rights"), 1)

    def test_adj_day_without_ex_rt_raises(self):
        # 退行: CA日に ExRT 欠落のまま持ち越し変換を素通りすると赤
        with self.assertRaises(ValueError):
            run(carryover_days({"adj_factors": {CODE: Decimal("0.5")}}))

    def test_fractional_liquidation_at_preopen_zero_yen(self):
        # 退行: 整数株0の端数だけの玉を売却額0円で精算せず残すと赤
        res = run(carryover_days(
            {"adj_factors": {CODE: Decimal("200")},
             "ex_rt_by_code": {CODE: 2}}))
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.CA_FRACTIONAL_LIQUIDATION)
        self.assertEqual(t.exit_exec_price, Decimal("0"))
        self.assertLess(t.net_pnl, Decimal("0"))
        self.assertEqual(res.ca_carryover_counts.get("fractional_liquidation"), 1)


if __name__ == "__main__":
    unittest.main()
