"""EIN-3 ステップB: verify_replay_subuniverse_against_ein2 の単体テスト (合成データのみ)。

data/・実データは読まない。合成在庫・ビルド手順は test_ein3_official_day_input の
_build を、分足バーの形は test_replay の bar/range_bars/breakout を踏襲する
(JST tz-aware)。EIN-2 合成在庫の日足終値は 10010→1005, 10020→1015, 10030→1025。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ein2_evaluation_inputs import (  # noqa: E402
    _build_synthetic_inventory,
    _make_builder,
    _make_window,
)
from daytrade_bot.ein3_official_day_input import (  # noqa: E402
    build_official_day_input,
    verify_replay_subuniverse_against_ein2,
)
from daytrade_bot.ein4_digest_gate import EvaluationDigests  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DailySubuniverseDiagnostic,
    EngineConfig,
    G1MathConfig,
    LockedSizingParams,
    ReplayResult,
    run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
D1 = date(2024, 12, 10)
D2 = date(2024, 12, 11)
A, B, C = "10010", "10020", "10030"
PMAX = Decimal("5000")


# ------------------------------------------------------------ バー生成 (JST tz-aware)

def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def flat_bars(day: date) -> list[MinuteBar]:
    """_make_bars と同形の平坦バー (O=1000,H=1005,L=995,C=1002,16本) の tz-aware 版。"""
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1005"), low=Decimal("995"),
                      close=Decimal("1002"), volume=100)
            for i in range(16)]


def range_bars(day: date) -> list[MinuteBar]:
    """09:00-09:14 に H=1010/L=990/C=1000 → or_high=1010, stop=1000。"""
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100)
            for i in range(15)]


def breakout(day: date, hh: int = 9, mm: int = 15, close=1020,
             v: int = 200) -> MinuteBar:
    return bar(day, hh, mm, 1015, 1025, 1012, close, v)


def _bars_flat_only(_code, day):
    # 全銘柄・全日 (過去日含む) 平坦バー → トレードなし
    return flat_bars(day)


def _bars_intraday_exit(code, day):
    # D1 の A だけブレイク→09:16約定→15:20強制決済 (当日中に決済、持ち越しなし)
    if code == A and day == D1:
        return (range_bars(day)
                + [breakout(day), bar(day, 9, 16, 1021, 1024, 1015, 1020),
                   bar(day, 15, 20, 1040, 1042, 1038, 1040)])
    return flat_bars(day)


def _bars_carryover(code, day):
    # D1 の A: ブレイク→09:16約定、以降バーなし → EV-1 で翌営業日へ持ち越し。
    # D2 の A: 09:00 のバー1本で繰越決済
    if code == A and day == D1:
        return (range_bars(day)
                + [breakout(day), bar(day, 9, 16, 1021, 1024, 1015, 1020)])
    if code == A and day == D2:
        return [bar(day, 9, 0, 1005, 1008, 1002, 1005)]
    return flat_bars(day)


# ------------------------------------------------------------ EIN-2 → DayInput → replay

def _build_days(root, days, bars_fn, *, pmax=PMAX):
    """合成在庫1つから複数営業日の EIN-2 公式入力を作る (_build の手順を踏襲)。"""
    manifest = _build_synthetic_inventory(root)
    union = tuple(json.loads(
        (root / "data/pit_universe.json").read_text(encoding="utf-8")
    )["union_codes"])
    window = _make_window(union)
    builder = _make_builder(root, manifest, minute_window=window)
    inputs_seq = []
    with patch("daytrade_bot.evaluation_window.load_day",
               side_effect=lambda _c, code, d: bars_fn(code, d)):
        for day in days:
            inputs_seq.append(builder.build_day(
                day.isoformat(), minute_cache_dir=root, pmax=pmax,
                range_minutes=15, rvol_lookback_days=2))
    return inputs_seq, window


def _expected(inputs):
    return EvaluationDigests(
        dataset_digest=inputs.minute_dataset_digest,
        aux_dataset_digest=inputs.aux_dataset_digest,
        rolls_digest=inputs.rolls_digest,
    )


def _to_day_inputs(inputs_seq, window, root, bars_fn, *, pmax=PMAX):
    with patch("daytrade_bot.evaluation_window.load_day",
               side_effect=lambda _c, code, d: bars_fn(code, d)):
        return [build_official_day_input(
            inputs, window=window, cache_dir=root, pmax=pmax,
            expected_digests=_expected(inputs)) for inputs in inputs_seq]


def _replay(day_inputs, *, pmax=PMAX):
    return run_historical_replay(
        day_inputs,
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"), p_max=pmax),
        engine_cfg=EngineConfig(volume_participation_rate=None,
                                apply_ev1_guards=True))


def _run_pipeline(bars_fn):
    """EIN-2 公式入力 (D1, D2) → build_official_day_input → replay。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        inputs_seq, window = _build_days(root, (D1, D2), bars_fn)
        day_inputs = _to_day_inputs(inputs_seq, window, root, bars_fn)
        return _replay(day_inputs), inputs_seq


