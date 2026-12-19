"""P0-NONORB-03 候補1 RVOL×VWAP押し目ロング (vwap_pullback) の実行前部分のテスト。

各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
Stage1 実行・試行計上・台帳書き込みは対象外 (U-4 完了まで)。

基本フィクスチャ (m_stop=1.0, theta_rvol=2.0, CAND1-E4、手計算可能):
  事前バー 15 本 (09:00-09:14)、Va = TP*V (TP は全て整数):
    09:00, 09:01  LOW  O982 H984 L976 C980  V1000  TP=980
    09:02-09:07   MID  O1000 H1002 L998 C1000 V1000 TP=1000 (6本)
    09:08         PEAK O1015 H1025 L1013 C1022 V2000 TP=1020
    09:09-09:14   MID  (6本)
  W = 16000, sum(Va) = 16,000,000 → VWAP = 1000
  sigma^2 = (2000*20^2 + 2000*20^2) / 16000 = 100 → sigma = 10
  上方バンド 1010, ストップ 990, tau* = 09:08 (C=1022)
  シグナルバー 09:15: O999 H1006 L995 C1005 V5000 Va=5,000,000 (TP*V=5,010,000 とは異なる)
  当日累積 Va = 21,000,000、過去20日の 09:15 までの累積 Va = 7,000,000 → RVOL = 3
"""
from __future__ import annotations

import dataclasses
import inspect
import os
import random
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import vwap_pullback as vp
from daytrade_bot.nonorb_preregistry import NONORB_REGISTRY
from daytrade_bot.strategy_orb import MinuteBar
from daytrade_bot.strategy_plugin import PluginOrderIntent
from daytrade_bot.vwap_pullback import (
    INELIGIBLE_AFTER_CUTOFF,
    INELIGIBLE_QMAX_BELOW_LOT,
    INELIGIBLE_STOP_NOT_POSITIVE,
    JST,
    RVOL_INSUFFICIENT_HISTORY,
    RVOL_NONPOSITIVE_BASELINE,
    RVOL_OK,
    TurnoverBar,
    VwapPullbackParams,
    all_grid_points,
    compute_features,
    evaluate_bar,
    evaluate_day,
    grid_points,
    q_max_for_volume,
    to_order_intent,
    turnover_bar_from_record,
)

D = Decimal
DAY = date(2026, 6, 1)
CODE = "72030"

P_E4 = VwapPullbackParams("CAND1-E4", D("2.0"), D("1.0"))
P_E0 = VwapPullbackParams("CAND1-E0", D("2.0"), D("1.0"))

LOW = (982, 984, 976, 980, 1000)
MID = (1000, 1002, 998, 1000, 1000)
PEAK = (1015, 1025, 1013, 1022, 2000)
PRIOR = (LOW, LOW) + (MID,) * 6 + (PEAK,) + (MID,) * 6   # index 8 = 09:08 = PEAK
SIG = (999, 1006, 995, 1005, 5000, 5_000_000)


def at(day: date, hh: int, mm: int) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=JST)


