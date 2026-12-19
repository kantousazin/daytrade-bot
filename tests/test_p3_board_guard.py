"""P-3 テスト: BBO 異常フィルタ＋Pre-G2 No-Go 判定。

各テストには「どの退行で赤になるか」を1行で明記する (プロジェクト規約)。
"""
from __future__ import annotations

import inspect
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal

from daytrade_bot.p3_board_guard import (
    ASK_MISSING,
    ASK_ZERO,
    BID_MISSING,
    BID_ZERO,
    CONTINUOUS_QUOTE,
    CROSSED_BOOK,
    FUTURE_TIMESTAMP,
    MAX_FUTURE_SKEW_MS,
    OUTSIDE_PRICE_LIMITS,
    SPECIAL_QUOTE,
    SPREAD_TOO_WIDE,
    STALE_TIMESTAMP,
    TRADING_HALTED,
    BoardGuardConfig,
    BoardSnapshot,
    SpreadObservation,
    evaluate_pre_g2,
    guarded_submit,
    summarize_verdicts,
    validate_board,
)
from daytrade_bot.paper import LivePaperAdapter
from daytrade_bot.risk_gate import OrderIntent

JST = timezone(timedelta(hours=9))
NOW = datetime(2026, 12, 10, 9, 30, tzinfo=JST)
D = Decimal


def snap(**kw) -> BoardSnapshot:
    base = dict(
        code="7203", ts=NOW - timedelta(seconds=5),
        bid=D("1000"), ask=D("1001"),
    )
    base.update(kw)
    return BoardSnapshot(**base)


def intent() -> OrderIntent:
    return OrderIntent(
        symbol="7203", side="buy", qty=100,
        ref_price=D("1000"), stop_price=D("990"),
    )


