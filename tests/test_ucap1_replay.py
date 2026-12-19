"""UCAP-1 replay配線テスト。各テストに退行条件を明記する。"""
from __future__ import annotations
import sys, unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.replay import DayInput, EngineConfig, G1MathConfig, LockedSizingParams, run_historical_replay
from daytrade_bot.strategy_orb import MinuteBar

JST = ZoneInfo("Asia/Tokyo"); DAY = date(2026, 12, 1)

def bar(hh, mm, o, h, l, c, v=100):
    return MinuteBar(ts=datetime.combine(DAY, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)

def breakout_bars():
    base = datetime.combine(DAY, time(9, 0), tzinfo=JST)
    bars = [MinuteBar(ts=base+timedelta(minutes=i), open=Decimal("1000"),
        high=Decimal("1010"), low=Decimal("990"), close=Decimal("1000"), volume=100)
        for i in range(15)]
    return bars + [bar(9,15,1015,1025,1012,1020,200), bar(9,16,1030,1035,1028,1032),
                   bar(15,20,1040,1042,1038,1040)]

def run(day):
    return run_historical_replay([day],
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000")),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
            alpha_stop_p75=Decimal("0.02"), p_max=Decimal("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None))

class TestUcap1Replay(unittest.TestCase):
    def test_zero_bar_consumes_slot_and_46th_never_trades(self):
        # 退行: 当日バー実在で母集合を作り46位が繰り上がる/取引すると赤
        codes = tuple(f"{10000+i}" for i in range(46))
        bars = {c: [] for c in codes}; bars[codes[45]] = breakout_bars()
        res = run(DayInput(DAY, bars, {c: Decimal("1000") for c in codes},
                           ranked_codes=codes))
        diag = res.subuniverse_diagnostics[0]
        self.assertEqual(diag.selection.new_codes, codes[:45])
        self.assertEqual(diag.selection.capped_out, codes[45:])
        self.assertEqual(diag.zero_bar_registered, codes[:45])
        self.assertEqual(res.trades, ())

    def test_shortage_uses_preopen_eligible_not_today_bars(self):
        # 退行: 当日0バーを適格母数から落とし20銘柄でも不足扱いになると赤
        codes = tuple(f"{10000+i}" for i in range(20))
        res = run(DayInput(DAY, {}, {c: Decimal("1000") for c in codes},
                           ranked_codes=codes))
        self.assertEqual(res.subuniverse_shortage_days, ())
        self.assertEqual(len(res.subuniverse_diagnostics[0].zero_bar_registered), 20)

    def test_ranked_order_and_missing_close_preserved_in_diagnostic(self):
        # 退行: コード順へ再ソートしたり終値欠落を黙って適格化すると赤
        codes = ("20000", "10000", "30000")
        res = run(DayInput(DAY, {}, {"20000": Decimal("1000"),
                                     "30000": Decimal("1000")}, ranked_codes=codes))
        sel = res.subuniverse_diagnostics[0].selection
        self.assertEqual(sel.new_codes, ("20000", "30000"))
        self.assertEqual(sel.pmax_missing_close, ("10000",))

if __name__ == "__main__":
    unittest.main()
