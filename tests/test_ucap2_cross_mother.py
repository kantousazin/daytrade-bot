"""UCAP-2 完了条件の通し検証: 4系統ラッパーの母数が切り詰め後の母集合と一致することの横断テスト。

適格48銘柄（>=46）から select_preopen_subuniverse で作った同一の SubuniverseSelection
（new_codes=先頭45、capped_out=残り3、close_only なし）を、V-1 対照・V-2 層別診断・
均等基準線・UC-1 間引き対照の4ラッパーへ共通に渡し、各ラッパーが本体へ渡す実効母集合が
mother_codes(selection)（45件・順序込み）と完全一致することを確認する。合成データのみ。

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

from daytrade_bot.replay import AmbiguityFlag, DayInput, ExitReason, ReplayTrade
from daytrade_bot.s1_supplement import intraday_equal_weight_benchmark
from daytrade_bot.strategy_orb import MinuteBar, OrbParams
from daytrade_bot.subuniverse_selector import select_preopen_subuniverse
from daytrade_bot.uc1_thinning_control import run_thinning_control
from daytrade_bot.ucap2_equal_weight import intraday_equal_weight_benchmark_within_mother
from daytrade_bot.ucap2_mother_set import mother_codes
from daytrade_bot.ucap2_uc1_thinning import run_thinning_control_within_mother
from daytrade_bot.ucap2_v1_control import run_control_test_within_mother
from daytrade_bot.ucap2_v2_stratification import build_v2_report_within_mother
from daytrade_bot.v1_control import ControlReport, eligible_replacements
from daytrade_bot.v2_stratification import GapThresholds, build_v2_report

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 1, 7)  # 水曜（V-2 の営業日カレンダー内）
CODES = tuple(f"{1300 + i:04d}0" for i in range(48))
PMAX = Decimal("1500")
PARAMS = OrbParams(range_minutes=15, volume_multiplier=Decimal("1.5"),
                   stop_fraction=Decimal("0.5"))
ITER = 20
SEED = 777

V1_TARGET = "daytrade_bot.ucap2_v1_control.run_control_test"
V2_TARGET = "daytrade_bot.ucap2_v2_stratification.build_v2_report"
EW_TARGET = "daytrade_bot.ucap2_equal_weight.intraday_equal_weight_benchmark"
UC1_TARGET = "daytrade_bot.ucap2_uc1_thinning.run_thinning_control"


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


def _ts(hh, mm, day=DAY):
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=JST)


def _bar(hh, mm, o, h, l, c, v=1000, day=DAY):
    return MinuteBar(ts=_ts(hh, mm, day), open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def make_bars(entry_open=1000, exit_open=1000, day=DAY):
    # tests/test_ucap2_v1_control.py の make_bars 相当（本ファイル内で再定義）。
    # 09:00-09:14 の15本で OR high=1010 / low=990、τ (09:20) までに OR 高値を上抜けない
    # ＝全銘柄が V-1 の置換候補として適格。09:00 open=1000、15:20 open=exit_open なので
    # 均等基準線（E0）の銘柄リターンは (exit_open - 1000) / 1000 になる。
    bars = [_bar(9, m, 1000, 1010, 990, 1000, day=day) for m in range(15)]
    bars += [_bar(9, 15 + i, 1000, 1005, 995, 1000, day=day) for i in range(5)]
    bars.append(_bar(9, 20, entry_open, entry_open + 5, 995, entry_open, day=day))
    bars.append(_bar(15, 20, exit_open, exit_open + 5, exit_open - 5, exit_open, day=day))
    return bars


def trade(code, day=DAY, entry=1000, exit_=1010, qty=100, minute=20):
    return ReplayTrade(
        code=code, trading_date=day, qty=qty,
        entry_time=_ts(9, 20, day), exit_time=_ts(14, minute, day),
        entry_ref=Decimal(str(entry)), exit_ref=Decimal(str(exit_)),
        entry_exec_price=Decimal(str(entry)), exit_exec_price=Decimal(str(exit_)),
        net_pnl=Decimal(str(exit_ - entry)) * qty,
        exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


def v1_trade(code, day=DAY):
    # V-1 の実トレード: τ=09:20 エントリー／15:20 決済（既存 V-1 テストと同形）
    return ReplayTrade(
        code=code, trading_date=day, qty=100,
        entry_time=_ts(9, 20, day), exit_time=_ts(15, 20, day),
        entry_ref=Decimal("1000"), exit_ref=Decimal("1003"),
        entry_exec_price=Decimal("1000"), exit_exec_price=Decimal("1003"),
        net_pnl=Decimal("0"), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


def selection():
    # 適格48銘柄（全銘柄 close=1000 <= PMAX、carryover なし）→ 先頭45が new_codes
    return select_preopen_subuniverse(
        CODES, {c: Decimal("1000") for c in CODES}, PMAX)


def day_input(bars_by_code, day=DAY):
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: Decimal("1000") for c in bars_by_code})


def full_day(sel, capped_exit=1005):
    # 全48銘柄のバーを CODES 順で持つ DayInput。母集合内は exit を散らし、
    # capped_out だけ capped_exit（既定は母集合と同程度）にする。
    capped = set(sel.capped_out)
    return day_input({
        c: make_bars(exit_open=capped_exit if c in capped else 1000 + (i % 7), )
        for i, c in enumerate(CODES)
    })


def mother_trades(sel):
    # 母集合内トレード（先頭・中間・45位境界の new_codes[44] を含む）。損益・決済時刻を散らす。
    picks = (0, 3, 10, 22, 30, 37, 41, 42, 43, 44)
    return [trade(sel.new_codes[k], exit_=1000 + ((j * 7) % 5 - 2) * 10, minute=j)
            for j, k in enumerate(picks)]


class TestSharedPremise(unittest.TestCase):
    def test_mother_is_first_45_in_original_order(self):
        # 退行検知: 切り詰め規則（45件上限・PiT 順保持）や mother_codes の定義
        # （new_codes そのもの）が崩れ、以降の横断テストの前提が空振りになると赤になる
        sel = selection()
        mother = mother_codes(sel)
        self.assertEqual(mother, sel.new_codes)
        self.assertEqual(len(mother), 45)
        self.assertEqual(mother, CODES[:45])
        self.assertEqual(sel.capped_out, CODES[45:])
        self.assertEqual(len(sel.capped_out), 3)
        self.assertEqual(sel.close_only, ())
        self.assertEqual(sel.eligible_before_cap, CODES)
        self.assertFalse(set(mother) & set(sel.capped_out))


class TestSpyEffectiveMother(unittest.TestCase):
    """各ラッパーが本体へ渡す実効母集合を patch で捕捉し、45件の mother と照合する。"""

    def setUp(self):
        self.sel = selection()
        self.mother = mother_codes(self.sel)
        self.sels = {DAY: self.sel}

    def test_v1_passes_exactly_mother_bars(self):
        # 退行検知: V-1 ラッパーの bars_by_code 絞り込みが外れる／過剰に削る／
        # 順序を崩すと（本体へ渡る候補母集合が mother 45件と一致せず）赤になる
        seen = []

        def spy(days, real_trades, params):
            seen.append((list(days), list(real_trades), params))
            return ControlReport("not_evaluated", None, None, None, None, 1000, 0, (), ())

        day = full_day(self.sel)
        self.assertEqual(len(day.bars_by_code), 48)
        real = [v1_trade(self.mother[0])]
        with mock.patch(V1_TARGET, side_effect=spy):
            run_control_test_within_mother(
                [day], real, PARAMS, selections_by_date=self.sels)
        self.assertEqual(len(seen), 1)
        days, trades, params = seen[0]
        self.assertEqual(len(days), 1)
        keys = tuple(days[0].bars_by_code)
        self.assertEqual(set(keys), set(self.mother))
        self.assertEqual(len(keys), 45)
        self.assertEqual(keys, self.mother)
        self.assertEqual(trades, real)
        self.assertIs(params, PARAMS)

    def test_v2_passes_mother_trades_unchanged(self):
        # 退行検知: V-2 ラッパーが母内トレードを間引く・並べ替える・母集合外を混ぜると赤になる
        trades = mother_trades(self.sel)
        with mock.patch(V2_TARGET, wraps=build_v2_report) as m:
            build_v2_report_within_mother(
                trades, CAL, GAPS, THRESHOLDS, selections_by_date=self.sels)
        m.assert_called_once()
        passed = list(m.call_args.args[0])
        self.assertEqual(passed, trades)
        self.assertLessEqual({t.code for t in passed}, set(self.mother))
        self.assertIn(self.mother[44], {t.code for t in passed})  # 45位境界が含まれる

    def test_equal_weight_restricts_48_to_mother_45(self):
        # 退行検知: 均等基準線ラッパーが capped_out 3件のバーを除かない／
        # 母集合内を削る／順序を崩すと赤になる
        day = full_day(self.sel)
        self.assertEqual(set(day.bars_by_code), set(CODES))
        with mock.patch(EW_TARGET, wraps=intraday_equal_weight_benchmark) as m:
            intraday_equal_weight_benchmark_within_mother(
                [day], selections_by_date=self.sels)
        m.assert_called_once()
        restricted = list(m.call_args.args[0])
        self.assertEqual(len(restricted), 1)
        keys = tuple(restricted[0].bars_by_code)
        self.assertEqual(set(keys), set(self.mother))
        self.assertEqual(len(keys), 45)
        self.assertEqual(keys, self.mother)
        for code in self.sel.capped_out:
            self.assertNotIn(code, restricted[0].bars_by_code)
        # 元の DayInput は48銘柄のまま（破壊的変更なし）
        self.assertEqual(len(day.bars_by_code), 48)

    def test_uc1_passes_mother_baseline_unchanged(self):
        # 退行検知: UC-1 ラッパーがベースラインを間引く・並べ替える・差し替えると赤になる
        base = mother_trades(self.sel)
        with mock.patch(UC1_TARGET, wraps=run_thinning_control) as m:
            run_thinning_control_within_mother(
                base, 4, selections_by_date=self.sels, iterations=ITER, seed=SEED)
        m.assert_called_once()
        passed = list(m.call_args.args[0])
        self.assertEqual(passed, base)
        self.assertEqual(len(passed), len(base))
        self.assertLessEqual({t.code for t in passed}, set(self.mother))


class TestRealCallsCrossCheck(unittest.TestCase):
    """モックなしの実呼び出しで、4系統が同じ45件の母集合で動くことを横断確認する。"""

    def setUp(self):
        self.sel = selection()
        self.mother = mother_codes(self.sel)
        self.sels = {DAY: self.sel}

    def test_v1_picks_within_mother_and_no_capped_out(self):
        # 退行検知: V-1 実行で capped_out（46位以降）が置換先に入る／母集合外が混ざると赤になる
        day = full_day(self.sel)
        real = v1_trade(self.mother[0])
        # 前提: 絞り込み無しなら capped_out も適格候補（テストが空振りでないこと）
        raw = eligible_replacements(day, real, PARAMS)
        for code in self.sel.capped_out:
            self.assertIn(code, raw)
        rep = run_control_test_within_mother(
            [day], [real], PARAMS, selections_by_date=self.sels)
        self.assertGreaterEqual(rep.iterations_valid, 1)
        mother_set = set(self.mother)
        capped_hits = 0
        n_picks = 0
        for picks in rep.picks:
            for p in picks:
                n_picks += 1
                self.assertIn(p.control_code, mother_set)
                if p.control_code in self.sel.capped_out:
                    capped_hits += 1
        self.assertGreater(n_picks, 0)
        self.assertEqual(capped_hits, 0)

    def test_equal_weight_ignores_extreme_capped_out(self):
        # 退行検知: 均等基準線ラッパーが capped_out の +100% バーを平均に混ぜる
        # （＝母数が48になる）と赤になる
        day = full_day(self.sel, capped_exit=2000)  # capped_out 3件だけ +100%
        got = intraday_equal_weight_benchmark_within_mother(
            [day], selections_by_date=self.sels)
        mother_only = day_input({c: day.bars_by_code[c] for c in self.mother})
        self.assertEqual(len(mother_only.bars_by_code), 45)
        expected = intraday_equal_weight_benchmark([mother_only])
        self.assertIsNotNone(got)
        self.assertEqual(got, expected)
        # 全48銘柄の直接呼び出しとは異なる＝capped_out 除外が実際に効いている
        self.assertNotEqual(got, intraday_equal_weight_benchmark([day]))

    def test_v2_and_uc1_both_reject_capped_out_trades(self):
        # 退行検知: V-2／UC-1 のどちらかが capped_out のトレードを黙って通す・
        # 黙って除外する（母集合外が混入する／母数が変わる）と赤になる
        for bad in self.sel.capped_out:
            trades = mother_trades(self.sel) + [trade(bad)]
            with self.subTest(system="V-2", code=bad):
                with self.assertRaises(ValueError) as cm:
                    build_v2_report_within_mother(
                        trades, CAL, GAPS, THRESHOLDS, selections_by_date=self.sels)
                self.assertIn(bad, str(cm.exception))
            with self.subTest(system="UC-1", code=bad):
                with self.assertRaises(ValueError) as cm:
                    run_thinning_control_within_mother(
                        trades, 4, selections_by_date=self.sels,
                        iterations=ITER, seed=SEED)
                self.assertIn(bad, str(cm.exception))

    def test_v2_mother_only_equals_direct_call(self):
        # 退行検知: 母内トレードだけの V-2 ラッパー結果が直接呼び出しとずれる
        # （トレードの欠落・加工・母数の変化）と赤になる
        trades = mother_trades(self.sel)
        got = build_v2_report_within_mother(
            trades, CAL, GAPS, THRESHOLDS, selections_by_date=self.sels)
        expected = build_v2_report(trades, CAL, GAPS, THRESHOLDS)
        self.assertEqual(got.overall.round_trips, len(trades))
        self.assertEqual(got.to_dict(), expected.to_dict())

    def test_uc1_mother_only_equals_direct_call(self):
        # 退行検知: 母内トレードだけの UC-1 ラッパー結果が直接呼び出しとずれる
        # （ベースラインの欠落・並べ替え・引数の変化）と赤になる
        base = mother_trades(self.sel)
        got = run_thinning_control_within_mother(
            base, 4, selections_by_date=self.sels, iterations=ITER, seed=SEED)
        expected = run_thinning_control(base, 4, iterations=ITER, seed=SEED)
        self.assertEqual(got.n_base, len(base))
        self.assertEqual(got.sampled_indices, expected.sampled_indices)
        self.assertEqual(got.baseline, expected.baseline)
        self.assertEqual(got.net_profit_p5, expected.net_profit_p5)
        self.assertEqual(got.net_profit_p50, expected.net_profit_p50)
        self.assertEqual(got.net_profit_p95, expected.net_profit_p95)
        self.assertEqual(got.max_drawdown_p50, expected.max_drawdown_p50)
        self.assertEqual(got.max_drawdown_p95, expected.max_drawdown_p95)
        self.assertEqual(got.exposure_ratio_p50, expected.exposure_ratio_p50)

    def test_boundary_45th_accepted_46th_rejected_across_trade_wrappers(self):
        # 退行検知: 母集合の境界が系統ごとにずれる（45位を拒否する／46位を通す）と赤になる
        ok = [trade(self.mother[44])]
        self.assertEqual(
            build_v2_report_within_mother(
                ok, CAL, GAPS, THRESHOLDS, selections_by_date=self.sels
            ).overall.round_trips, 1)
        self.assertEqual(
            run_thinning_control_within_mother(
                ok + [trade(self.mother[0], minute=5)], 1,
                selections_by_date=self.sels, iterations=ITER, seed=SEED).n_base, 2)
        ng = [trade(self.sel.capped_out[0])]
        with self.assertRaises(ValueError):
            build_v2_report_within_mother(
                ng, CAL, GAPS, THRESHOLDS, selections_by_date=self.sels)
        with self.assertRaises(ValueError):
            run_thinning_control_within_mother(
                ng, 1, selections_by_date=self.sels, iterations=ITER, seed=SEED)


if __name__ == "__main__":
    unittest.main()
