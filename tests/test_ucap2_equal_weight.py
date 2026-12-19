"""UCAP-2 均等基準線実配線ラッパー（ucap2_equal_weight）の単体テスト（合成データのみ）。

各テストは「どの退行で赤になるか」をコメントに明記する。
"""
import sys
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import DayInput
from daytrade_bot.s1_supplement import intraday_equal_weight_benchmark
from daytrade_bot.strategy_orb import MinuteBar
from daytrade_bot.subuniverse_selector import (
    SubuniverseSelection, select_preopen_subuniverse,
)
from daytrade_bot.ucap2_equal_weight import intraday_equal_weight_benchmark_within_mother

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 1, 7)
OTHER_DAY = date(2026, 1, 9)
CODES = tuple(f"{1300 + i:04d}0" for i in range(48))
PMAX = Decimal("1500")
PATCH_TARGET = "daytrade_bot.ucap2_equal_weight.intraday_equal_weight_benchmark"


def _bar(d, hh, mm, o, c=None):
    o = Decimal(str(o))
    c = o if c is None else Decimal(str(c))
    return MinuteBar(ts=datetime(d.year, d.month, d.day, hh, mm, tzinfo=JST),
                     open=o, high=max(o, c), low=min(o, c), close=c, volume=1000)


def bars_simple(d, entry, exit_e0, exit_e4=None):
    """09:00 open=entry, 11:20 open=exit_e4（省略時 entry）, 15:20 open=exit_e0。"""
    e4 = entry if exit_e4 is None else exit_e4
    return [_bar(d, 9, 0, entry), _bar(d, 11, 20, e4), _bar(d, 15, 20, exit_e0)]


def selection(ranked=CODES, carryover=()):
    return select_preopen_subuniverse(
        ranked, {c: Decimal("1000") for c in ranked}, PMAX,
        carryover_codes=carryover)


def day_input(d, bars_by_code, **kw):
    kw.setdefault("prev_closes", {})
    return DayInput(trading_date=d, bars_by_code=bars_by_code, **kw)


def run(days, selections_by_date, **kw):
    return intraday_equal_weight_benchmark_within_mother(
        days, selections_by_date=selections_by_date, **kw)


def mother_bars(sel, d=DAY):
    # new_codes[0]: E0 +0.02 / E4 +0.01、new_codes[1]: E0 +0.02 / E4 +0.04
    return {
        sel.new_codes[0]: bars_simple(d, 1000, 1020, 1010),
        sel.new_codes[1]: bars_simple(d, 500, 510, 520),
    }


class TestPremise(unittest.TestCase):
    def test_selection_has_45_new_and_3_capped_out(self):
        # 退行検知: フィクスチャ前提（適格48→new_codes 45・capped_out 3）が崩れ、
        # 以降の母集合外除外テストが空振りになると赤になる
        sel = selection()
        self.assertEqual(len(sel.new_codes), 45)
        self.assertEqual(sel.capped_out, CODES[45:])
        self.assertEqual(len(sel.capped_out), 3)


