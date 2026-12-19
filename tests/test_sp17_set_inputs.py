"""SP-17 L1: 集合ゲート注入値ビルダー (sp17_set_inputs) のテスト。

合成データ・一時台帳 (TrialLedger 実物、tmp) のみを使う。data/ と
本番台帳は読まない。重いリプレイは使わず、トレードは軽量の合成
オブジェクト／Mapping で作る。dsr_after_trial_addition は実物を
wraps した mock で呼び出し引数だけを捕捉する。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import dataclasses
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import rg3_gate  # noqa: E402
from daytrade_bot import sp17_set_inputs as sp17  # noqa: E402
from daytrade_bot.sp15_candidate_classes import (  # noqa: E402
    candidate_class_table, classification_planned_trials,
)
from daytrade_bot.sp15_set_gate import OverlapInputs, Rg3Inputs  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402

D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
EVAL = "d" * 64
EVAL2 = "e" * 64

TABLE = candidate_class_table()
NATR = sorted((e for e in TABLE.values()
               if e.classification == "filter_derived"),
              key=lambda e: e.candidate_id)
NATR0, NATR1 = NATR[0], NATR[1]
BASE0 = TABLE[NATR0.baseline_id]
FILLERS = [e for e in TABLE.values()
           if e.classification in ("orb_range_variant", "nonorb_independent")
           ][:2]


def _dates(months=20, per_month=2, y=2025, m=1):
    """各暦月の先頭から per_month 営業日 (平日) を取る合成日付列。"""
    out = []
    for k in range(months):
        dy, mm = divmod((m - 1) + k, 12)
        d = date(y + dy, mm + 1, 1)
        got = 0
        while got < per_month:
            if d.weekday() < 5:
                out.append(d)
                got += 1
            d += timedelta(days=1)
    return out


DATES = _dates()   # 20暦月 x 2営業日: IS 18ヶ月=36日 / OOS 2ヶ月=4日


def _t(d, code, pnl, **extra):
    return SimpleNamespace(trading_date=d, code=code, net_pnl=Decimal(pnl),
                           **extra)


class _LedgerCase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        path = Path(self._tmp.name) / "trial_ledger.jsonl"
        path.touch()
        self.led = TrialLedger(path)

    def tearDown(self):
        self._tmp.cleanup()

    def rec(self, entry, sharpe, *, evaluator=EVAL, hash_idx=0):
        return self.led.record(
            "candidate_eval", dataset_digest=D, evaluator_hash=evaluator,
            aux_dataset_digest=AUX, rolls_digest=ROLLS,
            rule_spec_hash=entry.rule_spec_hashes[hash_idx],
            strategy_family=entry.strategy_family, stage=1,
            is_sharpe=sharpe, candidate_id=entry.candidate_id,
            exit_variant=entry.exit_variant)

    def states(self):
        return self.led.trial_states(D)

    def fill(self):
        self.rec(FILLERS[0], "0.1")
        self.rec(FILLERS[1], "0.3")

    def build(self, trades=..., dates=DATES, entry=NATR0, states=None):
        return sp17.build_rg3_inputs(
            candidate_trades=[object()] * 5 if trades is ... else trades,
            dates=dates, ledger=self.led, dataset_digest=D,
            candidate_entry=entry,
            states=self.states() if states is None else states)

    def build_spy(self, **kw):
        with mock.patch.object(sp17, "dsr_after_trial_addition",
                               wraps=rg3_gate.dsr_after_trial_addition) as spy:
            out = self.build(**kw)
        return out, spy


class TestPreconditions(unittest.TestCase):
    def test_fixture_assumptions(self):
        # 退行: 実表の filter_derived planned が2でなくなる／フィクスチャ不足でテスト前提が崩れる
        self.assertEqual(classification_planned_trials("filter_derived"), 2)
        self.assertEqual(len(NATR), 2)
        self.assertEqual(len(FILLERS), 2)
        self.assertGreaterEqual(g1_runner.MIN_MONTHS, 19)


class TestPeriodAndRoundTrips(_LedgerCase):
    def test_rg3_round_trips_and_business_days_not_calendar(self):
        # 退行: 往復数がトレード件数でない／期間が暦日・暦月で数えられる
        self.fill()
        self.rec(BASE0, "0.5")
        self.rec(NATR0, "0.8")
        out = self.build(trades=[object()] * 7)
        self.assertIsInstance(out, Rg3Inputs)
        self.assertEqual(out.is_round_trips, 7)
        self.assertEqual(out.is_period_days, 36)
        self.assertEqual(out.oos_period_days, 4)
        layers = g1_runner.split_layers(DATES)
        calendar_is = (layers[g1_runner.LAYER_VALIDATION][-1]
                       - layers[g1_runner.LAYER_TRAIN][0]).days + 1
        self.assertNotEqual(out.is_period_days, calendar_is)
        self.assertNotEqual(out.is_period_days, 18)  # 暦月数でもない

    def test_period_days_counts_uneven_months_from_split_layers(self):
        # 退行: IS が Train だけ／OOS 側が別単位で数えられる
        dates = _dates(months=19, per_month=3)
        self.assertEqual(sp17.period_days(dates), (54, 3))

    def test_period_days_propagates_split_error(self):
        # 退行: split_layers の月数不足例外を握りつぶして期間を返す
        with self.assertRaises(ValueError):
            sp17.period_days(_dates(months=g1_runner.MIN_MONTHS - 1))

    def test_candidate_trades_must_be_sequence(self):
        # 退行: candidate_trades=None／非列を往復数0として通す
        self.rec(NATR0, "0.8")
        for bad in (None, 5, "abc"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.build(trades=bad)


class TestFilterK(_LedgerCase):
    def test_k_decreases_with_counted_filter_trials(self):
        # 退行: 計上済み filter_derived を引かない／別分類まで数える
        self.fill()
        self.rec(BASE0, "0.5")
        self.assertEqual(sp17.filter_k(self.states()), 2)
        self.rec(NATR0, "0.8")
        self.assertEqual(sp17.filter_k(self.states()), 1)
        self.rec(NATR1, "0.7")
        self.assertEqual(sp17.filter_k(self.states()), 0)

    def test_k_overflow_raises_without_numbers(self):
        # 退行: 計上が planned を超えても k<0 や 0 に丸めて通す
        self.rec(NATR0, "0.8")
        self.rec(NATR1, "0.7")
        self.rec(NATR0, "0.6", evaluator=EVAL2)
        with self.assertRaises(ValueError) as cm:
            sp17.filter_k(self.states())
        self.assertFalse(any(ch.isdigit() for ch in str(cm.exception)))

    def test_unclassifiable_state_raises(self):
        # 退行: 分類できない state を黙って数えない／数える (fail-closed でない)
        good = {"candidate_id": NATR0.candidate_id,
                "rule_spec_hash": NATR0.rule_spec_hashes[0],
                "strategy_family": NATR0.strategy_family,
                "exit_variant": NATR0.exit_variant}
        bads = [dict(good, candidate_id=None),
                dict(good, candidate_id="IMP-1"),
                dict(good, rule_spec_hash="f" * 64),
                dict(good, strategy_family="ORB"),
                dict(good, exit_variant="E9")]
        self.assertEqual(sp17.filter_k([good]), 1)
        for bad in bads:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                sp17.filter_k([good, bad])

    def test_table_override_uses_table_for_planned(self):
        # 退行: table 指定時も planned を実表から取る
        small = {cid: e for cid, e in TABLE.items()
                 if cid != NATR1.candidate_id}
        st = {"candidate_id": NATR0.candidate_id,
              "rule_spec_hash": NATR0.rule_spec_hashes[0],
              "strategy_family": NATR0.strategy_family,
              "exit_variant": NATR0.exit_variant}
        self.assertEqual(sp17.filter_k([st]), 1)
        self.assertEqual(sp17.filter_k([st], table=small), 0)
        st1 = {"candidate_id": NATR1.candidate_id,
               "rule_spec_hash": NATR1.rule_spec_hashes[0],
               "strategy_family": NATR1.strategy_family,
               "exit_variant": NATR1.exit_variant}
        with self.assertRaises(ValueError):  # 差し替え表に無い候補は拒否
            sp17.filter_k([st1], table=small)

    def test_candidate_itself_not_double_counted(self):
        # 退行: 計上済みの候補自身を k に再加算する (N=n_is+k が1件膨らむ)
        self.fill()
        self.rec(BASE0, "0.5")
        self.rec(NATR0, "0.8")
        _, spy = self.build_spy()
        cand_call = [c for c in spy.call_args_list
                     if c.kwargs["observed_sharpe"] == "0.8"]
        self.assertEqual(len(cand_call), 1)
        self.assertEqual(cand_call[0].kwargs["additional_trials"], 1)


class TestDsr(_LedgerCase):
    def test_candidate_uses_k_baseline_uses_zero(self):
        # 退行: 候補に k を足さない／baseline にも k を足す／n_observations を渡す
        self.fill()
        self.rec(BASE0, "0.5")
        self.rec(NATR0, "0.8")
        out, spy = self.build_spy()
        calls = {c.kwargs["observed_sharpe"]: c for c in spy.call_args_list}
        self.assertEqual(set(calls), {"0.8", "0.5"})
        self.assertEqual(calls["0.8"].kwargs["additional_trials"], 1)
        self.assertEqual(calls["0.5"].kwargs["additional_trials"], 0)
        for c in spy.call_args_list:
            self.assertEqual(c.args, (self.led, D))
            self.assertNotIn("n_observations", c.kwargs)
        exp_c = rg3_gate.dsr_after_trial_addition(
            self.led, D, additional_trials=1, observed_sharpe="0.8")
        exp_b = rg3_gate.dsr_after_trial_addition(
            self.led, D, additional_trials=0, observed_sharpe="0.5")
        self.assertEqual(out.candidate_dsr_after_addition,
                         Decimal(exp_c["dsr"]))
        self.assertEqual(out.baseline_dsr, Decimal(exp_b["dsr"]))

    def test_k_zero_vs_positive_changes_candidate_not_baseline(self):
        # 退行: 候補 DSR に k が効かない／baseline DSR が k に依存する
        self.fill()
        self.rec(BASE0, "0.5")
        self.rec(NATR0, "0.8")
        out = self.build()
        with mock.patch.object(sp17, "filter_k", return_value=0):
            out0 = self.build()
        self.assertNotEqual(out.candidate_dsr_after_addition,
                            out0.candidate_dsr_after_addition)
        self.assertEqual(out.baseline_dsr, out0.baseline_dsr)

    def test_baseline_absent_gives_none(self):
        # 退行: baseline 不在で DSR を捏造する／最大 Sharpe で代用する
        self.fill()
        self.rec(NATR0, "0.8")
        out, spy = self.build_spy()
        self.assertIsNone(out.baseline_dsr)
        self.assertIsNotNone(out.candidate_dsr_after_addition)
        self.assertEqual(spy.call_count, 1)

    def test_baseline_sharpe_none_gives_none_without_call(self):
        # 退行: baseline is_sharpe None で observed_sharpe=None 呼出し (最大 Sharpe 化)
        self.fill()
        self.rec(BASE0, None)
        self.rec(NATR0, "0.8")
        out, spy = self.build_spy()
        self.assertIsNone(out.baseline_dsr)
        self.assertEqual(spy.call_count, 1)
        for c in spy.call_args_list:
            self.assertIsNotNone(c.kwargs["observed_sharpe"])

    def test_candidate_sharpe_none_gives_none_without_call(self):
        # 退行: 候補 is_sharpe None で observed_sharpe=None 呼出し (最大 Sharpe 化)
        self.fill()
        self.rec(BASE0, "0.5")
        self.rec(NATR0, None)
        out, spy = self.build_spy()
        self.assertIsNone(out.candidate_dsr_after_addition)
        self.assertIsNotNone(out.baseline_dsr)
        for c in spy.call_args_list:
            self.assertIsNotNone(c.kwargs["observed_sharpe"])
            self.assertEqual(c.kwargs["additional_trials"], 0)

    def test_candidate_absent_gives_none(self):
        # 退行: 候補試行が台帳に無くても DSR を出す
        self.fill()
        self.rec(BASE0, "0.5")
        out, spy = self.build_spy()
        self.assertIsNone(out.candidate_dsr_after_addition)
        self.assertEqual(spy.call_count, 1)

    def test_not_evaluated_gives_none(self):
        # 退行: status!=evaluated の戻りを Decimal 化／0 扱いする
        self.rec(BASE0, None)
        self.rec(NATR0, "0.8")   # Sharpe 標本1件のみ -> not_evaluated
        out, spy = self.build_spy()
        self.assertEqual(spy.call_count, 1)
        self.assertIsNone(out.candidate_dsr_after_addition)
        self.assertIsNone(out.baseline_dsr)

    def test_duplicate_candidate_or_baseline_state_raises(self):
        # 退行: 同一候補／baseline の複数試行から黙って1件を選ぶ
        self.fill()
        self.rec(BASE0, "0.5")
        self.rec(NATR0, "0.8")
        self.rec(NATR0, "0.6", evaluator=EVAL2)
        with self.assertRaises(ValueError):
            self.build()
        self._tmp.cleanup()
        self.setUp()
        self.fill()
        self.rec(BASE0, "0.5")
        self.rec(BASE0, "0.4", evaluator=EVAL2)
        self.rec(NATR0, "0.8")
        with self.assertRaises(ValueError):
            self.build()

    def test_entry_must_be_filter_derived_with_baseline(self):
        # 退行: filter_derived 以外／baseline_id 欠落の entry で注入値を作る
        self.rec(NATR0, "0.8")
        with self.assertRaises(ValueError):
            self.build(entry=BASE0)
        with self.assertRaises(ValueError):
            self.build(entry=dataclasses.replace(NATR0, baseline_id=None))


class TestOverlap(unittest.TestCase):
    D1, D2 = date(2025, 3, 3), date(2025, 3, 4)

    def test_ratio_exactly_half(self):
        # 退行: 重複率の分母／分子取り違え・(date,code) 以外のキー
        cand = [_t(self.D1, "1111", "10"), _t(self.D2, "2222", "20")]
        out = sp17.build_overlap_inputs(
            candidate_trades=cand, partner_trades=[_t(self.D1, "1111", "-5")])
        self.assertIsInstance(out, OverlapInputs)
        self.assertEqual(out.overlap_ratio, Decimal("0.5"))

    def test_ratio_above_half_and_partner_duplicates_not_counted(self):
        # 退行: partner 側の重複を数えて比率が膨らむ／1を超える
        cand = [_t(self.D1, "1111", "1"), _t(self.D1, "2222", "1"),
                _t(self.D2, "3333", "1")]
        partner = [_t(self.D1, "1111", "1"), _t(self.D1, "1111", "2"),
                   _t(self.D1, "2222", "1")]
        out = sp17.build_overlap_inputs(candidate_trades=cand,
                                        partner_trades=partner)
        self.assertEqual(out.overlap_ratio, Decimal(2) / Decimal(3))
        self.assertGreater(out.overlap_ratio, Decimal("0.5"))

    def test_same_day_other_code_and_other_day_same_code_not_overlap(self):
        # 退行: 日付だけ／銘柄だけで重複扱いする
        cand = [_t(self.D1, "1111", "3"), _t(self.D2, "2222", "4")]
        partner = [_t(self.D1, "9999", "1"), _t(self.D1, "2222", "1")]
        out = sp17.build_overlap_inputs(candidate_trades=cand,
                                        partner_trades=partner)
        self.assertEqual(out.overlap_ratio, Decimal("0"))
        self.assertEqual(out.nonoverlap_net_pnl, Decimal("7"))

    def test_time_attribute_ignored(self):
        # 退行: entry_time 等の時刻属性までキーに含めて重複を見落とす
        cand = [_t(self.D1, "1111", "5",
                   entry_time=datetime(2025, 3, 3, 9, 5))]
        partner = [_t(self.D1, "1111", "5",
                      entry_time=datetime(2025, 3, 3, 13, 30))]
        out = sp17.build_overlap_inputs(candidate_trades=cand,
                                        partner_trades=partner)
        self.assertEqual(out.overlap_ratio, Decimal("1"))
        self.assertEqual(out.nonoverlap_net_pnl, Decimal("0"))

    def test_nonoverlap_pnl_zero_minus_plus_and_excludes_overlap(self):
        # 退行: 重複トレードの損益を合計に入れる／符号を落とす
        partner = [_t(self.D1, "1111", "0")]
        big = _t(self.D1, "1111", "1000000")   # 重複: 合計に入らない
        for rest, expected in ((["3", "-3"], "0"), (["2", "-3"], "-1"),
                               (["-2", "3"], "1")):
            with self.subTest(expected=expected):
                cand = [big, _t(self.D2, "2222", rest[0]),
                        _t(self.D2, "3333", rest[1])]
                out = sp17.build_overlap_inputs(candidate_trades=cand,
                                                partner_trades=partner)
                self.assertEqual(out.nonoverlap_net_pnl, Decimal(expected))
                self.assertIsInstance(out.nonoverlap_net_pnl, Decimal)

    def test_empty_partner_allowed(self):
        # 退行: partner 空で例外にする／ratio を None にする
        cand = [_t(self.D1, "1111", "2"), _t(self.D2, "1111", "-5")]
        out = sp17.build_overlap_inputs(candidate_trades=cand,
                                        partner_trades=[])
        self.assertEqual(out.overlap_ratio, Decimal("0"))
        self.assertEqual(out.nonoverlap_net_pnl, Decimal("-3"))

    def test_mapping_trades_accepted(self):
        # 退行: Mapping 形式のトレードを拒否する／キーを読み違える
        cand = [{"trading_date": self.D1, "code": "1111",
                 "net_pnl": Decimal("4")},
                {"trading_date": self.D2, "code": "1111",
                 "net_pnl": Decimal("6")}]
        partner = [_t(self.D1, "1111", "0")]
        out = sp17.build_overlap_inputs(candidate_trades=cand,
                                        partner_trades=partner)
        self.assertEqual(out.overlap_ratio, Decimal("0.5"))
        self.assertEqual(out.nonoverlap_net_pnl, Decimal("6"))

    def test_cand1_shape_empty_candidate_raises(self):
        # 退行: CAND1 形状で候補0件を ratio=0 等で通す (L2 に None の口が無い)
        with self.assertRaises(ValueError):
            sp17.build_overlap_inputs(candidate_trades=[],
                                      partner_trades=[_t(self.D1, "1", "1")])

    def test_malformed_trades_raise(self):
        # 退行: 欠落・非有限・空 code・型違いのトレードを黙って通す
        bads = [
            SimpleNamespace(trading_date=self.D1, code="1111"),
            {"trading_date": self.D1, "net_pnl": Decimal("1")},
            _t(self.D1, "", "1"),
            _t(self.D1, "1111", "NaN"),
            _t(self.D1, "1111", "Infinity"),
            SimpleNamespace(trading_date=self.D1, code="1111", net_pnl=1.0),
            SimpleNamespace(trading_date="2025-03-03", code="1111",
                            net_pnl=Decimal("1")),
            _t(datetime(2025, 3, 3, 9, 0), "1111", "1"),
            42,
        ]
        for bad in bads:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    sp17.build_overlap_inputs(candidate_trades=[bad],
                                              partner_trades=[])
                with self.assertRaises(ValueError):
                    sp17.build_overlap_inputs(
                        candidate_trades=[_t(self.D1, "1111", "1")],
                        partner_trades=[bad])


if __name__ == "__main__":
    unittest.main()
