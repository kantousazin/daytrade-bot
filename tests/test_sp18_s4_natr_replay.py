"""SP-18 S4: NATR14 エントリー時点フィルターの replay 配線テスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
前提は test_imp1_filter.py / test_replay.py と同じ合成データ
(レンジ H=1010/L=990, stop=1000, 9:15 ブレイク足 v=200 で出来高倍率 2.0)。
natr_filter はテスト側でのみ import する (replay は値の比較だけで判定する)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import natr_filter  # noqa: E402
from daytrade_bot.natr_filter import DailyBar  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
DAY2 = date(2026, 12, 2)
CODE = "11111"
THETA = Decimal("0.010")


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def window_bars(day: date) -> list[MinuteBar]:
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(15)]


def trade_bars(day: date) -> list[MinuteBar]:
    return window_bars(day) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),   # ブレイク確定足
        bar(day, 9, 16, 1030, 1035, 1028, 1032),        # 約定足
        bar(day, 11, 20, 1036, 1038, 1034, 1036),       # E4 強制決済足
        bar(day, 15, 20, 1040, 1042, 1038, 1040),       # E0 強制決済足
    ]


def repeated_break_bars(day: date) -> list[MinuteBar]:
    # 9:15/9:16/9:17 の3分連続でブレイク (Close>1010 かつ v=200) が成立する
    return window_bars(day) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),
        bar(day, 9, 16, 1020, 1030, 1018, 1025, 200),
        bar(day, 9, 17, 1025, 1035, 1022, 1030, 200),
        bar(day, 15, 20, 1040, 1042, 1038, 1040),
    ]


def run(days, engine_cfg, **kw):
    return run_historical_replay(
        days,
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=engine_cfg, **kw)


def natr_engine(**kw) -> EngineConfig:
    kw.setdefault("volume_participation_rate", None)
    kw.setdefault("apply_natr_filter", True)
    kw.setdefault("natr_theta", THETA)
    return EngineConfig(**kw)


def base_engine(**kw) -> EngineConfig:
    kw.setdefault("volume_participation_rate", None)
    return EngineConfig(**kw)


def day_input(day: date, bars_by_code, natr_by_code=None, **kw) -> DayInput:
    if natr_by_code is not None:
        kw["natr_by_code"] = natr_by_code
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: Decimal("1000") for c in bars_by_code}, **kw)


def daily_series(half_range: Decimal, n: int = 15) -> list[DailyBar]:
    # close=1000 固定・high/low=1000±half_range → TR=2*half_range、NATR14=TR/1000
    start = date(2026, 11, 1)
    return [DailyBar(day=start + timedelta(days=i), high=Decimal("1000") + half_range,
                     low=Decimal("1000") - half_range, close=Decimal("1000"))
            for i in range(n)]


class TestFlagOffIdentity(unittest.TestCase):
    def test_off_result_identical_with_or_without_natr_map(self):
        # 退行: フラグ無効でも natr_by_code を参照・検証すると従来挙動が崩れて赤
        bars = {CODE: trade_bars(DAY1), "22222": trade_bars(DAY1)}
        plain = run([day_input(DAY1, bars)], base_engine())
        with_map = run([day_input(DAY1, bars, {CODE: Decimal("0.0001"),
                                               "22222": None})], base_engine())
        garbage = run([day_input(DAY1, bars, {CODE: 0.5, "22222": True})],
                      base_engine(natr_theta=Decimal("-1")))
        self.assertEqual(len(plain.trades), 2)
        for other in (with_map, garbage):
            self.assertEqual(plain.trades, other.trades)
            self.assertEqual(plain.rejected_counts, other.rejected_counts)
            self.assertEqual(plain.events, other.events)
            self.assertEqual(plain, other)

    def test_off_theta_not_validated(self):
        # 退行: フラグ無効時に natr_theta を検証すると既存設定が ValueError になり赤
        for theta in (None, Decimal("0"), Decimal("-1"), Decimal("NaN"), 0.01, True):
            EngineConfig(natr_theta=theta)


class TestNatrDecision(unittest.TestCase):
    def test_at_threshold_allowed(self):
        # 退行: θちょうど (>=) を弾くと境界仕様がずれて赤
        res = run([day_input(DAY1, {CODE: trade_bars(DAY1)}, {CODE: Decimal("0.01")})],
                  natr_engine())
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].code, CODE)
        self.assertNotIn("natr_below_threshold", res.rejected_counts)
        self.assertNotIn("natr_missing", res.rejected_counts)

    def test_below_threshold_rejected(self):
        # 退行: θ未満を通す/理由コードを取り違えるとフィルターが無効化して赤
        res = run([day_input(DAY1, {CODE: trade_bars(DAY1)},
                             {CODE: Decimal("0.0099")})], natr_engine())
        self.assertEqual(res.trades, ())
        self.assertEqual(res.rejected_counts.get("natr_below_threshold"), 1)
        self.assertNotIn("natr_missing", res.rejected_counts)

    def test_none_and_missing_key_rejected_as_missing(self):
        # 退行: None・鍵欠落で通す (fail-open) と PiT 値なしに発火して赤
        for natr_map in ({CODE: None}, {}, None):
            with self.subTest(natr_map=natr_map):
                res = run([day_input(DAY1, {CODE: trade_bars(DAY1)}, natr_map)],
                          natr_engine())
                self.assertEqual(res.trades, ())
                self.assertEqual(res.rejected_counts.get("natr_missing"), 1)
                self.assertNotIn("natr_below_threshold", res.rejected_counts)

    def test_rejection_recorded_once_per_code_day(self):
        # 退行: ブレイクが続く毎分で棄却を重複記録すると件数が膨らみ赤
        bars = {CODE: repeated_break_bars(DAY1)}
        off = run([day_input(DAY1, bars)], base_engine())
        self.assertEqual(len(off.trades), 1)   # 前提: フィルター無効なら約定する
        res = run([day_input(DAY1, bars, {CODE: Decimal("0.005")})],
                  natr_engine(collect_rejection_records=True))
        self.assertEqual(res.trades, ())
        self.assertEqual(res.rejected_counts.get("natr_below_threshold"), 1)
        self.assertEqual(len(res.rejection_records), 1)
        rec = res.rejection_records[0]
        self.assertEqual(rec.signal_bar_time,
                         datetime.combine(DAY1, time(9, 15), tzinfo=JST))
        self.assertEqual(rec.reference_price, Decimal("1020"))

    def test_record_resets_per_day(self):
        # 退行: 初回記録の集合を日を跨いで持ち越すと翌日の棄却が記録されず赤
        days = [day_input(DAY1, {CODE: trade_bars(DAY1)}, {CODE: None}),
                day_input(DAY2, {CODE: trade_bars(DAY2)}, {CODE: None})]
        res = run(days, natr_engine())
        self.assertEqual(res.rejected_counts.get("natr_missing"), 2)

    def test_e4_filter_applies(self):
        # 退行: E4 経路で NATR 判定が効かない/許可銘柄まで弾くと赤
        e4_ok = run([day_input(DAY1, {CODE: trade_bars(DAY1)}, {CODE: Decimal("0.02")})],
                    natr_engine(exit_variant="E4"))
        self.assertEqual(len(e4_ok.trades), 1)
        self.assertEqual(e4_ok.trades[0].exit_reason.value, "force_close_1120")
        e4_ng = run([day_input(DAY1, {CODE: trade_bars(DAY1)}, {CODE: Decimal("0.005")})],
                    natr_engine(exit_variant="E4"))
        self.assertEqual(e4_ng.trades, ())
        self.assertEqual(e4_ng.rejected_counts.get("natr_below_threshold"), 1)
        e4_none = run([day_input(DAY1, {CODE: trade_bars(DAY1)}, {CODE: None})],
                      natr_engine(exit_variant="E4"))
        self.assertEqual(e4_none.trades, ())
        self.assertEqual(e4_none.rejected_counts.get("natr_missing"), 1)


class TestSubuniverseUnchanged(unittest.TestCase):
    def test_rejected_codes_consume_slots_no_promotion(self):
        # 退行: NATR 不合格銘柄を当日ユニバースから除外して46位を繰り上げると赤
        codes = [f"{10000 + i}" for i in range(47)]
        bars = {c: trade_bars(DAY1) for c in codes}
        natr = {c: None for c in codes[:45]}
        natr[codes[45]] = Decimal("0.05")   # 46位・47位は NATR 合格
        natr[codes[46]] = Decimal("0.05")
        on = run([day_input(DAY1, bars, natr, ranked_codes=codes)], natr_engine())
        off = run([day_input(DAY1, bars, natr, ranked_codes=codes)], base_engine())
        self.assertEqual(len(on.subuniverse_diagnostics), 1)
        self.assertEqual(on.subuniverse_diagnostics[0].selection,
                         off.subuniverse_diagnostics[0].selection)
        self.assertEqual(on.subuniverse_shortage_days, off.subuniverse_shortage_days)
        sel = on.subuniverse_diagnostics[0].selection
        self.assertEqual(sel.new_codes, tuple(codes[:45]))
        self.assertEqual(sel.capped_out, tuple(codes[45:]))
        # 45枠すべて不許可でも枠外の合格銘柄は約定しない (繰り上げなし)
        self.assertEqual(on.trades, ())
        self.assertEqual(on.rejected_counts.get("natr_missing"), 45)


class TestFailClosed(unittest.TestCase):
    def test_invalid_natr_values_raise(self):
        # 退行: NaN/inf/負値/float/bool の NATR を黙って比較・通過させると赤
        for bad in (Decimal("NaN"), Decimal("Infinity"), Decimal("-0.01"),
                    0.02, True, False):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    run([day_input(DAY1, {CODE: trade_bars(DAY1)}, {CODE: bad})],
                        natr_engine())

    def test_invalid_value_on_later_day_raises(self):
        # 退行: 2日目以降の natr_by_code を検証しないと不正値が素通りして赤
        days = [day_input(DAY1, {CODE: trade_bars(DAY1)}, {CODE: Decimal("0.02")}),
                day_input(DAY2, {CODE: trade_bars(DAY2)}, {"99999": Decimal("NaN")})]
        with self.assertRaises(ValueError):
            run(days, natr_engine())

    def test_invalid_value_for_uncandidate_code_raises(self):
        # 退行: 候補判定に到達した銘柄だけ検証すると対象外銘柄の不正値が素通りして赤
        with self.assertRaises(ValueError):
            run([day_input(DAY1, {CODE: trade_bars(DAY1)},
                           {CODE: Decimal("0.02"), "99999": Decimal("-1")})],
                natr_engine())

    def test_invalid_theta_raises_when_enabled(self):
        # 退行: フラグ有効時に θ の None/0/負/NaN/非Decimal を許すと全銘柄通過等で赤
        for bad in (None, Decimal("0"), Decimal("-0.01"), Decimal("NaN"),
                    Decimal("Infinity"), 0.01, True):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    EngineConfig(apply_natr_filter=True, natr_theta=bad)

    def test_imp1_combination_raises(self):
        # 退行: IMP-1 と NATR の併用を許すと判定順・棄却理由が未定義になり赤
        with self.assertRaises(ValueError):
            EngineConfig(apply_natr_filter=True, natr_theta=THETA,
                         apply_imp1_filter=True)

    def test_external_intents_combination_raises(self):
        # 退行: 外部インテント経路と併用できると NATR 判定が素通りされ赤
        with self.assertRaises(ValueError):
            run([day_input(DAY1, {CODE: trade_bars(DAY1)}, {CODE: Decimal("0.02")})],
                natr_engine(), external_intents={})


class TestAllowsEntryEquivalence(unittest.TestCase):
    def test_replay_decision_matches_allows_entry(self):
        # 退行: replay の比較方向・境界・None 扱いが natr_filter.allows_entry と食い違うと赤
        cases = {
            "boundary": daily_series(Decimal("5")),     # NATR=0.010 (θちょうど)
            "above": daily_series(Decimal("10")),       # NATR=0.020
            "below": daily_series(Decimal("4")),        # NATR=0.008
            "short": daily_series(Decimal("10"), n=10),  # TR<14 本 → None
        }
        seen = set()
        for name, daily in cases.items():
            with self.subTest(case=name):
                value = natr_filter.natr14(daily, DAY1)
                expected = natr_filter.allows_entry(daily, DAY1, THETA)
                seen.add(expected)
                res = run([day_input(DAY1, {CODE: trade_bars(DAY1)}, {CODE: value})],
                          natr_engine())
                self.assertEqual(len(res.trades) == 1, expected)
                if not expected:
                    self.assertEqual(res.trades, ())
        self.assertEqual(seen, {True, False})   # 前提: 許可・不許可の両方を検証した


if __name__ == "__main__":
    unittest.main()