class TestWithinMother(unittest.TestCase):
    def test_mother_only_days_equal_direct_call_and_hand_value(self):
        # 退行検知: 母集合内だけの入力でラッパーが銘柄を間引く・値を加工すると赤になる
        # (0.02 + 0.02) / 2 * 10000 = 200
        sel = selection()
        days = [day_input(DAY, mother_bars(sel))]
        got = run(days, {DAY: sel})
        self.assertEqual(got, intraday_equal_weight_benchmark(days))
        self.assertEqual(got, Decimal("200"))

    def test_capped_out_bars_excluded(self):
        # 退行検知: capped_out（46位以降）のバーを基準線に混ぜると赤になる
        sel = selection()
        bars = mother_bars(sel)
        bars[sel.capped_out[0]] = bars_simple(DAY, 1000, 2000)  # +100%
        days = [day_input(DAY, bars)]
        got = run(days, {DAY: sel})
        self.assertEqual(got, Decimal("200"))
        # 直接呼び出しでは +100% が混ざり値が変わる＝除外が実際に効いている
        self.assertNotEqual(intraday_equal_weight_benchmark(days), got)

    def test_close_only_bars_excluded(self):
        # 退行検知: close_only（異常持ち越し）を母集合に含めて基準線に混ぜると赤になる
        sel = selection(carryover=(CODES[0],))
        self.assertEqual(sel.close_only, (CODES[0],))
        self.assertNotIn(CODES[0], sel.new_codes)
        bars = mother_bars(sel)
        bars[CODES[0]] = bars_simple(DAY, 1000, 2000)  # +100%
        days = [day_input(DAY, bars)]
        got = run(days, {DAY: sel})
        self.assertEqual(got, Decimal("200"))
        self.assertNotEqual(intraday_equal_weight_benchmark(days), got)

    def test_unregistered_code_bars_excluded(self):
        # 退行検知: selection のどの欄にも無い銘柄のバーを基準線に混ぜると赤になる
        sel = selection()
        bars = mother_bars(sel)
        bars["99990"] = bars_simple(DAY, 1000, 2000)
        self.assertEqual(run([day_input(DAY, bars)], {DAY: sel}), Decimal("200"))

    def test_original_day_input_not_modified(self):
        # 退行検知: 元の DayInput の bars_by_code を破壊的に絞り込むと赤になる
        sel = selection()
        bars = mother_bars(sel)
        bars[sel.capped_out[0]] = bars_simple(DAY, 1000, 2000)
        snapshot = dict(bars)
        day = day_input(DAY, bars)
        run([day], {DAY: sel})
        self.assertIs(day.bars_by_code, bars)
        self.assertEqual(day.bars_by_code, snapshot)
        self.assertIn(sel.capped_out[0], day.bars_by_code)

    def test_empty_days_and_empty_selections_returns_none(self):
        # 退行検知: 空入力を拒否する／None 以外（0 等）を捏造すると赤になる
        self.assertIsNone(run([], {}))

    def test_e4_propagated(self):
        # 退行検知: exit_variant を本体へ渡さず既定 E0 で計算すると赤になる
        # (0.01 + 0.04) / 2 * 10000 = 250
        sel = selection()
        bars = mother_bars(sel)
        bars[sel.capped_out[0]] = bars_simple(DAY, 1000, 2000, 2000)
        got = run([day_input(DAY, bars)], {DAY: sel}, exit_variant="E4")
        self.assertEqual(got, Decimal("250"))

    def test_invalid_exit_variant_rejected(self):
        # 退行検知: 不正な出口区分を既定へ丸める／本体の検証を握りつぶすと赤になる
        sel = selection()
        with self.assertRaises(ValueError):
            run([day_input(DAY, mother_bars(sel))], {DAY: sel}, exit_variant="E1")

    def test_return_value_passed_through_and_days_restricted_copies(self):
        # 退行検知: 本体の戻り値を加工・差し替える／絞り込まずに元の days を渡す／
        # 他の欄を落とした複製を渡すと赤になる
        sel = selection()
        bars = mother_bars(sel)
        bars[sel.capped_out[0]] = bars_simple(DAY, 1000, 2000)
        day = day_input(DAY, bars, prev_closes={sel.new_codes[0]: Decimal("999")},
                        topix500_codes=frozenset({sel.new_codes[0]}))
        sentinel = object()
        with mock.patch(PATCH_TARGET, return_value=sentinel) as m:
            got = run([day], {DAY: sel}, exit_variant="E4")
        self.assertIs(got, sentinel)
        m.assert_called_once()
        passed = list(m.call_args.args[0])
        self.assertEqual(m.call_args.kwargs, {"exit_variant": "E4"})
        self.assertEqual(len(passed), 1)
        p = passed[0]
        self.assertIsNot(p, day)
        self.assertEqual(set(p.bars_by_code), {sel.new_codes[0], sel.new_codes[1]})
        self.assertEqual(p.bars_by_code[sel.new_codes[0]], bars[sel.new_codes[0]])
        self.assertEqual(p.trading_date, DAY)
        self.assertIs(p.prev_closes, day.prev_closes)
        self.assertIs(p.topix500_codes, day.topix500_codes)
        self.assertIs(p.sector_map, day.sector_map)