# ------------------------------------------------------------ 手組み ReplayResult

def _result(diagnostics) -> ReplayResult:
    return ReplayResult(
        trades=(), rejected_counts={}, events=(), subuniverse_shortage_days=(),
        eod_leak_days=(), ambiguous_ratio=Decimal("0"), net_profit=Decimal("0"),
        profit_factor=None, max_drawdown=Decimal("0"),
        subuniverse_diagnostics=tuple(diagnostics))


def _diag(inputs, *, selection=None, trading_date=None):
    return DailySubuniverseDiagnostic(
        trading_date=inputs.evaluation_day if trading_date is None else trading_date,
        selection=inputs.subuniverse if selection is None else selection,
        zero_bar_registered=())


class _HandBuiltBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        seq, _ = _build_days(cls.root, (D1, D2), _bars_flat_only)
        cls.inputs_seq = tuple(seq)
        cls.in1, cls.in2 = seq

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def good_result(self):
        return _result([_diag(self.in1), _diag(self.in2)])


class TestVerifyPasses(_HandBuiltBase):
    def test_hand_built_matching_result_passes(self):
        # 退行: 一致している日付列・selection を誤拒否する、または None 以外を返すと赤
        self.assertEqual(self.in1.evaluation_day, D1)
        self.assertEqual(self.in2.evaluation_day, D2)
        self.assertIsNone(verify_replay_subuniverse_against_ein2(
            self.good_result(), self.inputs_seq))
        # list でも受理する (Sequence であれば型は問わない)
        self.assertIsNone(verify_replay_subuniverse_against_ein2(
            self.good_result(), list(self.inputs_seq)))


class TestVerifyWithRealReplay(unittest.TestCase):
    def test_no_carryover_no_false_alarm(self):
        # 退行: 持ち越しのない複数日 replay (トレードなし／当日決済トレード) で誤警報を出すと赤
        for name, bars_fn, n_trades in (
            ("flat_only", _bars_flat_only, 0),
            ("intraday_exit", _bars_intraday_exit, 1),
        ):
            with self.subTest(case=name):
                res, inputs_seq = _run_pipeline(bars_fn)
                self.assertEqual(res.limit_down_carryover_count, 0)
                self.assertEqual(res.eod_leak_days, ())
                self.assertEqual(len(res.trades), n_trades)
                for t in res.trades:
                    self.assertEqual(t.trading_date, D1)
                self.assertEqual(len(res.subuniverse_diagnostics), 2)
                self.assertIsNone(
                    verify_replay_subuniverse_against_ein2(res, inputs_seq))

    def test_ev1_carryover_next_day_detected(self):
        # 退行: EV-1 持ち越しで replay 側 close_only が非空になった翌日の EIN-2 との食い違いを見逃すと赤
        res, inputs_seq = _run_pipeline(_bars_carryover)
        self.assertGreaterEqual(res.limit_down_carryover_count, 1)
        self.assertEqual(res.subuniverse_diagnostics[1].selection.close_only, (A,))
        self.assertEqual(inputs_seq[1].subuniverse.close_only, ())
        with self.assertRaises(ValueError) as cm:
            verify_replay_subuniverse_against_ein2(res, inputs_seq)
        msg = str(cm.exception)
        self.assertIn(D2.isoformat(), msg)
        self.assertIn("close_only", msg)
        self.assertNotIn(D1.isoformat(), msg)
        self.assertNotIn("1005", msg)  # 価格等の数値は出さない


