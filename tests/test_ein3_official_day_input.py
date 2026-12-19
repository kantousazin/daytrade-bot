"""EIN-3 ステップA: build_official_day_input の単体テスト (合成データのみ)。

data/・実データは読まない。合成在庫とバー生成は EIN-2 テストのヘルパーを、
ビルド手順は CA-1 S4 テストの合成ビルダーを踏襲する。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ein2_evaluation_inputs import (  # noqa: E402
    _TRADING_DAYS,
    _TRADING_DAYS_ISO,
    _build_synthetic_inventory,
    _make_bars,
    _make_builder,
    _make_window,
)
from daytrade_bot.ein3_official_day_input import (  # noqa: E402
    build_official_day_input,
)
from daytrade_bot.ein4_digest_gate import (  # noqa: E402
    DIGEST_FIELDS,
    EvaluationDigests,
)
from daytrade_bot.replay import DayInput  # noqa: E402

D = date(2024, 12, 10)
A, B, C = "10010", "10020", "10030"
PMAX = Decimal("5000")
CODES_46 = tuple(f"{1001 + i:04d}0" for i in range(46))


def _default_bars(code, day):
    # C は当日0バー (U ではない通常の新規枠銘柄の0バー日)
    if code == C and day == D:
        return ()
    return _make_bars(day)


def _all_bars(_code, day):
    return _make_bars(day)


def _build(root, *, day=D, bars_fn=_default_bars, pmax=PMAX,
           rvol_lookback_days=2, carryover_codes=(), **inventory_kwargs):
    """合成在庫→EIN-2公式入力。返り値 (inputs, window)。window は builder と同一内容。"""
    manifest = _build_synthetic_inventory(root, **inventory_kwargs)
    union = tuple(json.loads(
        (root / "data/pit_universe.json").read_text(encoding="utf-8")
    )["union_codes"])
    window = _make_window(union)
    builder = _make_builder(root, manifest, minute_window=window)
    with patch("daytrade_bot.evaluation_window.load_day",
               side_effect=lambda _c, code, d: bars_fn(code, d)):
        inputs = builder.build_day(
            day.isoformat(), minute_cache_dir=root, pmax=pmax,
            range_minutes=15, rvol_lookback_days=rvol_lookback_days,
            carryover_codes=carryover_codes)
    return inputs, window


def _expected(inputs):
    return EvaluationDigests(
        dataset_digest=inputs.minute_dataset_digest,
        aux_dataset_digest=inputs.aux_dataset_digest,
        rolls_digest=inputs.rolls_digest,
    )


def _call(inputs, window, root, *, bars_fn=_default_bars, pmax=PMAX,
          expected=None):
    """build_official_day_input を分足スパイ付きで呼ぶ。返り値 (結果 or 例外, 読込記録)。"""
    calls: list[tuple[str, date]] = []

    def spy(_cache, code, d):
        calls.append((code, d))
        return bars_fn(code, d)

    if expected is None:
        expected = _expected(inputs)
    with patch("daytrade_bot.evaluation_window.load_day", side_effect=spy):
        try:
            out = build_official_day_input(
                inputs, window=window, cache_dir=root, pmax=pmax,
                expected_digests=expected)
        except ValueError as exc:
            return exc, calls
    return out, calls


def _inject(inputs, **fields):
    """凍結 dataclass を検証後に改ざんした複製 (ビルダー経由では作れない欠陥の注入)。"""
    copy = replace(inputs)
    for name, value in fields.items():
        object.__setattr__(copy, name, value)
    return copy


class _Base(unittest.TestCase):
    def assertRejectedBeforeIo(self, result, calls, pattern):
        self.assertIsInstance(result, ValueError, f"not rejected: {result!r}")
        self.assertRegex(str(result), pattern)
        self.assertEqual(calls, [], "minute file accessed before validation")


class TestOfficialDayInputPasses(_Base):
    def test_surplus_keys_pass_and_s4_audit_agrees(self):
        # 退行: prev_closes/sector_map/topix500 の R 外余剰キーを「キー集合一致」で誤拒否するか、S4 照合と食い違う DayInput を組むと赤
        from daytrade_bot.ca1_causal_audit import audit_dayinput_against_ein2
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs, window = _build(root, codes_roll1=(A, B),
                                    codes_roll2=(A, B, C))
            self.assertEqual(inputs.subuniverse.registered, (A, B))
            self.assertIn(C, inputs.prev_closes)  # 和集合由来の余剰キー
            day, _ = _call(inputs, window, root)
            self.assertIsInstance(day, DayInput)
            self.assertIn(C, day.prev_closes)
            audit_dayinput_against_ein2(day, inputs)  # S4 照合はテスト側だけ
            extra = _inject(
                inputs,
                sector_map={**inputs.sector_map, C: "6050"},
                topix500={**inputs.topix500, C: False},
            )
            day2, _ = _call(extra, window, root)
            self.assertIsInstance(day2, DayInput)

    def test_46_codes_capped_out_not_loaded(self):
        # 退行: 46位 capped_out を DayInput の分足へ混入する、または45枠の順序が崩れると赤
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day12 = date(2024, 12, 12)
            inputs, window = _build(root, day=day12, bars_fn=_all_bars,
                                    pmax=Decimal("50000"),
                                    codes_roll1=CODES_46, codes_roll2=CODES_46)
            self.assertEqual(inputs.subuniverse.capped_out, (CODES_46[45],))
            day, calls = _call(inputs, window, root, bars_fn=_all_bars,
                               pmax=Decimal("50000"))
            self.assertIsInstance(day, DayInput)
            self.assertEqual(tuple(day.bars_by_code), CODES_46[:45])
            self.assertNotIn(CODES_46[45], day.bars_by_code)
            self.assertEqual([c for c, _ in calls], list(CODES_46[:45]))

    def test_untradable_with_zero_bars_passes(self):
        # 退行: 当日0本の U 銘柄を誤拒否する、または U に adj を補完すると赤
        u = B
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day12 = date(2024, 12, 12)

            def bars(code, d):
                return () if (code == u and d == day12) else _make_bars(d)

            inputs, window = _build(
                root, day=day12, bars_fn=bars,
                codes_roll1=(A, B, C), codes_roll2=(A, C),
                daily_absent={d: {u} for d in _TRADING_DAYS_ISO
                              if d >= "2024-12-12"},
                master_absent={"2024-12-13": {u}},
            )
            self.assertEqual(inputs.untradable_adj_absent_codes, (u,))
            day, _ = _call(inputs, window, root, bars_fn=bars)
            self.assertIsInstance(day, DayInput)
            self.assertEqual(day.bars_by_code[u], [])
            self.assertNotIn(u, day.adj_factors)
            self.assertIsNone(day.rvol_by_code[u])

    def test_rvol_all_none_passes(self):
        # 退行: ウォームアップ不足で正当に全 None の RVOL を値型違反として誤拒否すると赤
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day3 = date(2024, 12, 3)
            inputs, window = _build(root, day=day3, bars_fn=_all_bars)
            self.assertTrue(inputs.rvol)
            self.assertTrue(all(v is None for v in inputs.rvol.values()))
            day, _ = _call(inputs, window, root, bars_fn=_all_bars)
            self.assertIsInstance(day, DayInput)
            self.assertEqual(dict(day.rvol_by_code), dict(inputs.rvol))

    def test_zero_bar_new_code_passes_with_empty_list(self):
        # 退行: U でない新規枠銘柄の0バー日を拒否する、またはキーごと落とすと赤
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs, window = _build(root)
            self.assertIn(C, inputs.subuniverse.new_codes)
            self.assertNotIn(C, inputs.untradable_adj_absent_codes)
            day, _ = _call(inputs, window, root)
            self.assertIsInstance(day, DayInput)
            self.assertEqual(day.bars_by_code[C], [])

    def test_dayinput_fields_match_inputs(self):
        # 退行: DayInput の各欄 (日付・前日終値・業種・TOPIX500・RVOL・Adj・ranked・分足順) が EIN-2 入力とずれると赤
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs, window = _build(root)
            day, calls = _call(inputs, window, root)
            self.assertIsInstance(day, DayInput)
            self.assertEqual(day.trading_date, D)
            self.assertEqual(dict(day.prev_closes), dict(inputs.prev_closes))
            self.assertEqual(day.topix500_codes, inputs.topix500_codes)
            self.assertEqual(dict(day.sector_map), dict(inputs.sector_map))
            self.assertEqual(dict(day.rvol_by_code), dict(inputs.rvol))
            self.assertEqual(dict(day.adj_factors), dict(inputs.adj_factors))
            self.assertEqual(day.ranked_codes, inputs.ranked_codes)
            self.assertIsNotNone(day.ranked_codes)
            new = inputs.subuniverse.new_codes
            self.assertEqual(tuple(day.bars_by_code), new)
            self.assertEqual(calls, [(c, D) for c in new])
            for c in new:
                self.assertEqual(day.bars_by_code[c], list(_default_bars(c, D)))
            for name in ("prev_closes", "sector_map", "rvol_by_code",
                         "adj_factors"):
                self.assertIsInstance(getattr(day, name), dict)


class TestOfficialDayInputFailClosed(_Base):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        cls.root = Path(cls._tmp.name)
        cls.inputs, cls.window = _build(cls.root)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def _reject(self, inputs=None, *, window=None, pmax=PMAX, expected=None,
                pattern):
        result, calls = _call(
            self.inputs if inputs is None else inputs,
            self.window if window is None else window,
            self.root, pmax=pmax, expected=expected)
        self.assertRejectedBeforeIo(result, calls, pattern)

    def test_non_official_inputs_rejected(self):
        # 退行: require_official_evaluation_inputs を外して生 dict や任意オブジェクトを通すと赤
        for bad in ({"evaluation_day": D}, object(), None):
            with self.subTest(bad=type(bad).__name__):
                result, calls = _call(bad, self.window, self.root,
                                      expected=_expected(self.inputs))
                self.assertRejectedBeforeIo(result, calls, "official")

    def test_window_type_and_digest_mismatch_rejected(self):
        # 退行: 別データセットの窓 (dataset_digest 不一致) や窓以外の型で組み立てを通すと赤
        self._reject(window=replace(self.window, dataset_digest="b" * 64),
                     pattern="window.dataset_digest")
        self._reject(window=self.window.as_dict(), pattern="EvaluationWindow")

    def test_expected_digests_each_field_mismatch_rejected(self):
        # 退行: digest 三つ組 (分足・補助・ロール) のどれか1欄の照合漏れ、または型検査漏れで赤
        good = _expected(self.inputs)
        for name in DIGEST_FIELDS:
            with self.subTest(field=name):
                self._reject(expected=replace(good, **{name: "c" * 64}),
                             pattern=name)
        self._reject(expected=good.record_fields(),
                     pattern="EvaluationDigests")

    def test_evaluation_day_outside_window_rejected(self):
        # 退行: evaluation_day ∈ window.days の検査を落とし窓外日の分足読込へ進むと赤
        days = tuple(d for d in _TRADING_DAYS if d != D)
        self._reject(window=_make_window(self.window.codes, days),
                     pattern="outside evaluation window")

    def test_close_only_declared_passes(self):
        # 退行: ステップEで受理すべき宣言済み持ち越し (close_only) を拒否する、または持ち越し銘柄の分足を読まないと赤
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inputs, window = _build(root, codes_roll1=(A, B),
                                    codes_roll2=(A, B, C),
                                    carryover_codes=(C,))
            self.assertEqual(inputs.subuniverse.close_only, (C,))
            day, calls = _call(inputs, window, root)
            self.assertIsInstance(day, DayInput)
            registered = inputs.subuniverse.registered
            self.assertEqual(registered, (C, A, B))
            self.assertEqual(tuple(day.bars_by_code), registered)
            self.assertEqual([c for c, _ in calls], list(registered))
            self.assertEqual(day.untradable_codes, ())

    def test_close_only_untradable_with_master_fallback_passes(self):
        # 退行: 旧マスタ出所付きの持ち越し (当日AdjFactor欠落=U) を拒否する、または U なのに adj を補完すると赤
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day16 = date(2024, 12, 16)

            def bars(code, d):
                return () if (code == C and d == day16) else _make_bars(d)

            inputs, window = _build(
                root, day=day16, bars_fn=bars,
                codes_roll1=(A, B, C), codes_roll2=(A, B),
                daily_absent={d: {C} for d in _TRADING_DAYS_ISO
                              if d >= "2024-12-16"},
                master_absent={"2024-12-13": {C}},
                carryover_codes=(C,),
            )
            self.assertEqual(inputs.subuniverse.close_only, (C,))
            self.assertEqual(inputs.untradable_adj_absent_codes, (C,))
            self.assertEqual(
                dict(inputs.carryover_master_fallback_asof),
                {C: date(2024, 12, 2)})
            day, _ = _call(inputs, window, root, bars_fn=bars)
            self.assertIsInstance(day, DayInput)
            self.assertEqual(day.bars_by_code[C], [])
            self.assertNotIn(C, day.adj_factors)
            self.assertNotIn(C, day.rvol_by_code)
            self.assertEqual(day.untradable_codes, (C,))

    def test_close_only_untradable_with_today_bars_rejected(self):
        # 退行: 持ち越しでも当日AdjFactor欠落 (U) なのに当日バーがある銘柄を黙って通すと赤
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day16 = date(2024, 12, 16)
            inputs, window = _build(
                root, day=day16, bars_fn=_all_bars,
                codes_roll1=(A, B, C), codes_roll2=(A, B),
                daily_absent={d: {C} for d in _TRADING_DAYS_ISO
                              if d >= "2024-12-16"},
                master_absent={"2024-12-13": {C}},
                carryover_codes=(C,),
            )
            self.assertEqual(inputs.untradable_adj_absent_codes, (C,))
            result, calls = _call(inputs, window, root, bars_fn=_all_bars)
            self.assertIsInstance(result, ValueError)
            self.assertRegex(str(result), "zero bars")
            self.assertIn((C, day16), calls)  # 読込後の検査であること

    def test_carryover_master_fallback_outside_close_only_rejected(self):
        # 退行: 旧マスタ出所 (carryover_master_fallback_asof) を持ち越し外の銘柄へ注入しても通すと赤
        bad = _inject(self.inputs,
                      carryover_master_fallback_asof={A: date(2024, 11, 29)})
        self._reject(bad, pattern="carryover_master_fallback_asof")

    def test_prev_close_removed_by_replace_breaks_reselection(self):
        # 退行: UCAP-1 再選択一致検査を落とし、capped_out 銘柄の前日終値削除で変わる枠判定を通すと赤
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day12 = date(2024, 12, 12)
            pmax = Decimal("50000")
            inputs, window = _build(root, day=day12, bars_fn=_all_bars,
                                    pmax=pmax, codes_roll1=CODES_46,
                                    codes_roll2=CODES_46)
            dropped = CODES_46[45]  # capped_out (R 外) なので被覆検証は通る
            bad = replace(inputs, prev_closes={
                c: v for c, v in inputs.prev_closes.items() if c != dropped})
            result, calls = _call(bad, window, root, bars_fn=_all_bars,
                                  pmax=pmax)
            self.assertRejectedBeforeIo(result, calls, "reselection")

    def test_pmax_mismatch_breaks_reselection(self):
        # 退行: 呼び出し側 pmax と EIN-2 構築時 pmax の相違を再選択で検知できないと赤
        self._reject(pmax=Decimal("1010"), pattern="reselection")

    def test_injected_map_defects_rejected(self):
        # 退行: adj/rvol/sector/topix500/prev_closes のキー欠落・4文字キー・値型違反のどれかを素通りすると赤
        i = self.inputs
        cases = {
            "adj missing": ({"adj_factors": {c: v for c, v in
                             i.adj_factors.items() if c != A}},
                            "adj_factors keys"),
            "adj 4char": ({"adj_factors": {**i.adj_factors,
                                           "1001": Decimal("1")}},
                          "5-character"),
            "adj float": ({"adj_factors": {**i.adj_factors, A: 1.0}},
                          "adj_factors"),
            "adj zero": ({"adj_factors": {**i.adj_factors, A: Decimal("0")}},
                         "adj_factors"),
            "rvol missing": ({"rvol": {c: v for c, v in i.rvol.items()
                                       if c != A}}, "rvol keys"),
            "rvol 4char": ({"rvol": {**i.rvol, "1001": None}},
                           "5-character"),
            "rvol float": ({"rvol": {**i.rvol, A: 1.5}}, "rvol"),
            "rvol negative": ({"rvol": {**i.rvol, A: Decimal("-1")}}, "rvol"),
            "sector missing": ({"sector_map": {c: v for c, v in
                                i.sector_map.items() if c != A}},
                               "sector_map missing"),
            "sector 4char": ({"sector_map": {**i.sector_map, "1001": "3050"}},
                             "5-character"),
            "sector int": ({"sector_map": {**i.sector_map, A: 3050}},
                           "sector_map"),
            "sector None": ({"sector_map": {**i.sector_map, A: None}},
                            "sector_map"),
            "topix missing": ({"topix500": {c: v for c, v in
                               i.topix500.items() if c != A}},
                              "topix500 missing"),
            "topix 4char": ({"topix500": {**i.topix500, "1001": False}},
                            "5-character"),
            "topix int": ({"topix500": {**i.topix500, A: 1}}, "topix500"),
            "prev missing": ({"prev_closes": {c: v for c, v in
                              i.prev_closes.items() if c != A}},
                             "prev_closes missing"),
            "prev float": ({"prev_closes": {**i.prev_closes, A: 1005.0}},
                           "prev_closes"),
        }
        for name, (fields, pattern) in cases.items():
            with self.subTest(case=name):
                self._reject(_inject(i, **fields), pattern=pattern)

    def test_ranked_missing_new_code_rejected(self):
        # 退行: ranked_codes から新規枠銘柄が消えた入力 (N ⊄ ranked) を通すと赤
        bad = _inject(self.inputs, ranked_codes=tuple(
            c for c in self.inputs.ranked_codes if c != B))
        self._reject(bad, pattern="ranked_codes missing")

    def test_new_code_outside_window_codes_rejected(self):
        # 退行: N ⊆ window.codes の事前検査を落とし窓外銘柄の分足読込へ進むと赤
        self._reject(window=_make_window((A, C)),
                     pattern="outside evaluation window")

    def test_untradable_with_today_bars_rejected(self):
        # 退行: 当日AdjFactor欠落 (U) なのに当日バーがある銘柄を黙って通すと赤
        u = B
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            day12 = date(2024, 12, 12)
            inputs, window = _build(
                root, day=day12, bars_fn=_all_bars,
                codes_roll1=(A, B, C), codes_roll2=(A, C),
                daily_absent={d: {u} for d in _TRADING_DAYS_ISO
                              if d >= "2024-12-12"},
                master_absent={"2024-12-13": {u}},
            )
            self.assertEqual(inputs.untradable_adj_absent_codes, (u,))
            result, calls = _call(inputs, window, root, bars_fn=_all_bars)
            self.assertIsInstance(result, ValueError)
            self.assertRegex(str(result), "zero bars")
            self.assertIn((u, day12), calls)  # 読込後の検査であること


if __name__ == "__main__":
    unittest.main()
