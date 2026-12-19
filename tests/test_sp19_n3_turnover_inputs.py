"""SP-19 N3: EIN-2 の CAND1 売買代金入力ローダ (build_cand1_turnover_inputs) の単体テスト。

合成データのみ。在庫は test_ein2_evaluation_inputs の合成在庫に
test_sp18_s3_natr_table の 11月10営業日書き足しを加えた 23営業日
(2024-11-18〜2024-12-18) を使い、分足評価窓もこの 23 日全体に張る。
分足ファイルは minute_pipeline.write_day で turnover 付きレコードとして書く。
"""
from __future__ import annotations

import ast
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
from types import MappingProxyType
import unittest
from unittest.mock import patch

_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from daytrade_bot import ein2_evaluation_inputs as ein2_mod
from daytrade_bot.ein2_evaluation_inputs import (
    Cand1TurnoverDayInput,
    Ein2EvaluationInputBuilder,
    is_official_cand1_turnover_input,
    require_official_cand1_turnover_input,
)
from daytrade_bot.minute_pipeline import day_file_path, write_day
from daytrade_bot.strategy_orb import MinuteBar
from daytrade_bot.vwap_pullback import L_RVOL, TurnoverBar
from test_ein2_evaluation_inputs import (
    _DUMMY_DIGEST,
    _TRADING_DAYS,
    _build_synthetic_inventory,
    _make_builder,
    _make_window,
)
from test_sp18_s3_natr_table import _EXTRA_TRADING_DAYS_ISO, _extend_inventory_back

_JST = timezone(timedelta(hours=9))
_UNION_CODES: tuple[str, ...] = ("10010", "10020", "10030")
_TRADABLE_WRITTEN: tuple[str, ...] = ("10010", "10020")
# 23営業日 = 11月の10営業日 + 12月の13営業日。
_ALL_DAYS: tuple[date, ...] = (
    tuple(date.fromisoformat(d) for d in _EXTRA_TRADING_DAYS_ISO) + _TRADING_DAYS
)
_EVAL_DAY = _ALL_DAYS[22]  # 2024-12-18 (窓内 index 22)
_BARS_PER_DAY = 3


def _va(code: str, day: date, i: int) -> str:
    """(code, day, i) ごとに一意な実売買代金 (整数文字列)。"""
    return f"{code}{day:%m%d}{i}"


def _records(code: str, day: date, *, n: int = _BARS_PER_DAY) -> list[dict]:
    out = []
    for i in range(n):
        out.append(
            {
                "code": code,
                "ts": datetime.combine(day, time(9, i), tzinfo=_JST).isoformat(),
                "open": "1000",
                "high": "1005",
                "low": "995",
                "close": "1002",
                "volume": 100 + i,
                "turnover": _va(code, day, i),
            }
        )
    return out


def _write_minutes(cache: Path) -> None:
    for code in _TRADABLE_WRITTEN:
        for day in _ALL_DAYS:
            write_day(cache, code, day, _records(code, day))


def _setup(root: Path) -> tuple[Ein2EvaluationInputBuilder, Path]:
    _build_synthetic_inventory(root)
    manifest = _extend_inventory_back(root)
    window = _make_window(_UNION_CODES, days=_ALL_DAYS)
    builder = _make_builder(root, manifest, window)
    cache = root / "minute_cache"
    _write_minutes(cache)
    return builder, cache


def _build(builder, cache, *, day=_EVAL_DAY, new=_UNION_CODES, tradable=_TRADABLE_WRITTEN):
    return builder.build_cand1_turnover_inputs(
        evaluation_day=day,
        new_codes=new,
        tradable_codes=tradable,
        minute_cache_dir=cache,
    )


