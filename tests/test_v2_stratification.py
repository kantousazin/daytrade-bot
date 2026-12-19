"""V-2 層別診断レポートの単体テスト。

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
from daytrade_bot.v2_stratification import (
    GapThresholds, build_v2_report, classify_calendar_layer, classify_gap_layer,
)

JST = ZoneInfo("Asia/Tokyo")


def _cal(start: date, days: int, holidays: set[date]) -> list[date]:
    out, d = [], start
    while len(out) < days:
        if d.weekday() < 5 and d not in holidays:
            out.append(d)
        d += timedelta(days=1)
    return out


# 2025-09: 9/15(月) が祝日の3連休を含むカレンダー
HOLIDAYS = {date(2025, 9, 15)}
CAL = _cal(date(2025, 9, 1), 30, HOLIDAYS)


def _trade(d: date, entry=1000, exit_=1010, qty=100, net=None):
    return ReplayTrade(
        code="AAAA", trading_date=d, qty=qty,
        entry_time=datetime(d.year, d.month, d.day, 9, 20, tzinfo=JST),
        exit_time=datetime(d.year, d.month, d.day, 15, 20, tzinfo=JST),
        entry_ref=Decimal(str(entry)), exit_ref=Decimal(str(exit_)),
        entry_exec_price=Decimal(str(entry)), exit_exec_price=Decimal(str(exit_)),
        net_pnl=Decimal(str(net)) if net is not None else Decimal(str(exit_ - entry)) * qty,
        exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE,
    )


class TestCalendarLayer(unittest.TestCase):
    def test_normal_day(self):
        # 退行検知: 通常日まで pre_break/after に倒れると赤
        self.assertEqual(classify_calendar_layer(date(2025, 9, 3), CAL), "normal")

    def test_pre_break_friday(self):
        # 退行検知: 金曜 (翌営業日まで3日) を normal と判定すると赤
        self.assertEqual(classify_calendar_layer(date(2025, 9, 5), CAL), "pre_break")

    def test_pre_break_before_single_holiday(self):
        # 退行検知: 翌々日が営業日でも祝前日 (差2日) を取りこぼすと赤
        cal = _cal(date(2025, 9, 1), 30, {date(2025, 9, 10)})  # 9/10(水) 祝日
        self.assertEqual(classify_calendar_layer(date(2025, 9, 9), cal), "pre_break")

    def test_after_long_break(self):
        # 退行検知: 3連休明け 9/16(火) (前営業日 9/12 から差4日) を拾えないと赤
        self.assertEqual(classify_calendar_layer(date(2025, 9, 16), CAL), "after_long_break")

    def test_after_takes_priority_over_pre(self):
        # 退行検知: 連休明けかつ週末前日の日に pre_break を優先すると赤
        # 9/19(金) 祝日で 9/18(木) が祝前日、別カレンダーで両該当を作る:
        # 前に4日空き・後ろに2日空きの日 = 2025-10-14(火) (10/13祝日) かつ 10/15 が
        # 営業日でないケースは作りにくいため、合成カレンダーで直接検証する
        cal = [date(2025, 1, 6), date(2025, 1, 10), date(2025, 1, 13)]
        # 1/10: 前差4日 (after) かつ翌差3日 (pre) -> after 優先
        self.assertEqual(classify_calendar_layer(date(2025, 1, 10), cal), "after_long_break")

    def test_edges_unknown(self):
        # 退行検知: カレンダー端を normal に偽装すると赤
        self.assertEqual(classify_calendar_layer(CAL[0], CAL), "unknown")
        self.assertEqual(classify_calendar_layer(CAL[-1], CAL), "unknown")

    def test_date_not_in_calendar_raises(self):
        # 退行検知: 休日を営業日として層分けすると赤
        with self.assertRaises(ValueError):
            classify_calendar_layer(date(2025, 9, 15), CAL)


class TestGapThresholds(unittest.TestCase):
    def test_from_is_nearest_rank(self):
        # 退行検知: 分位計算 (nearest-rank) がずれると赤
        gaps = {date(2025, 1, i + 1): Decimal(v) for i, v in
                enumerate(["0.001", "-0.002", "0.003", "-0.004", "0.005",
                            "-0.006", "0.007", "-0.008", "0.009", "-0.010"])}
        th = GapThresholds.from_is(gaps, list(gaps))
        # |gap| ソート済み 0.001..0.010: p50=ceil(5)=0.005, p80=ceil(8)=0.008
        self.assertEqual(th.p50, Decimal("0.005"))
        self.assertEqual(th.p80, Decimal("0.008"))

    def test_from_is_ignores_non_is_dates(self):
        # 退行検知: IS期間外の極端値が閾値へ混入すると赤 (先読み防止)
        gaps = {date(2025, 1, 1): Decimal("0.001"), date(2025, 1, 2): Decimal("0.002"),
                date(2025, 6, 1): Decimal("0.900")}
        th = GapThresholds.from_is(gaps, [date(2025, 1, 1), date(2025, 1, 2)])
        self.assertEqual(th.p80, Decimal("0.002"))

    def test_oos_uses_frozen_thresholds(self):
        # 退行検知: OOS 側で閾値を再計算すると層分けが変わって赤
        th = GapThresholds(Decimal("0.005"), Decimal("0.008"))
        self.assertEqual(classify_gap_layer(Decimal("0.006"), th), "mid")
        self.assertEqual(classify_gap_layer(Decimal("-0.009"), th), "high")
        self.assertEqual(classify_gap_layer(Decimal("0.005"), th), "low")

    def test_invalid_thresholds_raise(self):
        # 退行検知: p50>p80 の不正閾値を受け入れると赤
        with self.assertRaises(ValueError):
            GapThresholds(Decimal("0.01"), Decimal("0.005"))


class TestReport(unittest.TestCase):
    def setUp(self):
        self.th = GapThresholds(Decimal("0.005"), Decimal("0.008"))

    def test_layer_totals_and_weighted_consistency(self):
        # 退行検知: 層別集計の合計・加重平均が全体とずれる (二重計上/取りこぼし) と赤
        d1, d2 = date(2025, 9, 3), date(2025, 9, 16)
        trades = [_trade(d1, 1000, 1010), _trade(d2, 1000, 970)]
        gaps = {d1: Decimal("0.001"), d2: Decimal("-0.020")}
        rep = build_v2_report(trades, CAL, gaps, self.th)
        self.assertEqual(sum(r.diagnostics.round_trips for r in rep.calendar_rows), 2)
        self.assertEqual(sum(r.diagnostics.round_trips for r in rep.gap_rows), 2)
        self.assertEqual(sum(r.trade_share for r in rep.gap_rows), Decimal("1"))
        # 想定元本加重: 全体 gross = (1000 + -3000) / (100000+100000) * 1e4 = -100
        self.assertEqual(rep.overall.gross_mid_bps, Decimal("-100"))
        notionals = {d1: Decimal("100000"), d2: Decimal("100000")}
        layer_of = {d1: "low", d2: "high"}
        weighted = sum(
            r.diagnostics.gross_mid_bps * notionals[d]
            for r in rep.gap_rows for d in (d1, d2) if layer_of[d] == r.layer
        ) / Decimal("200000")
        self.assertEqual(weighted, rep.overall.gross_mid_bps)

    def test_empty_layers_present_with_none_bps(self):
        # 退行検知: トレード0件の層を落とす / bps を捏造すると赤
        d1 = date(2025, 9, 3)
        rep = build_v2_report([_trade(d1)], CAL, {d1: Decimal("0.001")}, self.th)
        by_layer = {r.layer: r for r in rep.gap_rows}
        self.assertEqual(by_layer["high"].diagnostics.round_trips, 0)
        self.assertIsNone(by_layer["high"].diagnostics.gross_mid_bps)

    def test_sign_breakdown_counts(self):
        # 退行検知: 符号別内訳の件数が gap 層の件数と一致しなくなると赤
        d1, d2, d3 = date(2025, 9, 3), date(2025, 9, 4), date(2025, 9, 5)
        trades = [_trade(d1), _trade(d2), _trade(d3)]
        gaps = {d1: Decimal("0.001"), d2: Decimal("-0.002"), d3: Decimal("0.000")}
        rep = build_v2_report(trades, CAL, gaps, self.th)
        sign_counts = {r.layer: r.diagnostics.round_trips for r in rep.gap_sign_rows}
        self.assertEqual(sign_counts["low:positive"], 1)
        self.assertEqual(sign_counts["low:negative"], 1)
        self.assertEqual(sign_counts["low:zero"], 1)
        self.assertEqual(sum(sign_counts.values()), 3)

    def test_missing_gap_raises(self):
        # 退行検知: ギャップ欠落日を黙って層分けすると赤
        d1 = date(2025, 9, 3)
        with self.assertRaises(ValueError):
            build_v2_report([_trade(d1)], CAL, {}, self.th)

    def test_to_dict_shape(self):
        # 退行検知: レポート dict 化で層が欠けると赤
        d1 = date(2025, 9, 3)
        rep = build_v2_report([_trade(d1)], CAL, {d1: Decimal("0.001")}, self.th)
        out = rep.to_dict()
        self.assertEqual(len(out["calendar_rows"]), 4)
        self.assertEqual(len(out["gap_rows"]), 3)
        self.assertEqual(len(out["gap_sign_rows"]), 9)


if __name__ == "__main__":
    unittest.main()
