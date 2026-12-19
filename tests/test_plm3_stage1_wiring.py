"""PLM-3: Stage1 スイープレポートへの診断配線の単体テスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import plm3_price_limit_diagnostics as plm3  # noqa: E402
from daytrade_bot.plm3_price_limit_diagnostics import (  # noqa: E402
    PriceLimitFlags, flags_from_days, run_stage1_sweep_with_plm3,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
)
from daytrade_bot.stage_diagnostics import run_stage1_sweep  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
CODE = "11111"


def _weekdays(start, end):
    out, current = [], start
    while current <= end:
        if current.weekday() < 5:
            out.append(current)
        current += timedelta(days=1)
    return out


CAL = _weekdays(date(2026, 11, 2), date(2026, 12, 31))


def bar(day, hh, mm, o, h, l, c, v=100):
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def range_bars(day, n=15):
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(n)]


def sweep_day(flags=None):
    bars = range_bars(DAY1) + [
        bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 200),
        bar(DAY1, 9, 16, 1030, 1035, 1028, 1032),
        bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
    kw = {}
    if flags is not None:
        kw["limit_flags_by_code"] = {CODE: flags}
    return DayInput(trading_date=DAY1, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")}, **kw)


def sweep_kw():
    return dict(
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None))


VARIANTS = {"fires": OrbParams(volume_multiplier=Decimal("1.5")),
            "no_fire": OrbParams(volume_multiplier=Decimal("3.0"))}


class TestFlagsFromDays(unittest.TestCase):
    def test_derives_and_dedupes(self):
        # 退行検知: 封印欄からの導出が落ちる/同一値の重複で止まる、で赤
        days = [sweep_day((1, 0)), sweep_day((1, 0))]
        self.assertEqual(flags_from_days(days),
                         {(CODE, DAY1): PriceLimitFlags(1, 0)})

    def test_conflict_and_bad_pair_fail_closed(self):
        # 退行検知: 矛盾フラグの後勝ち、3要素・bool の素通し、で赤
        with self.assertRaises(ValueError):
            flags_from_days([sweep_day((1, 0)), sweep_day((0, 0))])
        with self.assertRaises(ValueError):
            flags_from_days([sweep_day((1, 0, 0))])
        with self.assertRaises(ValueError):
            flags_from_days([sweep_day((True, 0))])


class TestSweepWiring(unittest.TestCase):
    def test_attaches_plm3_layers_matching_sweep(self):
        # 退行検知: plm3 キーが付かない/層別が全体と合わない/別系列の診断を貼る、で赤
        entries = run_stage1_sweep_with_plm3(
            [sweep_day((1, 0))], VARIANTS, trading_calendar=CAL, **sweep_kw())
        by_key = {e.sweep_entry.key: e for e in entries}
        fires = by_key["fires"]
        self.assertEqual(fires.plm3_report.overall.round_trips, 1)
        self.assertEqual(
            fires.plm3_report.overall.net_profit,
            fires.sweep_entry.diagnostics.net_profit)
        rows = {r.layer: r.diagnostics
                for r in fires.plm3_report.price_limit_flag_rows}
        self.assertEqual(rows["ul_only"].round_trips, 1)
        self.assertEqual(rows["no_ul_ll"].round_trips, 0)
        no_fire = by_key["no_fire"]
        self.assertEqual(no_fire.plm3_report.overall.round_trips, 0)
        self.assertEqual(len(no_fire.plm3_report.price_limit_flag_rows), 4)
        d = fires.to_dict()
        self.assertIn("plm3", d)
        self.assertIn("price_limit_flag_rows", d["plm3"])
        self.assertEqual(d["fingerprint"], fires.sweep_entry.fingerprint)

    def test_missing_flags_for_trade_fail_closed(self):
        # 退行検知: フラグ欠落を no_ul_ll へ倒して配線が通る、で赤
        with self.assertRaises(ValueError):
            run_stage1_sweep_with_plm3(
                [sweep_day()], VARIANTS, trading_calendar=CAL, **sweep_kw())

    def test_fingerprint_mismatch_fail_closed(self):
        # 退行検知: 再実行系列がスイープとずれても診断を貼って返す、で赤
        with mock.patch.object(
                plm3, "trade_series_fingerprint", return_value="0" * 64):
            with self.assertRaises(ValueError):
                run_stage1_sweep_with_plm3(
                    [sweep_day((1, 0))], VARIANTS,
                    trading_calendar=CAL, **sweep_kw())

    def test_plain_sweep_has_no_plm3_key(self):
        # 退行検知: 従来スイープの出力形が配線で変わる、で赤
        entries = run_stage1_sweep(
            [sweep_day((1, 0))], VARIANTS, **sweep_kw())
        for e in entries:
            self.assertNotIn("plm3", e.to_dict())


if __name__ == "__main__":
    unittest.main()