class TestSp19N3Cand1TurnoverInputs(unittest.TestCase):
    def test_normal_build_returns_sealed_turnover_inputs(self) -> None:
        # 退行検知: Va の取り違え・TP*V 代用、過去日の本数/範囲ずれ、当日混入、
        # 返却順が tradable 引数順でなくなる、封印漏れ・past_days の可変化で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            result = _build(builder, cache, tradable=("10020", "10010"))
            self.assertEqual(list(result.keys()), ["10020", "10010"])
            expected_past = _ALL_DAYS[2:22]
            self.assertEqual(len(expected_past), L_RVOL)
            for code, inp in result.items():
                self.assertTrue(is_official_cand1_turnover_input(inp))
                self.assertIs(require_official_cand1_turnover_input(inp), inp)
                self.assertEqual(inp.code, code)
                self.assertEqual(inp.evaluation_day, _EVAL_DAY)
                self.assertEqual(inp.minute_dataset_digest, _DUMMY_DIGEST)
                self.assertEqual(inp.past_day_dates, expected_past)
                self.assertEqual(tuple(inp.past_days.keys()), expected_past)
                self.assertIsInstance(inp.past_days, MappingProxyType)
                with self.assertRaises(TypeError):
                    inp.past_days[_EVAL_DAY] = ()  # type: ignore[index]
                self.assertEqual(len(inp.today_bars), _BARS_PER_DAY)
                for i, tb in enumerate(inp.today_bars):
                    self.assertIsInstance(tb, TurnoverBar)
                    self.assertEqual(tb.turnover, Decimal(_va(code, _EVAL_DAY, i)))
                    self.assertEqual(tb.bar.close, Decimal("1002"))
                    self.assertEqual(tb.bar.volume, 100 + i)
                    self.assertEqual(
                        tb.ts, datetime.combine(_EVAL_DAY, time(9, i), tzinfo=_JST)
                    )
                for p_day in expected_past:
                    bars = inp.past_days[p_day]
                    self.assertEqual(
                        [b.turnover for b in bars],
                        [Decimal(_va(code, p_day, i)) for i in range(_BARS_PER_DAY)],
                    )
                    self.assertTrue(all(b.ts.date() == p_day for b in bars))
            # 文字列日付でも同じ結果。
            again = _build(builder, cache, day="2024-12-18", tradable=("10020", "10010"))
            self.assertEqual(again["10010"].past_day_dates, expected_past)
            self.assertEqual(again["10010"].today_bars, result["10010"].today_bars)

    def test_ohlcv_mismatch_against_verified_bars_raises(self) -> None:
        # 退行検知: 売買代金側の読み直しと load_evaluation_day の検証済み MinuteBar の
        # OHLCV 完全一致照合 (close・volume・本数) を省く退行で赤になる
        target = _ALL_DAYS[10]
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            orig = ein2_mod.load_evaluation_day

            def tamper(kind: str):
                def wrapper(window, cache_dir, code, day):
                    bars = list(orig(window, cache_dir, code, day))
                    if code == "10020" and day == target:
                        b = bars[1]
                        if kind == "close":
                            bars[1] = MinuteBar(ts=b.ts, open=b.open, high=b.high,
                                                low=b.low, close=b.close + Decimal("1"),
                                                volume=b.volume)
                        elif kind == "volume":
                            bars[1] = MinuteBar(ts=b.ts, open=b.open, high=b.high,
                                                low=b.low, close=b.close,
                                                volume=b.volume + 1)
                        elif kind == "ts":
                            bars[1] = MinuteBar(ts=b.ts + timedelta(minutes=30),
                                                open=b.open, high=b.high, low=b.low,
                                                close=b.close, volume=b.volume)
                        elif kind == "drop":
                            bars.pop(1)
                    return bars
                return wrapper

            for kind in ("close", "volume", "ts", "drop"):
                with self.subTest(kind=kind):
                    with patch.object(ein2_mod, "load_evaluation_day",
                                      side_effect=tamper(kind)):
                        with self.assertRaisesRegex(ValueError, "OHLCV mismatch"):
                            _build(builder, cache)

    def test_missing_or_invalid_turnover_stops_whole_build(self) -> None:
        # 退行検知: Va 欠損 (null・キー無し・float) の銘柄/日を飛ばす、或いは
        # TP*V で代用して通す退行で赤になる (2番目の tradable 銘柄でも全体停止)
        bad_day = _ALL_DAYS[15]
        cases = (
            ("null", lambda r: r.__setitem__("turnover", None), "null"),
            ("absent", lambda r: r.pop("turnover"), "no turnover"),
            ("float", lambda r: r.__setitem__("turnover", 1.5), "str/int/Decimal"),
        )
        for name, mutate, pattern in cases:
            with self.subTest(case=name):
                with tempfile.TemporaryDirectory() as tmp:
                    builder, cache = _setup(Path(tmp))
                    recs = _records("10020", bad_day)
                    mutate(recs[1])
                    write_day(cache, "10020", bad_day, recs)
                    with self.assertRaisesRegex(ValueError, pattern):
                        _build(builder, cache)
        # 当日側の欠損も同様に停止する。
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            recs = _records("10010", _EVAL_DAY)
            recs[0]["turnover"] = None
            write_day(cache, "10010", _EVAL_DAY, recs)
            with self.assertRaisesRegex(ValueError, "null"):
                _build(builder, cache)

    def test_invalid_inputs_rejected_before_any_file_access(self) -> None:
        # 退行検知: 窓外銘柄・窓外日・4文字コード・重複・空・部分集合違反の検証が
        # ファイルアクセスの後に回る (或いは消える) 退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, _ = _setup(Path(tmp))
            missing_cache = Path(tmp) / "no_such_cache"
            cases: list[tuple[object, object, object, str]] = [
                (_EVAL_DAY, ("10010", "99990"), ("10010",), "missing new codes"),
                (date(2024, 12, 19), _UNION_CODES, ("10010",), "outside minute_window"),
                ("2024-11-15", _UNION_CODES, ("10010",), "outside minute_window"),
                (datetime(2024, 12, 18, 9, 0), _UNION_CODES, ("10010",), "not datetime"),
                (_EVAL_DAY, ("1001",), ("1001",), "5-character"),
                (_EVAL_DAY, _UNION_CODES, ("1001",), "5-character"),
                (_EVAL_DAY, ("10010", "10010"), ("10010",), "duplicate"),
                (_EVAL_DAY, _UNION_CODES, ("10010", "10010"), "duplicate"),
                (_EVAL_DAY, (), (), "non-empty"),
                (_EVAL_DAY, ("10010",), ("10010", "10020"), "subset"),
                (_EVAL_DAY, "10010", ("10010",), "sequence"),
            ]
            with patch.object(ein2_mod, "load_evaluation_day",
                              side_effect=AssertionError("file access")), \
                    patch.object(ein2_mod, "day_file_path",
                                 side_effect=AssertionError("file access")):
                for day, new, tradable, pattern in cases:
                    with self.subTest(day=day, new=new, tradable=tradable):
                        with self.assertRaisesRegex(ValueError, pattern):
                            builder.build_cand1_turnover_inputs(
                                evaluation_day=day,  # type: ignore[arg-type]
                                new_codes=new,  # type: ignore[arg-type]
                                tradable_codes=tradable,  # type: ignore[arg-type]
                                minute_cache_dir=missing_cache,
                            )
                # tradable が空なら1ファイルも読まず空 dict。
                self.assertEqual(
                    _build(builder, missing_cache, tradable=()), {}
                )

    def test_past_days_are_exactly_contiguous_twenty_with_zero_bar_day(self) -> None:
        # 退行検知: 0バー日を飛ばして L+1 日前 (21日前) で補充する退行、
        # 21日前以前や当日以降を読む退行で、結果が変わるか読込日トラップで赤になる
        zero_day = _ALL_DAYS[12]
        day_21 = _ALL_DAYS[1]
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            for code in _TRADABLE_WRITTEN:
                write_day(cache, code, zero_day, [])
            baseline = _build(builder, cache)

            for code in _TRADABLE_WRITTEN:
                recs = _records(code, day_21)
                for r in recs:
                    r["turnover"] = "999999999999999"
                write_day(cache, code, day_21, recs)
            orig = ein2_mod.load_evaluation_day
            loaded: list[tuple[str, date]] = []

            def spy(window, cache_dir, code, day):
                loaded.append((code, day))
                return orig(window, cache_dir, code, day)

            with patch.object(ein2_mod, "load_evaluation_day", side_effect=spy):
                result = _build(builder, cache)

            for code in _TRADABLE_WRITTEN:
                inp = result[code]
                self.assertEqual(len(inp.past_day_dates), L_RVOL)
                self.assertEqual(inp.past_day_dates, _ALL_DAYS[2:22])
                self.assertIn(zero_day, inp.past_day_dates)
                self.assertEqual(inp.past_days[zero_day], ())
                self.assertNotIn(day_21, inp.past_days)
                self.assertNotIn(_ALL_DAYS[0], inp.past_days)
                self.assertEqual(inp.today_bars, baseline[code].today_bars)
                self.assertEqual(dict(inp.past_days), dict(baseline[code].past_days))
                self.assertEqual(inp, baseline[code])
            loaded_days = {day for _, day in loaded}
            self.assertEqual(loaded_days, set(_ALL_DAYS[2:23]))
            self.assertTrue(all(day <= _EVAL_DAY for day in loaded_days))

            # 1日前倒しの評価日でも直前連続20日だけ (index 1..20)。
            prev = _build(builder, cache, day=_ALL_DAYS[21])
            self.assertEqual(prev["10010"].past_day_dates, _ALL_DAYS[1:21])

    def test_window_head_returns_available_prior_days_without_raising(self) -> None:
        # 退行検知: 窓先頭で不足を例外にする、或いは窓開始前へ遡る退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            for idx, expected in (
                (0, ()),
                (5, _ALL_DAYS[:5]),
                (19, _ALL_DAYS[:19]),
                (20, _ALL_DAYS[:20]),
            ):
                with self.subTest(idx=idx):
                    result = _build(builder, cache, day=_ALL_DAYS[idx])
                    for inp in result.values():
                        self.assertEqual(inp.past_day_dates, expected)
                        self.assertEqual(tuple(inp.past_days.keys()), expected)
                        self.assertEqual(len(inp.today_bars), _BARS_PER_DAY)

    def test_untradable_code_is_never_read(self) -> None:
        # 退行検知: untradable 銘柄 (new_codes − tradable_codes) の分足を読む退行で、
        # 破損ファイルによる例外か読込トラップで赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            for day in (_EVAL_DAY, _ALL_DAYS[10]):
                path = day_file_path(cache, "10030", day)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"not a gzip file")
            orig = ein2_mod.load_evaluation_day
            loaded_codes: set[str] = set()

            def spy(window, cache_dir, code, day):
                loaded_codes.add(code)
                return orig(window, cache_dir, code, day)

            orig_path = ein2_mod.day_file_path
            path_codes: set[str] = set()

            def path_spy(cache_dir, code, day):
                path_codes.add(code)
                return orig_path(cache_dir, code, day)

            with patch.object(ein2_mod, "load_evaluation_day", side_effect=spy), \
                    patch.object(ein2_mod, "day_file_path", side_effect=path_spy):
                result = _build(builder, cache)
            self.assertEqual(list(result.keys()), list(_TRADABLE_WRITTEN))
            self.assertNotIn("10030", result)
            self.assertNotIn("10030", loaded_codes)
            self.assertNotIn("10030", path_codes)

    def test_seal_and_post_init_validation(self) -> None:
        # 退行検知: 封印なし・外部オブジェクト封印での直接構築を許す退行や、
        # 過去日順序/範囲・バー日付・digest・コードの検証が緩む退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            inp = _build(builder, cache)["10010"]
        base = dict(
            evaluation_day=inp.evaluation_day,
            code=inp.code,
            today_bars=inp.today_bars,
            past_days=dict(inp.past_days),
            past_day_dates=inp.past_day_dates,
            minute_dataset_digest=inp.minute_dataset_digest,
        )
        with self.assertRaisesRegex(ValueError, "constructed only via"):
            Cand1TurnoverDayInput(**base)
        with self.assertRaisesRegex(ValueError, "constructed only via"):
            Cand1TurnoverDayInput(**base, _seal=object())
        self.assertFalse(is_official_cand1_turnover_input(object()))
        self.assertFalse(is_official_cand1_turnover_input(base))
        with self.assertRaisesRegex(ValueError, "official CAND1"):
            require_official_cand1_turnover_input(object())

        seal = ein2_mod._OFFICIAL_BUILDER_SEAL
        ok = Cand1TurnoverDayInput(**base, _seal=seal)
        self.assertEqual(ok, inp)

        first_past = inp.past_day_dates[0]
        other_day_bars = inp.past_days[first_past]
        bad_cases: list[tuple[dict, str]] = [
            ({"code": "1001"}, "5-character"),
            ({"evaluation_day": datetime(2024, 12, 18)}, "not datetime"),
            ({"past_day_dates": tuple(reversed(inp.past_day_dates))}, "ascending"),
            ({"past_day_dates": inp.past_day_dates[1:]}, "sorted"),
            ({"past_days": {**base["past_days"], _EVAL_DAY: ()},
              "past_day_dates": inp.past_day_dates + (_EVAL_DAY,)},
             "strictly before"),
            ({"past_days": {**base["past_days"], datetime(2024, 11, 1): ()}},
             "not datetime"),
            ({"today_bars": other_day_bars}, "today bar date mismatch"),
            ({"today_bars": list(inp.today_bars)}, "tuple"),
            ({"today_bars": (object(),)}, "TurnoverBar"),
            ({"past_days": {**base["past_days"], first_past: inp.today_bars}},
             "past bar date mismatch"),
            ({"minute_dataset_digest": "A" * 64}, "minute_dataset_digest"),
        ]
        for override, pattern in bad_cases:
            with self.subTest(override=list(override)):
                with self.assertRaisesRegex(ValueError, pattern):
                    Cand1TurnoverDayInput(**{**base, **override}, _seal=seal)

    def test_module_does_not_import_ca1(self) -> None:
        # 退行検知: ein2_evaluation_inputs が ca1_causal_audit (ca1 系) を import し、
        # 純粋監査モジュールとの分離が崩れる退行で赤になる
        src = Path(ein2_mod.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        names: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.append(node.module or "")
                names.extend(a.name for a in node.names)
        self.assertTrue(names)
        self.assertFalse([n for n in names if "ca1" in n], names)


if __name__ == "__main__":
    unittest.main()
