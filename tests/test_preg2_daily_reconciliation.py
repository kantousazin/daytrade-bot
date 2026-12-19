import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.preg2_daily_reconciliation import (
    BarSnapshot, SignalKey, evaluate_five_consecutive_days, reconcile_day,
)

JST = timezone(timedelta(hours=9))
D = date(2026, 12, 10)


def sig(i, day=D):
    return SignalKey(f"{10000+i}", datetime(day.year, day.month, day.day, 9, 15, tzinfo=JST), "entry")


def bar(code="72030", minute=0, close="1000", day=D):
    c = Decimal(close)
    return BarSnapshot(code, datetime(day.year, day.month, day.day, 9, minute, tzinfo=JST),
                       Decimal(1000), max(Decimal(1000), c), min(Decimal(1000), c), c, 1000)


def day_result(day=D, n=200, **kw):
    s = [sig(i, day) for i in range(n)]
    kw.setdefault("preflight_ok", True); kw.setdefault("batch_ok", True)
    return reconcile_day(day, realtime_signals=s, official_signals=s, **kw)


class TestDaily(unittest.TestCase):
    def test_exact_99_5_passes(self):
        # 退行: 199/200を浮動小数丸めや > 判定で落とすと赤
        official = [sig(i) for i in range(200)]
        r = reconcile_day(D, realtime_signals=official[:199], official_signals=official,
                          preflight_ok=True, batch_ok=True)
        self.assertEqual(r.signal_match_rate, Fraction(199, 200)); self.assertEqual(r.status, "pass")

    def test_extra_signal_penalized(self):
        # 退行: 分母を公式件数だけにすると余分なシグナルが無罰になり赤
        official = [sig(i) for i in range(100)]
        r = reconcile_day(D, realtime_signals=official + [sig(999)], official_signals=official,
                          preflight_ok=True, batch_ok=True)
        self.assertEqual(r.signal_match_rate, Fraction(100, 101)); self.assertEqual(r.status, "fail")
        self.assertEqual(len(r.extra_signals), 1)

    def test_empty_not_evaluated(self):
        # 退行: 0件日を100%一致として合格に数えると赤
        r = reconcile_day(D, realtime_signals=[], official_signals=[], preflight_ok=True, batch_ok=True)
        self.assertEqual(r.status, "not_evaluated"); self.assertIsNone(r.signal_match_rate)

    def test_preflight_or_batch_failure_fails(self):
        # 退行: 一致率だけで通しプリフライト/照合異常を見逃すと赤
        self.assertEqual(day_result(preflight_ok=False).status, "fail")
        self.assertEqual(day_result(batch_ok=False).status, "fail")

    def test_bar_diagnostics(self):
        # 退行: バー欠落・余分・OHLCV差分を黙って捨てると赤
        r = reconcile_day(D, realtime_signals=[sig(1)], official_signals=[sig(1)],
                          realtime_bars=[bar(minute=0, close="1001"), bar(minute=2)],
                          official_bars=[bar(minute=0), bar(minute=1)],
                          preflight_ok=True, batch_ok=True)
        self.assertEqual(len(r.differing_bars), 1); self.assertEqual(len(r.missing_bars), 1)
        self.assertEqual(len(r.extra_bars), 1); self.assertEqual(r.status, "pass")

    def test_duplicates_and_wrong_date_fail_closed(self):
        # 退行: 重複や別日混入で一致率が嵩上げされると赤
        with self.assertRaises(ValueError):
            reconcile_day(D, realtime_signals=[sig(1), sig(1)], official_signals=[], preflight_ok=True, batch_ok=True)
        with self.assertRaises(ValueError):
            reconcile_day(D, realtime_signals=[sig(1, date(2026,12,9))], official_signals=[], preflight_ok=True, batch_ok=True)


class TestFiveDays(unittest.TestCase):
    def setUp(self):
        self.days = [date(2026,12,d) for d in (4,7,8,9,10)]  # 週末を跨ぐ営業日カレンダー

    def test_five_pass_ready(self):
        # 退行: 暦日連続を要求して週末跨ぎの5営業日を落とすと赤
        v = evaluate_five_consecutive_days(self.days, [day_result(d, 10) for d in self.days])
        self.assertTrue(v.ready_for_g2_count)

    def test_gap_or_fail_not_ready(self):
        # 退行: 欠落日を飛ばして古い合格日で埋めると赤
        results = [day_result(d, 10) for d in self.days[:-1]]
        v = evaluate_five_consecutive_days(self.days, results)
        self.assertFalse(v.ready_for_g2_count); self.assertIn("missing_result", v.reasons[0])
        bad = [day_result(d, 10) for d in self.days[:-1]] + [day_result(self.days[-1], 10, batch_ok=False)]
        self.assertFalse(evaluate_five_consecutive_days(self.days, bad).ready_for_g2_count)

    def test_only_latest_five_and_calendar_validation(self):
        # 退行: 直近5日より前の失敗で永久に止まる／不正カレンダーを通すと赤
        days = [date(2026,12,3)] + self.days
        results = [day_result(days[0], 10, batch_ok=False)] + [day_result(d, 10) for d in self.days]
        self.assertTrue(evaluate_five_consecutive_days(days, results).ready_for_g2_count)
        with self.assertRaises(ValueError):
            evaluate_five_consecutive_days(list(reversed(self.days)), [])


if __name__ == "__main__":
    unittest.main()