def row_bar(ts: datetime, row) -> TurnoverBar:
    """row = (O, H, L, C, V[, Va])。Va 省略時は TP*V (整数で割り切れることを確認)。"""
    o, h, l, c, v = row[:5]
    if len(row) > 5:
        va = D(row[5])
    else:
        assert (h + l + c) % 3 == 0, "fixture TP must be exact"
        va = D((h + l + c) // 3 * v)
    return TurnoverBar(MinuteBar(ts=ts, open=D(o), high=D(h), low=D(l), close=D(c),
                                 volume=v), va)


def build_today(prior=PRIOR, sig=SIG, start: time = time(9, 0), gap: int = 0,
                day: date = DAY):
    """事前バーを start から1分刻みで並べ、gap 分の欠落を挟んでシグナルバーを置く。"""
    t0 = datetime.combine(day, start, tzinfo=JST)
    bars = [row_bar(t0 + timedelta(minutes=i), r) for i, r in enumerate(prior)]
    sig_ts = t0 + timedelta(minutes=len(prior) + gap)
    bars.append(row_bar(sig_ts, sig))
    return bars, sig_ts


def flat(ts: datetime, va) -> TurnoverBar:
    return TurnoverBar(MinuteBar(ts=ts, open=D(1000), high=D(1000), low=D(1000),
                                 close=D(1000), volume=1000), D(va))


def past_days(n: int = 20, open_va=7_000_000, extra=(), late_va=10 ** 12,
              first_offset: int = 1) -> dict:
    """過去日: 09:00 に open_va、extra=((hh,mm,va),...)、15:30 に巨大 late_va (時計時刻後)。"""
    out = {}
    for k in range(first_offset, first_offset + n):
        d = DAY - timedelta(days=k)
        bars = []
        if open_va is not None:
            bars.append(flat(at(d, 9, 0), open_va))
        for hh, mm, va in extra:
            bars.append(flat(at(d, hh, mm), va))
        if late_va is not None:
            bars.append(flat(at(d, 15, 30), late_va))
        out[d] = bars
    return out


def feats(bars, sig_ts, past=None, params=P_E4):
    return compute_features(params, CODE, DAY, sig_ts, bars,
                            past_days() if past is None else past)


def sig_of(bars, sig_ts, past=None, params=P_E4):
    return evaluate_bar(params, CODE, DAY, sig_ts, bars,
                        past_days() if past is None else past)


def with_row(prior, idx, row):
    rows = list(prior)
    rows[idx] = row
    return tuple(rows)


# ================================================================ registry / grid

class TestRegistryGrid(unittest.TestCase):

    def test_18_combinations_9_per_id_deterministic(self):
        # 赤になる退行: グリッド点の欠落・重複・順序の非決定化、ID 混入 (CAND3 等)
        pts = all_grid_points()
        self.assertEqual(len(pts), 18)
        self.assertEqual(len({p.grid_key for p in pts}), 18)
        self.assertEqual(pts, all_grid_points())
        for cid in ("CAND1-E0", "CAND1-E4"):
            g = grid_points(cid)
            self.assertEqual(len(g), 9)
            self.assertEqual({(str(p.theta_rvol), str(p.m_stop)) for p in g},
                             {(t, m) for t in ("2.0", "3.0", "4.0")
                              for m in ("1.0", "1.5", "2.0")})
            self.assertTrue(all(p.l_rvol == 20 and p.n_warm == 15 for p in g))
        self.assertEqual([p.candidate_id for p in pts], ["CAND1-E0"] * 9 + ["CAND1-E4"] * 9)
        self.assertEqual((str(pts[0].theta_rvol), str(pts[0].m_stop)), ("2.0", "1.0"))
        self.assertEqual((str(pts[1].theta_rvol), str(pts[1].m_stop)), ("2.0", "1.5"))

    def test_off_grid_or_unregistered_params_rejected(self):
        # 赤になる退行: 未登録の閾値・固定値変更・他候補IDを受け付ける (事前登録の逸脱)
        bad = [
            dict(candidate_id="CAND1-E4", theta_rvol=D("2.5"), m_stop=D("1.0")),
            dict(candidate_id="CAND1-E4", theta_rvol=D("2.0"), m_stop=D("0.5")),
            dict(candidate_id="CAND1-E4", theta_rvol=2.0, m_stop=D("1.0")),
            dict(candidate_id="CAND3-E0", theta_rvol=D("2.0"), m_stop=D("1.0")),
            dict(candidate_id="CAND1-E1", theta_rvol=D("2.0"), m_stop=D("1.0")),
            dict(candidate_id="CAND1-E4", theta_rvol=D("2.0"), m_stop=D("1.0"), l_rvol=19),
            dict(candidate_id="CAND1-E4", theta_rvol=D("2.0"), m_stop=D("1.0"), n_warm=14),
            dict(candidate_id="CAND1-E4", theta_rvol=D("NaN"), m_stop=D("1.0")),
        ]
        for kw in bad:
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                VwapPullbackParams(**kw)

    def test_numerically_equal_value_normalized_to_registered(self):
        # 赤になる退行: Decimal("2") 等が別グリッド点として扱われ grid_key が揺れる
        p = VwapPullbackParams("CAND1-E0", D("2"), D("1.50"))
        self.assertEqual(p.grid_key, "CAND1-E0|theta_rvol=2.0|m_stop=1.5")
        self.assertEqual(p, VwapPullbackParams("CAND1-E0", D("2.0"), D("1.5")))
        self.assertEqual(p.exit_variant, "E0")

    def test_registry_drift_fails_closed(self):
        # 赤になる退行: 台帳の CAND1 グリッド/固定値が書き換わっても黙って列挙する
        drifted_grid = tuple(
            dataclasses.replace(s, grid_params=(("theta_rvol", ("2.0", "3.0", "5.0")),
                                                ("m_stop", ("1.0", "1.5", "2.0"))))
            if s.candidate_id == "CAND1-E4" else s for s in NONORB_REGISTRY)
        with self.assertRaises(ValueError):
            grid_points("CAND1-E4", registry=drifted_grid)
        drifted_fixed = tuple(
            dataclasses.replace(s, fixed_params=(("L_rvol", "21"), ("N_warm", "15")))
            if s.candidate_id == "CAND1-E0" else s for s in NONORB_REGISTRY)
        with self.assertRaises(ValueError):
            all_grid_points(registry=drifted_fixed)

    def test_enumeration_writes_nothing_and_has_no_ledger_path(self):
        # 赤になる退行: 列挙が試行台帳/墓場へ書き込む、またはファイル I/O を持ち込む
        old = os.getcwd()
        with tempfile.TemporaryDirectory() as tmp:
            os.chdir(tmp)
            try:
                all_grid_points()
                grid_points("CAND1-E4")
                self.assertEqual(os.listdir(tmp), [])
            finally:
                os.chdir(old)
        src = inspect.getsource(vp)
        for token in ("trial_ledger", "open(", "graveyard.jsonl", "urllib", "socket"):
            self.assertNotIn(token, src)


# ================================================================ turnover input

class TestTurnoverInput(unittest.TestCase):

    def _rec(self, **over):
        rec = {"code": CODE, "ts": "2026-06-01T09:00:00+09:00", "open": "1000",
               "high": "1002", "low": "998", "close": "1000", "volume": 1000,
               "turnover": "1000500"}
        rec.update(over)
        return rec

    def test_record_adapter_reads_actual_turnover(self):
        # 赤になる退行: 保存済み turnover を読まずに TP*V 等で置き換える
        tb = turnover_bar_from_record(self._rec())
        self.assertEqual(tb.turnover, D("1000500"))
        self.assertEqual(tb.bar.close, D("1000"))
        self.assertEqual(tb.ts, at(DAY, 9, 0))
        self.assertIs(tb.ts.tzinfo, JST)

    def test_record_adapter_missing_or_bad_turnover_fails_closed(self):
        # 赤になる退行: Va 欠損/null/非正/非有限で TP*V へフォールバックする
        rec = self._rec()
        del rec["turnover"]
        with self.assertRaises(ValueError):
            turnover_bar_from_record(rec)
        for bad in (None, "0", "-1", "NaN", "Infinity", "abc", 1000500.0, True):
            with self.subTest(turnover=bad), self.assertRaises(ValueError):
                turnover_bar_from_record(self._rec(turnover=bad))

    def test_record_adapter_rejects_zero_volume_and_bad_ohlc(self):
        # 赤になる退行: 出来高0や NaN 価格を実在バーとして通す
        for over in ({"volume": 0}, {"open": "NaN"}, {"high": "990"}, {"ts": "bad"}):
            with self.subTest(over=over), self.assertRaises(ValueError):
                turnover_bar_from_record(self._rec(**over))

    def test_turnover_bar_validation(self):
        # 赤になる退行: naive ts・分境界外・float 価格・非正出来高・Va 欠損を受け付ける
        good = dict(ts=at(DAY, 9, 0), open=D(1000), high=D(1002), low=D(998),
                    close=D(1000), volume=1000)
        cases = [
            (dict(good, ts=datetime(2026, 6, 1, 9, 0)), D(1)),
            (dict(good, ts=at(DAY, 9, 0).replace(second=30)), D(1)),
            (dict(good, open=1000.0), D(1)),
            (dict(good, high=D(997)), D(1)),
            (dict(good, low=D("NaN")), D(1)),
            (dict(good, volume=0), D(1)),
            (dict(good, volume=True), D(1)),
            (dict(good, volume=1000.0), D(1)),
            (good, None),
            (good, D(0)),
            (good, D("Infinity")),
            (good, 1000000.0),
        ]
        for kw, va in cases:
            with self.subTest(kw=kw, va=va), self.assertRaises(ValueError):
                TurnoverBar(MinuteBar(**kw), va)

    def test_ts_normalized_to_jst(self):
        # 赤になる退行: UTC 入力の時計時刻を JST に直さず時刻ガード/RVOL 整合が狂う
        utc = datetime(2026, 6, 1, 0, 0, tzinfo=timezone.utc)
        tb = TurnoverBar(MinuteBar(ts=utc, open=D(1), high=D(1), low=D(1), close=D(1),
                                   volume=1), D(1))
        self.assertIs(tb.ts.tzinfo, JST)
        self.assertEqual(tb.ts.time(), time(9, 0))
        self.assertEqual(tb.ts, utc)


# ================================================================ core features

class TestValidSignal(unittest.TestCase):

    def test_hand_checked_signal(self):
        # 赤になる退行: VWAP/sigma/RVOL/tau*/ストップ/Q_max の算出式の変更
        bars, t = build_today()
        s = sig_of(bars, t)
        self.assertIsNotNone(s)
        self.assertEqual(s.candidate_id, "CAND1-E4")
        self.assertEqual(s.exit_variant, "E4")
        self.assertEqual((s.theta_rvol, s.m_stop, s.l_rvol, s.n_warm),
                         (D("2.0"), D("1.0"), 20, 15))
        self.assertEqual((s.code, s.trade_date, s.signal_ts), (CODE, DAY, at(DAY, 9, 15)))
        self.assertEqual(s.vwap, D(1000))
        self.assertEqual(s.sigma, D(10))
        self.assertEqual(s.rvol, D(3))
        self.assertEqual(s.tau_star, at(DAY, 9, 8))
        self.assertEqual(s.tau_star_close, D(1022))
        self.assertEqual(s.ref_price, D(1005))
        self.assertEqual(s.stop_price, D(990))
        self.assertEqual((s.signal_volume, s.q_max), (5000, 500))
        self.assertTrue(s.entry_eligible)
        self.assertEqual(s.ineligible_reasons, ())
        d = s.as_dict()
        for key in ("candidate_id", "theta_rvol", "m_stop", "code", "trade_date",
                    "signal_ts", "vwap", "sigma", "rvol", "tau_star", "ref_price",
                    "stop_price", "signal_volume", "q_max", "entry_eligible",
                    "ineligible_reasons"):
            self.assertIn(key, d)

    def test_actual_turnover_not_tp_times_v_drives_vwap_and_rvol(self):
        # 赤になる退行: VWAP 分子や累積売買代金に TP*V を使う (Va を無視する)
        bars, t = build_today()
        f = feats(bars, t)
        # 当日累積 Va = 16,000,000 + 5,000,000。TP*V 合算なら 16,000,000 + 1002*5000。
        self.assertEqual(f.today_cum_turnover, D(21_000_000))
        self.assertNotEqual(f.today_cum_turnover, D(21_010_000))
        # 事前バーの Va を V*1024 にすると VWAP=1024、sigma^2 = 100 + 24^2 = 676 → 26
        rows = tuple(r + (r[4] * 1024,) for r in PRIOR)
        bars2, t2 = build_today(prior=rows)
        f2 = feats(bars2, t2)
        self.assertEqual(f2.vwap, D(1024))
        self.assertEqual(f2.sigma, D(26))
        self.assertEqual(f2.today_cum_turnover, D(1024 * 16000 + 5_000_000))
        self.assertLess(abs(f2.rvol - D(21_384_000) / D(7_000_000)), D("1e-20"))
        self.assertFalse(f2.c5)  # 終値 1005 < VWAP 1024
        self.assertIsNone(sig_of(bars2, t2))

    def test_warmup_boundary_14_vs_15(self):
        # 赤になる退行: N_warm 判定を > や t 含む本数に変える
        rows14 = PRIOR[:2] + PRIOR[3:]   # MID を1本除いて事前14本
        bars, t = build_today(prior=rows14)
        f = feats(bars, t)
        self.assertEqual(f.prior_bar_count, 14)
        self.assertFalse(f.c1)
        self.assertTrue(f.c2 and f.c3 and f.c4 and f.c5)  # C1 だけが落ちることを確認
        self.assertIsNone(sig_of(bars, t))
        bars15, t15 = build_today()
        self.assertEqual(feats(bars15, t15).prior_bar_count, 15)
        self.assertIsNotNone(sig_of(bars15, t15))

    def test_zero_sigma_no_signal(self):
        # 赤になる退行: sigma=0 (全 TP=VWAP) でもシグナルを出す
        rows = (MID,) * 15
        bars, t = build_today(prior=rows, sig=(999, 1002, 999, 1001, 5000, 5_000_000))
        f = feats(bars, t)
        self.assertEqual(f.sigma, D(0))
        self.assertFalse(f.c1)
        self.assertIsNone(sig_of(bars, t))


class TestRvol(unittest.TestCase):

    def test_exact_threshold_latest_20_and_clock_alignment(self):
        # 赤になる退行: 閾値の > 化、直近20日以外の混入、t 時計時刻以降の過去バー混入、<= を < にする
        # 直近20日: 09:00=10,000,000 + 09:15=500,000 (同時刻は含む) + 09:16=巨大 (除外)
        recent = past_days(open_va=10_000_000, extra=((9, 15, 500_000), (9, 16, 10 ** 12)))
        # それより古い2日は巨大値 (混入すると RVOL が閾値を割る)
        old = past_days(n=2, open_va=10 ** 12, first_offset=21)
        past = {**old, **recent}
        bars, t = build_today()
        f = feats(bars, t, past)
        self.assertEqual(f.rvol_status, RVOL_OK)
        self.assertEqual(f.rvol_history_days, 20)
        self.assertEqual(f.past_cum_turnover_mean, D(10_500_000))
        self.assertEqual(f.rvol, D(2))
        self.assertTrue(f.c2)
        self.assertIsNotNone(sig_of(bars, t, past))

    def test_just_below_threshold_and_old_days_ignored(self):
        # 赤になる退行: 平均を全供給日で取る (古い小さな2日が入ると RVOL>2 で誤発火)
        recent = past_days(open_va=10_000_000, extra=((9, 15, 500_001),))
        old = past_days(n=2, open_va=1, first_offset=21)
        past = {**old, **recent}
        bars, t = build_today()
        f = feats(bars, t, past)
        self.assertLess(f.rvol, D(2))
        self.assertFalse(f.c2)
        self.assertTrue(f.c1 and f.c3 and f.c4 and f.c5)
        self.assertIsNone(sig_of(bars, t, past))

    def test_past_bars_after_clock_time_do_not_affect_rvol(self):
        # 赤になる退行: 過去日の t 時計時刻より後のバー (終日集計) を RVOL に使う
        bars, t = build_today()
        a = feats(bars, t, past_days(extra=((9, 16, 1),)))
        b = feats(bars, t, past_days(extra=((9, 16, 10 ** 15),), late_va=7))
        self.assertEqual(a, b)

    def test_insufficient_history_no_signal(self):
        # 赤になる退行: 過去日が L_rvol 未満でも供給分で平均して発火する
        bars, t = build_today()
        f = feats(bars, t, past_days(n=19))
        self.assertEqual(f.rvol_status, RVOL_INSUFFICIENT_HISTORY)
        self.assertEqual(f.rvol_history_days, 19)
        self.assertIsNone(f.rvol)
        self.assertFalse(f.c2)
        self.assertTrue(f.c1 and f.c3 and f.c4 and f.c5)
        self.assertIsNone(sig_of(bars, t, past_days(n=19)))

    def test_nonpositive_baseline_no_signal(self):
        # 赤になる退行: 分母 0 でゼロ除算・無限大 RVOL で発火する
        past = past_days(open_va=None)  # t 時計時刻以前のバーが無い
        bars, t = build_today()
        f = feats(bars, t, past)
        self.assertEqual(f.rvol_status, RVOL_NONPOSITIVE_BASELINE)
        self.assertIsNone(f.rvol)
        self.assertFalse(f.c2)
        self.assertEqual(evaluate_day(P_E4, CODE, DAY, bars, past), ())

    def test_theta_grid_point_changes_threshold(self):
        # 赤になる退行: theta_rvol がグリッド点ごとに反映されない
        bars, t = build_today()   # RVOL = 3
        for theta, expect in (("2.0", True), ("3.0", True), ("4.0", False)):
            p = VwapPullbackParams("CAND1-E4", D(theta), D("1.0"))
            with self.subTest(theta=theta):
                self.assertEqual(sig_of(bars, t, params=p) is not None, expect)


class TestConditions(unittest.TestCase):

    def test_c3_latest_argmax(self):
        # 赤になる退行: tau* を最初の最大終値バーにする (C4 窓が広がり誤って不成立)
        # 09:10 は TP=1000 のままストップ割れ安値 985、09:12 は TP=1000 のまま終値 1022 (同値最大)
        rows = with_row(PRIOR, 10, (1000, 1010, 985, 1005, 1000))
        rows = with_row(rows, 12, (1000, 1022, 956, 1022, 1000))
        bars, t = build_today(prior=rows)
        f = feats(bars, t)
        self.assertEqual((f.vwap, f.sigma), (D(1000), D(10)))  # TP 不変
        self.assertEqual(f.tau_star, at(DAY, 9, 12))
        self.assertTrue(f.c3 and f.c4)
        self.assertIsNotNone(sig_of(bars, t))

    def test_c3_peak_below_upper_band(self):
        # 赤になる退行: C3 を省略、または m_stop を反映しない上方バンド
        p2 = VwapPullbackParams("CAND1-E4", D("2.0"), D("2.0"))   # 上方バンド 1020
        rows = with_row(PRIOR, 8, (1020, 1022, 1019, 1019, 2000))  # TP=1020, 終値 1019
        bars, t = build_today(prior=rows)
        f = feats(bars, t, params=p2)
        self.assertEqual(f.tau_star_close, D(1019))
        self.assertFalse(f.c3)
        self.assertIsNone(sig_of(bars, t, params=p2))
        bars_ok, t_ok = build_today()   # 終値 1022 >= 1020
        self.assertTrue(feats(bars_ok, t_ok, params=p2).c3)

    def test_c4_breach_and_equality_rejected(self):
        # 赤になる退行: C4 を >= にする、t 自身の安値を窓から外す、ピーク後の割れを見ない
        cases = {
            "prior_breach": (with_row(PRIOR, 10, (1000, 1010, 985, 1005, 1000)), SIG),
            "prior_equal": (with_row(PRIOR, 10, (1000, 1010, 990, 1000, 1000)), SIG),
            "signal_bar_equal": (PRIOR, (999, 1006, 990, 1005, 5000, 5_000_000)),
        }
        for name, (rows, sig) in cases.items():
            bars, t = build_today(prior=rows, sig=sig)
            f = feats(bars, t)
            with self.subTest(case=name):
                self.assertEqual(f.stop_price, D(990))
                self.assertFalse(f.c4)
                self.assertTrue(f.c1 and f.c2 and f.c3 and f.c5)
                self.assertIsNone(sig_of(bars, t))
        bars, t = build_today(sig=(999, 1006, 991, 1005, 5000, 5_000_000))
        self.assertIsNotNone(sig_of(bars, t))

    def test_c5_low_equal_vwap_allowed(self):
        # 赤になる退行: L_t <= VWAP を < にする
        bars, t = build_today(sig=(1000, 1006, 1000, 1005, 5000, 5_000_000))
        self.assertIsNotNone(sig_of(bars, t))

    def test_c5_close_equal_vwap_rejected(self):
        # 赤になる退行: VWAP < C_t を <= にする
        rows = with_row(PRIOR, 14, (1000, 1002, 999, 999, 1000))  # TP=1000, C_prev=999
        bars, t = build_today(prior=rows, sig=(998, 1002, 995, 1000, 5000, 5_000_000))
        f = feats(bars, t)
        self.assertEqual(f.vwap, D(1000))
        self.assertFalse(f.c5)
        self.assertTrue(f.c1 and f.c2 and f.c3 and f.c4)
        bars_ok, t_ok = build_today(prior=rows, sig=(998, 1002, 995, 1001, 5000, 5_000_000))
        self.assertIsNotNone(sig_of(bars_ok, t_ok))

    def test_c5_close_at_upper_band_allowed_above_rejected(self):
        # 赤になる退行: C_t <= 上方バンドを < にする、または上限判定を削る
        bars, t = build_today(sig=(1000, 1010, 998, 1010, 5000, 5_000_000))
        s = sig_of(bars, t)
        self.assertIsNotNone(s)
        self.assertEqual(s.ref_price, D(1010))
        bars2, t2 = build_today(sig=(1000, 1011, 998, 1011, 5000, 5_000_000))
        self.assertFalse(feats(bars2, t2).c5)
        self.assertIsNone(sig_of(bars2, t2))

    def test_c5_non_bullish_rejected(self):
        # 赤になる退行: 陽線条件 C_t > O_t を外す/>= にする
        bars, t = build_today(sig=(1005, 1006, 995, 1005, 5000, 5_000_000))
        f = feats(bars, t)
        self.assertFalse(f.c5)
        self.assertTrue(f.c1 and f.c2 and f.c3 and f.c4)

    def test_c5_not_above_previous_close_rejected(self):
        # 赤になる退行: C_t > C_prev を外す/>= にする
        rows = with_row(PRIOR, 14, (1000, 1003, 994, 1003, 1000))   # TP=1000, C_prev=1003
        sig = (1001, 1004, 998, 1003, 5000, 5_000_000)
        bars, t = build_today(prior=rows, sig=sig)
        f = feats(bars, t)
        self.assertFalse(f.c5)
        self.assertTrue(f.c1 and f.c2 and f.c3 and f.c4)
        rows_ok = with_row(PRIOR, 14, (1000, 1003, 995, 1002, 1000))  # C_prev=1002
        bars_ok, t_ok = build_today(prior=rows_ok, sig=sig)
        self.assertIsNotNone(sig_of(bars_ok, t_ok))


class TestMissingBars(unittest.TestCase):

    def test_missing_minutes_not_synthesized_prev_actual_bar_used(self):
        # 赤になる退行: 欠落分を前値埋め等で合成する、C_prev に合成バーを使う
        bars, t = build_today(gap=2)   # 09:15, 09:16 欠落、シグナルは 09:17
        self.assertEqual(t, at(DAY, 9, 17))
        f = feats(bars, t)
        self.assertEqual(f.prior_bar_count, 15)
        self.assertEqual(f.prev_ts, at(DAY, 9, 14))
        self.assertEqual((f.vwap, f.sigma), (D(1000), D(10)))
        self.assertEqual(f.today_cum_turnover, D(21_000_000))
        self.assertIsNotNone(sig_of(bars, t))
        # 直前実在バー (09:14) の終値 1003 を上回らないので不成立
        rows = with_row(PRIOR, 14, (1000, 1003, 994, 1003, 1000))
        bars2, t2 = build_today(prior=rows, sig=(1001, 1004, 998, 1003, 5000, 5_000_000),
                                gap=2)
        self.assertFalse(feats(bars2, t2).c5)
        # 欠落時刻を指定した評価は fail-closed
        with self.assertRaises(ValueError):
            feats(bars, at(DAY, 9, 15))


class TestGuardsAndEligibility(unittest.TestCase):

    def test_e4_signal_time_guard(self):
        # 赤になる退行: E4 の t < 11:20 を <= にする、またはガードを外す
        bars, t = build_today(start=time(11, 4))
        self.assertEqual(t, at(DAY, 11, 19))
        s = sig_of(bars, t)
        self.assertTrue(s.entry_eligible)
        bars2, t2 = build_today(start=time(11, 5))
        self.assertEqual(t2, at(DAY, 11, 20))
        s2 = sig_of(bars2, t2)
        self.assertIsNotNone(s2)   # 生シグナルは保持
        self.assertFalse(s2.entry_eligible)
        self.assertEqual(s2.ineligible_reasons, (INELIGIBLE_AFTER_CUTOFF,))
        self.assertTrue(sig_of(bars2, t2, params=P_E0).entry_eligible)

    def test_e0_signal_time_guard(self):
        # 赤になる退行: E0 の t < 15:19 を <= にする、または E4 の時刻を流用する
        bars, t = build_today(start=time(15, 3))
        self.assertEqual(t, at(DAY, 15, 18))
        self.assertTrue(sig_of(bars, t, params=P_E0).entry_eligible)
        self.assertFalse(sig_of(bars, t, params=P_E4).entry_eligible)
        bars2, t2 = build_today(start=time(15, 4))
        s2 = sig_of(bars2, t2, params=P_E0)
        self.assertEqual(s2.ineligible_reasons, (INELIGIBLE_AFTER_CUTOFF,))

    def test_q_max_formula(self):
        # 赤になる退行: Q_max の床関数・単元丸め・参加率の変更
        for v, q in ((999, 0), (1000, 100), (1999, 100), (2000, 200), (5000, 500),
                     (12345, 1200)):
            with self.subTest(v=v):
                self.assertEqual(q_max_for_volume(v), q)
        for bad in (0, -1, True, 1000.0):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                q_max_for_volume(bad)

    def test_low_volume_raw_signal_retained_but_ineligible(self):
        # 赤になる退行: V_t<1000 の生シグナルを黙って捨てる、または適格扱いする
        bars, t = build_today(sig=(999, 1006, 995, 1005, 999, 5_000_000))
        s = sig_of(bars, t)
        self.assertIsNotNone(s)
        self.assertEqual((s.signal_volume, s.q_max), (999, 0))
        self.assertFalse(s.entry_eligible)
        self.assertEqual(s.ineligible_reasons, (INELIGIBLE_QMAX_BELOW_LOT,))
        self.assertEqual(evaluate_day(P_E4, CODE, DAY, bars, past_days()), (s,))
        with self.assertRaises(ValueError):
            to_order_intent(s)
        bars2, t2 = build_today(sig=(999, 1006, 995, 1005, 1000, 5_000_000))
        self.assertEqual(sig_of(bars2, t2).q_max, 100)
        self.assertTrue(sig_of(bars2, t2).entry_eligible)

    def test_nonpositive_stop_retained_but_ineligible(self):
        # 赤になる退行: ストップ<=0 で不正な PluginOrderIntent を作る/例外で落ちる/捨てる
        # VWAP=100, sigma=60 (TP 40 と 160 を出来高半々)、m_stop=2 → ストップ = -20
        h160 = (150, 200, 120, 160, 1000)
        peak = (100, 220, 40, 220, 2000)
        l40 = (40, 45, 35, 40, 1000)
        rows = (h160,) * 6 + (peak,) + (l40,) * 8
        p = VwapPullbackParams("CAND1-E4", D("2.0"), D("2.0"))
        past = past_days(open_va=1)
        bars, t = build_today(prior=rows, sig=(95, 150, 90, 140, 5000, 700_000))
        s = evaluate_bar(p, CODE, DAY, t, bars, past)
        self.assertIsNotNone(s)
        self.assertEqual((s.vwap, s.sigma, s.stop_price), (D(100), D(60), D(-20)))
        self.assertEqual(s.ineligible_reasons, (INELIGIBLE_STOP_NOT_POSITIVE,))
        with self.assertRaises(ValueError):
            to_order_intent(s)
        bars2, t2 = build_today(prior=rows, sig=(95, 150, 90, 140, 999, 700_000))
        s2 = evaluate_bar(p, CODE, DAY, t2, bars2, past)
        self.assertEqual(s2.ineligible_reasons,
                         (INELIGIBLE_QMAX_BELOW_LOT, INELIGIBLE_STOP_NOT_POSITIVE))

    def test_eligible_conversion_to_plugin_intent(self):
        # 赤になる退行: 変換で ref/stop/ts/銘柄を取り違える、buy 以外を出す
        bars, t = build_today()
        s = sig_of(bars, t)
        intent = to_order_intent(s)
        self.assertIsInstance(intent, PluginOrderIntent)
        self.assertEqual((intent.symbol, intent.ref_price, intent.stop_price, intent.ts,
                          intent.side), (CODE, D(1005), D(990), t, "buy"))

    def test_tampered_signal_conversion_refused(self):
        # 赤になる退行: entry_eligible フラグだけを信じて変換する
        bars, t = build_today()
        s = sig_of(bars, t)
        for over in ({"q_max": 0}, {"stop_price": D(0)},
                     {"signal_ts": at(DAY, 11, 20)}, {"entry_eligible": False}):
            with self.subTest(over=over), self.assertRaises(ValueError):
                to_order_intent(dataclasses.replace(s, **over))
        with self.assertRaises(ValueError):
            to_order_intent(feats(bars, t))


class TestCausality(unittest.TestCase):

    WILD = (500, 3000, 400, 2900, 999_999, 10 ** 12)

    def test_future_append_and_mutation_do_not_change_signal(self):
        # 赤になる退行: t より後のバーを VWAP/RVOL/C4 等に使う (未来参照)
        bars, t = build_today()
        base_f, base_s = feats(bars, t), sig_of(bars, t)
        future = [row_bar(t + timedelta(minutes=k), self.WILD) for k in range(1, 6)]
        appended = bars + future
        self.assertEqual(feats(appended, t), base_f)
        self.assertEqual(sig_of(appended, t), base_s)
        mutated = bars + [row_bar(t + timedelta(minutes=1), (1, 1, 1, 1, 1, 1))] + future[1:]
        self.assertEqual(feats(mutated, t), base_f)
        self.assertEqual(sig_of(mutated, t), base_s)

    def test_signal_bar_mutation_keeps_prior_features(self):
        # 赤になる退行: シグナルバー自身を VWAP/sigma/tau* の集合に含める
        bars, t = build_today()
        base = feats(bars, t)
        bars2, t2 = build_today(sig=(900, 1100, 800, 1100, 1, 1))
        f = feats(bars2, t2)
        for name in ("vwap", "sigma", "tau_star", "tau_star_close", "upper_band",
                     "stop_price", "prior_bar_count", "prev_ts"):
            self.assertEqual(getattr(f, name), getattr(base, name), name)
        self.assertFalse(f.c5)
        self.assertIsNone(sig_of(bars2, t2))

    def test_day_evaluation_prefix_consistency(self):
        # 赤になる退行: evaluate_day が後続バーを見て過去シグナルの特徴量を変える
        bars, t = build_today()
        nxt = row_bar(t + timedelta(minutes=1), (1000, 1007, 996, 1006, 5000, 5_000_000))
        full = evaluate_day(P_E4, CODE, DAY, bars + [nxt], past_days())
        self.assertEqual(full[0], sig_of(bars, t))


class TestDeterminismAndInvalidInputs(unittest.TestCase):

    def test_all_raw_signals_in_order_independent_of_input_order(self):
        # 赤になる退行: 入力順依存、先着1件で打ち切る (日次ロックをこの層で決める)
        bars, t = build_today()
        nxt = row_bar(t + timedelta(minutes=1), (1000, 1007, 996, 1006, 5000, 5_000_000))
        day = bars + [nxt]
        ref = evaluate_day(P_E4, CODE, DAY, day, past_days())
        self.assertEqual([s.signal_ts for s in ref], [at(DAY, 9, 15), at(DAY, 9, 16)])
        self.assertEqual(ref[1].tau_star, at(DAY, 9, 8))
        shuffled = list(day)
        random.Random(7).shuffle(shuffled)
        past_rev = dict(reversed(list(past_days().items())))
        self.assertEqual(evaluate_day(P_E4, CODE, DAY, shuffled, past_rev), ref)

    def test_duplicate_timestamps_fail_closed(self):
        # 赤になる退行: 同一時刻 (別タイムゾーン表記を含む) の重複バーを黙って許す
        bars, t = build_today()
        with self.assertRaises(ValueError):
            evaluate_day(P_E4, CODE, DAY, bars + [bars[3]], past_days())
        utc_dup = row_bar(at(DAY, 9, 3).astimezone(timezone.utc), MID)
        with self.assertRaises(ValueError):
            evaluate_day(P_E4, CODE, DAY, bars + [utc_dup], past_days())
        past = past_days()
        d0 = DAY - timedelta(days=1)
        past[d0] = past[d0] + [past[d0][0]]
        with self.assertRaises(ValueError):
            evaluate_day(P_E4, CODE, DAY, bars, past)

    def test_wrong_date_bars_fail_closed(self):
        # 赤になる退行: 申告日と異なる日付のバーを当日/過去日に混ぜても通す
        bars, t = build_today()
        other = row_bar(at(DAY - timedelta(days=1), 9, 30), MID)
        with self.assertRaises(ValueError):
            evaluate_day(P_E4, CODE, DAY, bars + [other], past_days())
        past = past_days()
        d0 = DAY - timedelta(days=1)
        past[d0] = past[d0] + [flat(at(DAY - timedelta(days=2), 10, 0), 1)]
        with self.assertRaises(ValueError):
            evaluate_day(P_E4, CODE, DAY, bars, past)

    def test_future_or_same_day_past_dates_fail_closed(self):
        # 赤になる退行: 当日以降の日付を過去日として RVOL 分母に入れる
        bars, t = build_today()
        for d in (DAY, DAY + timedelta(days=1)):
            past = past_days()
            past[d] = [flat(at(d, 9, 0), 1)]
            with self.subTest(d=d), self.assertRaises(ValueError):
                evaluate_day(P_E4, CODE, DAY, bars, past)
        past = past_days()
        past[datetime(2026, 5, 1, tzinfo=JST)] = []
        with self.assertRaises(ValueError):
            evaluate_day(P_E4, CODE, DAY, bars, past)

    def test_bad_call_arguments_fail_closed(self):
        # 赤になる退行: naive signal_ts・非 TurnoverBar・空コード・datetime の trade_date を受け付ける
        bars, t = build_today()
        with self.assertRaises(ValueError):
            compute_features(P_E4, CODE, DAY, t.replace(tzinfo=None), bars, past_days())
        raw = [b.bar for b in bars]
        with self.assertRaises(ValueError):
            evaluate_day(P_E4, CODE, DAY, raw, past_days())
        with self.assertRaises(ValueError):
            evaluate_day(P_E4, "", DAY, bars, past_days())
        with self.assertRaises(ValueError):
            evaluate_day(P_E4, CODE, datetime(2026, 6, 1, tzinfo=JST), bars, past_days())


if __name__ == "__main__":
    unittest.main()
