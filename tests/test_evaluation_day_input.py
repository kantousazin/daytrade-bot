"""evaluation_day_input のテスト。各コメントは退行検知内容。合成データのみ。"""
import hashlib
import sys
import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import evaluation_day_input
from daytrade_bot.evaluation_day_input import build_evaluation_day_input
from daytrade_bot.evaluation_window import freeze_evaluation_window, load_evaluation_day
from daytrade_bot.minute_pipeline import (
    EXPECTED_BARS_PER_DAY,
    dataset_digest,
    day_file_path,
    write_day,
)
from daytrade_bot.replay import DayInput

CODES = ["61460", "70110"]
CAL = ["2024-12-12", "2024-12-13", "2024-12-16"]  # 12-14/15 は窓内非営業日


def _entry(code, day_str, rc=EXPECTED_BARS_PER_DAY):
    return {
        "code": code,
        "date": day_str,
        "record_count": rc,
        "expected_bars": EXPECTED_BARS_PER_DAY,
        "opening_15m_present": min(15, rc),
        "is_zero_bar_day": rc == 0,
        "sha256": hashlib.sha256(f"{code}/{day_str}".encode()).hexdigest(),
    }


def _window(codes=CODES, cal=CAL, start=CAL[1], end=CAL[2], zero_pairs=()):
    entries = [
        _entry(c, d, 0 if (c, d) in zero_pairs else EXPECTED_BARS_PER_DAY)
        for c in codes
        for d in cal
    ]
    files = {f"{e['code']}/{e['date']}": e for e in entries}
    manifest = {
        "schema_version": 1,
        "price_adjustment": "UNADJUSTED",
        "files": files,
        "quarantined": [],
        "dataset_digest": dataset_digest(files),
    }
    return freeze_evaluation_window(
        manifest, codes, cal, start=start, end=end, ruling_reference="DECISIONS test"
    )


def _bar(code, day_str, close="1005"):
    return {
        "code": code,
        "ts": f"{day_str}T09:00:00+09:00",
        "open": "1000",
        "high": "1010",
        "low": "995",
        "close": close,
        "volume": 100,
        "turnover": None,
    }


