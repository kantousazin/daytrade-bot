"""UCAP-2 V-1 実配線ラッパー（ucap2_v1_control）の単体テスト（合成データのみ）。

各テストは「どの退行で赤になるか」をコメントに明記する。
"""
import dataclasses
import sys
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import AmbiguityFlag, DayInput, ExitReason, ReplayTrade
from daytrade_bot.strategy_orb import MinuteBar, OrbParams
from daytrade_bot.subuniverse_selector import (
    SubuniverseSelection, select_preopen_subuniverse,
)
from daytrade_bot.ucap2_v1_control import run_control_test_within_mother
from daytrade_bot.v1_control import ControlPick, ControlReport, eligible_replacements

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 1, 5)
OTHER_DAY = date(2026, 1, 6)
PARAMS = OrbParams(range_minutes=15, volume_multiplier=Decimal("1.5"),
                   stop_fraction=Decimal("0.5"))
CODES = tuple(f"{1300 + i:04d}0" for i in range(48))
PMAX = Decimal("1500")


def _ts(hh, mm, day=DAY):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=JST)


def _bar(hh, mm, o, h, l, c, v=1000, day=DAY):
    return MinuteBar(ts=_ts(hh, mm, day), open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def flat_range_bars(day=DAY):
    # 09:00-09:14 の15本: OR high=1010 / low=990 / width=20
    return [_bar(9, m, 1000, 1010, 990, 1000, day=day) for m in range(15)]


def make_bars(entry_open=1000, exit_open=1000, day=DAY):
    # τ (09:20) までに OR 高値を上抜けない＝全銘柄が置換候補として適格
    bars = flat_range_bars(day)
    bars += [_bar(9, 15 + i, 1000, 1005, 995, 1000, day=day) for i in range(5)]  # 09:15-09:19
    bars.append(_bar(9, 20, entry_open, entry_open + 5, 995, entry_open, day=day))  # τバー
    bars.append(_bar(15, 20, exit_open, exit_open + 5, exit_open - 5, exit_open, day=day))
    return bars


def trade(code, day=DAY, entry_ref=1000, exit_ref=1003, qty=100):
    return ReplayTrade(
        code=code, trading_date=day, qty=qty,
        entry_time=_ts(9, 20, day), exit_time=_ts(15, 20, day),
        entry_ref=Decimal(str(entry_ref)), exit_ref=Decimal(str(exit_ref)),
        entry_exec_price=Decimal(str(entry_ref)), exit_exec_price=Decimal(str(exit_ref)),
        net_pnl=Decimal("0"), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


def day_input(bars_by_code, day=DAY):
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: Decimal("1000") for c in bars_by_code})


def selection():
    return select_preopen_subuniverse(
        CODES, {c: Decimal("1000") for c in CODES}, PMAX)


def full_day(day=DAY):
    return day_input({c: make_bars(exit_open=1005, day=day) for c in CODES}, day=day)


class TestMotherRestriction(unittest.TestCase):
    def test_picks_stay_within_top45_and_capped_out_never_appears(self):
        # 退行検知: bars_by_code の母集合絞り込みが外れ capped_out（46位以降）が置換先になると赤になる
        sel = selection()
        self.assertEqual(len(sel.new_codes), 45)
        self.assertEqual(sel.capped_out, CODES[45:])
        day = full_day()
        # 前提確認: 絞り込み無しなら capped_out も適格候補である（テストが空振りでない）
        raw_elig = eligible_replacements(day, trade(sel.new_codes[0]), PARAMS)
        for code in sel.capped_out:
            self.assertIn(code, raw_elig)

        rep = run_control_test_within_mother(
            [day], [trade(sel.new_codes[0])], PARAMS,
            selections_by_date={DAY: sel})
        self.assertGreaterEqual(rep.iterations_valid, 1)
        top45 = set(CODES[:45])
        for picks in rep.picks:
            for p in picks:
                self.assertIn(p.control_code, top45)
                self.assertNotIn(p.control_code, sel.capped_out)

    def test_real_trade_outside_mother_rejected(self):
        # 退行検知: 母集合外（capped_out）の実トレードを黙って通すと赤になる
        sel = selection()
        bad = sel.capped_out[0]
        with self.assertRaises(ValueError) as cm:
            run_control_test_within_mother(
                [full_day()], [trade(bad)], PARAMS,
                selections_by_date={DAY: sel})
        self.assertIn(bad, str(cm.exception))
        self.assertIn(DAY.isoformat(), str(cm.exception))


