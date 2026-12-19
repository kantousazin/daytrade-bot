"""SP-11 Loop 2: Stage 2 記録関数 (sp11_stage2_record) のテスト。

合成値・一時台帳のみを使う (data/ や実データは読まない)。リプレイは回さず、
Stage2Report は合成した ReplayResult / LayerMetrics から直接組み立てる。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
import dataclasses
import itertools
import json
import sys
import tempfile
import types
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = ROOT / "src" / "daytrade_bot"
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import sp11_stage2_record as sp11  # noqa: E402
from daytrade_bot.g1_runner import LayerMetrics, Stage2Report  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, ExitReason, ReplayResult, ReplayTrade,
)
from daytrade_bot.sp11_stage2_record import (  # noqa: E402
    outcome_from_stage2_detail, record_stage2_result, stage2_detail_from_report,
)
from daytrade_bot.sp13_stage2_gate import Stage2GateResult  # noqa: E402
from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_FUTILITY, TrialLedger,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
OTHER = "e" * 64
EH = "eval-sp11"
ATTRS = dict(strategy_family="orb", candidate_id="CAND1-E0", exit_variant="E0")
BASIS = "is_train_daily_return_mean_over_sample_sd_v1"

_SEQ = itertools.count()


def _monthly(n, y=2025, m=1):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        d = date(y + dy, mm + 1, 1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


DATES = _monthly(19)          # 1暦月1営業日 x 19 か月: 先頭12日が IS-Train
TRAIN = DATES[:12]
VAL_DAY = DATES[12]


def _trade(d, net, entry=1000, qty=100):
    k = next(_SEQ)
    t0 = datetime(d.year, d.month, d.day, 9, 0, tzinfo=JST) + timedelta(microseconds=k)
    net = Decimal(str(net))
    exit_ = Decimal(str(entry)) + Decimal(int(net / qty))
    return ReplayTrade(
        code="AAAA", trading_date=d, qty=qty,
        entry_time=t0, exit_time=t0 + timedelta(hours=6),
        entry_ref=Decimal(str(entry)), exit_ref=exit_,
        entry_exec_price=Decimal(str(entry)), exit_exec_price=exit_,
        net_pnl=net, exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE,
    )


def _base_trades():
    # 日次純損益 (円): 700 (2件合算), 200, 100.5, 100, 0, 100, 0, 0.5, 0, 0, 0, 0
    # capital 1,000,000 で 6桁偶数丸め: 100.5 -> 0.000100 (切上げなら 0.000101)、
    # 0.5 -> 0.000000 (切上げなら 0.000001)
    return [
        _trade(TRAIN[0], "456.789"), _trade(TRAIN[0], "243.211"),
        _trade(TRAIN[1], "200"), _trade(TRAIN[2], "100.5"),
        _trade(TRAIN[3], "100"), _trade(TRAIN[5], "100"),
        _trade(TRAIN[7], "0.5"),
    ]


# 手計算の期待系列 (単位 1e-4 で y = 7,2,1,1,0,1,0,0,0,0,0,0)
SERIES = ["0.000700", "0.000200", "0.000100", "0.000100", "0.000000",
          "0.000100", "0.000000", "0.000000", "0.000000", "0.000000",
          "0.000000", "0.000000"]
# 手計算: sum y = 12 -> 平均 1、sum y^2 = 56 -> 標本分散 (56 - 12*1^2)/11 = 4 ->
# 標本SD 2 -> Sharpe = 1/2 = 0.500000。母SD (sqrt(44/12)) なら 0.522233 になる。
SHARPE = "0.500000"


def _lm(net="100", pf="1.5", amb="0.1", **kw):
    vals = dict(round_trips=3, net_profit=Decimal(net),
                profit_factor=None if pf is None else Decimal(pf),
                max_drawdown=Decimal("0"), win_rate=None,
                ambiguous_ratio=Decimal(amb), trimmed_net_profit=Decimal("0"),
                top_symbol_contribution=None,
                net_excluding_top3_days=Decimal("0"))
    vals.update(kw)
    return LayerMetrics(**vals)


def _result(trades):
    trades = tuple(trades)
    return ReplayResult(
        trades=trades, rejected_counts={}, events=(),
        subuniverse_shortage_days=(), eod_leak_days=(),
        ambiguous_ratio=Decimal("0"),
        # 不正トレード (float/NaN net_pnl・非 ReplayTrade) でも組み立てだけは
        # 通し、拒否は対象関数側の検証にさせる
        net_profit=sum((t.net_pnl for t in trades
                        if isinstance(getattr(t, "net_pnl", None), Decimal)
                        and t.net_pnl.is_finite()), Decimal("0")),
        profit_factor=None, max_drawdown=Decimal("0"))


# 漏えい検査用の目印値 (Stage 2 行に出てはいけない)
VAL_MARK = dict(net="987654.321", pf="1.777777", amb="0.031415",
                max_drawdown=Decimal("24680.1357"))
TRAIN_METRICS_MARK = _lm(net="13579.2468")


def _report(trades=None, vm=None, codes=("validation_ok",)):
    return Stage2Report(
        train_result=_result(_base_trades() if trades is None else trades),
        train_metrics=TRAIN_METRICS_MARK,
        validation_metrics=_lm(**VAL_MARK) if vm is None else vm,
        validation_codes=codes)


def _days():
    return [DayInput(trading_date=d, bars_by_code={}, prev_closes={})
            for d in DATES]


def _detail(**over):
    d = {"validation_codes": ["validation_ok"], "sharpe_basis": BASIS,
         "sharpe_observations": 12}
    d.update(over)
    return d


# SP-13 L3: record_stage2_result は gate_result 必須で、4キー detail だけを書く
GATE_OK = Stage2GateResult(("stage2_gate_ok",))


def _detail4(**over):
    return _detail(gate_codes=["stage2_gate_ok"], **over)


# ---------------------------------------------------------------- Sharpe

class TestSharpe(unittest.TestCase):
    def test_hand_computed_sample_sd_sharpe_with_no_trade_days(self):
        # 退行: 母標準偏差 (ddof=0) を使う／ノートレード日を除く／丸め前の生損益や切上げ丸めの系列で計算する／detail のキーや観測数が変わると赤
        outcome, sharpe, detail = stage2_detail_from_report(
            _report(), _days(), capital_c2=CAP, futility_return_series=SERIES)
        self.assertEqual(sharpe, SHARPE)
        self.assertEqual(outcome, OUTCOME_COMPLETED)
        self.assertEqual(detail, _detail())

    def test_sharpe_half_even_rounding_and_ddof1(self):
        # 退行: Sharpe の6桁丸めが偶数丸めでない (切上げなら 0.123457)、または母SD (0.142555) を使うと赤
        # 手計算: 平均 0.246913、偏差 3,-1,-1,-1 -> 標本分散 12/3 = 4 -> SD 2 -> 0.1234565
        vals = [Decimal("3.246913")] + [Decimal("-0.753087")] * 3
        self.assertEqual(sp11._sharpe_text(vals), "0.123456")

    def test_fewer_than_two_observations_rejected(self):
        # 退行: 日数2未満で Sharpe を捏造する (0 除算の握りつぶし・0 を返す等) と赤
        # stage2_detail_from_report 経由では IS-Train が12暦月を要するため最小12日で、2未満は作れない
        for vals in ([], [Decimal("0.000100")]):
            with self.subTest(n=len(vals)):
                with self.assertRaises(ValueError):
                    sp11._sharpe_text(vals)

    def test_zero_sd_rejected_via_report(self):
        # 退行: 標準偏差0 (全ノートレード・全日同額) で Sharpe を出す (無限大・0 等) と赤
        cases = {
            "no_trades": ([], ["0.000000"] * 12),
            "constant": ([_trade(d, "100") for d in TRAIN], ["0.000100"] * 12),
        }
        for name, (trades, series) in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    stage2_detail_from_report(
                        _report(trades=trades), _days(), capital_c2=CAP,
                        futility_return_series=series)


# ---------------------------------------------------------------- SP-14 ① 事前遮断

class TestRequireStage2SharpeDefined(unittest.TestCase):
    def test_constant_series_rejected_without_value_repr(self):
        # 退行: 標準偏差0の定数系列 (全ノートレード・全日同額) を事前遮断が通す、または文言に系列値の repr を出すと赤
        for series in (["0.000000"] * 12, ["0.002000"] * 12):
            with self.subTest(series[0]):
                with self.assertRaises(ValueError) as cm:
                    sp11.require_stage2_sharpe_defined(series)
                self.assertNotIn(series[0], str(cm.exception))

    def test_fewer_than_two_observations_rejected(self):
        # 退行: 件数0・1の系列 (list/tuple とも) を事前遮断が通すと赤
        for series in ([], (), ["0.000100"], ("0.000100",)):
            with self.subTest(series=series):
                with self.assertRaises(ValueError):
                    sp11.require_stage2_sharpe_defined(series)

    def test_non_string_elements_and_non_sequences_rejected(self):
        # 退行: 台帳の文字列列以外 (Decimal/float/int/None 要素・数値でない文字列・非有限・None・文字列単体・集合・ジェネレータ・辞書) を受けて判定すると赤
        bad = {
            "decimal_elems": [Decimal("0.000100"), Decimal("0.000200")],
            "float_elems": [0.0001, 0.0002],
            "int_elems": [1, 2],
            "none_elem": ["0.000100", None],
            "not_decimal_text": ["0.000100", "abc"],
            "nan_text": ["0.000100", "NaN"],
            "inf_text": ["0.000100", "Infinity"],
            "none": None,
            "str": "0.000100,0.000200",
            "set": {"0.000100", "0.000200"},
            "generator": (v for v in SERIES),
            "dict": {"0.000100": 1, "0.000200": 2},
        }
        for name, series in bad.items():
            with self.subTest(name):
                with self.assertRaises(ValueError) as cm:
                    sp11.require_stage2_sharpe_defined(series)
                self.assertNotIn("abc", str(cm.exception))

    def test_varying_series_passes(self):
        # 退行: ばらつきのある正常な 1.5 系列 (list/tuple、2件の最小ケースを含む) まで事前遮断が拒否すると赤
        for series in (SERIES, tuple(SERIES), ["0.000100", "0.000200"],
                       ["-0.000100", "0.000000", "0.000100"]):
            with self.subTest(series=series):
                self.assertIsNone(sp11.require_stage2_sharpe_defined(series))

    def test_matches_sharpe_text_exception_presence(self):
        # 退行: 事前遮断と記録時の _sharpe_text が別実装になり、片方だけが拒否する系列 (件数・分散0・微小な分散) が生じると赤
        cases = [
            [], ["0.000100"], ["0.000000"] * 12, ["0.000100"] * 2,
            ["0.000100", "0.000100", "0.000101"], ["0.000100", "0.000200"],
            SERIES, ["-0.000500"] * 5 + ["-0.000499"],
            ["0.000001", "-0.000001"],
        ]
        for series in cases:
            with self.subTest(series=series):
                try:
                    sp11._sharpe_text([Decimal(v) for v in series])
                    sharpe_raises = False
                except ValueError:
                    sharpe_raises = True
                try:
                    sp11.require_stage2_sharpe_defined(series)
                    require_raises = False
                except ValueError:
                    require_raises = True
                self.assertEqual(require_raises, sharpe_raises)
        # 共用の内部関数が1つであること (片方だけ書き換えられる形に戻ると赤)
        self.assertTrue(callable(sp11._mean_and_sample_variance))


# ---------------------------------------------------------------- 1.5 系列照合と入力検証

class TestSeriesAndInputs(unittest.TestCase):
    def call(self, report=None, series=SERIES, capital=CAP, days=None):
        return stage2_detail_from_report(
            _report() if report is None else report,
            _days() if days is None else days,
            capital_c2=capital, futility_return_series=series)

    def test_futility_series_mismatch_rejected(self):
        # 退行: 1.5 系列との照合を省く・数値比較で済ませる・長さ違いを zip で黙って切り詰めると赤
        one_off = list(SERIES)
        one_off[2] = "0.000101"   # 切上げ丸めなら一致してしまう値
        numeric_same = list(SERIES)
        numeric_same[2] = "0.0001"
        cases = {
            "one_element": one_off,
            "numeric_equal_text_differs": numeric_same,
            "shorter": SERIES[:-1],
            "longer": SERIES + ["0.000000"],
            "decimals_not_strings": [Decimal(v) for v in SERIES],
        }
        for name, series in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.call(series=series)

    def test_invalid_days_rejected(self):
        # 退行: sp6 が分割前に課す日付検証 (空・重複・非昇順・datetime) を省き、split_layers の暗黙の整列/重複除去で通すと赤
        days = _days()
        cases = {
            "empty": [],
            "duplicate": days[:1] + days,
            "unsorted": [days[1], days[0]] + days[2:],
            "datetime": [dataclasses.replace(
                days[0], trading_date=datetime(2025, 1, 1, tzinfo=JST))] + days[1:],
        }
        for name, ds in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.call(days=ds)

    def test_invalid_capital_rejected(self):
        # 退行: capital_c2 に int/float/0/負/非有限/None を受けて系列を作ると赤
        for cap in (1000000, 1e6, Decimal("0"), Decimal("-1"),
                    Decimal("Infinity"), Decimal("NaN"), None):
            with self.subTest(cap=repr(cap)):
                with self.assertRaises(ValueError):
                    self.call(capital=cap)

    def test_trade_outside_train_rejected_without_value_repr(self):
        # 退行: IS-Train 営業日外 (Validation 日・days に無い日) のトレードを黙って捨てる/数える、または文言に日付の repr を出すと赤
        off_day = date(2025, 1, 15)
        for d in (VAL_DAY, off_day):
            with self.subTest(day=str(d)):
                with self.assertRaises(ValueError) as cm:
                    self.call(report=_report(trades=_base_trades() + [_trade(d, "1")]))
                self.assertNotIn(repr(d), str(cm.exception))
                self.assertNotIn(str(d), str(cm.exception))

    def test_invalid_trade_values_rejected(self):
        # 退行: sp6 と同じトレード検証 (net_pnl 有限 Decimal・qty 正 int・ReplayTrade 型・重複禁止) を通さずに系列を作ると赤
        t = _trade(TRAIN[4], "100")
        cases = {
            "net_float": dataclasses.replace(t, net_pnl=100.0),
            "net_nan": dataclasses.replace(t, net_pnl=Decimal("NaN")),
            "qty_zero": dataclasses.replace(t, qty=0),
            "qty_bool": dataclasses.replace(t, qty=True),
        }
        for name, bad in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.call(report=_report(trades=_base_trades() + [bad]))
        with self.subTest("duplicate"):
            with self.assertRaises(ValueError):
                self.call(report=_report(trades=_base_trades() + [t, t]))
        with self.subTest("not_replay_trade"):
            with self.assertRaises(ValueError):
                self.call(report=_report(trades=_base_trades() + [object()]))


# ---------------------------------------------------------------- outcome / 改竄拒否

class TestOutcome(unittest.TestCase):
    def call(self, report):
        return stage2_detail_from_report(report, _days(), capital_c2=CAP,
                                         futility_return_series=SERIES)

    def test_codes_decide_outcome(self):
        # 退行: validation_ok 単独以外を completed にする／死因コードを detail へ写さない／境界 (PF=1.25・曖昧比率=15%) の扱いが g1_runner とずれると赤
        cases = [
            (_lm(), ("validation_ok",), OUTCOME_COMPLETED),
            (_lm(pf="1.25", amb="0.15"), ("validation_ok",), OUTCOME_COMPLETED),
            (_lm(net="0"), ("validation_net_nonpositive",), OUTCOME_REJECTED),
            (_lm(pf="1.2"), ("validation_pf_below_1_25",), OUTCOME_REJECTED),
            (_lm(pf=None), ("validation_pf_below_1_25",), OUTCOME_REJECTED),
            (_lm(amb="0.16"), ("validation_ambiguous_ratio_over_15pct",),
             OUTCOME_REJECTED),
            (_lm(net="-5", pf="0.5", amb="0.2"),
             ("validation_net_nonpositive", "validation_pf_below_1_25",
              "validation_ambiguous_ratio_over_15pct"), OUTCOME_REJECTED),
        ]
        for vm, codes, want in cases:
            with self.subTest(codes=codes):
                outcome, sharpe, detail = self.call(_report(vm=vm, codes=codes))
                self.assertEqual(outcome, want)
                self.assertEqual(detail["validation_codes"], list(codes))
                self.assertEqual(sharpe, SHARPE)

    def test_tampered_codes_rejected(self):
        # 退行: 手作り report の validation_codes を再計算と照合せず、改竄された合格・不合格・型違いを通すと赤
        cases = {
            "fake_ok": _report(vm=_lm(net="0"), codes=("validation_ok",)),
            "fake_fail": _report(vm=_lm(), codes=("validation_net_nonpositive",)),
            "dropped_code": _report(vm=_lm(net="-5", pf="0.5"),
                                    codes=("validation_net_nonpositive",)),
            "list_not_tuple": _report(vm=_lm(), codes=["validation_ok"]),
            "metrics_not_layer_metrics": _report(
                vm=types.SimpleNamespace(**dataclasses.asdict(_lm()))),
        }
        for name, report in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.call(report)

    def test_non_stage2report_rejected(self):
        # 退行: Stage2Report 以外 (同形の名前空間・to_dict 辞書・None) をダックタイプで受けると赤
        r = _report()
        fakes = {
            "namespace": types.SimpleNamespace(
                train_result=r.train_result, train_metrics=r.train_metrics,
                validation_metrics=r.validation_metrics,
                validation_codes=r.validation_codes),
            "dict": r.to_dict(),
            "none": None,
        }
        for name, fake in fakes.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.call(fake)

    def test_outcome_from_detail_validates_fail_closed(self):
        # 退行: detail のキー過不足・型違い・basis 違い・validation_ok 併記などを検証せず outcome を返すと赤
        self.assertEqual(outcome_from_stage2_detail(_detail()), OUTCOME_COMPLETED)
        self.assertEqual(outcome_from_stage2_detail(_detail(
            validation_codes=["validation_net_nonpositive",
                              "validation_pf_below_1_25"])), OUTCOME_REJECTED)
        missing = _detail()
        del missing["sharpe_basis"]
        bad = {
            "missing_key": missing,
            "extra_key": _detail(sharpe="0.5"),
            "basis_other": _detail(sharpe_basis="daily_net_return"),
            "basis_none": _detail(sharpe_basis=None),
            "ok_combined": _detail(validation_codes=["validation_ok",
                                                     "validation_pf_below_1_25"]),
            "codes_empty": _detail(validation_codes=[]),
            "codes_tuple": _detail(validation_codes=("validation_ok",)),
            "codes_dup": _detail(validation_codes=["x", "x"]),
            "obs_one": _detail(sharpe_observations=1),
            "obs_bool": _detail(sharpe_observations=True),
            "obs_str": _detail(sharpe_observations="12"),
            "not_mapping": [("validation_codes", ["validation_ok"])],
        }
        for name, d in bad.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    outcome_from_stage2_detail(d)


# ---------------------------------------------------------------- record_stage2_result

class RecordCase(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)

    def tearDown(self):
        self._td.cleanup()

    def text(self):
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""

    def key(self, rule="r1", **over):
        k = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
                 evaluator_hash=EH, rule_spec_hash=rule, **ATTRS)
        k.update(over)
        return k

    def futility(self, rule="r1", series=SERIES, fd_days=12):
        # 合成の Stage 1.5 completed (futility_detail は days だけの合成値)
        return self.led.record("candidate_eval", stage=STAGE_FUTILITY,
                               outcome=OUTCOME_COMPLETED, return_series=series,
                               futility_detail={"days": fd_days},
                               **self.key(rule))

    def call(self, report=None, rule="r1", gate=GATE_OK, **over):
        return record_stage2_result(
            self.led, _report() if report is None else report, _days(),
            capital_c2=CAP, gate_result=gate, **self.key(rule, **over))

    def state(self, rule="r1"):
        return [s for s in self.led.trial_states(D)
                if s["rule_spec_hash"] == rule][0]


class TestRecordStage2Result(RecordCase):
    def test_records_once_with_key_attrs_and_no_leak(self):
        # 退行: 記録回数・stage 型 (int 2)・試行キー/三つ組/属性・counted=False・is_sharpe/outcome/detail が崩れる、または Validation 数値・明細・系列値が Stage 2 行に漏れると赤
        self.futility()
        before = self.text().splitlines()
        rec = self.call()
        after = self.text().splitlines()
        self.assertEqual(after[:-1], before)
        self.assertEqual(len(after), len(before) + 1)
        line = json.loads(after[-1])
        self.assertEqual(line, rec)
        self.assertIs(type(rec["stage"]), int)
        self.assertEqual(rec["stage"], 2)
        self.assertIs(rec["counted"], False)
        self.assertEqual(rec["kind"], "candidate_eval")
        for k, v in self.key().items():
            self.assertEqual(rec[k], v, k)
        self.assertEqual(rec["is_sharpe"], SHARPE)
        self.assertEqual(rec["outcome"], OUTCOME_COMPLETED)
        self.assertIsNone(rec["return_series"])
        # SP-13 L3 追随: 記録は gate_codes 付き4キー形式 (3キーは書けない)
        self.assertEqual(rec["stage2_detail"], _detail4())
        raw = after[-1]
        for mark in ("987654.321", "1.777777", "0.031415", "24680.1357",
                     "13579.2468", "456.789", "243.211", "100.5",
                     "0.000700", "0.000200"):
            self.assertNotIn(mark, raw, mark)
        st = self.state()
        self.assertEqual(st["stage_outcomes"],
                         {"1.5": OUTCOME_COMPLETED, "2": OUTCOME_COMPLETED})
        self.assertEqual(st["stage2_detail"], _detail4())

    def test_rejected_codes_recorded_as_rejected(self):
        # 退行: 死因コード付き report を completed で記録する、または rejected 時に is_sharpe/コードを落とすと赤
        self.futility("r2")
        rec = self.call(_report(vm=_lm(pf="1.2"),
                                codes=("validation_pf_below_1_25",)), rule="r2")
        self.assertEqual(rec["outcome"], OUTCOME_REJECTED)
        self.assertEqual(rec["is_sharpe"], SHARPE)
        self.assertEqual(rec["stage2_detail"],
                         _detail4(validation_codes=["validation_pf_below_1_25"]))

    def test_precondition_failures_leave_ledger_unchanged(self):
        # 退行: 1.5 系列なし・系列長≠futility days・試行なし・属性/digest 不一致のまま Stage 2 を記録すると赤
        self.futility("r_ok")
        self.futility("r_noseries", series=None)
        self.futility("r_days", fd_days=11)
        before = self.text()
        cases = {
            "no_series": dict(rule="r_noseries"),
            "days_mismatch": dict(rule="r_days"),
            "no_trial": dict(rule="r_absent"),
            "family": dict(rule="r_ok", strategy_family="vwap"),
            "candidate_id": dict(rule="r_ok", candidate_id="CAND9"),
            "exit_variant": dict(rule="r_ok", exit_variant="E9"),
            "candidate_id_none": dict(rule="r_ok", candidate_id=None),
            "aux_digest": dict(rule="r_ok", aux_dataset_digest=OTHER),
            "rolls_digest": dict(rule="r_ok", rolls_digest=OTHER),
        }
        for name, over in cases.items():
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.call(**over)
                self.assertEqual(self.text(), before)

    def test_conflicting_rerecord_refused_by_ledger(self):
        # 退行: 同じ試行へ食い違う Stage 2 結果 (completed 済みに rejected) を追記できる、または衝突を握りつぶして結果を返すと赤
        self.futility()
        self.call()
        before = self.text()
        # SP-14 ②: 記録後は段階確認 (1.5 completed でない) で台帳の衝突検査より
        # 先に止まる場合がある。ValueError と台帳不変の主張は弱めない
        with self.assertRaises(ValueError):
            self.call(_report(vm=_lm(net="0"),
                              codes=("validation_net_nonpositive",)))
        self.assertEqual(self.text(), before)

    def test_identical_rerecord_after_stage2_refused(self):
        # 退行: 記録後の同一引数再呼び出しが台帳の完全一致重複受理 (counted=False) に届いて行を追記・戻り値を返す、または段階確認が属性照合の後・digest 照合の前から外れると赤
        self.futility()
        self.call()
        before = self.text()
        with self.assertRaisesRegex(
                ValueError, r"^trial is not at stage 1\.5 completed; "
                            r"refusing stage 2 record$"):
            self.call()
        self.assertEqual(self.text(), before)
        # 属性照合は段階確認より先 (属性違いは属性の文言で止まる)
        with self.assertRaisesRegex(ValueError, "trial attributes"):
            self.call(strategy_family="vwap")
        # digest 照合は段階確認より後 (記録後の digest 違いも段階の文言で止まる)
        with self.assertRaisesRegex(ValueError, "not at stage 1.5 completed"):
            self.call(aux_dataset_digest=OTHER)
        self.assertEqual(self.text(), before)

    def test_rejected_futility_trial_refused_by_stage_check(self):
        # 退行: 1.5 rejected で止まった試行へ Stage 2 行を書こうとして段階確認を素通りすると赤
        self.led.record("candidate_eval", stage=STAGE_FUTILITY,
                        outcome=OUTCOME_REJECTED, return_series=SERIES,
                        futility_detail={"days": 12}, **self.key("r_rej"))
        before = self.text()
        with self.assertRaisesRegex(ValueError, "not at stage 1.5 completed"):
            self.call(rule="r_rej")
        self.assertEqual(self.text(), before)


# ---------------------------------------------------------------- 参照範囲 (AST)

class TestModuleBoundaries(unittest.TestCase):
    def setUp(self):
        self.tree = ast.parse(
            (SRC_PKG / "sp11_stage2_record.py").read_text(encoding="utf-8"))

    def test_does_not_reference_run_stage2(self):
        # 退行: 記録モジュールが run_stage2 を import・参照し、futility ゲートを経ない Stage 2 実行経路ができると赤
        for node in ast.walk(self.tree):
            names = []
            if isinstance(node, ast.Name):
                names.append(node.id)
            elif isinstance(node, ast.Attribute):
                names.append(node.attr)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                names.append(node.name)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                names += [a.name for a in node.names] + [a.asname for a in node.names]
            elif isinstance(node, ast.Constant):
                names.append(node.value)
            self.assertNotIn("run_stage2", names)

    def test_package_imports_are_relative_only(self):
        # 退行: パッケージ内を絶対 import (daytrade_bot.*) で参照し、sp10 の evaluator 閉包追跡が拒否/漏れる形になると赤
        relative = 0
        for node in ast.walk(self.tree):
            if isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    self.assertNotEqual((node.module or "").split(".")[0],
                                        "daytrade_bot")
                else:
                    self.assertEqual(node.level, 1)
                    relative += 1
            elif isinstance(node, ast.Import):
                for a in node.names:
                    self.assertNotEqual(a.name.split(".")[0], "daytrade_bot")
        self.assertGreater(relative, 0)


if __name__ == "__main__":
    unittest.main()