class TestEvaluationDayInput(unittest.TestCase):
    def test_in_window_build_order_and_zero_bar_preserved(self):
        # 窓内 DayInput 組み立て、codes 順序どおりの load_evaluation_day 呼出、0バー空リスト保持、prev_closes 欠落許容が壊れたら赤
        w = _window(zero_pairs=[(CODES[0], CAL[1])])
        target = date.fromisoformat(CAL[1])
        ordered_codes = [CODES[1], CODES[0]]  # window.codes と逆順を指定
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            write_day(cache, CODES[0], target, [])
            write_day(cache, CODES[1], target, [_bar(CODES[1], CAL[1], close="1008")])
            with mock.patch.object(
                evaluation_day_input,
                "load_evaluation_day",
                wraps=load_evaluation_day,
            ) as spy:
                di = build_evaluation_day_input(
                    w,
                    cache,
                    CAL[1],
                    ordered_codes,
                    prev_closes={CODES[1]: Decimal("2000")},  # CODES[0] は欠落許容
                    topix500_codes=[CODES[1]],
                    sector_map={CODES[1]: "3600", CODES[0]: None},
                    rvol_by_code={CODES[1]: Decimal("1.5"), CODES[0]: None},
                    adj_factors={CODES[1]: Decimal("1")},
                )
            self.assertIsInstance(di, DayInput)
            self.assertEqual(di.trading_date, target)
            self.assertEqual(list(di.bars_by_code.keys()), ordered_codes)
            self.assertEqual([b.close for b in di.bars_by_code[CODES[1]]], [Decimal("1008")])
            self.assertEqual(di.bars_by_code[CODES[0]], [])
            self.assertEqual(
                [c.args for c in spy.call_args_list],
                [(w, cache, CODES[1], target), (w, cache, CODES[0], target)],
            )
            self.assertEqual(di.prev_closes, {CODES[1]: Decimal("2000")})
            self.assertEqual(di.topix500_codes, frozenset({CODES[1]}))
            self.assertEqual(di.sector_map, {CODES[1]: "3600", CODES[0]: None})
            self.assertEqual(di.rvol_by_code, {CODES[1]: Decimal("1.5"), CODES[0]: None})
            self.assertEqual(di.adj_factors, {CODES[1]: Decimal("1")})

    def test_rejects_pre_window_and_invalid_days_before_file_access(self):
        # 窓開始日前・窓内非営業日・窓終了後・datetime・非窓をファイルアクセス前に拒否できなくなったら赤
        w = _window()
        pre = date.fromisoformat(CAL[0])
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            write_day(cache, CODES[0], pre, [_bar(CODES[0], CAL[0])])
            p = day_file_path(cache, CODES[1], pre); p.parent.mkdir(parents=True, exist_ok=True); p.write_bytes(b"NOT_A_GZIP_FILE")
            with mock.patch.object(
                evaluation_day_input, "load_evaluation_day"
            ) as spy:
                for bad_day in (
                    pre,
                    CAL[0],
                    "2024-12-14",  # 窓内非営業日
                    "2024-12-17",  # 窓終了後
                    datetime(2024, 12, 13, 9, 0),
                ):
                    with self.assertRaises(ValueError):
                        build_evaluation_day_input(
                            w, cache, bad_day, CODES, prev_closes={}
                        )
                for bad_window in (None, w.as_dict()):
                    with self.assertRaisesRegex(ValueError, "EvaluationWindow"):
                        build_evaluation_day_input(
                            bad_window, cache / "missing", CAL[1], CODES, prev_closes={}
                        )
                spy.assert_not_called()

    def test_rejects_out_of_scope_codes_in_all_inputs_before_file_access(self):
        # 窓外銘柄または対象外銘柄が codes/prev_closes/補助マップ/topix500 のどこにあってもファイルアクセス前に拒否できなくなったら赤
        w = _window()
        missing = Path("/nonexistent_eval_day_input_cache")
        target_codes = [CODES[0]]  # CODES[1] は窓内だが対象外銘柄
        out_of_window = "99990"
        with mock.patch.object(evaluation_day_input, "load_evaluation_day") as spy:
            # codes に窓外銘柄
            with self.assertRaisesRegex(ValueError, "codes outside evaluation window"):
                build_evaluation_day_input(
                    w, missing, CAL[1], [CODES[0], out_of_window], prev_closes={}
                )
            # prev_closes / 補助マップ / topix500 に窓外・対象外銘柄
            for extra_code in (out_of_window, CODES[1]):
                with self.assertRaisesRegex(ValueError, "prev_closes"):
                    build_evaluation_day_input(
                        w,
                        missing,
                        CAL[1],
                        target_codes,
                        prev_closes={extra_code: Decimal("1000")},
                    )
                with self.assertRaisesRegex(ValueError, "sector_map"):
                    build_evaluation_day_input(
                        w,
                        missing,
                        CAL[1],
                        target_codes,
                        prev_closes={},
                        sector_map={extra_code: "3600"},
                    )
                with self.assertRaisesRegex(ValueError, "rvol_by_code"):
                    build_evaluation_day_input(
                        w,
                        missing,
                        CAL[1],
                        target_codes,
                        prev_closes={},
                        rvol_by_code={extra_code: Decimal("1.2")},
                    )
                with self.assertRaisesRegex(ValueError, "adj_factors"):
                    build_evaluation_day_input(
                        w,
                        missing,
                        CAL[1],
                        target_codes,
                        prev_closes={},
                        adj_factors={extra_code: Decimal("1")},
                    )
                with self.assertRaisesRegex(ValueError, "topix500_codes"):
                    build_evaluation_day_input(
                        w,
                        missing,
                        CAL[1],
                        target_codes,
                        prev_closes={},
                        topix500_codes={extra_code},
                    )
            spy.assert_not_called()

    def test_rejects_invalid_prev_close_values_and_non_mappings_before_file_access(self):
        # 非Decimal・非有限・0以下・非Mappingの prev_closes や非Mapping補助マップを通したら赤
        w = _window()
        missing = Path("/nonexistent_eval_day_input_cache")
        bad_values = [
            Decimal("0"),
            Decimal("-0"),
            Decimal("-1"),
            Decimal("NaN"),
            Decimal("sNaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
            1000,
            1000.0,
            "1000",
            None,
        ]
        with mock.patch.object(evaluation_day_input, "load_evaluation_day") as spy:
            for bad in bad_values:
                with self.assertRaisesRegex(ValueError, "prev_closes"):
                    build_evaluation_day_input(
                        w, missing, CAL[1], CODES, prev_closes={CODES[0]: bad}
                    )
            for bad_map in (None, [(CODES[0], Decimal("1000"))], CODES[0]):
                with self.assertRaisesRegex(ValueError, "prev_closes"):
                    build_evaluation_day_input(
                        w, missing, CAL[1], CODES, prev_closes=bad_map
                    )
            for kw in ("sector_map", "rvol_by_code", "adj_factors"):
                with self.assertRaisesRegex(ValueError, kw):
                    build_evaluation_day_input(
                        w, missing, CAL[1], CODES, prev_closes={}, **{kw: [CODES[0]]}
                    )
            with self.assertRaisesRegex(ValueError, "topix500_codes"):
                build_evaluation_day_input(
                    w, missing, CAL[1], CODES, prev_closes={}, topix500_codes=CODES[0]
                )
            spy.assert_not_called()

    def test_rejects_empty_duplicate_string_or_non_sequence_codes_before_file_access(self):
        # 空・重複・文字列そのまま・非Sequence の codes をファイルアクセス前に拒否できなくなったら赤
        w = _window()
        missing = Path("/nonexistent_eval_day_input_cache")
        bad_codes_cases = [
            [],
            (),
            [CODES[0], CODES[0]],
            CODES[0],
            b"61460",
            set(CODES),
            None,
            [61460],
        ]
        with mock.patch.object(evaluation_day_input, "load_evaluation_day") as spy:
            for bad_codes in bad_codes_cases:
                with self.assertRaisesRegex(ValueError, "codes"):
                    build_evaluation_day_input(
                        w, missing, CAL[1], bad_codes, prev_closes={}
                    )
            spy.assert_not_called()

    def test_caller_mutation_does_not_affect_returned_day_input(self):
        # 返却後に呼び出し側が入力マップ/集合を変更したとき DayInput に波及したら赤
        w = _window()
        target = date.fromisoformat(CAL[1])
        prev_closes = {CODES[0]: Decimal("1000")}
        sector_map = {CODES[0]: "3600"}
        rvol_by_code = {CODES[0]: Decimal("1.5")}
        adj_factors = {CODES[0]: Decimal("1")}
        topix500 = {CODES[0]}
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            write_day(cache, CODES[0], target, [_bar(CODES[0], CAL[1])])
            di = build_evaluation_day_input(
                w,
                cache,
                target,
                [CODES[0]],
                prev_closes=prev_closes,
                topix500_codes=topix500,
                sector_map=sector_map,
                rvol_by_code=rvol_by_code,
                adj_factors=adj_factors,
            )
        prev_closes[CODES[0]] = Decimal("9999")
        prev_closes["99990"] = Decimal("1")
        sector_map[CODES[0]] = "9999"
        rvol_by_code[CODES[0]] = Decimal("99.9")
        adj_factors[CODES[0]] = Decimal("2")
        topix500.add("99990")

        self.assertEqual(di.prev_closes, {CODES[0]: Decimal("1000")})
        self.assertEqual(di.sector_map, {CODES[0]: "3600"})
        self.assertEqual(di.rvol_by_code, {CODES[0]: Decimal("1.5")})
        self.assertEqual(di.adj_factors, {CODES[0]: Decimal("1")})
        self.assertEqual(di.topix500_codes, frozenset({CODES[0]}))


MISSING_CACHE = Path("/nonexistent_eval_day_input_cache")


def _full_prev_closes():
    return {CODES[0]: Decimal("1000"), CODES[1]: Decimal("2000")}


def _full_adj():
    return {CODES[0]: Decimal("1"), CODES[1]: Decimal("0.5")}


def _full_sector():
    return {CODES[0]: "3600", CODES[1]: "5250"}


def _full_rvol():
    return {CODES[0]: Decimal("1.5"), CODES[1]: Decimal("0.8")}


class TestEin3GuardLinkedCompleteness(unittest.TestCase):
    """EIN-3: ガード連動の入力完全性検証と ranked_codes 配線。"""

    def _build(self, codes=CODES, prev_closes=None, **kw):
        return build_evaluation_day_input(
            _window(),
            MISSING_CACHE,
            CAL[1],
            codes,
            prev_closes=_full_prev_closes() if prev_closes is None else prev_closes,
            **kw,
        )

    def _assert_rejected(self, regex, **kw):
        with mock.patch.object(evaluation_day_input, "load_evaluation_day") as spy:
            with self.assertRaisesRegex(ValueError, regex):
                self._build(**kw)
            spy.assert_not_called()

    def _assert_passes(self, **kw):
        with mock.patch.object(
            evaluation_day_input, "load_evaluation_day", return_value=[]
        ) as spy:
            di = self._build(**kw)
        self.assertEqual(spy.call_count, len(kw.get("codes", CODES)))
        return di

    # ---------------------------------------------------------- ranked_codes

    def test_ranked_codes_wired_to_day_input_preserving_pit_order(self):
        # ranked_codes が codes と異なる PiT 順のまま tuple で DayInput へ渡らなくなったら、
        # また未指定時に None（挿入順フォールバック）でなくなったら、呼び出し側の変更が波及したら赤
        ranked = [CODES[1], CODES[0]]  # codes とは逆順
        di = self._assert_passes(ranked_codes=ranked)
        self.assertIsInstance(di.ranked_codes, tuple)
        self.assertEqual(di.ranked_codes, (CODES[1], CODES[0]))
        self.assertEqual(list(di.bars_by_code.keys()), CODES)  # 読込順は codes のまま
        ranked.reverse()
        self.assertEqual(di.ranked_codes, (CODES[1], CODES[0]))
        self.assertIsNone(self._assert_passes().ranked_codes)

    def test_rejects_invalid_ranked_codes_before_file_access(self):
        # 重複・集合不一致（欠落／対象外）・文字列そのまま・bytes・非Sequence・非str要素の
        # ranked_codes をファイルアクセス前に拒否できなくなったら赤
        for bad in (
            [CODES[0], CODES[0], CODES[1]],  # 重複
            [CODES[0]],  # codes の一部欠落
            [CODES[0], CODES[1], "99990"],  # 窓外銘柄の混入
            CODES[0],  # 文字列そのまま
            b"61460",
            set(CODES),  # 非Sequence
            [CODES[0], 70110],  # 非str要素
        ):
            with self.subTest(bad=bad):
                self._assert_rejected("ranked_codes", ranked_codes=bad)
        # codes 側が対象外にした窓内銘柄を ranked_codes に入れても拒否
        self._assert_rejected(
            "ranked_codes",
            codes=[CODES[0]],
            prev_closes={},
            ranked_codes=[CODES[0], CODES[1]],
        )

    # ---------------------------------------------------------- enabled_guards

    def test_rejects_unknown_or_malformed_enabled_guards_before_file_access(self):
        # 未知のガード名・大文字小文字違い・文字列そのまま・非Iterable・非str要素を
        # ファイルアクセス前に拒否できなくなったら赤（タイポでガード検証が無言で外れるのを防ぐ）
        full = dict(
            adj_factors=_full_adj(),
            sector_map=_full_sector(),
            rvol_by_code=_full_rvol(),
            ranked_codes=list(CODES),
        )
        for bad in (["EV-2"], ["ev-1"], ["EV-1", "UNKNOWN"], [None], "EV-1", b"EV-1", 1, None):
            with self.subTest(bad=bad):
                self._assert_rejected("enabled_guards", enabled_guards=bad, **full)

    def test_empty_guards_keep_legacy_lenient_behavior(self):
        # enabled_guards 未指定／空のとき、補助マップ None・キー欠落・prev_closes 欠落を
        # 従来どおり許容しなくなったら赤（既存経路の挙動互換）
        for guards in ((), [], frozenset()):
            with self.subTest(guards=guards):
                di = self._assert_passes(
                    prev_closes={CODES[0]: Decimal("1000")},
                    adj_factors={CODES[0]: Decimal("1")},
                    enabled_guards=guards,
                )
                self.assertEqual(di.sector_map, {})
                self.assertEqual(di.rvol_by_code, {})
                self.assertIsNone(di.ranked_codes)
        self._assert_passes(prev_closes={})

    # ---------------------------------------------------------- EV-1

    def test_ev1_requires_complete_adj_factors(self):
        # EV-1 有効時に adj_factors の None・空dict・キー欠落を拒否できなくなったら
        # （replay が欠落を adj=1.0 として CA 日を見逃す）、欠落銘柄名が消えたら、完全なら通らなかったら赤
        self._assert_rejected("EV-1.*adj_factors", enabled_guards=["EV-1"])
        self._assert_rejected(
            "EV-1.*adj_factors", enabled_guards=["EV-1"], adj_factors={}
        )
        self._assert_rejected(
            CODES[1], enabled_guards=["EV-1"], adj_factors={CODES[0]: Decimal("1")}
        )
        di = self._assert_passes(enabled_guards=["EV-1"], adj_factors=_full_adj())
        self.assertEqual(di.adj_factors, _full_adj())

    def test_ev1_rejects_invalid_adj_factor_values(self):
        # EV-1 有効時に 0・負・NaN・無限大・非Decimal（int/float/str/None）の AdjFactor を
        # ファイルアクセス前に拒否できなくなったら赤
        for bad in (
            Decimal("0"),
            Decimal("-0"),
            Decimal("-1"),
            Decimal("NaN"),
            Decimal("sNaN"),
            Decimal("Infinity"),
            1,
            1.0,
            "1",
            None,
            True,
        ):
            with self.subTest(bad=bad):
                adj = _full_adj()
                adj[CODES[0]] = bad
                self._assert_rejected("EV-1", enabled_guards=["EV-1"], adj_factors=adj)

    # ---------------------------------------------------------- PH-3

    def test_ph3_requires_complete_sector_map_and_accepts_explicit_none(self):
        # PH-3 有効時に sector_map の None・空dict・キー欠落を拒否できなくなったら
        # （replay が欠落を UNKNOWN 独立業種としてクラスター上限を無効化する）、
        # 値 None（明示的な業種不明）を誤って拒否したら、非str値を通したら赤
        self._assert_rejected("PH-3.*sector_map", enabled_guards=["PH-3"])
        self._assert_rejected("PH-3.*sector_map", enabled_guards=["PH-3"], sector_map={})
        self._assert_rejected(
            CODES[1], enabled_guards=["PH-3"], sector_map={CODES[0]: "3600"}
        )
        self._assert_rejected(
            "PH-3", enabled_guards=["PH-3"], sector_map={CODES[0]: "3600", CODES[1]: 5250}
        )
        di = self._assert_passes(enabled_guards=["PH-3"], sector_map=_full_sector())
        self.assertEqual(di.sector_map, _full_sector())
        di = self._assert_passes(
            enabled_guards=["PH-3"], sector_map={CODES[0]: "3600", CODES[1]: None}
        )
        self.assertEqual(di.sector_map, {CODES[0]: "3600", CODES[1]: None})

    # ---------------------------------------------------------- IMP-1

    def test_imp1_requires_complete_rvol_and_accepts_explicit_none(self):
        # IMP-1 有効時に rvol_by_code の None・空dict・キー欠落を拒否できなくなったら、
        # 値 None（正当な不発火）や 0 を誤って拒否したら、負・NaN・非Decimal を通したら赤
        self._assert_rejected("IMP-1.*rvol_by_code", enabled_guards=["IMP-1"])
        self._assert_rejected(
            "IMP-1.*rvol_by_code", enabled_guards=["IMP-1"], rvol_by_code={}
        )
        self._assert_rejected(
            CODES[1], enabled_guards=["IMP-1"], rvol_by_code={CODES[0]: Decimal("1.5")}
        )
        for bad in (Decimal("-0.1"), Decimal("NaN"), Decimal("Infinity"), 1.5, "1.5"):
            with self.subTest(bad=bad):
                rvol = _full_rvol()
                rvol[CODES[0]] = bad
                self._assert_rejected("IMP-1", enabled_guards=["IMP-1"], rvol_by_code=rvol)
        di = self._assert_passes(
            enabled_guards=["IMP-1"],
            rvol_by_code={CODES[0]: None, CODES[1]: Decimal("0")},
        )
        self.assertEqual(di.rvol_by_code, {CODES[0]: None, CODES[1]: Decimal("0")})

    # ---------------------------------------------------------- UCAP-1

    def test_ucap1_requires_ranked_codes(self):
        # UCAP-1 有効時に ranked_codes 未指定（挿入順フォールバック）を拒否できなくなったら、
        # 指定時に通らなかったら赤
        self._assert_rejected("UCAP-1.*ranked_codes", enabled_guards=["UCAP-1"])
        di = self._assert_passes(
            enabled_guards=["UCAP-1"], ranked_codes=[CODES[1], CODES[0]]
        )
        self.assertEqual(di.ranked_codes, (CODES[1], CODES[0]))

    # ---------------------------------------------------------- PRICE_LIMIT

    def test_price_limit_requires_complete_prev_closes(self):
        # PRICE_LIMIT 有効時に prev_closes の空dict・キー欠落を拒否できなくなったら
        # （Pmax 判定と制限値幅ガードが同一前日終値を参照できない）、完全なら通らなかったら、
        # ガードなしでの欠落許容が壊れたら赤
        self._assert_rejected(
            "PRICE_LIMIT.*prev_closes", enabled_guards=["PRICE_LIMIT"], prev_closes={}
        )
        self._assert_rejected(
            CODES[1],
            enabled_guards=["PRICE_LIMIT"],
            prev_closes={CODES[0]: Decimal("1000")},
        )
        di = self._assert_passes(enabled_guards=["PRICE_LIMIT"])
        self.assertEqual(di.prev_closes, _full_prev_closes())
        di = self._assert_passes(prev_closes={CODES[0]: Decimal("1000")})
        self.assertEqual(di.prev_closes, {CODES[0]: Decimal("1000")})

    # ---------------------------------------------------------- 全ガード同時

    def test_all_guards_together_pass_with_complete_inputs_and_any_one_gap_fails(self):
        # 全ガード同時有効で完全入力が通らなかったら、どれか1つの欠落を見逃したら、
        # Iterable（ジェネレータ）での指定が受理されなくなったら赤
        all_guards = ["EV-1", "PH-3", "IMP-1", "UCAP-1", "PRICE_LIMIT"]
        full = dict(
            adj_factors=_full_adj(),
            sector_map=_full_sector(),
            rvol_by_code=_full_rvol(),
            ranked_codes=[CODES[1], CODES[0]],
        )
        di = self._assert_passes(enabled_guards=(g for g in all_guards), **full)
        self.assertEqual(di.ranked_codes, (CODES[1], CODES[0]))
        for drop, regex in (
            ("adj_factors", "EV-1"),
            ("sector_map", "PH-3"),
            ("rvol_by_code", "IMP-1"),
            ("ranked_codes", "UCAP-1"),
        ):
            with self.subTest(drop=drop):
                kw = {k: v for k, v in full.items() if k != drop}
                self._assert_rejected(regex, enabled_guards=all_guards, **kw)
        self._assert_rejected(
            "PRICE_LIMIT",
            enabled_guards=all_guards,
            prev_closes={CODES[1]: Decimal("2000")},
            **full,
        )


CODE5_ERR = "5-character J-Quants code"
BAD_CODES = ("6146", "7011", "285a0", " 6146", "61460 ", 61460)  # 4文字・小文字・前後空白・非str


class TestEin3Code5AndTopix500(unittest.TestCase):
    """EIN-3 第2ステップ: 銘柄コード5文字表記の全面検証と TOPIX500 明示性ガード。"""

    def _build(self, window=None, codes=CODES, prev_closes=None, **kw):
        return build_evaluation_day_input(
            _window() if window is None else window,
            MISSING_CACHE,
            CAL[1],
            codes,
            prev_closes=_full_prev_closes() if prev_closes is None else prev_closes,
            **kw,
        )

    def _assert_rejected(self, regex, **kw):
        with mock.patch.object(evaluation_day_input, "load_evaluation_day") as spy:
            with self.assertRaisesRegex(ValueError, regex):
                self._build(**kw)
            spy.assert_not_called()

    def _assert_passes(self, **kw):
        with mock.patch.object(
            evaluation_day_input, "load_evaluation_day", return_value=[]
        ) as spy:
            di = self._build(**kw)
        self.assertEqual(spy.call_count, len(kw.get("codes", CODES)))
        return di

    # ---------------------------------------------------------- 5文字表記

    def test_rejects_non_code5_in_codes_before_file_access(self):
        # codes に4文字・小文字・前後空白のコードを渡したとき、窓外エラーではなく形式エラーで
        # ファイルアクセス前に拒否できなくなったら赤（4文字表記が素通りして別銘柄扱いになるのを防ぐ）
        for bad in ("6146", "285a0", " 6146", "61460 "):
            with self.subTest(bad=bad):
                self._assert_rejected(
                    f"codes.*{CODE5_ERR}.*{bad!r}",
                    codes=[CODES[0], bad],
                    prev_closes={},
                )

    def test_rejects_non_code5_keys_in_all_maps_before_file_access(self):
        # prev_closes／sector_map／rvol_by_code／adj_factors のキーに4文字・小文字等のコードが
        # 混ざったとき、所属エラーより前に形式エラー（マップ名と問題コードを明示）で拒否できなくなったら赤
        values = {
            "prev_closes": Decimal("1000"),
            "sector_map": "3600",
            "rvol_by_code": Decimal("1.2"),
            "adj_factors": Decimal("1"),
        }
        for name, val in values.items():
            for bad in BAD_CODES:
                with self.subTest(name=name, bad=bad):
                    kw = {name: {CODES[0]: val, bad: val}}
                    if name != "prev_closes":
                        kw["prev_closes"] = {}
                    with mock.patch.object(
                        evaluation_day_input, "load_evaluation_day"
                    ) as spy:
                        with self.assertRaises(ValueError) as cm:
                            self._build(**kw)
                        spy.assert_not_called()
                    msg = str(cm.exception)
                    self.assertIn(name, msg)
                    self.assertIn(CODE5_ERR, msg)
                    self.assertIn(repr(bad), msg)

    def test_rejects_non_code5_in_topix500_and_ranked_codes_before_file_access(self):
        # topix500_codes／ranked_codes に4文字等のコードが混ざったとき、形式エラー（対象名と
        # 問題コードを明示）でファイルアクセス前に拒否できなくなったら赤
        for bad in BAD_CODES:
            with self.subTest(target="topix500_codes", bad=bad):
                self._assert_rejected(
                    f"topix500_codes.*{CODE5_ERR}",
                    topix500_codes=[CODES[0], bad],
                )
            if isinstance(bad, str):  # 非str要素は既存の「must be str」エラーで落ちる
                with self.subTest(target="ranked_codes", bad=bad):
                    self._assert_rejected(
                        f"ranked_codes.*{CODE5_ERR}",
                        ranked_codes=[CODES[1], CODES[0], bad],
                    )
        self._assert_rejected("ranked_codes", ranked_codes=[CODES[1], CODES[0], 70110])
        # ranked_codes=None は従来どおりスキップ
        self.assertIsNone(self._assert_passes(ranked_codes=None).ranked_codes)

    def test_alphanumeric_code5_passes_everywhere(self):
        # 英字混じり5文字コード（例 285A0）を codes／各マップ／topix500／ranked_codes の
        # どこかで誤って拒否するようになったら赤（新形式コードの正当性）
        codes = ["285A0", CODES[0]]
        w = _window(codes=codes)
        di = self._assert_passes(
            window=w,
            codes=codes,
            prev_closes={"285A0": Decimal("1500"), CODES[0]: Decimal("1000")},
            sector_map={"285A0": "3600", CODES[0]: "5250"},
            rvol_by_code={"285A0": Decimal("1.1"), CODES[0]: None},
            adj_factors={"285A0": Decimal("1"), CODES[0]: Decimal("1")},
            topix500_codes={"285A0"},
            ranked_codes=["285A0", CODES[0]],
            enabled_guards=["EV-1", "PH-3", "IMP-1", "UCAP-1", "PRICE_LIMIT", "TOPIX500"],
        )
        self.assertEqual(list(di.bars_by_code.keys()), codes)
        self.assertEqual(di.topix500_codes, frozenset({"285A0"}))
        self.assertEqual(di.ranked_codes, ("285A0", CODES[0]))

    # ---------------------------------------------------------- TOPIX500

    def test_topix500_guard_rejects_unspecified_topix500_codes(self):
        # TOPIX500 ガード有効で topix500_codes 未指定（None）をファイルアクセス前に拒否できなく
        # なったら赤（未指定が空集合に化けて「構成銘柄なし」として素通りするのを防ぐ）
        self._assert_rejected("TOPIX500.*topix500_codes", enabled_guards=["TOPIX500"])
        self._assert_rejected(
            "TOPIX500.*topix500_codes", enabled_guards=["TOPIX500"], topix500_codes=None
        )

    def test_topix500_guard_accepts_explicit_empty_set(self):
        # TOPIX500 ガード有効で空集合を明示したとき、未指定と混同して拒否したら、
        # DayInput.topix500_codes が frozenset() でなくなったら赤
        for empty in (frozenset(), set(), [], ()):
            with self.subTest(empty=empty):
                di = self._assert_passes(enabled_guards=["TOPIX500"], topix500_codes=empty)
                self.assertEqual(di.topix500_codes, frozenset())
                self.assertIsInstance(di.topix500_codes, frozenset)

    def test_topix500_guard_passes_explicit_subset(self):
        # TOPIX500 ガード有効で片方のコードだけを明示したとき、その集合が frozenset のまま
        # DayInput へ渡らなくなったら赤
        di = self._assert_passes(enabled_guards=["TOPIX500"], topix500_codes=[CODES[1]])
        self.assertEqual(di.topix500_codes, frozenset({CODES[1]}))
        self.assertIsInstance(di.topix500_codes, frozenset)

    def test_no_guard_and_unspecified_topix500_keeps_legacy_empty_set(self):
        # ガード未指定＋topix500_codes 未指定で従来どおり通過し空 frozenset にならなかったら赤
        # （既定値を None へ変えたことによる呼び出し側結果の互換性）
        di = self._assert_passes()
        self.assertEqual(di.topix500_codes, frozenset())
        self.assertIsInstance(di.topix500_codes, frozenset)
        di = self._assert_passes(enabled_guards=["EV-1"], adj_factors=_full_adj())
        self.assertEqual(di.topix500_codes, frozenset())

    def test_topix500_guard_combined_with_existing_guards(self):
        # TOPIX500 を既存ガードと併用したとき、完全入力が通らなかったら、TOPIX500 の未指定
        # だけを見逃したら、既存ガードの欠落検知が TOPIX500 追加で壊れたら赤
        all_guards = ["EV-1", "PH-3", "IMP-1", "UCAP-1", "PRICE_LIMIT", "TOPIX500"]
        full = dict(
            adj_factors=_full_adj(),
            sector_map=_full_sector(),
            rvol_by_code=_full_rvol(),
            ranked_codes=[CODES[1], CODES[0]],
            topix500_codes={CODES[0]},
        )
        di = self._assert_passes(enabled_guards=all_guards, **full)
        self.assertEqual(di.topix500_codes, frozenset({CODES[0]}))
        self.assertEqual(di.ranked_codes, (CODES[1], CODES[0]))
        self.assertEqual(di.adj_factors, _full_adj())
        for drop, regex in (
            ("topix500_codes", "TOPIX500.*topix500_codes"),
            ("adj_factors", "EV-1"),
            ("sector_map", "PH-3"),
            ("rvol_by_code", "IMP-1"),
            ("ranked_codes", "UCAP-1"),
        ):
            with self.subTest(drop=drop):
                kw = {k: v for k, v in full.items() if k != drop}
                self._assert_rejected(regex, enabled_guards=all_guards, **kw)


if __name__ == "__main__":
    unittest.main()
