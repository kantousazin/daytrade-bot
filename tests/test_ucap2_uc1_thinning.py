"""UCAP-2 UC-1 実配線ラッパー（ucap2_uc1_thinning）の単体テスト（合成データのみ）。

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

from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade
from daytrade_bot.subuniverse_selector import select_preopen_subuniverse
from daytrade_bot.uc1_thinning_control import (
    evaluate_candidate_percentile, run_thinning_control,
)
from daytrade_bot.ucap2_uc1_thinning import (
    evaluate_candidate_percentile_within_mother,
    run_thinning_control_within_mother,
)

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 1, 7)
OTHER_DAY = date(2026, 1, 9)
CODES = tuple(f"{1300 + i:04d}0" for i in range(48))
PMAX = Decimal("1500")
ITER = 20
SEED = 777
MODULE = "daytrade_bot.ucap2_uc1_thinning"


def trade(code, day=DAY, entry=1000, exit_=1010, qty=100, minute=20):
    return ReplayTrade(
        code=code, trading_date=day, qty=qty,
        entry_time=datetime(day.year, day.month, day.day, 9, 20, tzinfo=JST),
        exit_time=datetime(day.year, day.month, day.day, 14, minute, tzinfo=JST),
        entry_ref=Decimal(str(entry)), exit_ref=Decimal(str(exit_)),
        entry_exec_price=Decimal(str(entry)), exit_exec_price=Decimal(str(exit_)),
        net_pnl=Decimal(str(exit_ - entry)) * qty,
        exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


def selection(ranked=CODES, carryover=()):
    return select_preopen_subuniverse(
        ranked, {c: Decimal("1000") for c in ranked}, PMAX,
        carryover_codes=carryover)


def baseline_for(sel, day=DAY, n=10):
    # 損益・決済時刻を散らし、間引きごとに指標が変わるようにする
    return [trade(sel.new_codes[i], day=day, exit_=1000 + ((i * 7) % 5 - 2) * 10,
                  minute=i)
            for i in range(n)]


class TestPremise(unittest.TestCase):
    def test_selection_has_45_new_and_3_capped_out(self):
        # 退行検知: フィクスチャ前提（適格48→new_codes 45・capped_out 3）が崩れ、
        # 以降の母集合外テストが空振りになると赤になる
        sel = selection()
        self.assertEqual(len(sel.new_codes), 45)
        self.assertEqual(sel.capped_out, CODES[45:])
        self.assertEqual(len(sel.capped_out), 3)


class TestRunWithinMother(unittest.TestCase):
    def test_report_equals_direct_call(self):
        # 退行検知: ラッパーがトレードを間引く・並べ替える・引数を変える・レポートを
        # 加工すると（抽出添字・パーセンタイル・ベースライン指標がずれて）赤になる
        sel = selection()
        base = baseline_for(sel)
        got = run_thinning_control_within_mother(
            base, 4, selections_by_date={DAY: sel}, iterations=ITER, seed=SEED)
        expected = run_thinning_control(base, 4, iterations=ITER, seed=SEED)
        self.assertEqual(got.sampled_indices, expected.sampled_indices)
        self.assertEqual(len(got.sampled_indices), ITER)
        self.assertEqual(got.baseline, expected.baseline)
        self.assertEqual(got.net_profit_p5, expected.net_profit_p5)
        self.assertEqual(got.net_profit_p50, expected.net_profit_p50)
        self.assertEqual(got.net_profit_p95, expected.net_profit_p95)
        self.assertEqual(got.max_drawdown_p50, expected.max_drawdown_p50)
        self.assertEqual(got.max_drawdown_p95, expected.max_drawdown_p95)
        self.assertEqual(got.exposure_ratio_p50, expected.exposure_ratio_p50)
        self.assertEqual(got, expected)
        self.assertEqual(got.to_dict(), expected.to_dict())

    def test_return_value_passed_through_unmodified(self):
        # 退行検知: run_thinning_control の戻り値を加工・差し替えて返す、
        # または引数（件数・iterations・seed・is_oos）を変えて渡すと赤になる
        sel = selection()
        base = baseline_for(sel)
        sentinel = object()
        with mock.patch(f"{MODULE}.run_thinning_control", return_value=sentinel) as m:
            got = run_thinning_control_within_mother(
                base, 3, selections_by_date={DAY: sel}, iterations=7, seed=99,
                is_oos=True)
        self.assertIs(got, sentinel)
        m.assert_called_once()
        self.assertEqual(list(m.call_args.args[0]), base)
        self.assertEqual(m.call_args.args[1], 3)
        self.assertEqual(m.call_args.kwargs,
                         {"iterations": 7, "seed": 99, "is_oos": True})

    def test_one_shot_iterable_accepted_consistently(self):
        # 退行検知: 一度きりの反復可能体を検証で消費して空の列を下位へ渡す
        # （または拒否する）と赤になる
        sel = selection()
        base = baseline_for(sel)
        got = run_thinning_control_within_mother(
            (t for t in base), 4, selections_by_date={DAY: sel},
            iterations=ITER, seed=SEED)
        self.assertEqual(got, run_thinning_control(base, 4, iterations=ITER, seed=SEED))

    def test_is_oos_passthrough(self):
        # 退行検知: is_oos を下位へ渡し忘れ、OOS で標本・抽出添字が出力されると赤になる
        sel = selection()
        base = baseline_for(sel)
        rep = run_thinning_control_within_mother(
            base, 4, selections_by_date={DAY: sel}, iterations=ITER, seed=SEED,
            is_oos=True)
        self.assertTrue(rep.is_oos)
        self.assertEqual(rep.distributions, ())
        self.assertEqual(rep.sampled_indices, ())
        d = rep.to_dict()
        self.assertNotIn("samples", d)
        self.assertNotIn("sampled_indices", d)
        self.assertEqual(d["iterations_valid"], ITER)

    def test_inputs_not_mutated(self):
        # 退行検知: ラッパーが呼び出し元のリストや selections を書き換える
        # （母集合外を除去する・並べ替える）と赤になる
        sel = selection()
        base = baseline_for(sel)
        snapshot = list(base)
        sels = {DAY: sel}
        run_thinning_control_within_mother(
            base, 4, selections_by_date=sels, iterations=ITER, seed=SEED)
        self.assertEqual(base, snapshot)
        self.assertEqual(len(base), 10)
        self.assertEqual(sels, {DAY: sel})


class TestRunOutsideMotherRejected(unittest.TestCase):
    def test_capped_out_trade_rejected(self):
        # 退行検知: 母集合外（capped_out＝46位以降）のトレードを黙って通す・黙って除外すると赤になる
        sel = selection()
        bad = sel.capped_out[0]
        base = baseline_for(sel) + [trade(bad)]
        with mock.patch(f"{MODULE}.run_thinning_control") as m:
            with self.assertRaises(ValueError) as cm:
                run_thinning_control_within_mother(
                    base, 4, selections_by_date={DAY: sel}, iterations=ITER)
        m.assert_not_called()
        self.assertIn(bad, str(cm.exception))
        self.assertIn(DAY.isoformat(), str(cm.exception))

    def test_close_only_trade_rejected(self):
        # 退行検知: close_only（異常持ち越し）を母集合に含めてしまうと赤になる
        sel = selection(carryover=(CODES[0],))
        self.assertEqual(sel.close_only, (CODES[0],))
        self.assertNotIn(CODES[0], sel.new_codes)
        base = baseline_for(sel) + [trade(CODES[0])]
        with self.assertRaises(ValueError) as cm:
            run_thinning_control_within_mother(
                base, 4, selections_by_date={DAY: sel}, iterations=ITER)
        self.assertIn(CODES[0], str(cm.exception))
        # 同じ selection でも new_codes 内だけなら通る（拒否が過剰でないこと）
        rep = run_thinning_control_within_mother(
            baseline_for(sel), 4, selections_by_date={DAY: sel}, iterations=ITER)
        self.assertEqual(rep.n_base, 10)

    def test_unregistered_code_rejected(self):
        # 退行検知: selection のどの欄にも無い銘柄のトレードを通すと赤になる
        sel = selection()
        base = baseline_for(sel) + [trade("99990")]
        with self.assertRaises(ValueError) as cm:
            run_thinning_control_within_mother(
                base, 4, selections_by_date={DAY: sel}, iterations=ITER)
        self.assertIn("99990", str(cm.exception))


class TestRunFailClosedInputs(unittest.TestCase):
    def test_missing_selection_rejected(self):
        # 退行検知: トレード日付の selection 欠落を素通し（母集合無し）で実行すると赤になる
        sel = selection()
        base = baseline_for(sel) + [trade(sel.new_codes[0], day=OTHER_DAY)]
        with self.assertRaises(ValueError):
            run_thinning_control_within_mother(
                base, 4, selections_by_date={DAY: sel}, iterations=ITER)
        with self.assertRaises(ValueError):
            run_thinning_control_within_mother(
                baseline_for(sel), 4, selections_by_date={}, iterations=ITER)

    def test_extra_selection_rejected(self):
        # 退行検知: ベースラインに現れない日付の selection を黙って無視すると赤になる
        sel = selection()
        with self.assertRaises(ValueError):
            run_thinning_control_within_mother(
                baseline_for(sel), 4, selections_by_date={DAY: sel, OTHER_DAY: sel},
                iterations=ITER)

    def test_non_mapping_selections_rejected(self):
        # 退行検知: Mapping 以外（list・tuple 対列・None・selection 単体）を受け付けると赤になる
        sel = selection()
        for bad in ([(DAY, sel)], ((DAY, sel),), None, sel):
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(ValueError):
                    run_thinning_control_within_mother(
                        baseline_for(sel), 4, selections_by_date=bad, iterations=ITER)

    def test_none_or_non_sequence_baseline_rejected(self):
        # 退行検知: None・文字列・反復不能なベースラインを TypeError 等で落とす
        # （ValueError で fail-closed しない）と赤になる
        sel = selection()
        for bad in (None, "13000", 12345):
            with self.subTest(bad=repr(bad)):
                with self.assertRaises(ValueError):
                    run_thinning_control_within_mother(
                        bad, 1, selections_by_date={}, iterations=ITER)

    def test_empty_baseline_with_empty_selections_delegates_and_raises(self):
        # 退行検知: 空ベースラインで成功結果を捏造する、または下位関数へ委ねずに
        # 独自処理すると赤になる
        with mock.patch(f"{MODULE}.run_thinning_control",
                        wraps=run_thinning_control) as m:
            with self.assertRaises(ValueError):
                run_thinning_control_within_mother(
                    [], 1, selections_by_date={}, iterations=ITER)
        m.assert_called_once()
        self.assertEqual(list(m.call_args.args[0]), [])

    def test_empty_baseline_with_nonempty_selections_rejected(self):
        # 退行検知: 空ベースラインで selections が非空の過剰を見逃すと赤になる
        with mock.patch(f"{MODULE}.run_thinning_control") as m:
            with self.assertRaises(ValueError):
                run_thinning_control_within_mother(
                    [], 1, selections_by_date={DAY: selection()}, iterations=ITER)
        m.assert_not_called()


class TestRunMultiDay(unittest.TestCase):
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

    def _valid(self):
        return [trade(CODES[0]), trade(CODES[44], exit_=990, minute=5),
                trade(CODES[1], minute=7),
                trade(self.flip, day=OTHER_DAY, exit_=995),
                trade(CODES[0], day=OTHER_DAY, exit_=1020, minute=3),
                trade(CODES[2], day=OTHER_DAY, exit_=980, minute=9)]

    def test_per_day_membership_accepts_valid(self):
        # 退行検知: 日ごとの selection でなく単一日／全日の和集合で判定すると
        # （他日の母集合で誤って拒否すると）赤になる
        base = self._valid()
        got = run_thinning_control_within_mother(
            base, 3, selections_by_date=self.sels, iterations=ITER, seed=SEED)
        self.assertEqual(got, run_thinning_control(base, 3, iterations=ITER, seed=SEED))
        self.assertEqual(got.n_base, 6)

    def test_flip_code_rejected_on_day_where_outside(self):
        # 退行検知: 全日の母集合の和集合で判定し、DAY では capped_out の銘柄を通すと赤になる
        base = self._valid() + [trade(self.flip)]
        with self.assertRaises(ValueError) as cm:
            run_thinning_control_within_mother(
                base, 3, selections_by_date=self.sels, iterations=ITER)
        self.assertIn(self.flip, str(cm.exception))
        self.assertIn(DAY.isoformat(), str(cm.exception))

    def test_code_valid_on_day1_rejected_when_dated_day2(self):
        # 退行検知: OTHER_DAY の capped_out（CODES[44]）を DAY の母集合で判定して通すと赤になる
        base = self._valid() + [trade(CODES[44], day=OTHER_DAY)]
        with self.assertRaises(ValueError) as cm:
            run_thinning_control_within_mother(
                base, 3, selections_by_date=self.sels, iterations=ITER)
        self.assertIn(CODES[44], str(cm.exception))
        self.assertIn(OTHER_DAY.isoformat(), str(cm.exception))


class TestEvaluateWithinMother(unittest.TestCase):
    def test_equals_direct_call(self):
        # 退行検知: ラッパーが候補・ベースラインを間引く・入れ替える・結果 dict を
        # 加工すると赤になる
        sel = selection()
        base = baseline_for(sel)
        cand = [trade(sel.new_codes[0], exit_=1030, minute=1),
                trade(sel.new_codes[1], exit_=1005, minute=2),
                trade(sel.new_codes[2], exit_=990, minute=3)]
        got = evaluate_candidate_percentile_within_mother(
            cand, base, selections_by_date={DAY: sel}, iterations=ITER, seed=SEED)
        expected = evaluate_candidate_percentile(cand, base, iterations=ITER, seed=SEED)
        self.assertEqual(got, expected)
        self.assertEqual(got["n_candidate"], 3)
        self.assertEqual(got["n_base"], 10)
        self.assertEqual(got["iterations"], ITER)

    def test_return_value_passed_through_unmodified(self):
        # 退行検知: evaluate_candidate_percentile の戻り値を加工・差し替える、
        # または候補とベースラインを取り違えて渡すと赤になる
        sel = selection()
        base = baseline_for(sel)
        cand = base[:2]
        sentinel = {"marker": object()}
        with mock.patch(f"{MODULE}.evaluate_candidate_percentile",
                        return_value=sentinel) as m:
            got = evaluate_candidate_percentile_within_mother(
                cand, base, selections_by_date={DAY: sel}, iterations=5, seed=3)
        self.assertIs(got, sentinel)
        m.assert_called_once()
        self.assertEqual(list(m.call_args.args[0]), cand)
        self.assertEqual(list(m.call_args.args[1]), base)
        self.assertEqual(m.call_args.kwargs, {"iterations": 5, "seed": 3})

    def test_outside_mother_candidate_rejected(self):
        # 退行検知: 候補側の母集合外トレード（capped_out）を検証せずに通すと赤になる
        sel = selection()
        bad = sel.capped_out[1]
        with mock.patch(f"{MODULE}.evaluate_candidate_percentile") as m:
            with self.assertRaises(ValueError) as cm:
                evaluate_candidate_percentile_within_mother(
                    [trade(sel.new_codes[0]), trade(bad)], baseline_for(sel),
                    selections_by_date={DAY: sel}, iterations=ITER)
        m.assert_not_called()
        self.assertIn(bad, str(cm.exception))

    def test_outside_mother_baseline_rejected(self):
        # 退行検知: ベースライン側の母集合外トレード（close_only）を検証せずに通すと赤になる
        sel = selection(carryover=(CODES[0],))
        base = baseline_for(sel) + [trade(CODES[0])]
        with mock.patch(f"{MODULE}.evaluate_candidate_percentile") as m:
            with self.assertRaises(ValueError) as cm:
                evaluate_candidate_percentile_within_mother(
                    [trade(sel.new_codes[0])], base,
                    selections_by_date={DAY: sel}, iterations=ITER)
        m.assert_not_called()
        self.assertIn(CODES[0], str(cm.exception))

    def test_dates_must_cover_union_of_candidate_and_baseline(self):
        # 退行検知: 日付網羅をベースラインだけ（または候補だけ）で判定し、
        # 候補の日付の selection 欠落や和集合外の余分を見逃すと赤になる
        sel = selection()
        base = baseline_for(sel)
        cand = [trade(sel.new_codes[0], day=OTHER_DAY)]
        with self.assertRaises(ValueError):
            evaluate_candidate_percentile_within_mother(
                cand, base, selections_by_date={DAY: sel}, iterations=ITER)
        # 和集合を過不足なく与えれば通る
        got = evaluate_candidate_percentile_within_mother(
            cand, base, selections_by_date={DAY: sel, OTHER_DAY: sel},
            iterations=ITER, seed=SEED)
        self.assertEqual(
            got, evaluate_candidate_percentile(cand, base, iterations=ITER, seed=SEED))
        # 余分な日付は拒否
        third = date(2026, 1, 8)
        with self.assertRaises(ValueError):
            evaluate_candidate_percentile_within_mother(
                base[:2], base, selections_by_date={DAY: sel, third: sel},
                iterations=ITER)

    def test_non_mapping_selections_rejected(self):
        # 退行検知: evaluate 側で Mapping 検証を省くと赤になる
        sel = selection()
        base = baseline_for(sel)
        with self.assertRaises(ValueError):
            evaluate_candidate_percentile_within_mother(
                base[:2], base, selections_by_date=[(DAY, sel)], iterations=ITER)


if __name__ == "__main__":
    unittest.main()
