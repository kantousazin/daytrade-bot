"""PLM-2 S1 封印欄土台のテスト。各テストに退行検知を1行明記。"""
from __future__ import annotations
import sys, unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.config import CostConfig  # noqa
from daytrade_bot.replay import DayInput, EngineConfig, G1MathConfig, LockedSizingParams, run_historical_replay, validate_limit_flags_coverage, _validate_complete_day_inputs  # noqa
from daytrade_bot.strategy_orb import MinuteBar  # noqa
from daytrade_bot.ca1_causal_audit import truncate_day_causal, CausalTimestamp  # noqa
JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
CODE = "11111"

def bar(day, hh, mm, o, h, l, c, v=100):
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST), open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)), close=Decimal(str(c)), volume=v)

def make_day(flags=None):
    bars=[]
    base=datetime.combine(DAY1, time(9,0), tzinfo=JST)
    for i in range(15):
        bars.append(MinuteBar(ts=base+timedelta(minutes=i), open=Decimal("1000"), high=Decimal("1010"), low=Decimal("990"), close=Decimal("1000"), volume=100))
    bars += [bar(DAY1,9,15,1015,1025,1012,1020,200), bar(DAY1,9,16,1030,1035,1028,1032), bar(DAY1,15,20,1040,1042,1038,1040)]
    return DayInput(trading_date=DAY1, bars_by_code={CODE: bars}, prev_closes={CODE: Decimal("1000")}, limit_flags_by_code=flags or {})

def run(day):
    return run_historical_replay([day], math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6), locked=LockedSizingParams(r_trade=Decimal("2500"), alpha_stop_p75=Decimal("0.02"), p_max=Decimal("1250")), engine_cfg=EngineConfig(volume_participation_rate=None))

class TestPlm2S1(unittest.TestCase):
    def test_default_empty_flags_unchanged(self):
        # 退行: 既定空で従来挙動が変わると赤
        res=run(make_day())
        self.assertEqual(len(res.trades),1)
    def test_flag_flip_invariance_in_s1(self):
        # 退行: S1で封印フラグが意思決定/執行を変えると赤 (判定切替はS2)
        a=run(make_day({CODE:(0,0)})); b=run(make_day({CODE:(1,1)}))
        self.assertEqual(a.trades,b.trades); self.assertEqual(a.events,b.events)
    def test_coverage_requires_all_codes(self):
        # 退行: 入口被覆検証が欠落キーを見逃すと赤
        with self.assertRaises(ValueError): validate_limit_flags_coverage(make_day({}))
        validate_limit_flags_coverage(make_day({CODE:(1,0)}))
    def test_coverage_bad_values_rejected(self):
        # 退行: 値域外フラグ (2/bool/文字列) を入口で通すと赤
        for bad in [(2,0),(True,0),("1",0),(1,), (1,0,0)]:
            with self.assertRaises(ValueError, msg=str(bad)): validate_limit_flags_coverage(make_day({CODE:bad}))
    def test_formal_mode_rejects_bad_values_but_not_missing(self):
        # 退行: 正式モード内部検証が値域外を通す/被覆欠落で決済を止めると赤
        day=make_day({CODE:(9,0)})
        # need ranked etc for formal validator: supply minimal complete maps
        from dataclasses import replace
        day2=replace(day, ranked_codes=(CODE,), sector_map={CODE:None}, adj_factors={CODE:Decimal("1")}, rvol_by_code={CODE:None})
        with self.assertRaises(ValueError): _validate_complete_day_inputs(day2, ())
        day3=replace(day2, limit_flags_by_code={})
        _validate_complete_day_inputs(day3, ())  # missing flags must not raise in replay internal
    def test_ca1_truncate_drops_sealed_field(self):
        # 退行: S5で因果切断が封印2欄を引き継がない/定数を切断前バーから計算しないと赤
        day=make_day({CODE:(1,1)})
        cut=truncate_day_causal(day, datetime.combine(DAY1,time(10,0),tzinfo=JST), rvol_available_at={})
        self.assertEqual(cut.limit_flags_by_code, {CODE:(1,1)})
        # 定数は切断前 (全バー) から: P_up=15:20バーの1042、P_down=レンジの990
        self.assertEqual(cut.limit_prices_by_code, {CODE:(Decimal("1042"), Decimal("990"))})
if __name__=="__main__": unittest.main()