class TestValidateBoard(unittest.TestCase):
    # 退行検知: ゼロ気配を通すと出来高ゼロ分の幻シグナルが Paper 約定してしまう
    def test_zero_and_missing_quotes(self):
        self.assertIn(BID_ZERO, validate_board(snap(bid=D("0")), now=NOW).reasons)
        self.assertIn(ASK_ZERO, validate_board(snap(ask=D("0")), now=NOW).reasons)
        self.assertIn(BID_MISSING, validate_board(snap(bid=None), now=NOW).reasons)
        self.assertIn(ASK_MISSING, validate_board(snap(ask=None), now=NOW).reasons)

    # 退行検知: 同値 bid==ask をクロスでないとすると異常板で約定価格が捏造される
    def test_crossed_book_including_equal(self):
        self.assertIn(CROSSED_BOOK,
                      validate_board(snap(bid=D("1001")), now=NOW).reasons)
        self.assertIn(CROSSED_BOOK,
                      validate_board(snap(bid=D("1002")), now=NOW).reasons)

    # 退行検知: 特別気配等を無視すると寄付き未成立銘柄で幻の約定が出る
    def test_quote_flags(self):
        self.assertIn(SPECIAL_QUOTE,
                      validate_board(snap(special_quote=True), now=NOW).reasons)
        self.assertIn(CONTINUOUS_QUOTE,
                      validate_board(snap(continuous_quote=True), now=NOW).reasons)
        self.assertIn(TRADING_HALTED,
                      validate_board(snap(trading_halted=True), now=NOW).reasons)

    # 退行検知: 値幅制限外の気配を通すと約定不能価格で損益が計算される
    def test_outside_price_limits(self):
        v = validate_board(
            snap(ask=D("1300"), upper_limit=D("1200"), lower_limit=D("800")),
            now=NOW)
        self.assertIn(OUTSIDE_PRICE_LIMITS, v.reasons)
        ok = validate_board(
            snap(upper_limit=D("1200"), lower_limit=D("800")), now=NOW)
        self.assertTrue(ok.ok)

    # 退行検知: 鮮度境界を緩めると古い板で発火し実板と乖離する
    def test_staleness_boundaries(self):
        cfg = BoardGuardConfig(max_age_seconds=60)
        edge = validate_board(snap(ts=NOW - timedelta(seconds=60)),
                              now=NOW, config=cfg)
        self.assertNotIn(STALE_TIMESTAMP, edge.reasons)
        stale = validate_board(snap(ts=NOW - timedelta(seconds=61)),
                               now=NOW, config=cfg)
        self.assertIn(STALE_TIMESTAMP, stale.reasons)
        future = validate_board(snap(ts=NOW + timedelta(seconds=4)), now=NOW)
        self.assertIn(FUTURE_TIMESTAMP, future.reasons)

    # 退行検知: 未来許容をゼロへ戻すと微小なVM時計遅れで正常板を未来時刻と誤判定する
    def test_future_skew_millisecond_boundaries(self):
        self.assertEqual(MAX_FUTURE_SKEW_MS, 3_000)
        for ms in (1, 1_000, 2_999, 3_000):
            v = validate_board(
                snap(ts=NOW + timedelta(milliseconds=ms)), now=NOW)
            self.assertTrue(v.ok, ms)
        over = validate_board(
            snap(ts=NOW + timedelta(milliseconds=3_001)), now=NOW)
        self.assertEqual(over.reasons, (FUTURE_TIMESTAMP,))
        # 60秒鮮度もms精度で厳密に見る (ちょうどは通過、1ms超過は古い板)
        edge = validate_board(
            snap(ts=NOW - timedelta(milliseconds=60_000)), now=NOW)
        self.assertTrue(edge.ok)
        stale = validate_board(
            snap(ts=NOW - timedelta(milliseconds=60_001)), now=NOW)
        self.assertEqual(stale.reasons, (STALE_TIMESTAMP,))

    # 退行検知: 秒精度タイムスタンプの量子化を無視すると正常板の誤判定か古い板の素通りが出る
    def test_future_skew_second_precision_boundaries(self):
        # 板時刻は秒精度 (整数秒)、now は秒の途中にあるモック
        now = NOW + timedelta(milliseconds=500)
        # +2,500ms先の秒精度時刻は許容内、+3,500ms先は許容外
        self.assertTrue(validate_board(
            snap(ts=NOW + timedelta(seconds=3)), now=now).ok)
        self.assertEqual(
            validate_board(snap(ts=NOW + timedelta(seconds=4)), now=now).reasons,
            (FUTURE_TIMESTAMP,))
        # 鮮度側も同じ量子化で見る: 59,500ms前は通過、60,500ms前は古い板
        self.assertTrue(validate_board(
            snap(ts=NOW - timedelta(seconds=59)), now=now).ok)
        self.assertEqual(
            validate_board(snap(ts=NOW - timedelta(seconds=60)), now=now).reasons,
            (STALE_TIMESTAMP,))
        # now が整数秒なら秒精度でも境界ちょうど (+3秒/-60秒) は通過する
        self.assertTrue(validate_board(
            snap(ts=NOW + timedelta(seconds=3)), now=NOW).ok)
        self.assertTrue(validate_board(
            snap(ts=NOW - timedelta(seconds=60)), now=NOW).ok)

    # 退行検知: スプレッド計算がずれると No-Go の前提比が静かに壊れる
    def test_spread_hand_calc_and_cap(self):
        v = validate_board(snap(bid=D("1000"), ask=D("1010")), now=NOW)
        # mid=1005, spread=10/1005*10000 = 99.502...bps <= 100 で通過
        self.assertAlmostEqual(float(v.spread_bps), 99.502, places=2)
        self.assertTrue(v.ok)
        wide = validate_board(snap(bid=D("1000"), ask=D("1030")), now=NOW)
        self.assertIn(SPREAD_TOO_WIDE, wide.reasons)
        self.assertFalse(wide.ok)


class TestGuardedSubmit(unittest.TestCase):
    # 退行検知: 異常板で submit すると幻の Paper 約定が建玉に残る
    def test_anomalous_boards_never_fill(self):
        cases = [
            snap(bid=D("0")), snap(bid=D("1001")),
            snap(special_quote=True),
            snap(ts=NOW - timedelta(seconds=3600)),
        ]
        for board in cases:
            adapter = LivePaperAdapter()
            result = guarded_submit(adapter, intent(), board, now=NOW)
            self.assertFalse(result.submitted)
            self.assertIsNone(result.order_id)
            self.assertEqual(adapter.positions(), {})

    # 退行検知: 正常板まで遮断すると Pre-G2 のシグナル一致率が測れなくなる
    def test_normal_board_fills(self):
        adapter = LivePaperAdapter()
        result = guarded_submit(adapter, intent(), snap(), now=NOW)
        self.assertTrue(result.submitted)
        self.assertIsNotNone(result.order_id)
        self.assertEqual(adapter.positions(), {"7203": 100})

    # 退行検知: 銘柄取り違えを通すと別銘柄の板で発注が通ってしまう
    def test_symbol_mismatch_rejected(self):
        with self.assertRaises(ValueError):
            guarded_submit(LivePaperAdapter(), intent(),
                           snap(code="8306"), now=NOW)


