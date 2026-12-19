"""EIN-3 ステップD: replay 正式モード (require_complete_day_inputs) のテスト。

合成データのみ。各テストには「どの退行で赤になるか」を1行で明記する。
フィクスチャは tests/test_replay.py と同じ前提 (価格帯1000円前後、
レンジ 09:00-09:14 H=1010/L=990/C=1000、stop=1000)。
"""
from __future__ import annotations

import importlib.util
import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ein3_official_runner", ROOT / "ci" / "ein3_official_runner.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
CODE = "11111"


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


def trade_bars(day: date) -> list[MinuteBar]:
    return range_bars(day) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),
        bar(day, 9, 16, 1030, 1035, 1028, 1032),
        bar(day, 15, 20, 1040, 1042, 1038, 1040)]


def run(days, **kw):
    kw.setdefault("math_cfg", G1MathConfig(capital_c2=Decimal("1000000"),
                                           loss_streak_k=6))
    kw.setdefault("locked", LockedSizingParams(
        r_trade=Decimal("2500"), alpha_stop_p75=Decimal("0.02"),
        p_max=Decimal("1250")))
    kw.setdefault("engine_cfg", EngineConfig(volume_participation_rate=None))
    return run_historical_replay(days, **kw)


def complete_day(day: date, **overrides) -> DayInput:
    kw = dict(
        trading_date=day,
        bars_by_code={CODE: trade_bars(day)},
        prev_closes={CODE: Decimal("1000")},
        sector_map={CODE: "3800"},
        adj_factors={CODE: Decimal("1")},
        rvol_by_code={CODE: None},
        ranked_codes=(CODE,),
    )
    kw.update(overrides)
    return DayInput(**kw)


FORMAL = EngineConfig(volume_participation_rate=None,
                      require_complete_day_inputs=True)

# 持ち越し (EV-1) を起こすには apply_ev1_guards が要る
FORMAL_EV1 = EngineConfig(volume_participation_rate=None,
                          require_complete_day_inputs=True,
                          apply_ev1_guards=True)


class TestFormalModeFailClosed(unittest.TestCase):
    def test_default_flag_off_keeps_legacy_defaults(self):
        # 退行: 既定 (フラグFalse) で素通り既定が壊れると赤
        day = DayInput(trading_date=DAY1, bars_by_code={CODE: trade_bars(DAY1)},
                       prev_closes={CODE: Decimal("1000")})
        res = run([day])
        self.assertEqual(len(res.trades), 1)

    def test_ranked_none_rejected(self):
        # 退行: 正式モードで ranked_codes=None フォールバックが復活すると赤
        with self.assertRaisesRegex(ValueError, "ranked_codes"):
            run([complete_day(DAY1, ranked_codes=None)], engine_cfg=FORMAL)

    def test_sector_key_missing_rejected_none_value_ok(self):
        # 退行: sector キー欠落が UNKNOWN 素通りになると赤。値None明示は正当
        with self.assertRaisesRegex(ValueError, "sector_map"):
            run([complete_day(DAY1, sector_map={})], engine_cfg=FORMAL)
        res = run([complete_day(DAY1, sector_map={CODE: None})],
                  engine_cfg=FORMAL)
        self.assertEqual(len(res.trades), 1)

    def test_adj_key_missing_and_bad_value_rejected(self):
        # 退行: adj キー欠落=1.0 素通り、または不正値が通ると赤
        with self.assertRaisesRegex(ValueError, "adj_factors"):
            run([complete_day(DAY1, adj_factors={})], engine_cfg=FORMAL)
        for bad in (Decimal("0"), Decimal("-1"), Decimal("NaN"), 1, True):
            with self.assertRaisesRegex(ValueError, "adj_factors"):
                run([complete_day(DAY1, adj_factors={CODE: bad})],
                    engine_cfg=FORMAL)

    def test_rvol_key_missing_rejected_none_value_ok(self):
        # 退行: rvol キー欠落と None (正当な不発火) が区別されなくなると赤
        with self.assertRaisesRegex(ValueError, "rvol_by_code"):
            run([complete_day(DAY1, rvol_by_code={})], engine_cfg=FORMAL)
        res = run([complete_day(DAY1)], engine_cfg=FORMAL)
        self.assertEqual(len(res.trades), 1)

    def test_complete_inputs_match_legacy_result(self):
        # 退行: 正式モードの検証が完全入力の結果を変えると赤
        legacy = run([complete_day(DAY1)])
        formal = run([complete_day(DAY1)], engine_cfg=FORMAL)
        self.assertEqual(formal.trades, legacy.trades)
        self.assertEqual(formal.events, legacy.events)
        self.assertEqual(formal.net_profit, legacy.net_profit)


