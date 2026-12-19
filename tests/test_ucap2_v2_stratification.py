"""UCAP-2 V-2 実配線ラッパー（ucap2_v2_stratification）の単体テスト（合成データのみ）。

各テストは「どの退行で赤になるか」をコメントに明記する。
"""
import sys
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade
from daytrade_bot.subuniverse_selector import (
    SubuniverseSelection, select_preopen_subuniverse,
)
from daytrade_bot.ucap2_v2_stratification import build_v2_report_within_mother
from daytrade_bot.v2_stratification import GapThresholds, build_v2_report

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 1, 7)        # 水曜（normal 層）
OTHER_DAY = date(2026, 1, 9)  # 金曜（pre_break 層）
CODES = tuple(f"{1300 + i:04d}0" for i in range(48))
PMAX = Decimal("1500")


def _cal(start, end):
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


CAL = _cal(date(2026, 1, 5), date(2026, 1, 16))
GAPS = {d: Decimal(str((i % 5) - 2)) / Decimal("100") for i, d in enumerate(CAL)}
THRESHOLDS = GapThresholds(p50=Decimal("0.01"), p80=Decimal("0.015"))


def trade(code, day=DAY, entry=1000, exit_=1010, qty=100):
    return ReplayTrade(
        code=code, trading_date=day, qty=qty,
        entry_time=datetime(day.year, day.month, day.day, 9, 20, tzinfo=JST),
        exit_time=datetime(day.year, day.month, day.day, 15, 20, tzinfo=JST),
        entry_ref=Decimal(str(entry)), exit_ref=Decimal(str(exit_)),
        entry_exec_price=Decimal(str(entry)), exit_exec_price=Decimal(str(exit_)),
        net_pnl=Decimal(str(exit_ - entry)) * qty,
        exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


def selection(ranked=CODES, carryover=()):
    return select_preopen_subuniverse(
        ranked, {c: Decimal("1000") for c in ranked}, PMAX,
        carryover_codes=carryover)


def run(trades, selections_by_date):
    return build_v2_report_within_mother(
        trades, CAL, GAPS, THRESHOLDS, selections_by_date=selections_by_date)


class TestPremise(unittest.TestCase):
    def test_selection_has_45_new_and_3_capped_out(self):
        # 退行検知: フィクスチャ前提（適格48→new_codes 45・capped_out 3）が崩れ、
        # 以降の母集合外テストが空振りになると赤になる
        sel = selection()
        self.assertEqual(len(sel.new_codes), 45)
        self.assertEqual(sel.capped_out, CODES[45:])
        self.assertEqual(len(sel.capped_out), 3)


class TestWithinMother(unittest.TestCase):
    def test_report_equals_direct_call(self):
        # 退行検知: ラッパーがトレードを間引く・並べ替える・レポートを加工すると赤になる
        sel = selection()
        trades = [trade(sel.new_codes[0]), trade(sel.new_codes[1], exit_=990),
                  trade(sel.new_codes[44], exit_=1020)]
        got = run(trades, {DAY: sel})
        expected = build_v2_report(trades, CAL, GAPS, THRESHOLDS)
        self.assertEqual(got.overall.round_trips, 3)
        self.assertEqual(got.overall, expected.overall)
        self.assertEqual(got.calendar_rows, expected.calendar_rows)
        self.assertEqual(got.gap_rows, expected.gap_rows)
        self.assertEqual(got.gap_sign_rows, expected.gap_sign_rows)
        self.assertEqual(got.to_dict(), expected.to_dict())

    def test_return_value_passed_through_unmodified(self):
        # 退行検知: build_v2_report の戻り値を加工・差し替えて返すと赤になる
        sel = selection()
        trades = [trade(sel.new_codes[0])]
        sentinel = object()
        with mock.patch("daytrade_bot.ucap2_v2_stratification.build_v2_report",
                        return_value=sentinel) as m:
            got = run(trades, {DAY: sel})
        self.assertIs(got, sentinel)
        m.assert_called_once()
        args = m.call_args.args
        self.assertEqual(list(args[0]), trades)
        self.assertIs(args[1], CAL)
        self.assertIs(args[2], GAPS)
        self.assertIs(args[3], THRESHOLDS)

    def test_empty_trades_and_empty_selections(self):
        # 退行検知: 空トレード＋空 selections を拒否する／空レポート以外を返すと赤になる
        rep = run([], {})
        self.assertEqual(rep.overall.round_trips, 0)
        self.assertEqual(rep.to_dict(), build_v2_report([], CAL, GAPS, THRESHOLDS).to_dict())


class TestOutsideMotherRejected(unittest.TestCase):
    def test_capped_out_trade_rejected(self):
        # 退行検知: 母集合外（capped_out＝46位以降）のトレードを黙って通す・黙って除外すると赤になる
        sel = selection()
        bad = sel.capped_out[0]
        with self.assertRaises(ValueError) as cm:
            run([trade(sel.new_codes[0]), trade(bad)], {DAY: sel})
        self.assertIn(bad, str(cm.exception))
        self.assertIn(DAY.isoformat(), str(cm.exception))

    def test_close_only_trade_rejected(self):
        # 退行検知: close_only（異常持ち越し）を母集合に含めてしまうと赤になる
        sel = selection(carryover=(CODES[0],))
        self.assertEqual(sel.close_only, (CODES[0],))
        self.assertNotIn(CODES[0], sel.new_codes)
        self.assertEqual(len(sel.new_codes), 44)
        with self.assertRaises(ValueError) as cm:
            run([trade(CODES[0])], {DAY: sel})
        self.assertIn(CODES[0], str(cm.exception))
        # 同じ selection でも new_codes 内の銘柄は通る（拒否が過剰でないこと）
        self.assertEqual(run([trade(sel.new_codes[0])], {DAY: sel}).overall.round_trips, 1)

    def test_unregistered_code_rejected(self):
        # 退行検知: selection のどの欄にも無い銘柄のトレードを通すと赤になる
        sel = selection()
        with self.assertRaises(ValueError):
            run([trade("99990")], {DAY: sel})


class TestFailClosedInputs(unittest.TestCase):
    def test_missing_selection_rejected(self):
        # 退行検知: トレード日付の selection 欠落を素通し（母集合無し）で集計すると赤になる
        sel = selection()
        with self.assertRaises(ValueError):
            run([trade(sel.new_codes[0], day=OTHER_DAY)], {DAY: sel})
        with self.assertRaises(ValueError):
            run([trade(sel.new_codes[0])], {})

    def test_extra_selection_rejected(self):
        # 退行検知: trades に現れない日付の selection を黙って無視すると赤になる
        sel = selection()
        with self.assertRaises(ValueError):
            run([trade(sel.new_codes[0])], {DAY: sel, OTHER_DAY: sel})

    def test_selection_without_trades_rejected(self):
        # 退行検知: 空トレードで selections が非空の過剰を見逃すと赤になる
        with self.assertRaises(ValueError):
            run([], {DAY: selection()})

    def test_non_mapping_selections_rejected(self):
        # 退行検知: Mapping 以外（list・tuple 対列・None）を受け付けると赤になる
        sel = selection()
        for bad in ([(DAY, sel)], ((DAY, sel),), None, sel):
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(ValueError):
                    run([trade(sel.new_codes[0])], bad)

    def test_inconsistent_selection_rejected_via_mother_codes(self):
        # 退行検知: mother_codes による selection 検証を経由しなくなると赤になる
        sel = selection()
        broken = SubuniverseSelection(
            close_only=(), new_codes=sel.new_codes,
            eligible_before_cap=tuple(reversed(sel.eligible_before_cap)),
            capped_out=sel.capped_out, pmax_missing_close=(), pmax_excluded=())
        with self.assertRaises(ValueError):
            run([trade(sel.new_codes[0])], {DAY: broken})

    def test_rejection_happens_before_build(self):
        # 退行検知: 検証より先に build_v2_report を呼ぶ（拒否前に集計が走る）と赤になる
        sel = selection()
        with mock.patch("daytrade_bot.ucap2_v2_stratification.build_v2_report") as m:
            with self.assertRaises(ValueError):
                run([trade(sel.capped_out[0])], {DAY: sel})
        m.assert_not_called()


class TestMultiDay(unittest.TestCase):
    def setUp(self):
        # DAY: 通常順位 → CODES[45] は capped_out
        # OTHER_DAY: 順位を回転 → CODES[45] は母集合内、CODES[42..44] が capped_out
        self.sel_day = selection()
        self.sel_other = selection(ranked=CODES[45:] + CODES[:45])
        self.flip = CODES[45]
        self.assertIn(self.flip, self.sel_day.capped_out)
        self.assertIn(self.flip, self.sel_other.new_codes)
        self.assertIn(CODES[44], self.sel_day.new_codes)
        self.assertIn(CODES[44], self.sel_other.capped_out)
        self.sels = {DAY: self.sel_day, OTHER_DAY: self.sel_other}

    def test_per_day_membership_accepts_valid(self):
        # 退行検知: 日ごとの selection でなく単一日／全日の和集合で判定すると
        # （他日の母集合で誤って拒否・許可すると）赤になる
        trades = [trade(CODES[0]), trade(CODES[44]),
                  trade(self.flip, day=OTHER_DAY, exit_=995),
                  trade(CODES[0], day=OTHER_DAY)]
        got = run(trades, self.sels)
        expected = build_v2_report(trades, CAL, GAPS, THRESHOLDS)
        self.assertEqual(got.overall.round_trips, 4)
        self.assertEqual(got.to_dict(), expected.to_dict())
        layers = {r.layer: r.diagnostics.round_trips for r in got.calendar_rows}
        self.assertEqual(layers["normal"], 2)
        self.assertEqual(layers["pre_break"], 2)

    def test_flip_code_rejected_on_day_where_outside(self):
        # 退行検知: 全日の母集合の和集合で判定し、DAY では capped_out の銘柄を通すと赤になる
        with self.assertRaises(ValueError) as cm:
            run([trade(self.flip), trade(self.flip, day=OTHER_DAY)], self.sels)
        self.assertIn(DAY.isoformat(), str(cm.exception))

    def test_code_rejected_on_other_day_where_capped(self):
        # 退行検知: OTHER_DAY の capped_out（CODES[44]）を DAY の母集合で判定して通すと赤になる
        with self.assertRaises(ValueError) as cm:
            run([trade(CODES[0]), trade(CODES[44], day=OTHER_DAY)], self.sels)
        self.assertIn(OTHER_DAY.isoformat(), str(cm.exception))


if __name__ == "__main__":
    unittest.main()