class TestVerifyFailClosed(_HandBuiltBase):
    def _reject(self, result, inputs_seq, pattern):
        with self.assertRaisesRegex(ValueError, pattern):
            verify_replay_subuniverse_against_ein2(result, inputs_seq)

    def test_single_selection_field_tamper_rejected(self):
        # 退行: selection 6欄のどれか1欄の照合漏れ (欄単位の比較抜け) で赤
        tamper = {
            "close_only": (C,),
            "new_codes": (A, B),
            "eligible_before_cap": (A,),
            "capped_out": (C,),
            "pmax_missing_close": (B,),
            "pmax_excluded": (A,),
        }
        for name, value in tamper.items():
            with self.subTest(field=name):
                self.assertNotEqual(getattr(self.in2.subuniverse, name), value)
                bad_sel = replace(self.in2.subuniverse, **{name: value})
                result = _result([_diag(self.in1),
                                  _diag(self.in2, selection=bad_sel)])
                with self.assertRaises(ValueError) as cm:
                    verify_replay_subuniverse_against_ein2(
                        result, self.inputs_seq)
                msg = str(cm.exception)
                self.assertIn(D2.isoformat(), msg)
                self.assertIn(name, msg)
                for other in (f for f in tamper if f != name):
                    self.assertNotIn(other, msg)  # 該当欄だけを名指しする

    def test_non_selection_type_rejected(self):
        # 退行: selection の型検査を落とし、欄が同値な別型オブジェクトを通すと赤
        fake = {f: getattr(self.in1.subuniverse, f) for f in (
            "close_only", "new_codes", "eligible_before_cap", "capped_out",
            "pmax_missing_close", "pmax_excluded")}
        result = _result([_diag(self.in1, selection=fake), _diag(self.in2)])
        self._reject(result, self.inputs_seq, "SubuniverseSelection")

    def test_diagnostics_count_mismatch_rejected(self):
        # 退行: diagnostics の件数不足・過剰 (zip による黙った切り詰め) を通すと赤
        self._reject(_result([_diag(self.in1)]), self.inputs_seq, "length")
        self._reject(_result([_diag(self.in1), _diag(self.in2),
                              _diag(self.in2)]), self.inputs_seq, "length")
        self._reject(_result([]), self.inputs_seq, "length")

    def test_date_order_swap_rejected(self):
        # 退行: 日付列の順序不一致 (inputs 側の非昇順・diagnostics 側の入れ替え) を通すと赤
        swapped_result = _result([_diag(self.in2), _diag(self.in1)])
        self._reject(swapped_result, (self.in2, self.in1), "strictly increasing")
        self._reject(swapped_result, self.inputs_seq, "trading_date mismatch")
        self._reject(_result([_diag(self.in1), _diag(self.in1)]),
                     (self.in1, self.in1), "strictly increasing")
        # 日付だけ書き換えた diagnostics (selection は一致) も拒否
        self._reject(_result([_diag(self.in1),
                              _diag(self.in2, trading_date=date(2024, 12, 12))]),
                     self.inputs_seq, "trading_date mismatch")

    def test_raw_dict_in_inputs_seq_rejected(self):
        # 退行: require_official_evaluation_inputs を外して生 dict 等の非公式入力を通すと赤
        raw = {"evaluation_day": D2, "subuniverse": self.in2.subuniverse}
        self._reject(self.good_result(), (self.in1, raw), "official")
        self._reject(self.good_result(), [self.in1, None], "official")

    def test_non_replay_result_rejected(self):
        # 退行: ReplayResult 型検査を落とし、diagnostics 属性を持つ任意オブジェクトを通すと赤
        class Fake:
            subuniverse_diagnostics = (None, None)

        for bad in (Fake(), {"subuniverse_diagnostics": ()}, None):
            with self.subTest(bad=type(bad).__name__):
                self._reject(bad, self.inputs_seq, "ReplayResult")

    def test_empty_or_non_sequence_inputs_rejected(self):
        # 退行: 空の inputs_seq を「照合対象なし=合格」として通す、または str/Mapping を受理すると赤
        self._reject(_result([]), (), "empty")
        self._reject(_result([]), [], "empty")
        self._reject(self.good_result(), "2024-12-10", "sequence")
        self._reject(self.good_result(), {D1: self.in1}, "sequence")
        self._reject(self.good_result(), iter(self.inputs_seq), "sequence")

    def test_non_diagnostic_entry_rejected(self):
        # 退行: diagnostics 要素の型検査を落とし、DailySubuniverseDiagnostic 以外を通すと赤
        result = _result([_diag(self.in1), (D2, self.in2.subuniverse)])
        self._reject(result, self.inputs_seq, "DailySubuniverseDiagnostic")


class TestNoCa1Dependency(unittest.TestCase):
    def test_module_does_not_import_ca1(self):
        # 退行: 本体モジュールが ca1_causal_audit を import すると赤
        src = (ROOT / "src/daytrade_bot/ein3_official_day_input.py").read_text(
            encoding="utf-8")
        self.assertNotIn("import ca1_causal_audit", src)
        self.assertNotIn("from .ca1_causal_audit", src)
        self.assertNotIn("from daytrade_bot.ca1_causal_audit", src)


if __name__ == "__main__":
    unittest.main()
