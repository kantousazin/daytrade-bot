"""R-1追補3: TOPIX500 呼値区分の銘柄別・時点適用と 2027-03-01 制度境界のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
前提フィクスチャは test_replay_e4.py と同一: レンジ H=1010/L=990、stop=1000、
09:15 ブレイク (close 1020) → 09:16 open 1021 で約定。
価格帯 1000超〜3000以下の呼値: その他の銘柄=1円、TOPIX500=0.5円 (slippage_ticks=2)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.backtester import Bar, CostModel  # noqa: E402
from daytrade_bot.config import TICK_REGIME_SWITCH_DATE, tick_size  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
CODE_T5 = "11111"   # TOPIX500 構成として渡す銘柄
CODE_OTH = "22222"  # その他の銘柄


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def entry_bars(day: date, tail: list[tuple] | None = None) -> list[MinuteBar]:
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    out = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                     high=Decimal("1010"), low=Decimal("990"),
                     close=Decimal("1000"), volume=100) for i in range(15)]
    out.append(bar(day, 9, 15, 1015, 1025, 1012, 1020, 200))
    out.append(bar(day, 9, 16, 1021, 1024, 1015, 1020))
    for t in tail or [(15, 20, 1030, 1032, 1028, 1030)]:
        out.append(bar(day, *t))
    return out


def run(days, *, apply: bool, tp_rr: Decimal | None = None):
    return run_historical_replay(
        days,
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None,
                                take_profit_rr=tp_rr,
                                apply_topix500_ticks=apply))


def day_input(day: date, bars_by_code, topix500=frozenset()) -> DayInput:
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: Decimal("1000") for c in bars_by_code},
                    topix500_codes=frozenset(topix500))


def two_code_day(day: date = DAY1, tail=None) -> DayInput:
    return day_input(day, {CODE_T5: entry_bars(day, tail), CODE_OTH: entry_bars(day, tail)},
                     topix500={CODE_T5})


def by_code(res):
    return {t.code: t for t in res.trades}


class TestTickSizeRegimeBoundary(unittest.TestCase):
    def test_switch_date_constant(self):
        # 退行: 制度境界日が 2027-03-01 からずれると赤
        self.assertEqual(TICK_REGIME_SWITCH_DATE, date(2027, 3, 1))

    def test_before_boundary_uses_current_table(self):
        # 退行: 境界前日 (2027-02-26 金) まで fail-closed が早発、または表選択が壊れると赤
        d = date(2027, 2, 26)
        self.assertEqual(tick_size(Decimal("1500"), on_date=d), Decimal("1"))
        self.assertEqual(tick_size(Decimal("1500"), is_topix500=True, on_date=d),
                         Decimal("0.5"))

    def test_on_or_after_boundary_fails_closed(self):
        # 退行: 境界以後に旧表へ黙って倒れる (新制度未登録のまま評価が続く) と赤
        for d in (date(2027, 3, 1), date(2027, 3, 2), date(2028, 1, 4)):
            with self.subTest(d=d):
                with self.assertRaises(ValueError):
                    tick_size(Decimal("1500"), on_date=d)
                with self.assertRaises(ValueError):
                    tick_size(Decimal("1500"), is_topix500=True, on_date=d)

    def test_on_date_none_keeps_legacy(self):
        # 退行: on_date 省略/None の互換 (1引数・is_topix500 呼び出し) が壊れると赤
        self.assertEqual(tick_size(Decimal("1500")), Decimal("1"))
        self.assertEqual(tick_size(Decimal("1500"), on_date=None), Decimal("1"))
        self.assertEqual(tick_size(Decimal("1500"), is_topix500=True), Decimal("0.5"))


class TestCostModelPropagation(unittest.TestCase):
    def setUp(self):
        self.cm = CostModel()

    def test_default_unchanged(self):
        # 退行: 既定引数で呼値が「その他の銘柄」以外に変わり従来コストがずれると赤
        self.assertEqual(self.cm._slippage(Decimal("1500")), Decimal("2"))
        self.assertEqual(self.cm.market_fill_price("buy", Decimal("1500")), Decimal("1502"))
        self.assertEqual(self.cm.market_fill_price("sell", Decimal("1500")), Decimal("1498"))
        self.assertEqual(self.cm.market_fill_price("buy", Decimal("1500"), on_date=DAY1),
                         Decimal("1502"))

    def test_topix500_changes_slippage(self):
        # 退行: CostModel が is_topix500 を tick_size へ伝播しないと赤
        self.assertEqual(self.cm._slippage(Decimal("1500"), is_topix500=True), Decimal("1.0"))
        self.assertEqual(self.cm.market_fill_price("buy", Decimal("1500"), is_topix500=True),
                         Decimal("1501.0"))
        self.assertEqual(self.cm.market_fill_price("sell", Decimal("1500"), is_topix500=True),
                         Decimal("1499.0"))

    def test_limit_filled_topix500_tick(self):
        # 退行: 指値の1ティック貫通判定が is_topix500 を無視すると赤
        b = Bar(open=Decimal("1500"), high=Decimal("1501"), low=Decimal("1499.5"),
                close=Decimal("1500"))
        self.assertFalse(self.cm.limit_filled("buy", Decimal("1500"), b))
        self.assertTrue(self.cm.limit_filled("buy", Decimal("1500"), b, is_topix500=True))
        self.assertIsNone(self.cm.limit_fill_price("buy", Decimal("1500"), b))
        self.assertEqual(self.cm.limit_fill_price("buy", Decimal("1500"), b, is_topix500=True),
                         Decimal("1500"))

    def test_cost_model_on_date_fails_closed(self):
        # 退行: CostModel が on_date を伝播せず境界以後も旧表で約定価格を出すと赤
        b = Bar(open=Decimal("1500"), high=Decimal("1510"), low=Decimal("1490"),
                close=Decimal("1500"))
        d = date(2027, 3, 1)
        with self.assertRaises(ValueError):
            self.cm.market_fill_price("buy", Decimal("1500"), on_date=d)
        with self.assertRaises(ValueError):
            self.cm.limit_filled("buy", Decimal("1500"), b, on_date=d)
        with self.assertRaises(ValueError):
            self.cm.limit_fill_price("sell", Decimal("1500"), b, on_date=d)


class TestReplayTopix500Wiring(unittest.TestCase):
    def test_flag_off_ignores_topix500_codes(self):
        # 退行: apply_topix500_ticks=False なのに topix500_codes が結果へ影響すると赤
        with_codes = run([two_code_day()], apply=False)
        without = run([day_input(DAY1, {CODE_T5: entry_bars(DAY1),
                                        CODE_OTH: entry_bars(DAY1)})], apply=False)
        self.assertEqual(with_codes, without)
        t = by_code(with_codes)
        self.assertEqual(t[CODE_T5].entry_exec_price, Decimal("1023"))
        self.assertEqual(t[CODE_T5].exit_exec_price, Decimal("1028"))

    def test_flag_on_changes_only_topix500_code(self):
        # 退行: True でも TOPIX500 列が約定価格へ配線されない、または非対象銘柄まで変わると赤
        off = by_code(run([two_code_day()], apply=False))
        on = by_code(run([two_code_day()], apply=True))
        self.assertEqual(on[CODE_T5].entry_exec_price, Decimal("1022.0"))  # 1021 + 2*0.5
        self.assertEqual(on[CODE_T5].exit_exec_price, Decimal("1029.0"))   # 1030 - 2*0.5
        self.assertEqual(on[CODE_OTH], off[CODE_OTH])
        self.assertGreater(on[CODE_T5].net_pnl, off[CODE_T5].net_pnl)

    def test_flag_on_take_profit_uses_topix500_tick(self):
        # 退行: 利確判定の tick_size(tp_price) に銘柄フラグが伝播しないと赤
        # tp = 1020 + 1*(1020-1000) = 1040。high 1040.5 は TOPIX500 (0.5) のみ貫通
        tail = [(9, 30, 1035, Decimal("1040.5"), 1034, 1036),
                (15, 20, 1030, 1032, 1028, 1030)]
        off = by_code(run([two_code_day(tail=tail)], apply=False, tp_rr=Decimal("1")))
        on = by_code(run([two_code_day(tail=tail)], apply=True, tp_rr=Decimal("1")))
        self.assertEqual(off[CODE_T5].exit_reason, ExitReason.FORCE_CLOSE_1520)
        self.assertEqual(on[CODE_T5].exit_reason, ExitReason.TAKE_PROFIT)
        self.assertEqual(on[CODE_OTH].exit_reason, ExitReason.FORCE_CLOSE_1520)

    def test_point_in_time_membership_per_day(self):
        # 退行: 構成銘柄集合が日ごとでなく固定・持ち越しで適用されると赤
        day2 = date(2026, 12, 2)
        d1 = day_input(DAY1, {CODE_T5: entry_bars(DAY1)}, topix500={CODE_T5})
        d2 = day_input(day2, {CODE_T5: entry_bars(day2)}, topix500=frozenset())
        trades = run([d1, d2], apply=True).trades
        self.assertEqual([t.entry_exec_price for t in trades],
                         [Decimal("1022.0"), Decimal("1023")])

    def test_replay_after_boundary_fails_closed(self):
        # 退行: replay が on_date=trading_date を伝播せず新制度日を旧表で評価すると赤
        d = date(2027, 3, 1)
        for apply in (False, True):
            with self.subTest(apply=apply):
                with self.assertRaises(ValueError):
                    run([day_input(d, {CODE_T5: entry_bars(d)}, topix500={CODE_T5})],
                        apply=apply)


if __name__ == "__main__":
    unittest.main()
