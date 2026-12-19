"""P0-NONORB-02 候補3-E0 前場→後場セッション継続モメンタム (session_momentum) のテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.nonorb_preregistry import NONORB_REGISTRY
from daytrade_bot.session_momentum import (
    EXIT_FORCE_1520,
    EXIT_FORCE_1530,
    EXIT_STOP,
    JST,
    OVERNIGHT_ANOMALY,
    SKIP_BELOW_VWAP,
    SKIP_LOW_VOLUME,
    SKIP_NO_BREAKOUT,
    SKIP_R_AM_OUT,
    SessionMomentumParams,
    run_session_momentum,
    run_session_momentum_day,
    stage1_verdict,
)
from daytrade_bot.strategy_orb import MinuteBar

DAY = date(2026, 6, 1)
CODE = "7203"
P = SessionMomentumParams.from_registry()


def bar(hh: int, mm: int, o, h, l, c, v: int = 10000, day: date = DAY) -> MinuteBar:
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


# 前場: O_AM=1000, C_AM=1030 (r_AM=+3%), H_AM=1032, L_AM=995 (幅37), VWAP_AM≈1016.3 < C_AM
AM = [
    bar(9, 0, 1000, 1010, 995, 1005),
    bar(10, 0, 1005, 1030, 1000, 1025),
    bar(11, 30, 1025, 1032, 1020, 1030),
]
# 後場最初のバー: 終値 1038 > H_AM=1032 かつ >= O_PM=1030、V_t=20000 → Q_max=2000
SIG = bar(12, 30, 1030, 1040, 1029, 1038, v=20000)
ENTRY = bar(12, 31, 1040, 1045, 1039, 1044)          # P_entry=1040, P_stop=1040-0.5*37=1021.5
MID = bar(13, 0, 1044, 1050, 1043, 1048)
FC = bar(15, 20, 1066, 1067, 1065, 1066)              # 強制決済 open=1066


def base_day() -> list[MinuteBar]:
    return [*AM, SIG, ENTRY, MID, FC]


class TestNormal(unittest.TestCase):
    def test_breakout_entry_next_open_force_close_1520(self):
        # 退行: 特徴量/シグナル/約定/強制決済/粗利計算のいずれかが仕様からずれると赤
        trade, skips = run_session_momentum_day(CODE, DAY, base_day(), P)
        self.assertEqual(skips, [])
        self.assertIsNotNone(trade)
        self.assertEqual(trade.signal_time.time(), time(12, 30))
        self.assertEqual(trade.entry_time.time(), time(12, 31))
        self.assertEqual(trade.entry_price, Decimal("1040"))
        self.assertEqual(trade.qty, 2000)
        self.assertEqual(trade.stop_price, Decimal("1021.5"))
        self.assertEqual(trade.exit_time.time(), time(15, 20))
        self.assertEqual(trade.exit_price, Decimal("1066"))
        self.assertEqual(trade.exit_reason, EXIT_FORCE_1520)
        self.assertEqual(trade.gross_pnl, Decimal("52000"))      # (1066-1040)*2000
        self.assertEqual(trade.gross_bps, Decimal("250"))        # 26/1040*1e4

    def test_unsorted_input_same_result(self):
        # 退行: バーを ts 昇順ソートせず入力順で処理すると赤
        a, _ = run_session_momentum_day(CODE, DAY, base_day(), P)
        b, _ = run_session_momentum_day(CODE, DAY, list(reversed(base_day())), P)
        self.assertEqual(a, b)

    def test_max_qty_caps_quantity(self):
        # 退行: 呼び出し側 max_qty との min を取らず Q_max をそのまま使うと赤
        trade, _ = run_session_momentum_day(CODE, DAY, base_day(), P, max_qty=300)
        self.assertEqual(trade.qty, 300)

    def test_force_close_1530_fallback(self):
        # 退行: 15:20〜15:30未満にバーが無い時の 15:30 フォールバックが欠落すると赤
        bars = [*AM, SIG, ENTRY, MID, bar(15, 30, 1050, 1051, 1049, 1050)]
        trade, _ = run_session_momentum_day(CODE, DAY, bars, P)
        self.assertEqual(trade.exit_reason, EXIT_FORCE_1530)
        self.assertEqual(trade.exit_price, Decimal("1050"))

    def test_overnight_anomaly_recorded_not_in_pnl(self):
        # 退行: 決済不能日を捏造決済したり黙って捨てたりすると赤
        bars = [*AM, SIG, ENTRY, MID]
        res = run_session_momentum({(CODE, DAY): bars}, P)
        self.assertEqual(res.n_trades, 0)
        self.assertEqual(res.total_gross_pnl, Decimal("0"))
        self.assertEqual([s.reason for s in res.skips], [OVERNIGHT_ANOMALY])


class TestNoLookahead(unittest.TestCase):
    def test_high_only_breakout_is_not_signal(self):
        # 退行: 終値ではなく高値で H_AM 上抜けを判定 (バー内先読み) すると赤
        sig = bar(12, 30, 1030, 1040, 1029, 1031, v=20000)   # 高値1040>1032, 終値1031<=1032
        trade, skips = run_session_momentum_day(CODE, DAY, [*AM, sig, ENTRY, MID, FC], P)
        self.assertIsNone(trade)
        self.assertEqual([s.reason for s in skips], [SKIP_NO_BREAKOUT])

    def test_no_rejudge_on_later_window_bars(self):
        # 退行: 最初の後場バー不成立後に窓内の後続バー (12:31 終値1044>H_AM) で再判定すると赤
        sig = bar(12, 30, 1030, 1035, 1029, 1031, v=20000)
        trade, _ = run_session_momentum_day(CODE, DAY, [*AM, sig, ENTRY, MID, FC], P)
        self.assertIsNone(trade)

    def test_entry_is_next_bar_open_not_signal_close(self):
        # 退行: シグナルバーの終値で同一バー約定すると赤
        trade, _ = run_session_momentum_day(CODE, DAY, base_day(), P)
        self.assertNotEqual(trade.entry_price, SIG.close)
        self.assertEqual(trade.entry_price, ENTRY.open)
        self.assertGreater(trade.entry_time, trade.signal_time)

    def test_first_pm_bar_outside_window_no_signal(self):
        # 退行: W_PM 窓 (12:30+30分) の外の後場最初バーでシグナルを出すと赤
        sig = bar(13, 1, 1030, 1040, 1029, 1038, v=20000)
        trade, _ = run_session_momentum_day(
            CODE, DAY, [*AM, sig, bar(13, 2, 1040, 1045, 1039, 1044), FC], P)
        self.assertIsNone(trade)


class TestFilters(unittest.TestCase):
    def _am_with_close(self, close, high=1032):
        return [AM[0], AM[1], bar(11, 30, 1025, high, min(1020, close), close)]

    def test_r_am_below_theta_min(self):
        # 退行: theta_min 下限 (1.5%) 判定が抜けると赤
        am = self._am_with_close(1010)                         # r_AM=1%
        trade, skips = run_session_momentum_day(CODE, DAY, [*am, SIG, ENTRY, MID, FC], P)
        self.assertIsNone(trade)
        self.assertEqual(skips[0].reason, SKIP_R_AM_OUT)

    def test_r_am_above_theta_max(self):
        # 退行: theta_max 上限 (6%) 判定が抜けると赤
        am = self._am_with_close(1070, high=1072)              # r_AM=7%
        sig = bar(12, 30, 1070, 1080, 1069, 1078, v=20000)
        trade, skips = run_session_momentum_day(
            CODE, DAY, [*am, sig, bar(12, 31, 1080, 1081, 1079, 1080), FC], P)
        self.assertIsNone(trade)
        self.assertEqual(skips[0].reason, SKIP_R_AM_OUT)

    def test_r_am_equal_theta_min_is_inclusive(self):
        # 退行: theta_min <= r_AM の等号を < にすると赤
        am = self._am_with_close(1015)                         # r_AM=1.5% ちょうど
        trade, _ = run_session_momentum_day(CODE, DAY, [*am, SIG, ENTRY, MID, FC], P)
        self.assertIsNotNone(trade)

    def test_close_not_above_vwap(self):
        # 退行: C_AM > VWAP_AM 条件 (出来高加重) が抜けると赤
        am = [
            bar(9, 0, 1000, 1001, 999, 1000, v=100),
            bar(10, 0, 1060, 1080, 1060, 1070, v=100000),       # 高値圏に出来高集中
            bar(11, 30, 1070, 1070, 1025, 1030, v=100),        # r_AM=3%, VWAP≈1070
        ]
        sig = bar(12, 30, 1030, 1085, 1029, 1082, v=20000)
        trade, skips = run_session_momentum_day(
            CODE, DAY, [*am, sig, bar(12, 31, 1082, 1083, 1081, 1082), FC], P)
        self.assertIsNone(trade)
        self.assertEqual(skips[0].reason, SKIP_BELOW_VWAP)

    def test_signal_volume_below_1000_skipped(self):
        # 退行: V_t<1000 のスキップ記録が抜ける/Q_max=0 で約定すると赤
        sig = bar(12, 30, 1030, 1040, 1029, 1038, v=999)
        trade, skips = run_session_momentum_day(CODE, DAY, [*AM, sig, ENTRY, MID, FC], P)
        self.assertIsNone(trade)
        self.assertEqual([s.reason for s in skips], [SKIP_LOW_VOLUME])

    def test_qmax_uses_signal_bar_volume(self):
        # 退行: 参加率キャップに約定バー等シグナルバー以外の出来高を使うと赤
        sig = bar(12, 30, 1030, 1040, 1029, 1038, v=1999)      # floor(199.9/100)*100=100
        trade, _ = run_session_momentum_day(CODE, DAY, [*AM, sig, ENTRY, MID, FC], P)
        self.assertEqual(trade.qty, 100)


class TestStopAndReentry(unittest.TestCase):
    def test_stop_on_close_exits_next_open(self):
        # 退行: 終値 <= P_stop の確定判定/次バー open 決済が崩れると赤
        drop = bar(13, 0, 1044, 1045, 1020, 1021.5)            # 終値=P_stop ちょうど (<= で確定)
        nxt = bar(13, 1, 1019, 1020, 1015, 1016)
        trade, _ = run_session_momentum_day(CODE, DAY, [*AM, SIG, ENTRY, drop, nxt, FC], P)
        self.assertEqual(trade.exit_reason, EXIT_STOP)
        self.assertEqual(trade.exit_time.time(), time(13, 1))
        self.assertEqual(trade.exit_price, Decimal("1019"))
        self.assertEqual(trade.gross_pnl, Decimal("-42000"))   # (1019-1040)*2000

    def test_intrabar_low_touch_does_not_stop(self):
        # 退行: バー内安値タッチだけでストップ決済すると赤
        wick = bar(13, 0, 1044, 1045, 1010, 1030)              # 安値1010<1021.5, 終値1030
        trade, _ = run_session_momentum_day(CODE, DAY, [*AM, SIG, ENTRY, wick, FC], P)
        self.assertEqual(trade.exit_reason, EXIT_FORCE_1520)

    def test_stop_checked_on_entry_bar_close(self):
        # 退行: 約定バー自身の終値をストップ判定から外すと赤
        entry = bar(12, 31, 1040, 1041, 1015, 1020)            # 終値1020<=1021.5
        nxt = bar(12, 32, 1018, 1019, 1017, 1018)
        trade, _ = run_session_momentum_day(CODE, DAY, [*AM, SIG, entry, nxt, FC], P)
        self.assertEqual(trade.exit_reason, EXIT_STOP)
        self.assertEqual(trade.exit_price, Decimal("1018"))

    def test_stop_then_next_bar_after_1520_keeps_stop_reason(self):
        # 退行: ストップ確定後の次バーが 15:20 以降の時に理由を強制決済へ上書きすると赤
        drop = bar(15, 19, 1030, 1031, 1015, 1016)
        trade, _ = run_session_momentum_day(CODE, DAY, [*AM, SIG, ENTRY, drop, FC], P)
        self.assertEqual(trade.exit_reason, EXIT_STOP)
        self.assertEqual(trade.exit_time.time(), time(15, 20))

    def test_no_reentry_after_exit(self):
        # 退行: 決済後に再度ブレイク条件を満たした時に2件目のトレードを作ると赤
        drop = bar(13, 0, 1044, 1045, 1015, 1016)
        nxt = bar(13, 1, 1019, 1020, 1015, 1016)
        rebreak = [bar(13, 2, 1030, 1060, 1030, 1058, v=50000),
                   bar(13, 3, 1058, 1070, 1057, 1068, v=50000)]
        res = run_session_momentum(
            {(CODE, DAY): [*AM, SIG, ENTRY, drop, nxt, *rebreak, FC]}, P)
        self.assertEqual(res.n_trades, 1)
        self.assertEqual(res.trades[0].exit_reason, EXIT_STOP)


class TestRegistry(unittest.TestCase):
    def test_params_match_cand3_e0_registry(self):
        # 退行: パラメータが事前登録台帳 CAND3-E0 から乖離 (ハードコード改変等) すると赤
        spec = next(s for s in NONORB_REGISTRY if s.candidate_id == "CAND3-E0")
        fixed = dict(spec.fixed_params)
        self.assertEqual(P.theta_min, Decimal(fixed["theta_min"]))
        self.assertEqual(P.theta_max, Decimal(fixed["theta_max"]))
        self.assertEqual(P.window_pm_minutes, int(fixed["W_PM"]))
        self.assertEqual(P.k_stop, Decimal(fixed["k_stop"]))
        self.assertEqual((P.theta_min, P.theta_max, P.window_pm_minutes, P.k_stop),
                         (Decimal("0.015"), Decimal("0.060"), 30, Decimal("0.50")))


class TestFailClosed(unittest.TestCase):
    def test_duplicate_ts_raises(self):
        # 退行: 重複 ts を黙って上書き/無視すると赤
        with self.assertRaises(ValueError):
            run_session_momentum_day(CODE, DAY, [*base_day(), SIG], P)

    def test_nan_price_raises(self):
        # 退行: NaN 価格を受け入れて比較が素通りすると赤
        bad = MinuteBar(ts=datetime.combine(DAY, time(13, 5), tzinfo=JST),
                        open=Decimal("NaN"), high=Decimal("1050"),
                        low=Decimal("1040"), close=Decimal("1045"), volume=100)
        with self.assertRaises(ValueError):
            run_session_momentum_day(CODE, DAY, [*base_day(), bad], P)

    def test_non_positive_price_raises(self):
        # 退行: 0 以下の価格を受け入れると赤
        with self.assertRaises(ValueError):
            run_session_momentum_day(CODE, DAY, [*base_day(), bar(13, 5, 0, 1, 0, 1)], P)

    def test_other_day_bar_raises(self):
        # 退行: 当日以外のバーを混入させたまま処理すると赤
        other = bar(13, 5, 1040, 1041, 1039, 1040, day=DAY + timedelta(days=1))
        with self.assertRaises(ValueError):
            run_session_momentum_day(CODE, DAY, [*base_day(), other], P)

    def test_naive_ts_raises(self):
        # 退行: tz なし ts を受け入れて時刻判定がずれると赤
        naive = MinuteBar(ts=datetime(2026, 6, 1, 13, 5), open=Decimal("1040"),
                          high=Decimal("1041"), low=Decimal("1039"),
                          close=Decimal("1040"), volume=100)
        with self.assertRaises(ValueError):
            run_session_momentum_day(CODE, DAY, [*base_day(), naive], P)

    def test_utc_ts_normalized_to_jst(self):
        # 退行: UTC ts を JST 正規化せず時刻窓判定すると赤
        utc_bars = [MinuteBar(ts=b.ts.astimezone(timezone.utc), open=b.open, high=b.high,
                              low=b.low, close=b.close, volume=b.volume)
                    for b in base_day()]
        a, _ = run_session_momentum_day(CODE, DAY, base_day(), P)
        b, _ = run_session_momentum_day(CODE, DAY, utc_bars, P)
        self.assertEqual(a, b)

    def test_invalid_max_qty_raises(self):
        # 退行: 100株単位でない max_qty を受け入れると赤
        with self.assertRaises(ValueError):
            run_session_momentum_day(CODE, DAY, base_day(), P, max_qty=150)


class TestAggregateAndStage1(unittest.TestCase):
    def test_deterministic_order_independent_of_mapping_order(self):
        # 退行: 入力 Mapping の反復順で結果順序が変わると赤
        d2 = date(2026, 6, 2)
        day2 = [MinuteBar(ts=b.ts + timedelta(days=1), open=b.open, high=b.high,
                          low=b.low, close=b.close, volume=b.volume) for b in base_day()]
        m1 = {("9984", DAY): base_day(), (CODE, d2): day2, (CODE, DAY): base_day()}
        m2 = dict(reversed(list(m1.items())))
        r1 = run_session_momentum(m1, P)
        r2 = run_session_momentum(m2, P)
        self.assertEqual(r1, r2)
        self.assertEqual([(t.code, t.day) for t in r1.trades],
                         [(CODE, DAY), (CODE, d2), ("9984", DAY)])
        self.assertEqual(r1.total_gross_pnl, Decimal("156000"))
        self.assertEqual(r1.mean_gross_bps, Decimal("250"))

    def test_stage1_zero_trades_not_evaluated(self):
        # 退行: トレード0件で pass/数値を捏造すると赤
        res = run_session_momentum({}, P)
        v = stage1_verdict(res, Decimal("20"))
        self.assertFalse(v["pass_stage1"])
        self.assertIn("not_evaluated", v["reason"])
        self.assertIsNone(v["mean_gross_bps"])
        self.assertIsNone(v["stop_exit_ratio"])
        self.assertEqual(v["n_trades"], 0)

    def test_stage1_threshold_strictly_above_twice_cost(self):
        # 退行: 閾値を往復コスト×2 以外にする/等号で pass にすると赤
        res = run_session_momentum({(CODE, DAY): base_day()}, P)   # 250bps
        self.assertTrue(stage1_verdict(res, Decimal("124"))["pass_stage1"])
        v = stage1_verdict(res, Decimal("125"))                      # 閾値250ちょうど
        self.assertFalse(v["pass_stage1"])
        self.assertEqual(v["n_trades"], 1)
        self.assertEqual(v["stop_exit_ratio"], Decimal("0"))
        self.assertEqual(v["exit_reason_breakdown"],
                         {EXIT_FORCE_1520: {"count": 1, "mean_gross_bps": Decimal("250")}})

    def test_stage1_rejects_invalid_cost(self):
        # 退行: 負/非有限の往復コストを受け入れると赤
        res = run_session_momentum({}, P)
        with self.assertRaises(ValueError):
            stage1_verdict(res, Decimal("-1"))
        with self.assertRaises(ValueError):
            stage1_verdict(res, Decimal("NaN"))


if __name__ == "__main__":
    unittest.main()
