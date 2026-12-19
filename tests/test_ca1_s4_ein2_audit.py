"""CA-1 S4: DayInput と EIN-2 公式入力の因果照合＋②③注入テスト。

合成在庫のみ (data/・実データは読まない)。合成在庫とバー生成は
EIN-2 テストのヘルパーを再利用する。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, time
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ein2_evaluation_inputs import (  # noqa: E402
    _TRADING_DAYS_ISO,
    _build_synthetic_inventory,
    _make_bars,
    _make_builder,
)
from daytrade_bot.ca1_causal_audit import (  # noqa: E402
    CausalAuditViolation,
    audit_dayinput_against_ein2,
)
from daytrade_bot.ein2_evaluation_inputs import CausalTimestamp  # noqa: E402
from daytrade_bot.replay import DayInput  # noqa: E402

D = date(2024, 12, 10)
A, B, C = "10010", "10020", "10030"


def _default_bars(code, day):
    # C は当日0バー (窓不成立 -> EIN-2 は前引けを付与する)
    if code == C and day == D:
        return ()
    return _make_bars(day)


def _build(root, bars_fn=_default_bars, **inventory_kwargs):
    manifest = _build_synthetic_inventory(root, **inventory_kwargs)
    builder = _make_builder(root, manifest)
    with patch("daytrade_bot.evaluation_window.load_day",
               side_effect=lambda _c, code, day: bars_fn(code, day)):
        return builder.build_day(
            D.isoformat(), minute_cache_dir=root, pmax=Decimal("5000"),
            range_minutes=15, rvol_lookback_days=2)


def _day(inputs, bars_fn=_default_bars):
    return DayInput(
        trading_date=inputs.evaluation_day,
        bars_by_code={c: bars_fn(c, D) for c in inputs.subuniverse.new_codes},
        prev_closes=dict(inputs.prev_closes),
        topix500_codes=inputs.topix500_codes,
        sector_map=dict(inputs.sector_map),
        rvol_by_code=dict(inputs.rvol),
        adj_factors=dict(inputs.adj_factors),
        ranked_codes=inputs.ranked_codes,
    )


class TestAuditDayinputAgainstEin2(unittest.TestCase):
    def test_consistent_day_passes_including_no_window_code(self):
        # 退行: 正しいつなぎ目 (窓成立 t_end=09:15 と当日0バーの前引け) を誤警報で止めると赤
        with tempfile.TemporaryDirectory() as tmp:
            inputs = _build(Path(tmp))
            self.assertEqual(inputs.rvol_available_at[A],
                             CausalTimestamp.intraday(D, time(9, 15)))
            self.assertEqual(inputs.rvol_available_at[C],
                             CausalTimestamp.intraday(D, time(11, 30)))
            audit_dayinput_against_ein2(_day(inputs), inputs)

    def test_ranked_none_fallback_detected(self):
        # 退行: ranked_codes=None の挿入順フォールバックを正式経路で通すと赤
        with tempfile.TemporaryDirectory() as tmp:
            inputs = _build(Path(tmp))
            with self.assertRaisesRegex(CausalAuditViolation, "ranked_codes is None"):
                audit_dayinput_against_ein2(
                    replace(_day(inputs), ranked_codes=None), inputs)

    def test_same_day_close_in_prev_closes_detected(self):
        # 退行: prev_closes の値照合を落とし当日の終値相当の差し込みを通すと赤
        with tempfile.TemporaryDirectory() as tmp:
            inputs = _build(Path(tmp))
            day = _day(inputs)
            poisoned = dict(day.prev_closes)
            poisoned[A] = poisoned[A] + Decimal("777")
            with self.assertRaisesRegex(CausalAuditViolation, "prev_closes"):
                audit_dayinput_against_ein2(
                    replace(day, prev_closes=poisoned), inputs)

    def test_rvol_available_at_one_minute_early_detected(self):
        # 退行: rvol_available_at を t_end-1分に偽装してもバー再計算と照合せず通すと赤
        with tempfile.TemporaryDirectory() as tmp:
            inputs = _build(Path(tmp))
            early = dict(inputs.rvol_available_at)
            early[A] = CausalTimestamp.intraday(D, time(9, 14))
            with self.assertRaisesRegex(CausalAuditViolation, "rvol_available_at"):
                audit_dayinput_against_ein2(
                    _day(inputs), replace(inputs, rvol_available_at=early))

    def test_other_mismatches_fail_closed(self):
        # 退行: 日付・順序・Adj・非公式入力・バーキー欠落・他日バーのどれかを通すと赤
        with tempfile.TemporaryDirectory() as tmp:
            inputs = _build(Path(tmp))
            day = _day(inputs)
            bars = dict(day.bars_by_code)
            cases = {
                "date": replace(day, trading_date=date(2024, 12, 11)),
                "ranked order": replace(
                    day, ranked_codes=tuple(reversed(day.ranked_codes))),
                "adj": replace(day, adj_factors={
                    **day.adj_factors, A: Decimal("2")}),
                "missing bars": replace(day, bars_by_code={
                    c: b for c, b in bars.items() if c != B}),
                "other day bar": replace(day, bars_by_code={
                    **bars, B: _make_bars(date(2024, 12, 11))}),
            }
            for name, bad in cases.items():
                with self.subTest(name=name):
                    with self.assertRaises(CausalAuditViolation):
                        audit_dayinput_against_ein2(bad, inputs)
            with self.assertRaises(CausalAuditViolation):
                audit_dayinput_against_ein2(day, {"evaluation_day": D})


class TestEin2Injections(unittest.TestCase):
    def test_t_end_bar_extreme_volume_does_not_change_rvol(self):
        # 退行: RVOL分子がラベル=t_end (1分先) のバーを含むようになると赤
        # (EIN-2の切り詰めと cumulative_volume_until の二重ガードで、
        #  片方だけを無効化する変異は生き残りうる)
        def poisoned(code, day):
            bars = _default_bars(code, day)
            if code == A and day == D:
                assert bars[-1].ts.time() == time(9, 15)  # t_end ラベル
                bars = bars[:-1] + (replace(bars[-1], volume=10 ** 9),)
            return bars

        with tempfile.TemporaryDirectory() as t1, \
                tempfile.TemporaryDirectory() as t2:
            clean = _build(Path(t1))
            dirty = _build(Path(t2), bars_fn=poisoned)
            self.assertIsNotNone(clean.rvol[A])
            self.assertEqual(dict(dirty.rvol), dict(clean.rvol))
            self.assertEqual(dict(dirty.rvol_available_at),
                             dict(clean.rvol_available_at))

    def test_later_roll_only_code_poisoning_does_not_change_decisions(self):
        # 退行: 後のロールにしか出ない銘柄の d-1 以前の日足が当日の
        # ranked・subuniverse・RVOL へ漏れるようになると赤
        rolls = dict(codes_roll1=(A, B), codes_roll2=(A, B, C))
        overrides = {
            (d, C): {"O": 9000, "H": 9100, "L": 8900, "C": 9050,
                     "Vo": 999999999}
            for d in _TRADING_DAYS_ISO if d < D.isoformat()
        }
        with tempfile.TemporaryDirectory() as t1, \
                tempfile.TemporaryDirectory() as t2:
            clean = _build(Path(t1), **rolls)
            dirty = _build(Path(t2), daily_overrides=overrides, **rolls)
            # 毒が和集合の prev_closes までは実際に届いていること
            self.assertNotEqual(dirty.prev_closes[C], clean.prev_closes[C])
            self.assertEqual(dirty.ranked_codes, clean.ranked_codes)
            self.assertEqual(dirty.subuniverse, clean.subuniverse)
            self.assertEqual(dict(dirty.rvol), dict(clean.rvol))
            self.assertEqual(dict(dirty.rvol_available_at),
                             dict(clean.rvol_available_at))


if __name__ == "__main__":
    unittest.main()