class TestSummaryAndPreG2(unittest.TestCase):
    def _verdicts(self, n_ok: int, n_bad: int):
        ok = [validate_board(snap(), now=NOW) for _ in range(n_ok)]
        bad = [validate_board(snap(bid=D("0")), now=NOW) for _ in range(n_bad)]
        return ok + bad

    # 退行検知: 理由別集計がずれると日次照合で異常の内訳が追えなくなる
    def test_reason_counts_and_rate(self):
        summary = summarize_verdicts(self._verdicts(3, 1))
        self.assertEqual(summary.total, 4)
        self.assertEqual(summary.reason_counts[BID_ZERO], 1)
        self.assertEqual(summary.anomaly_rate, D("0.25"))
        self.assertIsNone(summarize_verdicts([]).anomaly_rate)

    # 退行検知: 前提内の実測まで No-Go にするとフェーズ2へ永久に進めない
    def test_go_when_within_assumptions(self):
        obs = [SpreadObservation(D("10"), True) for _ in range(10)]
        report = evaluate_pre_g2(obs, self._verdicts(20, 0),
                                 stage2_assumed_spread_bps=D("20"))
        self.assertEqual(report.status, "go")
        self.assertEqual(report.spread_ratio_p90, D("0.5"))
        self.assertEqual(report.signal_match_rate, D("1"))

    # 退行検知: スプレッド逸脱を見逃すと Stage2 コスト前提が崩れたまま実弾へ進む
    def test_no_go_on_spread_breach(self):
        obs = [SpreadObservation(D("30"), True) for _ in range(10)]
        report = evaluate_pre_g2(obs, self._verdicts(20, 0),
                                 stage2_assumed_spread_bps=D("20"))
        self.assertEqual(report.status, "no_go")
        self.assertIn("spread_exceeds_stage2_assumption", report.no_go_reasons)

    # 退行検知: 異常率超過を見逃すと配信破損下のデータを正常系として扱ってしまう
    def test_no_go_on_anomaly_rate(self):
        obs = [SpreadObservation(D("10"), True) for _ in range(10)]
        report = evaluate_pre_g2(obs, self._verdicts(18, 2),
                                 stage2_assumed_spread_bps=D("20"))
        self.assertEqual(report.status, "no_go")
        self.assertIn("anomaly_rate_exceeds_threshold", report.no_go_reasons)

    # 退行検知: 観測ゼロで go を出すと未計測のまま承認上申できてしまう
    def test_not_evaluated_when_empty(self):
        report = evaluate_pre_g2([], [], stage2_assumed_spread_bps=D("20"))
        self.assertEqual(report.status, "not_evaluated")
        self.assertIsNone(report.signal_match_rate)

    # 退行検知: 損益で No-Go を救済できる余地が型に混入すると規約違反になる
    def test_no_pnl_parameter_in_signature(self):
        params = inspect.signature(evaluate_pre_g2).parameters
        self.assertNotIn("pnl", " ".join(params).lower())
        self.assertNotIn("profit", " ".join(params).lower())


class TestInputValidation(unittest.TestCase):
    # 退行検知: naive 時刻を通すと鮮度判定がタイムゾーン分ずれて誤発火する
    def test_naive_datetime_rejected(self):
        with self.assertRaises(ValueError):
            BoardSnapshot(code="7203", ts=datetime(2026, 12, 10, 9, 30),
                          bid=D("1"), ask=D("2"))
        with self.assertRaises(ValueError):
            validate_board(snap(), now=datetime(2026, 12, 10, 9, 30))

    # 退行検知: 不正な制限・設定を通すとガード自体が fail-open 化する
    def test_invalid_limits_and_config(self):
        with self.assertRaises(ValueError):
            snap(bid=D("-1"))
        with self.assertRaises(ValueError):
            snap(upper_limit=D("900"), lower_limit=D("1000"))
        with self.assertRaises(ValueError):
            BoardGuardConfig(max_age_seconds=0)
        with self.assertRaises(ValueError):
            BoardGuardConfig(max_anomaly_rate=D("1.5"))
        with self.assertRaises(ValueError):
            SpreadObservation(D("0"), True)


if __name__ == "__main__":
    unittest.main()
