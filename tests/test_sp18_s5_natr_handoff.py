"""SP-18 S5: EIN-3 から DayInput へ NATR 表を受け渡し、鍵の完全性を検証する (合成データのみ)。

data/・実データは読まない。アダプタ側の合成在庫・EIN-2 ビルドは
test_ein3_official_day_input の _build を、ランナー側は
test_ein3_official_runner の _RunnerBase / バー生成を流用する。
NATR 表の値は合成の固定値 (build_natr_table は呼ばない。鍵と値型の受け渡しだけを見る)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ein3_official_day_input import (  # noqa: E402
    _build,
    _default_bars,
    _expected,
)
from test_ein3_official_runner import (  # noqa: E402
    D1,
    D2,
    LOCKED,
    MATH_CFG,
    PMAX,
    _bars_intraday_exit,
    _patch_load_day,
    _RunnerBase,
    formal_engine_cfg,
    runner,
)
from daytrade_bot.ein3_official_day_input import build_official_day_input  # noqa: E402
from daytrade_bot.replay import DayInput, ReplayResult  # noqa: E402


def _call_adapter(inputs, window, cache_dir, *, natr_table=None, use_default=False,
                  bars_fn=_default_bars, patch_io=True):
    """build_official_day_input を分足スパイ付きで呼ぶ。返り値 (結果 or ValueError, 読込記録)。"""
    calls: list[tuple[str, date]] = []

    def spy(_cache, code, d):
        calls.append((code, d))
        return bars_fn(code, d)

    kwargs = dict(window=window, cache_dir=cache_dir, pmax=PMAX,
                  expected_digests=_expected(inputs))
    if not use_default:
        kwargs["natr_table"] = natr_table
    try:
        if patch_io:
            with patch("daytrade_bot.evaluation_window.load_day", side_effect=spy):
                return build_official_day_input(inputs, **kwargs), calls
        return build_official_day_input(inputs, **kwargs), calls
    except ValueError as exc:
        return exc, calls


def _table(new_codes, *, none_code=None):
    """new_codes 全銘柄の合成 NATR 表 (none_code だけ None=履歴不足)。"""
    return {
        code: (None if code == none_code else Decimal(i + 1) / Decimal(100))
        for i, code in enumerate(new_codes)
    }


class _AdapterBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.inputs, cls.window = _build(cls.root)
        cls.new_codes = tuple(cls.inputs.subuniverse.new_codes)
        assert len(cls.new_codes) >= 2, cls.new_codes  # 欠落/余分テストの前提

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def assertRejectedBeforeIo(self, result, calls, pattern="natr_table"):
        self.assertIsInstance(result, ValueError, f"not rejected: {result!r}")
        self.assertRegex(str(result), pattern)
        self.assertEqual(calls, [], "minute file accessed before NATR validation")


# ------------------------------------------------------------ アダプタ正常系

class TestAdapterHandoff(_AdapterBase):
    def test_table_passed_to_dayinput(self):
        # 退行: natr_table を DayInput.natr_by_code へ渡し忘れる・中身を変えて渡すと赤
        table = _table(self.new_codes)
        day, _ = _call_adapter(self.inputs, self.window, self.root, natr_table=table)
        self.assertIsInstance(day, DayInput)
        self.assertEqual(dict(day.natr_by_code), table)
        self.assertIsNot(day.natr_by_code, table)  # 呼び出し側の表と別物 (dict 複製)

    def test_table_with_none_values_passes(self):
        # 退行: 履歴不足の明示値 None を不正値として誤拒否すると赤
        table = _table(self.new_codes, none_code=self.new_codes[0])
        day, _ = _call_adapter(self.inputs, self.window, self.root, natr_table=table)
        self.assertIsInstance(day, DayInput)
        self.assertIsNone(day.natr_by_code[self.new_codes[0]])
        self.assertEqual(dict(day.natr_by_code), table)

    def test_zero_natr_passes(self):
        # 退行: 非負の境界値 0 を負値扱いで誤拒否すると赤
        table = {c: Decimal("0") for c in self.new_codes}
        day, _ = _call_adapter(self.inputs, self.window, self.root, natr_table=table)
        self.assertIsInstance(day, DayInput)
        self.assertEqual(dict(day.natr_by_code), table)

    def test_unspecified_keeps_legacy_behaviour(self):
        # 退行: natr_table 未指定・None 指定で natr_by_code が空でなくなる、または他欄が従来と変わると赤
        legacy, _ = _call_adapter(self.inputs, self.window, self.root, use_default=True)
        explicit_none, _ = _call_adapter(self.inputs, self.window, self.root,
                                         natr_table=None)
        with_table, _ = _call_adapter(self.inputs, self.window, self.root,
                                      natr_table=_table(self.new_codes))
        for day in (legacy, explicit_none, with_table):
            self.assertIsInstance(day, DayInput)
        self.assertEqual(dict(legacy.natr_by_code), {})
        self.assertEqual(legacy, explicit_none)
        # 表の有無で natr_by_code 以外の欄は変わらない
        for name in ("trading_date", "bars_by_code", "prev_closes", "topix500_codes",
                     "sector_map", "rvol_by_code", "adj_factors", "ranked_codes"):
            self.assertEqual(getattr(legacy, name), getattr(with_table, name), name)


# ------------------------------------------------------------ アダプタ fail-closed

class TestAdapterFailClosed(_AdapterBase):
    def test_missing_key_rejected(self):
        # 退行: new_codes の一部が欠けた表を通し、欠落銘柄が replay で黙って NATR 無し扱いになると赤
        table = _table(self.new_codes)
        dropped = self.new_codes[-1]
        del table[dropped]
        res, calls = _call_adapter(self.inputs, self.window, self.root, natr_table=table)
        self.assertRejectedBeforeIo(res, calls, "missing")
        self.assertIn(dropped, str(res))

    def test_extra_key_rejected(self):
        # 退行: new_codes 外の余分キー (窓外・capped_out 等) を含む表を通すと赤
        extra = "99990"
        self.assertNotIn(extra, self.new_codes)
        table = {**_table(self.new_codes), extra: Decimal("0.03")}
        res, calls = _call_adapter(self.inputs, self.window, self.root, natr_table=table)
        self.assertRejectedBeforeIo(res, calls, "extra")
        self.assertIn(extra, str(res))
        self.assertNotIn("0.03", str(res))  # 数値は出さない

    def test_four_char_code_key_rejected(self):
        # 退行: 4文字コードキー (5↔4 変換の混入) を5文字正準検証なしで受けると赤
        table = _table(self.new_codes)
        first = self.new_codes[0]
        table[first[:4]] = table.pop(first)
        res, calls = _call_adapter(self.inputs, self.window, self.root, natr_table=table)
        self.assertRejectedBeforeIo(res, calls, "natr_table key")

    def test_bad_values_rejected(self):
        # 退行: float・bool・NaN・±inf・負値のどれかを値型検査で素通しすると赤
        bad_values = {
            "float": 0.02,
            "bool_true": True,
            "bool_false": False,
            "nan": Decimal("NaN"),
            "snan": Decimal("sNaN"),
            "inf": Decimal("Infinity"),
            "neg_inf": Decimal("-Infinity"),
            "negative": Decimal("-0.01"),
            "int": 1,
            "str": "0.02",
        }
        target = self.new_codes[0]
        for name, bad in bad_values.items():
            with self.subTest(value=name):
                table = {**_table(self.new_codes), target: bad}
                res, calls = _call_adapter(self.inputs, self.window, self.root,
                                           natr_table=table)
                self.assertRejectedBeforeIo(res, calls, f"natr_table\\[{target}\\]")

    def test_non_mapping_rejected(self):
        # 退行: Mapping でない表 (列・文字列・bytes) を受けて dict() 変換等で通すと赤
        pairs = list(_table(self.new_codes).items())
        for name, bad in (("list_of_pairs", pairs), ("tuple_of_pairs", tuple(pairs)),
                          ("str", "10010"), ("bytes", b"10010"),
                          ("set", set(self.new_codes)), ("int", 0)):
            with self.subTest(case=name):
                res, calls = _call_adapter(self.inputs, self.window, self.root,
                                           natr_table=bad)
                self.assertRejectedBeforeIo(res, calls, "natr_table must be a mapping")

    def test_key_validation_precedes_file_access(self):
        # 退行: NATR 鍵検証を分足読込 (load_evaluation_day) の後ろへ移し、存在しない cache_dir でファイル系エラーが先に出ると赤
        missing_dir = self.root / "no_such_cache_dir_sp18_s5"
        self.assertFalse(missing_dir.exists())
        table = _table(self.new_codes)
        del table[self.new_codes[0]]
        # load_day を差し替えず実ファイル経路のまま呼ぶ
        res, _ = _call_adapter(self.inputs, self.window, missing_dir,
                               natr_table=table, patch_io=False)
        self.assertIsInstance(res, ValueError, f"not rejected: {res!r}")
        self.assertNotIsInstance(res, FileNotFoundError)
        self.assertRegex(str(res), "natr_table keys must equal new_codes")


# ------------------------------------------------------------ ランナー

def _tables_for(inputs_seq):
    """各日の new_codes に合わせた合成 NATR 表 (各日先頭銘柄は None)。"""
    out = {}
    for inputs in inputs_seq:
        codes = tuple(inputs.subuniverse.new_codes)
        out[inputs.evaluation_day] = _table(codes, none_code=codes[0] if codes else None)
    return out


class TestRunnerHandoff(_RunnerBase):
    def _run(self, inputs_seq, window, expected, bars_fn, natr_tables_by_date):
        with _patch_load_day(bars_fn):
            return runner.run_official_replay(
                inputs_seq, window=window, cache_dir=self.root, pmax=PMAX,
                expected_digests=expected, engine_cfg=formal_engine_cfg(),
                math_cfg=MATH_CFG, locked=LOCKED,
                natr_tables_by_date=natr_tables_by_date)

    def test_tables_reach_replay_and_do_not_change_results(self):
        # 退行: 各日の表が DayInput へ届かない・日付を取り違える、または表を渡すだけで NATR フィルターが効いて結果が変わると赤
        inputs_seq, window, expected = self.prepare(_bars_intraday_exit)
        tables = _tables_for(inputs_seq)
        self.assertEqual(set(tables), {D1, D2})
        with patch.object(runner, "verify_replay_subuniverse_against_ein2",
                          wraps=runner.verify_replay_subuniverse_against_ein2) as vf, \
                patch.object(runner, "run_historical_replay",
                             wraps=runner.run_historical_replay) as rh:
            with_tables = self._run(inputs_seq, window, expected,
                                    _bars_intraday_exit, tables)
        vf.assert_called_once()  # ステップB 事後照合まで完走
        rh.assert_called_once()
        day_inputs = rh.call_args.args[0]
        self.assertEqual([d.trading_date for d in day_inputs], [D1, D2])
        for day in day_inputs:
            self.assertEqual(dict(day.natr_by_code), tables[day.trading_date])

        without = self._run(inputs_seq, window, expected, _bars_intraday_exit, None)
        self.assertIsInstance(with_tables, ReplayResult)
        self.assertIsInstance(without, ReplayResult)
        self.assertEqual(with_tables.trades, without.trades)
        self.assertEqual(with_tables.subuniverse_diagnostics,
                         without.subuniverse_diagnostics)
        self.assertEqual(len(with_tables.subuniverse_diagnostics), 2)

    def test_without_tables_natr_by_code_empty(self):
        # 退行: natr_tables_by_date 未指定時に DayInput.natr_by_code へ何かが入る (従来挙動からのずれ) と赤
        inputs_seq, window, expected = self.prepare(_bars_intraday_exit)
        with patch.object(runner, "run_historical_replay",
                          wraps=runner.run_historical_replay) as rh:
            self.run_official(inputs_seq, window, expected, _bars_intraday_exit)
        for day in rh.call_args.args[0]:
            self.assertEqual(dict(day.natr_by_code), {})


class TestRunnerFailClosed(_RunnerBase):
    def test_date_key_mismatch_rejected_before_replay(self):
        # 退行: 日付の欠落・余分・非 date キー・非 Mapping を通して DayInput 化／replay へ進むと赤
        inputs_seq, window, expected = self.prepare(_bars_intraday_exit)
        tables = _tables_for(inputs_seq)
        extra_day = date(2024, 12, 12)
        cases = (
            ("missing_day", {D1: tables[D1]}, "missing"),
            ("extra_day", {**tables, extra_day: tables[D2]}, "extra"),
            ("empty", {}, "missing"),
            ("iso_str_keys", {d.isoformat(): t for d, t in tables.items()},
             "key must be a date"),
            ("list", list(tables.values()), "must be a mapping"),
        )
        for name, bad, pattern in cases:
            with self.subTest(case=name):
                with patch.object(runner, "run_historical_replay") as rh, \
                        patch.object(runner, "build_official_day_input") as bo, \
                        patch("daytrade_bot.evaluation_window.load_day") as ld:
                    with self.assertRaisesRegex(ValueError, pattern):
                        runner.run_official_replay(
                            inputs_seq, window=window, cache_dir=self.root,
                            pmax=PMAX, expected_digests=expected,
                            engine_cfg=formal_engine_cfg(),
                            math_cfg=MATH_CFG, locked=LOCKED,
                            natr_tables_by_date=bad)
                rh.assert_not_called()
                bo.assert_not_called()
                ld.assert_not_called()

    def test_bad_day_table_rejected_by_adapter_before_replay(self):
        # 退行: ランナーが当日の表をアダプタへ渡し忘れ、日付は揃っていても銘柄キー欠落の表で replay へ進むと赤
        inputs_seq, window, expected = self.prepare(_bars_intraday_exit)
        tables = _tables_for(inputs_seq)
        broken = dict(tables[D2])
        broken.pop(next(iter(broken)))
        tables[D2] = broken
        with patch.object(runner, "run_historical_replay") as rh:
            with self.assertRaisesRegex(ValueError, "natr_table keys must equal"):
                self._call_with(inputs_seq, window, expected, tables)
        rh.assert_not_called()

    def _call_with(self, inputs_seq, window, expected, tables):
        with _patch_load_day(_bars_intraday_exit):
            return runner.run_official_replay(
                inputs_seq, window=window, cache_dir=self.root, pmax=PMAX,
                expected_digests=expected, engine_cfg=formal_engine_cfg(),
                math_cfg=MATH_CFG, locked=LOCKED, natr_tables_by_date=tables)


if __name__ == "__main__":
    unittest.main()
