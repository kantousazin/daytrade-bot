import sys, unittest
from dataclasses import fields
from datetime import date, datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.professional_plan_reminder import (
    ExecutionRecord, evaluate_professional_plan)

HOLIDAYS = {date(2026, 2, 11), date(2026, 2, 23)}
CAL = tuple(date(2026, 1, 5) + timedelta(days=i) for i in range(90)
            if (date(2026, 1, 5) + timedelta(days=i)).weekday() < 5
            and date(2026, 1, 5) + timedelta(days=i) not in HOLIDAYS)
AS_OF = date(2026, 3, 16)          # 月曜
WEND = date(2026, 3, 13)           # 直前の金曜
WSTART = date(2026, 1, 13)         # 呼び出し側が明示的に渡す窓開始
WARN = 5


def back(k):
    """window_end から k 営業日前の営業日。"""
    return CAL[CAL.index(WEND) - k]


def cash(d):
    return ExecutionRecord(d, "cash")


def margin(d):
    return ExecutionRecord(d, "margin")


def run(execs, complete=True, as_of=AS_OF, start=WSTART, warn=WARN, cal=CAL):
    return evaluate_professional_plan(as_of, cal, start, execs, complete, warn)


class TestStatus(unittest.TestCase):
    def test_recent_cash_execution_satisfied(self):
        # 退行検知: 直近の現物約定があるのに通知を出す／件数・日付を取り違えると赤
        r = run([cash(back(1)), cash(back(10))])
        self.assertEqual(r.status, "satisfied")
        self.assertFalse(r.reminder_due)
        self.assertEqual(r.action, "none")
        self.assertEqual(r.latest_qualifying_date, back(1))
        self.assertEqual(r.qualifying_count, 2)
        self.assertEqual(r.age_business_days, 1)

    def test_execution_on_window_end_has_age_zero(self):
        # 退行検知: window_end 当日の約定の経過日数を0以外（両端含み等）で数えると赤
        self.assertEqual(run([cash(WEND)]).age_business_days, 0)

    def test_age_equal_to_threshold_is_at_risk(self):
        # 退行検知: 境界を > 判定にして閾値ちょうどで警告を出し損ねると赤
        r = run([cash(back(WARN))])
        self.assertEqual(r.status, "at_risk")
        self.assertTrue(r.reminder_due)
        self.assertEqual(r.action, "notify_user")
        self.assertEqual(r.age_business_days, WARN)

    def test_age_one_below_threshold_is_satisfied(self):
        # 退行検知: 境界を1日早めて閾値-1で誤警告すると赤
        r = run([cash(back(WARN - 1))])
        self.assertEqual(r.status, "satisfied")
        self.assertEqual(r.age_business_days, WARN - 1)

    def test_age_counts_business_days_not_calendar_days(self):
        # 退行検知: 経過を暦日で数え、週末・祝日で警告が早まると赤
        r = run([cash(date(2026, 3, 6))])  # 金曜→翌週5営業日
        self.assertEqual(r.age_business_days, 5)

    def test_incomplete_and_none_is_unknown_complete_is_lapsed(self):
        # 退行検知: 履歴不完全で「無い」と断定する／完全なのに unknown に逃げると赤
        u = run([], complete=False)
        l = run([], complete=True)
        self.assertEqual((u.status, u.reminder_due), ("unknown", True))
        self.assertEqual((l.status, l.reminder_due), ("lapsed", True))
        self.assertIsNone(u.latest_qualifying_date)
        self.assertIsNone(l.age_business_days)
        self.assertNotEqual(u.reasons, l.reasons)

    def test_qualifier_with_incomplete_records_still_proves_status(self):
        # 退行検知: 適格約定が見つかっても records_complete=False で unknown に落とすと赤
        s = run([cash(back(1))], complete=False)
        a = run([cash(back(WARN))], complete=False)
        self.assertEqual(s.status, "satisfied")
        self.assertEqual(a.status, "at_risk")
        self.assertIn("execution_records_incomplete", s.reasons)

    def test_duplicate_same_day_executions_counted_deterministically(self):
        # 退行検知: 同日複数約定を重複排除・順序依存で数えると赤
        d = back(2)
        r1 = run([cash(d), cash(back(7)), cash(d)])
        r2 = run([cash(d), cash(d), cash(back(7))])
        self.assertEqual(r1, r2)
        self.assertEqual(r1.qualifying_count, 3)


