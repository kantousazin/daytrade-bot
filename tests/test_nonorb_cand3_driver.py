"""SP-19 N2: nonorb_cand3_driver (CAND3 オフセット意図ドライバ) のテスト。

合成バーのみを使う (data/ は読まない)。
"""
from __future__ import annotations

import sys
import unittest
from dataclasses import replace
from pathlib import Path
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import session_momentum as sm
from daytrade_bot.nonorb_binding import all_bindings
from daytrade_bot.nonorb_cand3_driver import (Cand3DriverResult, Cand3OffsetIntent,
                                              Cand3Skip, cand3_intents_for_binding,
                                              cand3_intents_for_day)
from daytrade_bot.replay import DayInput
from daytrade_bot.session_momentum import (SessionMomentumParams,
                                           run_session_momentum_day)
from daytrade_bot.strategy_orb import MinuteBar

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 3, 2)
PARAMS = SessionMomentumParams.from_registry()


def bar(hh: int, mm: int, o, h, l, c, v: int, day: date = DAY) -> MinuteBar:
    return MinuteBar(ts=datetime(day.year, day.month, day.day, hh, mm, tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


# 前場: O_AM=1000, C_AM=1030 (r_AM=0.03), H_AM=1030, L_AM=998, VWAP_AM≈1013.7 < C_AM
AM_OK = [
    bar(9, 0, 1000, 1005, 998, 1004, 10000),
    bar(10, 0, 1004, 1020, 1003, 1018, 10000),
    bar(11, 30, 1018, 1030, 1015, 1030, 10000),
]
SIGNAL_BAR = bar(12, 30, 1030, 1040, 1029, 1038, 20000)   # C_t>H_AM, C_t>=O_PM
AFTER_SIGNAL = [
    bar(12, 31, 1039, 1042, 1036, 1040, 5000),            # エントリーバー
    bar(15, 20, 1045, 1046, 1044, 1045, 3000),            # 強制決済バー
]
BARS_OK = AM_OK + [SIGNAL_BAR] + AFTER_SIGNAL
H_AM = Decimal("1030")
L_AM = Decimal("998")


def day_input(bars_by_code, **kw) -> DayInput:
    kw.setdefault("prev_closes", {})
    return DayInput(trading_date=DAY, bars_by_code=bars_by_code, **kw)


def run_driver(bars, code: str = "7203") -> Cand3DriverResult:
    return cand3_intents_for_day(day_input({code: bars}), PARAMS)


class TestSignalConsistency(unittest.TestCase):
    def test_intent_matches_session_momentum_trade(self):
        # 回帰: シグナル時刻・C_t・W が自己シミュレータと一致し、
        # 約定時の stop_price = entry_price - stop_width が成り立つ (N2 の等価性の要)
        trade, sk = run_session_momentum_day("7203", DAY, BARS_OK, PARAMS)
        self.assertIsNotNone(trade, sk)
        res = run_driver(BARS_OK)
        self.assertEqual(len(res.intents), 1)
        self.assertEqual(res.skips, ())
        it = res.intents[0]
        self.assertEqual(it.candidate_id, sm.CANDIDATE_ID)
        self.assertEqual(it.code, "7203")
        self.assertEqual(it.trading_date, DAY)
        self.assertEqual(it.signal_time, trade.signal_time)
        self.assertEqual(it.ref_price, SIGNAL_BAR.close)
        self.assertEqual(it.stop_width, PARAMS.k_stop * (H_AM - L_AM))
        self.assertEqual(it.am_high, H_AM)
        self.assertEqual(it.am_low, L_AM)
        self.assertEqual(trade.stop_price, trade.entry_price - it.stop_width)
        self.assertEqual(it.stop_estimate, it.ref_price - it.stop_width)

    def test_input_order_irrelevant(self):
        # 回帰: バー入力順が逆でも (検証で JST ソートされるため) 同じ意図になる
        self.assertEqual(run_driver(list(reversed(BARS_OK))), run_driver(BARS_OK))


SKIP_CASES = {
    "am_bars_lt_2": (
        [AM_OK[0], SIGNAL_BAR] + AFTER_SIGNAL, sm.SKIP_NO_AM_BARS),
    "am_range_zero": (
        [bar(9, 0, 1000, 1000, 1000, 1000, 1000),
         bar(11, 30, 1000, 1000, 1000, 1000, 1000),
         bar(12, 30, 1000, 1010, 1000, 1010, 20000)] + AFTER_SIGNAL,
        sm.SKIP_AM_RANGE_ZERO),
    "r_am_below": (
        [bar(9, 0, 1000, 1005, 998, 1004, 10000),
         bar(11, 30, 1004, 1012, 1003, 1010, 10000),
         SIGNAL_BAR] + AFTER_SIGNAL, sm.SKIP_R_AM_OUT),
    "r_am_above": (
        [bar(9, 0, 1000, 1005, 998, 1004, 10000),
         bar(11, 30, 1020, 1070, 1019, 1070, 10000),
         bar(12, 30, 1070, 1080, 1069, 1078, 20000)] + AFTER_SIGNAL,
        sm.SKIP_R_AM_OUT),
    "am_volume_zero": (
        [replace(b, volume=0) for b in AM_OK] + [SIGNAL_BAR] + AFTER_SIGNAL,
        sm.SKIP_AM_VOLUME_ZERO),
    "below_vwap": (
        [bar(9, 0, 1000, 1100, 999, 1090, 100000),
         bar(11, 30, 1030, 1031, 1020, 1030, 100),
         bar(12, 30, 1100, 1110, 1099, 1105, 20000)] + AFTER_SIGNAL,
        sm.SKIP_BELOW_VWAP),
    "no_pm_bar": (list(AM_OK), sm.SKIP_NO_PM_BAR),
    "pm_bar_after_window": (
        AM_OK + [bar(13, 1, 1030, 1040, 1029, 1038, 20000),
                 bar(13, 2, 1039, 1042, 1036, 1040, 5000),
                 AFTER_SIGNAL[1]], sm.SKIP_NO_PM_BAR),
    "no_breakout_close_le_h_am": (
        AM_OK + [bar(12, 30, 1028, 1029, 1020, 1025, 20000)] + AFTER_SIGNAL,
        sm.SKIP_NO_BREAKOUT),
    "no_breakout_close_lt_open": (
        AM_OK + [bar(12, 30, 1040, 1045, 1031, 1035, 20000)] + AFTER_SIGNAL,
        sm.SKIP_NO_BREAKOUT),
}


class TestSkipParity(unittest.TestCase):
    def test_skip_reason_matches_session_momentum(self):
        # 回帰: シグナル前段の各不成立で、ドライバのスキップ理由が自己シミュレータと
        # 同一 (判定順 am数->レンジ->r_AM->VWAP(出来高0含む)->後場窓->ブレイク を保持)
        for name, (bars, expected) in SKIP_CASES.items():
            with self.subTest(case=name):
                trade, sk = run_session_momentum_day("7203", DAY, bars, PARAMS)
                self.assertIsNone(trade)
                self.assertEqual(len(sk), 1)
                self.assertEqual(sk[0].reason, expected)
                res = run_driver(bars)
                self.assertEqual(res.intents, ())
                self.assertEqual(len(res.skips), 1)
                s = res.skips[0]
                self.assertIsInstance(s, Cand3Skip)
                self.assertEqual(s.reason, sk[0].reason)
                self.assertEqual(s.code, "7203")
                self.assertEqual(s.trading_date, DAY)


class TestFutureReference(unittest.TestCase):
    def test_later_bars_do_not_change_intent(self):
        # 回帰: シグナルバー後のバーの追加・価格/出来高の改変は意図を変えない (未来参照なし)
        base = run_driver(BARS_OK).intents
        mutated_after = [
            bar(12, 31, 900, 950, 800, 820, 1),
            bar(13, 15, 2000, 2100, 1990, 2050, 999999),
            bar(14, 0, 1000, 1000, 1000, 1000, 0),
            bar(15, 20, 500, 600, 400, 450, 7),
            bar(15, 30, 3000, 3001, 2999, 3000, 12345),
        ]
        res = run_driver(AM_OK + [SIGNAL_BAR] + mutated_after)
        self.assertEqual(res.intents, base)
        self.assertEqual(res.skips, ())

    def test_bars_after_signal_removed(self):
        # 回帰: シグナルバー以降が無くても意図は同一 (自己シミュレータは
        # no_entry_bar で見送り得るが、執行層は N6 の責務なのでパリティは問わない)
        base = run_driver(BARS_OK).intents
        res = run_driver(AM_OK + [SIGNAL_BAR])
        self.assertEqual(res.intents, base)
        self.assertEqual(len(res.intents), 1)

    def test_execution_layer_skips_not_applied(self):
        # 回帰: 自己シミュレータの執行層スキップ (signal_volume_below_min) は
        # ドライバでは適用しない (SP-19 N2 の差異注記)
        low_vol = AM_OK + [replace(SIGNAL_BAR, volume=10)] + AFTER_SIGNAL
        trade, sk = run_session_momentum_day("7203", DAY, low_vol, PARAMS)
        self.assertIsNone(trade)
        self.assertEqual(sk[0].reason, sm.SKIP_LOW_VOLUME)
        res = run_driver(low_vol)
        self.assertEqual(len(res.intents), 1)
        self.assertEqual(res.intents[0].ref_price, SIGNAL_BAR.close)


def _intent_kwargs(**over):
    kw = dict(candidate_id=sm.CANDIDATE_ID, code="7203", trading_date=DAY,
              signal_time=datetime(2026, 3, 2, 12, 30, tzinfo=JST),
              ref_price=Decimal("1038"), stop_width=Decimal("16"),
              am_high=Decimal("1030"), am_low=Decimal("998"))
    kw.update(over)
    return kw


class TestIntentValidation(unittest.TestCase):
    def test_valid_intent(self):
        # 回帰: 正常値は構築でき、stop_estimate = ref_price - stop_width
        it = Cand3OffsetIntent(**_intent_kwargs())
        self.assertEqual(it.stop_estimate, Decimal("1022"))

    def test_invalid_fields_raise(self):
        # 回帰: fail-closed。W>=ref・W<=0・非有限・候補ID違い・naive 時刻・
        # 空コード・am_high<=am_low は ValueError
        bad = {
            "stop_width_eq_ref": {"stop_width": Decimal("1038")},
            "stop_width_gt_ref": {"stop_width": Decimal("2000")},
            "stop_width_zero": {"stop_width": Decimal("0")},
            "stop_width_negative": {"stop_width": Decimal("-1")},
            "stop_width_nan": {"stop_width": Decimal("NaN")},
            "stop_width_float": {"stop_width": 16.0},
            "wrong_candidate": {"candidate_id": "CAND1-E0"},
            "naive_signal_time": {"signal_time": datetime(2026, 3, 2, 12, 30)},
            "empty_code": {"code": ""},
            "ref_price_inf": {"ref_price": Decimal("Infinity")},
            "am_high_le_low": {"am_high": Decimal("998")},
            "am_low_zero": {"am_low": Decimal("0")},
        }
        for name, over in bad.items():
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    Cand3OffsetIntent(**_intent_kwargs(**over))


class TestBindingEntry(unittest.TestCase):
    def test_cand3_binding_delegates(self):
        # 回帰: 既定台帳の CAND3-E0 バインディング経由でも直接呼び出しと同一結果
        (b,) = all_bindings("CAND3-E0")
        di = day_input({"7203": BARS_OK})
        self.assertEqual(cand3_intents_for_binding(di, b),
                         cand3_intents_for_day(di, PARAMS))
        self.assertEqual(len(cand3_intents_for_binding(di, b).intents), 1)

    def test_cand1_binding_rejected(self):
        # 回帰: CAND1 バインディングは ValueError (候補取り違えの fail-closed)
        b = all_bindings("CAND1-E0")[0]
        with self.assertRaises(ValueError):
            cand3_intents_for_binding(day_input({"7203": BARS_OK}), b)

    def test_non_binding_and_bad_params_rejected(self):
        # 回帰: バインディング以外・SessionMomentumParams 以外は ValueError
        di = day_input({"7203": BARS_OK})
        with self.assertRaises(ValueError):
            cand3_intents_for_binding(di, PARAMS)
        with self.assertRaises(ValueError):
            cand3_intents_for_day(di, all_bindings("CAND1-E0")[0].params)
        with self.assertRaises(ValueError):
            cand3_intents_for_day(di, None)


class TestMultiCode(unittest.TestCase):
    def test_sorted_and_one_per_code(self):
        # 回帰: 銘柄コード昇順・1銘柄1件 (意図またはスキップ)。入力 Mapping 順に依存しない
        di = day_input({
            "9984": BARS_OK,
            "6758": list(AM_OK),            # 後場バーなし -> スキップ
            "1301": BARS_OK,
        })
        res = cand3_intents_for_day(di, PARAMS)
        self.assertEqual([i.code for i in res.intents], ["1301", "9984"])
        self.assertEqual([(s.code, s.reason) for s in res.skips],
                         [("6758", sm.SKIP_NO_PM_BAR)])
        codes = [i.code for i in res.intents]
        self.assertEqual(len(codes), len(set(codes)))

    def test_one_signal_one_skip(self):
        # 回帰: 2銘柄 (1件シグナル・1件スキップ) で結果が分かれる
        di = day_input({"7203": SKIP_CASES["no_breakout_close_le_h_am"][0],
                        "4063": BARS_OK})
        res = cand3_intents_for_day(di, PARAMS)
        self.assertEqual([i.code for i in res.intents], ["4063"])
        self.assertEqual([s.code for s in res.skips], ["7203"])
        self.assertEqual(res.skips[0].reason, sm.SKIP_NO_BREAKOUT)

    def test_other_day_input_fields_unused(self):
        # 回帰: trading_date / bars_by_code 以外の DayInput フィールドは読まない
        di = DayInput(trading_date=DAY, bars_by_code={"7203": BARS_OK},
                      prev_closes=None, topix500_codes=None, sector_map=None,
                      rvol_by_code=None, adj_factors=None, ranked_codes=None)
        self.assertEqual(cand3_intents_for_day(di, PARAMS),
                         run_driver(BARS_OK))

    def test_empty_day(self):
        # 回帰: 銘柄0件なら空結果
        res = cand3_intents_for_day(day_input({}), PARAMS)
        self.assertEqual(res, Cand3DriverResult(intents=(), skips=()))


class TestInvalidBars(unittest.TestCase):
    def test_invalid_bars_fail_whole_day(self):
        # 回帰: 不正バー (重複 ts・他日バー・非有限価格) は ValueError で日全体を止める
        # (他銘柄が正常でも結果を部分的に返さない = SP-18 S3 前例)
        cases = {
            "duplicate_ts": BARS_OK + [AM_OK[0]],
            "other_day": BARS_OK + [bar(10, 0, 1000, 1001, 999, 1000, 10,
                                        day=date(2026, 3, 3))],
            "non_finite": AM_OK + [replace(SIGNAL_BAR, close=Decimal("NaN"))]
                          + AFTER_SIGNAL,
            "non_finite_after_signal": AM_OK + [SIGNAL_BAR]
                                       + [replace(AFTER_SIGNAL[0],
                                                  open=Decimal("Infinity"))],
        }
        for name, bad in cases.items():
            with self.subTest(case=name):
                di = day_input({"1301": BARS_OK, "7203": bad})
                with self.assertRaises(ValueError):
                    cand3_intents_for_day(di, PARAMS)

    def test_non_day_input_rejected(self):
        # 回帰: DayInput 以外は ValueError
        with self.assertRaises(ValueError):
            cand3_intents_for_day({"7203": BARS_OK}, PARAMS)


if __name__ == "__main__":
    unittest.main()