class TestFailClosedInputs(unittest.TestCase):
    def _assert_rejected_without_call(self, days, sels):
        with mock.patch(PATCH_TARGET) as m:
            with self.assertRaises(ValueError):
                run(days, sels)
        m.assert_not_called()

    def test_missing_selection_rejected(self):
        # 退行検知: days の日付の selection 欠落を素通し（母集合無し）で集計すると赤になる
        sel = selection()
        self._assert_rejected_without_call(
            [day_input(DAY, mother_bars(sel)),
             day_input(OTHER_DAY, mother_bars(sel, OTHER_DAY))], {DAY: sel})
        self._assert_rejected_without_call([day_input(DAY, mother_bars(sel))], {})

    def test_extra_selection_rejected(self):
        # 退行検知: days に現れない日付の selection を黙って無視すると赤になる
        sel = selection()
        self._assert_rejected_without_call(
            [day_input(DAY, mother_bars(sel))], {DAY: sel, OTHER_DAY: sel})
        self._assert_rejected_without_call([], {DAY: sel})

    def test_duplicate_day_input_rejected(self):
        # 退行検知: 同一営業日の DayInput 重複を許し、同じ日を二重計上すると赤になる
        sel = selection()
        d = day_input(DAY, mother_bars(sel))
        self._assert_rejected_without_call([d, day_input(DAY, mother_bars(sel))], {DAY: sel})

    def test_non_mapping_selections_rejected(self):
        # 退行検知: Mapping 以外（list・tuple 対列・None・selection 単体）を受け付けると赤になる
        sel = selection()
        for bad in ([(DAY, sel)], ((DAY, sel),), None, sel):
            with self.subTest(bad=type(bad).__name__):
                self._assert_rejected_without_call([day_input(DAY, mother_bars(sel))], bad)

    def test_inconsistent_selection_rejected_via_mother_codes(self):
        # 退行検知: mother_codes による selection 検証を経由しなくなると赤になる
        sel = selection()
        broken = SubuniverseSelection(
            close_only=(), new_codes=sel.new_codes,
            eligible_before_cap=tuple(reversed(sel.eligible_before_cap)),
            capped_out=sel.capped_out, pmax_missing_close=(), pmax_excluded=())
        self._assert_rejected_without_call([day_input(DAY, mother_bars(sel))], {DAY: broken})


class TestMultiDay(unittest.TestCase):
    def test_per_day_restriction(self):
        # 退行検知: 日ごとの selection でなく単一日／全日の和集合で絞り込むと赤になる
        # DAY: 通常順位 → CODES[45] は capped_out、CODES[44] は母集合内
        # OTHER_DAY: 順位を回転 → CODES[45] は母集合内、CODES[44] は capped_out
        sel_day = selection()
        sel_other = selection(ranked=CODES[45:] + CODES[:45])
        flip = CODES[45]
        self.assertIn(flip, sel_day.capped_out)
        self.assertIn(flip, sel_other.new_codes)
        self.assertIn(CODES[44], sel_day.new_codes)
        self.assertIn(CODES[44], sel_other.capped_out)
        days = [
            day_input(DAY, {
                CODES[0]: bars_simple(DAY, 1000, 1020),    # +0.02 採用
                CODES[44]: bars_simple(DAY, 1000, 1080),   # +0.08 採用
                flip: bars_simple(DAY, 1000, 2000),        # +1.00 除外（capped_out）
            }),
            day_input(OTHER_DAY, {
                CODES[0]: bars_simple(OTHER_DAY, 1000, 1020),   # +0.02 採用
                flip: bars_simple(OTHER_DAY, 1000, 1050),       # +0.05 採用
                CODES[44]: bars_simple(OTHER_DAY, 1000, 2000),  # +1.00 除外（capped_out）
            }),
        ]
        got = run(days, {DAY: sel_day, OTHER_DAY: sel_other})
        # (0.02 + 0.08 + 0.02 + 0.05) / 4 * 10000 = 425
        self.assertEqual(got, Decimal("425"))
        # 和集合で絞れば全6件が入り値が変わる（日別絞り込みが効いていることの確認）
        self.assertNotEqual(intraday_equal_weight_benchmark(days), got)


if __name__ == "__main__":
    unittest.main()