class TestFormalModeUntradableAndCarryover(unittest.TestCase):
    """ステップE: untradable (adj欠落) と持ち越しの被覆範囲の整合。"""

    def test_untradable_adj_absent_passes(self):
        # 退行: 当日AdjFactor欠落 (U・0バー) の adj 欠落を素通り既定と混同して一律拒否すると赤
        other = "22222"
        day = complete_day(
            DAY1,
            bars_by_code={CODE: trade_bars(DAY1), other: []},
            prev_closes={CODE: Decimal("1000"), other: Decimal("1000")},
            sector_map={CODE: "3800", other: "3800"},
            rvol_by_code={CODE: None, other: None},
            ranked_codes=(CODE, other),
            untradable_codes=(other,))
        res = run([day], engine_cfg=FORMAL)
        self.assertEqual(len(res.trades), 1)

    def test_untradable_contradictions_rejected(self):
        # 退行: untradable なのに adj がある矛盾・対象外コード・重複を通すと赤
        other = "22222"
        base = dict(
            bars_by_code={CODE: trade_bars(DAY1), other: []},
            prev_closes={CODE: Decimal("1000"), other: Decimal("1000")},
            sector_map={CODE: "3800", other: "3800"},
            rvol_by_code={CODE: None, other: None},
            ranked_codes=(CODE, other))
        with self.assertRaisesRegex(ValueError, "untradable_codes"):
            run([complete_day(DAY1, **base, untradable_codes=(other,),
                              adj_factors={CODE: Decimal("1"),
                                           other: Decimal("1")})],
                engine_cfg=FORMAL)
        with self.assertRaisesRegex(ValueError, "untradable_codes"):
            run([complete_day(DAY1, **base, untradable_codes=("33333",))],
                engine_cfg=FORMAL)
        with self.assertRaisesRegex(ValueError, "untradable_codes"):
            run([complete_day(DAY1, **base,
                              untradable_codes=(other, other))],
                engine_cfg=FORMAL)

    def _carryover_days(self, day2_overrides):
        day1 = complete_day(DAY1, bars_by_code={CODE: (
            range_bars(DAY1)
            + [bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 200),
               bar(DAY1, 9, 16, 1030, 1035, 1028, 1032)])})
        day2 = date(2026, 12, 2)
        kw = dict(
            bars_by_code={CODE: [bar(day2, 9, 0, 1005, 1008, 1002, 1005)]},
            prev_closes={CODE: Decimal("1000")},
            sector_map={CODE: "3800"},
            adj_factors={CODE: Decimal("1")},
            rvol_by_code={CODE: None},
            ranked_codes=(CODE,))
        kw.update(day2_overrides)
        return [day1, DayInput(trading_date=day2, **kw)]

    def test_carryover_code_rvol_absent_passes(self):
        # 退行: 持ち越し銘柄 (新規候補でなく RVOL を参照しない) の rvol 欠落を拒否すると赤
        days = self._carryover_days({"rvol_by_code": {}})
        res = run(days, engine_cfg=FORMAL_EV1)
        self.assertEqual(len(res.trades), 1)
        self.assertGreaterEqual(res.limit_down_carryover_count, 1)

    def test_carryover_code_adj_absent_rejected(self):
        # 退行: 持ち越しでも取引不能でない銘柄の adj 欠落=1.0 素通りが復活すると赤
        days = self._carryover_days({"adj_factors": {}})
        with self.assertRaisesRegex(ValueError, "adj_factors"):
            run(days, engine_cfg=FORMAL_EV1)


class TestFormalRunnerFlags(unittest.TestCase):
    def test_runner_requires_complete_inputs_flag(self):
        # 退行: ci 正式ランナーが require_complete_day_inputs=False を通すと赤
        cfg = EngineConfig(apply_ev1_guards=True, apply_topix500_ticks=True,
                           apply_imp1_filter=True)
        with self.assertRaisesRegex(ValueError, "require_complete_day_inputs"):
            runner.validate_formal_engine_config(cfg)
        ok = EngineConfig(apply_ev1_guards=True, apply_topix500_ticks=True,
                          apply_imp1_filter=True,
                          require_complete_day_inputs=True)
        runner.validate_formal_engine_config(ok)


if __name__ == "__main__":
    unittest.main()
