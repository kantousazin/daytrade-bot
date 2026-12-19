"""V-2追補 (レジーム3軸 + カレンダー具体化) の単体テスト。

各テストは「どの退行で赤になるか」をコメントに明記する。
"""
import sys
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade
from daytrade_bot.v2_regime import (
    StockGapThresholds, VolThresholds, build_v2_regime_report,
    classify_concrete_calendar_layer, classify_stock_gap_layer,
    classify_vol_layer, is_vol_extreme, realized_vol_asof,
)

JST = ZoneInfo("Asia/Tokyo")


def _cal(start: date, days: int, holidays=frozenset()) -> list[date]:
    out, d = [], start
    while len(out) < days:
        if d.weekday() < 5 and d not in holidays:
            out.append(d)
        d += timedelta(days=1)
    return out


CAL = _cal(date(2025, 9, 1), 60, {date(2025, 9, 15)})  # 9/1(月) 開始


def _trade(d: date, code="AAAA", net="1000"):
    return ReplayTrade(
        code=code, trading_date=d, qty=100,
        entry_time=datetime(d.year, d.month, d.day, 9, 20, tzinfo=JST),
        exit_time=datetime(d.year, d.month, d.day, 15, 20, tzinfo=JST),
        entry_ref=Decimal("1000"), exit_ref=Decimal("1010"),
        entry_exec_price=Decimal("1000"), exit_exec_price=Decimal("1010"),
        net_pnl=Decimal(net), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


class TestRealizedVol(unittest.TestCase):
    def test_uses_only_prior_days(self):
        # 退行検知: 当日終値をボラ計算へ混入させると値が変わって赤
        closes = {d: Decimal("100") for d in CAL[:30]}
        d = CAL[25]
        base = realized_vol_asof(closes, CAL, d, window=20)
        self.assertEqual(base, Decimal("0"))
        closes[d] = Decimal("200")  # 当日を毒入れしても不変
        self.assertEqual(realized_vol_asof(closes, CAL, d, window=20), base)

    def test_rms_hand_computed(self):
        # 退行検知: RMS (二乗平均平方根) でなく標準偏差等へ変えると赤
        closes = {d: Decimal("100") for d in CAL[:30]}
        closes[CAL[1]] = Decimal("110")
        closes[CAL[2]] = Decimal("110")
        closes[CAL[3]] = Decimal("999")  # 当日は不使用
        v = realized_vol_asof(closes, CAL, CAL[3], window=2)
        # 窓は d より前の2リターン: CAL[0]->CAL[1]=+10%, CAL[1]->CAL[2]=0%
        # RMS = sqrt((0.1^2 + 0^2)/2) = sqrt(0.005)
        self.assertEqual(v, Decimal("0.005").sqrt())

    def test_insufficient_history_none(self):
        # 退行検知: 履歴不足を 0 で捏造すると赤
        closes = {d: Decimal("100") for d in CAL[:30]}
        self.assertIsNone(realized_vol_asof(closes, CAL, CAL[10], window=20))

    def test_vol_thresholds_from_is_only(self):
        # 退行検知: IS外の極端値が閾値へ混入すると赤 (先読み防止)
        vols = {CAL[i]: Decimal(str(i)) / Decimal("1000") for i in range(30)}
        th = VolThresholds.from_is(vols, CAL[:10])
        # IS 値 0..0.009 ソート済み: p33=ceil(3.33)=4番目=0.003, p66=ceil(6.6)=7番目=0.006, p95=ceil(9.5)=10番目=0.009
        self.assertEqual((th.p33, th.p66, th.p95),
                         (Decimal("0.003"), Decimal("0.006"), Decimal("0.009")))
        self.assertEqual(classify_vol_layer(Decimal("0.003"), th), "low")
        self.assertEqual(classify_vol_layer(Decimal("0.006"), th), "mid")
        self.assertEqual(classify_vol_layer(Decimal("0.007"), th), "high")
        self.assertTrue(is_vol_extreme(Decimal("0.010"), th))
        self.assertFalse(is_vol_extreme(Decimal("0.009"), th))


class TestStockGap(unittest.TestCase):
    def test_layers_and_is_threshold(self):
        # 退行検知: 負/小幅/大幅の境界 (IS正ギャップp80) がずれると赤
        th = StockGapThresholds.from_is(
            [Decimal("-0.01"), Decimal("0.001"), Decimal("0.002"),
             Decimal("0.003"), Decimal("0.004"), Decimal("0.005")])
        # 正は5件: p80=ceil(4)=4番目=0.004
        self.assertEqual(th.positive_p80, Decimal("0.004"))
        self.assertEqual(classify_stock_gap_layer(Decimal("-0.001"), th), "negative")
        self.assertEqual(classify_stock_gap_layer(Decimal("0"), th), "small_positive")
        self.assertEqual(classify_stock_gap_layer(Decimal("0.004"), th), "small_positive")
        self.assertEqual(classify_stock_gap_layer(Decimal("0.005"), th), "large_positive")


class TestConcreteCalendar(unittest.TestCase):
    def test_monday_is_week_start(self):
        # 退行検知: 月曜 (9/8) を midweek と判定すると赤
        self.assertEqual(classify_concrete_calendar_layer(date(2025, 9, 8), CAL),
                         "week_start_or_after_long_break")

    def test_after_long_break_priority(self):
        # 退行検知: 3連休明け 9/16(火) が week_start 層に入らないと赤
        self.assertEqual(classify_concrete_calendar_layer(date(2025, 9, 16), CAL),
                         "week_start_or_after_long_break")

    def test_friday_pre_break_and_midweek(self):
        # 退行検知: 金曜の pre_break / 水曜の midweek が壊れると赤
        self.assertEqual(classify_concrete_calendar_layer(date(2025, 9, 5), CAL),
                         "pre_break")
        self.assertEqual(classify_concrete_calendar_layer(date(2025, 9, 3), CAL),
                         "midweek")

    def test_edge_unknown(self):
        # 退行検知: カレンダー端を midweek に偽装すると赤
        self.assertEqual(classify_concrete_calendar_layer(CAL[0], CAL), "unknown")


class TestReport(unittest.TestCase):
    def _inputs(self):
        closes = {d: Decimal("100") for d in CAL}
        trades = [_trade(CAL[30], net="3000"), _trade(CAL[31], net="-1000"),
                  _trade(CAL[32], net="-500")]
        vol_th = VolThresholds(Decimal("0.001"), Decimal("0.002"), Decimal("0.003"))
        gap_th = StockGapThresholds(Decimal("0.004"))
        gaps = {("AAAA", CAL[30]): Decimal("-0.01"),
                ("AAAA", CAL[31]): Decimal("0.002"),
                ("AAAA", CAL[32]): Decimal("0.01")}
        breadth = {CAL[30]: "improving", CAL[31]: "neutral",
                   CAL[32]: "deteriorating"}
        return trades, closes, vol_th, gaps, gap_th, breadth

    def test_report_axes_pf_and_maxdd(self):
        # 退行検知: PF/最大DD/往復数が層別に出ない・全体と一致しないと赤
        trades, closes, vol_th, gaps, gap_th, breadth = self._inputs()
        rep = build_v2_regime_report(trades, CAL, closes, vol_th, gaps, gap_th, breadth)
        self.assertEqual(rep.overall.diagnostics.round_trips, 3)
        # 累積: +3000 -> +2000 -> +1500, peak 3000 からの DD は 1500
        self.assertEqual(rep.overall.max_drawdown, Decimal("1500"))
        # PF = 3000 / 1500 = 2
        self.assertEqual(rep.overall.profit_factor, Decimal("2"))
        # ボラは全日 0 なので low に全件、extreme は 0 件で PF None
        low = rep.vol_rows[0]
        self.assertEqual((low.layer, low.diagnostics.round_trips), ("low", 3))
        self.assertEqual(rep.vol_extreme_row.diagnostics.round_trips, 0)
        self.assertIsNone(rep.vol_extreme_row.profit_factor)
        # ギャップ3層に各1件
        self.assertEqual([r.diagnostics.round_trips for r in rep.stock_gap_rows],
                         [1, 1, 1])
        # 地合い3層に各1件、not_evaluated は 0 件行として残る
        self.assertEqual([r.diagnostics.round_trips for r in rep.breadth_rows],
                         [1, 1, 1, 0])
        # 全軸の合計が全体往復数と一致
        for rows in (rep.vol_rows, rep.stock_gap_rows, rep.breadth_rows,
                     rep.concrete_calendar_rows):
            self.assertEqual(sum(r.diagnostics.round_trips for r in rows), 3)

    def test_missing_inputs_fail_closed(self):
        # 退行検知: 欠落入力を捏造して完走すると赤
        trades, closes, vol_th, gaps, gap_th, breadth = self._inputs()
        del gaps[("AAAA", CAL[31])]
        with self.assertRaises(ValueError):
            build_v2_regime_report(trades, CAL, closes, vol_th, gaps, gap_th, breadth)
        trades, closes, vol_th, gaps, gap_th, breadth = self._inputs()
        breadth[CAL[30]] = "bullish"  # RG-1 にない層名
        with self.assertRaises(ValueError):
            build_v2_regime_report(trades, CAL, closes, vol_th, gaps, gap_th, breadth)

    def test_no_gate_reference_from_trading_logic(self):
        # 退行検知: 売買判定モジュールが v2_regime を参照 (ゲート接続) すると赤
        src_root = Path(__file__).resolve().parents[1] / "src" / "daytrade_bot"
        for name in ("replay.py", "risk_gate.py", "strategy_orb.py", "g1_runner.py"):
            self.assertNotIn("v2_regime", (src_root / name).read_text(encoding="utf-8"),
                             f"{name} must not reference v2_regime")


if __name__ == "__main__":
    unittest.main()