class TestFailClosedInputs(unittest.TestCase):
    def test_missing_selection_rejected(self):
        # 退行検知: selection 欠落日を素通し（母集合無し）で実行すると赤になる
        with self.assertRaises(ValueError):
            run_control_test_within_mother(
                [full_day()], [trade(CODES[0])], PARAMS,
                selections_by_date={})

    def test_extra_selection_rejected(self):
        # 退行検知: days に無い日付の selection を黙って無視すると赤になる
        sel = selection()
        with self.assertRaises(ValueError):
            run_control_test_within_mother(
                [full_day()], [trade(CODES[0])], PARAMS,
                selections_by_date={DAY: sel, OTHER_DAY: sel})

    def test_trade_date_without_dayinput_rejected(self):
        # 退行検知: 実トレード日付の DayInput 欠落を素通しすると赤になる
        sel = selection()
        with self.assertRaises(ValueError):
            run_control_test_within_mother(
                [full_day()], [trade(CODES[0], day=OTHER_DAY)], PARAMS,
                selections_by_date={DAY: sel})

    def test_duplicate_dayinput_rejected(self):
        # 退行検知: 同一 trading_date の DayInput 重複を許すと赤になる
        sel = selection()
        with self.assertRaises(ValueError):
            run_control_test_within_mother(
                [full_day(), full_day()], [trade(CODES[0])], PARAMS,
                selections_by_date={DAY: sel})

    def test_inconsistent_selection_rejected_via_mother_codes(self):
        # 退行検知: mother_codes の selection 検証を経由しなくなると赤になる
        sel = selection()
        broken = SubuniverseSelection(
            close_only=(), new_codes=sel.new_codes,
            eligible_before_cap=tuple(reversed(sel.eligible_before_cap)),
            capped_out=sel.capped_out, pmax_missing_close=(), pmax_excluded=())
        with self.assertRaises(ValueError):
            run_control_test_within_mother(
                [full_day()], [trade(CODES[0])], PARAMS,
                selections_by_date={DAY: broken})


class TestPostValidationAndInvariants(unittest.TestCase):
    def test_post_validation_catches_out_of_mother_pick(self):
        # 退行検知: 実行後の validate_control_picks による事後検証（二重化）が消えると赤になる
        sel = selection()
        leaked = ControlReport(
            "evaluated", False, Decimal("0"), Decimal("0"), Decimal("1"), 1, 1,
            (Decimal("0"),),
            ((ControlPick(DAY.isoformat(), _ts(9, 20).isoformat(),
                          sel.new_codes[0], sel.capped_out[0]),),))
        with mock.patch("daytrade_bot.ucap2_v1_control.run_control_test",
                        return_value=leaked):
            with self.assertRaises(ValueError):
                run_control_test_within_mother(
                    [full_day()], [trade(sel.new_codes[0])], PARAMS,
                    selections_by_date={DAY: sel})

    def test_original_dayinput_unchanged(self):
        # 退行検知: 絞り込みが元の DayInput.bars_by_code を破壊的に変更すると赤になる
        sel = selection()
        day = full_day()
        before_keys = tuple(day.bars_by_code)
        run_control_test_within_mother(
            [day], [trade(sel.new_codes[0])], PARAMS,
            selections_by_date={DAY: sel})
        self.assertEqual(len(day.bars_by_code), 48)
        self.assertEqual(tuple(day.bars_by_code), before_keys)

    def test_restricted_copy_keeps_other_fields(self):
        # 退行検知: 複製時に bars_by_code 以外の欄（prev_closes 等）を落とす／書き換えると赤になる
        sel = selection()
        day = dataclasses.replace(full_day(), topix500_codes=frozenset({CODES[0]}))
        seen = []

        def spy(days, real_trades, params):
            seen.extend(days)
            return ControlReport("not_evaluated", None, None, None, None,
                                 1000, 0, (), ())

        with mock.patch("daytrade_bot.ucap2_v1_control.run_control_test", side_effect=spy):
            run_control_test_within_mother(
                [day], [trade(sel.new_codes[0])], PARAMS,
                selections_by_date={DAY: sel})
        self.assertEqual(len(seen), 1)
        passed = seen[0]
        self.assertEqual(set(passed.bars_by_code), set(sel.new_codes))
        self.assertIs(passed.prev_closes, day.prev_closes)
        self.assertEqual(passed.topix500_codes, day.topix500_codes)
        self.assertEqual(passed.trading_date, day.trading_date)

    def test_fixed_seed_reproducible(self):
        # 退行検知: 固定シードで置換列が再現しなくなると赤になる
        sel = selection()
        kwargs = dict(selections_by_date={DAY: sel})
        r1 = run_control_test_within_mother([full_day()], [trade(sel.new_codes[0])],
                                            PARAMS, **kwargs)
        r2 = run_control_test_within_mother([full_day()], [trade(sel.new_codes[0])],
                                            PARAMS, **kwargs)
        self.assertEqual(r1.picks, r2.picks)
        self.assertEqual(r1.distribution, r2.distribution)


if __name__ == "__main__":
    unittest.main()