class TestWindow(unittest.TestCase):
    def test_execution_on_window_start_counts(self):
        # 退行検知: 窓開始日を排他的に扱い、境界日の約定を落とすと赤
        r = run([cash(WSTART)])
        self.assertEqual(r.qualifying_count, 1)
        self.assertEqual(r.latest_qualifying_date, WSTART)

    def test_execution_before_window_start_does_not_count(self):
        # 退行検知: 窓開始前日の約定を維持実績として数えると赤
        r = run([cash(date(2026, 1, 12))])
        self.assertEqual(r.status, "lapsed")
        self.assertIn("cash_execution_before_window_start_not_counted",
                      r.reasons)

    def test_execution_on_as_of_does_not_count_yet(self):
        # 退行検知: as_of 当日の約定を前営業日までの窓に含めると赤
        r = run([cash(AS_OF)])
        self.assertEqual(r.status, "lapsed")
        self.assertEqual(r.qualifying_count, 0)
        self.assertIn("cash_execution_after_window_end_not_yet_counted",
                      r.reasons)

    def test_window_end_skips_weekend_and_holiday(self):
        # 退行検知: 前営業日を暦の前日で求め、週末＋祝日の月曜を跨げないと赤
        r = run([], as_of=date(2026, 2, 24))  # 2/23(月)祝日
        self.assertEqual(r.window_end, date(2026, 2, 20))
        self.assertEqual(r.window_start, WSTART)

    def test_margin_only_never_qualifies_and_is_surfaced(self):
        # 退行検知: 信用約定で維持条件を満たしたことにする／黙って無視すると赤
        r = run([margin(back(1)), margin(back(3))])
        self.assertEqual(r.status, "lapsed")
        self.assertEqual(r.qualifying_count, 0)
        self.assertTrue(r.reminder_due)
        self.assertIn("margin_execution_in_window_never_counts_cash_only",
                      r.reasons)

    def test_margin_alongside_cash_is_still_surfaced(self):
        # 退行検知: 現物で充足している時に信用約定の可視化を省くと赤
        r = run([cash(back(1)), margin(back(2))])
        self.assertEqual(r.status, "satisfied")
        self.assertEqual(r.qualifying_count, 1)
        self.assertTrue(r.reminder_due)
        self.assertEqual(r.action, "notify_user")
        self.assertIn("margin_execution_in_window_never_counts_cash_only",
                      r.reasons)


class TestFailClosed(unittest.TestCase):
    def test_unsorted_or_duplicated_calendar(self):
        # 退行検知: 壊れたカレンダーで window_end／経過日数を誤算すると赤
        with self.assertRaises(ValueError):
            run([], cal=(CAL[1], CAL[0]) + CAL[2:])
        with self.assertRaises(ValueError):
            run([], cal=(CAL[0],) + CAL)

    def test_no_prior_business_day(self):
        # 退行検知: 前営業日が無いのに窓を捏造すると赤
        with self.assertRaises(ValueError):
            run([], as_of=CAL[0], start=CAL[0])

    def test_window_start_after_window_end(self):
        # 退行検知: 空窓を黙って lapsed 扱いすると赤
        with self.assertRaises(ValueError):
            run([], start=AS_OF)

    def test_future_execution(self):
        # 退行検知: as_of より後の約定（時刻ずれ・誤データ）を受け入れると赤
        with self.assertRaises(ValueError):
            run([cash(AS_OF + timedelta(days=1))])

    def test_unknown_account_type(self):
        # 退行検知: 未知の口座区分を現物として数えると赤
        with self.assertRaises(ValueError):
            ExecutionRecord(back(1), "Cash")

    def test_bad_threshold(self):
        # 退行検知: bool や非正の閾値を int として通すと赤
        for bad in (True, 0, -1, 5.0):
            with self.assertRaises(ValueError):
                run([cash(back(1))], warn=bad)

    def test_datetime_rejected(self):
        # 退行検知: datetime を date として通し日付比較がずれると赤
        with self.assertRaises(ValueError):
            run([], as_of=datetime(2026, 3, 16, 9, 0))

    def test_cash_execution_on_non_business_day_in_window(self):
        # 退行検知: カレンダーと矛盾する約定日を証拠として数えると赤
        with self.assertRaises(ValueError):
            run([cash(date(2026, 3, 7))])  # 土曜


class TestNotificationOnly(unittest.TestCase):
    def test_result_has_no_order_fields_and_action_is_notify(self):
        # 退行検知: 結果に銘柄・数量・価格・注文の推奨が混入すると赤
        r = run([])
        names = {f.name for f in fields(r)}
        for bad in ("symbol", "code", "quantity", "qty", "price", "order",
                    "side"):
            self.assertFalse(any(bad in n for n in names), bad)
        self.assertEqual(r.action, "notify_user")


if __name__ == "__main__":
    unittest.main()
