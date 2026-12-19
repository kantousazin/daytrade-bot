"""S-1: プラグイン→replay 接続配線 (external_intents) のテスト。

各テストには「どの退行で赤になるか」を1行コメントで明記する。
フィクスチャは test_replay と同型: レンジ H=1010/L=990、ブレイク close=1020。
strategy_orb の stop は close-width*0.5=1010、replay内部ORBの stop は
or_high-0.5*width=1000 で定義が異なる (仕様差として固定する)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot.strategy_plugin import (  # noqa: E402
    DailyContext, IntradayBarView, OrbPlugin, PluginOrderIntent,
    PortfolioView, run_plugin,
)

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 12, 1)
CODE = "11111"


def bar(hh, mm, o, h, l, c, v=100):
    return MinuteBar(ts=datetime.combine(DAY, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def fixture_bars():
    bars = [MinuteBar(ts=datetime.combine(DAY, time(9, m), tzinfo=JST),
                      open=Decimal("1000"), high=Decimal("1010"),
                      low=Decimal("990"), close=Decimal("1000"), volume=100)
            for m in range(15)]
    bars.append(bar(9, 15, 1015, 1025, 1012, 1020, 200))  # ブレイク
    bars.append(bar(9, 16, 1030, 1035, 1028, 1032))       # 約定バー
    bars.append(bar(9, 17, 1032, 1034, 1030, 1033))
    return bars


def day_input(bars):
    return DayInput(trading_date=DAY, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")})


def run(days, **kw):
    kw.setdefault("math_cfg", G1MathConfig(capital_c2=Decimal("1000000"),
                                           loss_streak_k=6))
    kw.setdefault("locked", LockedSizingParams(
        r_trade=Decimal("2500"), alpha_stop_p75=Decimal("0.02"),
        p_max=Decimal("1250")))
    kw.setdefault("engine_cfg", EngineConfig(volume_participation_rate=None))
    return run_historical_replay(days, **kw)


def orb_intents(bars):
    daily = DailyContext(trade_date=DAY, symbols=(CODE,),
                         prev_close_by_code={CODE: Decimal("1000")})
    view = IntradayBarView({CODE: bars},
                           datetime.combine(DAY, time(15, 31), tzinfo=JST))
    return run_plugin(OrbPlugin(), daily, view,
                      PortfolioView(cash=Decimal("1000000")))


class TestExternalIntentsWiring(unittest.TestCase):
    def test_plugin_intent_trades_through_engine(self):
        # 退行: external_intents を無視するとプラグイン候補が約定しなくなる
        bars = fixture_bars() + [bar(9, 18, 1015, 1020, 1005, 1012)]
        intents = orb_intents(bars)
        self.assertEqual(len(intents), 1)
        result = run([day_input(bars)], external_intents={DAY: intents})
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.code, CODE)
        # 約定はシグナルバーの次バー (09:16) で、同一バー約定はしない
        self.assertEqual(trade.entry_time,
                         datetime.combine(DAY, time(9, 16), tzinfo=JST))

    def test_intent_stop_definition_is_preserved(self):
        # 退行: エンジンが stop を内部ORB定義へ寄せると候補側の事前登録とずれる
        bars = fixture_bars() + [bar(9, 18, 1015, 1020, 1005, 1012)]
        intents = orb_intents(bars)
        self.assertEqual(intents[0].stop_price, Decimal("1010"))
        # 同一フィクスチャで外部駆動は stop=1010 で決済し、内部ORB経路は
        # stop=1000 のため同じバー (low=1005) では決済しない。定義差を固定する
        result = run([day_input(bars)], external_intents={DAY: intents})
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_ref, Decimal("1010"))
        internal = run([day_input(bars)])
        self.assertEqual(internal.trades, ())

    def test_wide_stop_intent_uses_intent_stop(self):
        # 退行: intent.stop_price を使わず再計算すると決済水準が変わる
        bars = fixture_bars()
        intent = PluginOrderIntent(
            symbol=CODE, ref_price=Decimal("1020"),
            stop_price=Decimal("1000"),
            ts=datetime.combine(DAY, time(9, 15), tzinfo=JST))
        # 09:17 バーを stop (1000) 未満へ落としてストップ決済させる
        bars2 = bars[:17] + [bar(9, 17, 1005, 1006, 995, 998)]
        result = run([day_input(bars2)], external_intents={DAY: (intent,)})
        self.assertEqual(len(result.trades), 1)
        # 約定はシグナルバーの次バー (09:16) で、同一バー約定はしない
        self.assertEqual(result.trades[0].entry_time,
                         datetime.combine(DAY, time(9, 16), tzinfo=JST))
        self.assertEqual(result.trades[0].exit_ref, Decimal("1000"))

    def test_none_external_matches_internal(self):
        # 退行: 既定 None で従来経路が変わると既存検証が全て無効になる
        bars = fixture_bars()
        a = run([day_input(bars)])
        b = run([day_input(bars)], external_intents=None)
        self.assertEqual(a.trades, b.trades)
        self.assertEqual(a.net_profit, b.net_profit)

    def test_empty_mapping_means_no_entries(self):
        # 退行: 外部駆動時に内部ORBが混入すると候補の二重生成になる
        bars = fixture_bars()
        result = run([day_input(bars)], external_intents={})
        self.assertEqual(result.trades, ())

    def test_future_intent_not_filled_early(self):
        # 退行: ts+1分より前に候補化すると未来参照約定になる
        bars = fixture_bars()
        intent = PluginOrderIntent(
            symbol=CODE, ref_price=Decimal("1020"),
            stop_price=Decimal("1000"),
            ts=datetime.combine(DAY, time(15, 0), tzinfo=JST))
        result = run([day_input(bars)], external_intents={DAY: (intent,)})
        self.assertEqual(result.trades, ())

    def test_invalid_intents_fail_closed(self):
        # 退行: 不正インテントを通すと現物限定・日付整合の境界が崩れる
        bars = fixture_bars()
        good = PluginOrderIntent(
            symbol=CODE, ref_price=Decimal("1020"),
            stop_price=Decimal("1000"),
            ts=datetime.combine(DAY, time(9, 15), tzinfo=JST))
        with self.assertRaises(ValueError):
            run([day_input(bars)], external_intents={DAY: (good, good)})
        other_day = date(2026, 12, 2)
        with self.assertRaises(ValueError):
            run([day_input(bars)], external_intents={other_day: (good,)})

    def test_pmax_subuniverse_still_applies(self):
        # 退行: 外部インテントが Pmax サブユニバースを迂回すると G1 制約違反
        bars = fixture_bars()
        intent = PluginOrderIntent(
            symbol=CODE, ref_price=Decimal("1020"),
            stop_price=Decimal("1000"),
            ts=datetime.combine(DAY, time(9, 15), tzinfo=JST))
        day = DayInput(trading_date=DAY, bars_by_code={CODE: bars},
                       prev_closes={CODE: Decimal("2000")})  # Pmax=1250 超
        result = run([day], external_intents={DAY: (intent,)})
        self.assertEqual(result.trades, ())


if __name__ == "__main__":
    unittest.main()
