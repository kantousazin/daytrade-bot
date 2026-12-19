import sys, unittest
from dataclasses import fields
from datetime import date, datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.pro2_professional_plan import (
    AccountPrerequisites, CategorizedExecution, evaluate_professional_plan_v2)

HOLIDAYS = {date(2026, 2, 11), date(2026, 2, 23), date(2026, 1, 1),
            date(2026, 1, 12), date(2025, 12, 31)}
START = date(2025, 11, 3)
CAL = tuple(START + timedelta(days=i) for i in range(220)
            if (START + timedelta(days=i)).weekday() < 5
            and START + timedelta(days=i) not in HOLIDAYS)
AS_OF = date(2026, 3, 16)  # 月曜
# 保守窓: 開始=2026-01-01 (前々月月初), 終端=2営業日前=2026-03-12 (木)
WSTART = date(2026, 1, 1)
WEND = date(2026, 3, 12)


def ex(d, cat="domestic_cash_stock_normal"):
    return CategorizedExecution(d, cat)


def run(execs, complete=True, as_of=AS_OF, prereq=True, **kw):
    return evaluate_professional_plan_v2(
        as_of, CAL, execs, complete, AccountPrerequisites(prereq), **kw)


def biz_before(d, k):
    """d より前で k 番目の営業日 (k>=1)。"""
    prior = [x for x in CAL if x < d]
    return prior[-k]


class TestConservativeBoundary(unittest.TestCase):
    def test_window_is_conservative(self):
        # 退行検知: 窓開始を前々々月へ広げる/終端を前営業日に戻すと赤
        r = run([])
        self.assertEqual((r.window_start, r.window_end), (WSTART, WEND))
        self.assertEqual(r.boundary_mode, "conservative")

    def test_year_crossing_window_start(self):
        # 退行検知: 1月の前々月月初を前年11月にできないと赤
        r = run([], as_of=date(2026, 1, 15))
        self.assertEqual(r.window_start, date(2025, 11, 1))
        self.assertEqual(r.window_end, biz_before(date(2026, 1, 15), 2))

    def test_execution_on_conservative_end_counts_next_day_does_not(self):
        # 退行検知: 公式終端(前営業日)で数え保守終端を守らないと赤
        self.assertEqual(run([ex(WEND)]).qualifying_count, 1)
        r = run([ex(date(2026, 3, 13))])  # 前営業日だが保守窓外
        self.assertEqual(r.qualifying_count, 0)
        self.assertIn("eligible_execution_after_window_end_not_counted",
                      r.reasons)

    def test_execution_on_window_start_counts_day_before_does_not(self):
        # 退行検知: 窓開始の境界(月初ちょうど/前日)をずらすと赤
        # 2026-06-16 なら保守窓開始は 2026-04-01 (水・営業日)
        r = run([ex(date(2026, 4, 1))], as_of=date(2026, 6, 16))
        self.assertEqual(r.window_start, date(2026, 4, 1))
        self.assertEqual(r.qualifying_count, 1)
        r = run([ex(date(2026, 3, 31))], as_of=date(2026, 6, 16))
        self.assertEqual(r.qualifying_count, 0)
        self.assertIn("eligible_execution_before_window_start_not_counted",
                      r.reasons)
        # 既定 as_of でも窓開始直後の営業日は数え、開始前は数えない
        self.assertEqual(run([ex(date(2026, 1, 2))]).qualifying_count, 1)
        r = run([ex(date(2025, 12, 30))])
        self.assertEqual(r.qualifying_count, 0)

    def test_official_window_requires_confirmation_and_values(self):
        # 退行検知: 未確定で公式値を使い始める/確定で欠落を通すと赤
        with self.assertRaises(ValueError):
            run([], official_window_start=WSTART, official_window_end=WEND)
        with self.assertRaises(ValueError):
            run([], boundary_confirmed=True)
        r = run([ex(date(2026, 3, 13))], boundary_confirmed=True,
                official_window_start=WSTART,
                official_window_end=date(2026, 3, 13))
        self.assertEqual(r.boundary_mode, "official")
        self.assertEqual(r.qualifying_count, 1)


class TestWhitelistAndPrerequisites(unittest.TestCase):
    def test_excluded_four_categories_never_count(self):
        # 退行検知: 除外4種(品受品渡/SQ/TOB/外貨)を適格に数えると赤
        for cat in ("receipt_delivery", "sq_settlement", "tob_offer",
                    "foreign_currency"):
            r = run([ex(WEND, cat)])
            self.assertEqual(r.qualifying_count, 0, cat)
            self.assertEqual(r.current_status, "not_qualified", cat)
            self.assertIn("excluded_category_execution_never_counts",
                          r.reasons)

    def test_margin_and_unknown_categories_never_count(self):
        # 退行検知: ホワイトリスト外(信用/不明区分)を適格に数えると赤
        r = run([ex(WEND, "margin_stock"), ex(WEND, "mystery_kind")])
        self.assertEqual(r.qualifying_count, 0)
        self.assertEqual(r.ineligible_count, 2)
        self.assertIn("non_whitelist_execution_never_counts", r.reasons)
        self.assertIn("unknown_category_execution_never_counts", r.reasons)

    def test_prerequisite_unconfirmed_or_unmet_never_satisfied(self):
        # 退行検知: 口座前提が未確認/未充足でも satisfied を返すと赤
        for pre in (None, False):
            r = run([ex(WEND)], prereq=pre)
            self.assertFalse(r.satisfied, pre)
            self.assertEqual(r.current_status, "not_qualified", pre)
        self.assertTrue(run([ex(WEND)], prereq=True).satisfied)


class TestTwoAxesAndInitialPeriod(unittest.TestCase):
    def test_axes_are_separate_fields(self):
        # 退行検知: 適用と継続を単一statusへ混同する構造に戻すと赤
        r = run([ex(WEND)])
        self.assertEqual(r.current_status, "qualified")
        self.assertIn(r.continuation_status, ("secure", "at_risk"))

    def test_initial_period_suppresses_false_lapse(self):
        # 退行検知: 確認済み初回期間中に実績なしを lapsed と誤報すると赤
        r = run([], initial_period_end=date(2026, 3, 25),
                initial_period_confirmed=True)
        self.assertEqual(r.current_status, "applied_initial_period")
        self.assertEqual(r.continuation_status, "at_risk")
        self.assertNotEqual(r.continuation_status, "lapsed")
        self.assertIn("initial_period_applies_no_false_lapse", r.reasons)

    def test_unconfirmed_initial_period_gives_no_special_treatment(self):
        # 退行検知: 未確認の初回期間を特例として使うと赤
        r = run([], initial_period_end=date(2026, 3, 31),
                initial_period_confirmed=False)
        self.assertEqual(r.current_status, "not_qualified")
        self.assertEqual(r.continuation_status, "lapsed")

    def test_initial_period_still_needs_prerequisite_for_satisfied(self):
        # 退行検知: 初回期間だけで口座前提なしに satisfied を返すと赤
        r = run([], prereq=None, initial_period_end=date(2026, 3, 31),
                initial_period_confirmed=True)
        self.assertFalse(r.satisfied)


class TestDeadlineLadder(unittest.TestCase):
    def test_deadline_is_first_business_day_three_months_later(self):
        # 退行検知: 期限を約定+90日等の暦日近似で求め月跨ぎを誤ると赤
        r = run([ex(date(2026, 1, 15))])
        # 2026-04-01 (水) が第1営業日
        self.assertEqual(r.deadline, date(2026, 4, 1))
        r2 = run([ex(date(2025, 12, 15))], as_of=date(2026, 1, 15))
        # 年跨ぎ: 2026-03-02 (月) が第1営業日 (3/1は日曜)
        self.assertEqual(r2.deadline, date(2026, 3, 2))

    def test_ladder_stages_from_deadline(self):
        # 退行検知: 梯子段階を実期限でなく任意warn_ageから出すと赤
        # 適格約定 2026-01-15 -> 期限 2026-04-01
        cases = [
            (date(2026, 3, 2), "none"),      # 残り営業日 >20
            (date(2026, 3, 16), "warn_10"),  # [3/16,4/1) = 12? -> 下で検証
        ]
        r = run([ex(date(2026, 1, 15))], as_of=cases[0][0])
        self.assertEqual(r.reminder_stage, "none")
        self.assertFalse(r.reminder_due)
        r = run([ex(date(2026, 1, 15))], as_of=date(2026, 3, 30))
        self.assertEqual(r.business_days_until_deadline, 2)
        self.assertEqual(r.reminder_stage, "urgent_5")
        self.assertTrue(r.reminder_due)
        r = run([ex(date(2026, 1, 15))], as_of=date(2026, 3, 31))
        self.assertEqual(r.business_days_until_deadline, 1)
        self.assertEqual(r.reminder_stage, "final_1")
        r = run([ex(date(2026, 1, 15))], as_of=date(2026, 4, 1))
        self.assertEqual(r.business_days_until_deadline, 0)
        self.assertEqual(r.reminder_stage, "due_0")

    def test_end_of_window_warning_when_latest_is_old(self):
        # 退行検知: 窓内最古級の約定で期末警告が出ないと赤
        r = run([ex(date(2026, 1, 2))])
        self.assertEqual(r.current_status, "qualified")
        self.assertEqual(r.deadline, date(2026, 4, 1))
        self.assertEqual(r.business_days_until_deadline, 12)
        self.assertEqual(r.reminder_stage, "watch_20")
        self.assertTrue(r.reminder_due)

    def test_no_qualifying_complete_is_lapsed_incomplete_is_unknown(self):
        # 退行検知: 履歴不完全で lapsed と断定/完全なのに unknown と赤
        self.assertEqual(run([]).continuation_status, "lapsed")
        u = run([], complete=False)
        self.assertEqual(u.current_status, "unknown")
        self.assertEqual(u.continuation_status, "unknown")
        self.assertFalse(u.satisfied)


class TestFailClosed(unittest.TestCase):
    def test_future_execution_and_datetime_rejected(self):
        # 退行検知: 未来約定/datetime を通すと赤
        with self.assertRaises(ValueError):
            run([ex(AS_OF + timedelta(days=1))])
        with self.assertRaises(ValueError):
            run([], as_of=datetime(2026, 3, 16, 9, 0))

    def test_bad_calendar_and_bad_category_rejected(self):
        # 退行検知: 壊れたカレンダー/空区分を通すと赤
        with self.assertRaises(ValueError):
            evaluate_professional_plan_v2(
                AS_OF, (CAL[1], CAL[0]) + CAL[2:], [], True,
                AccountPrerequisites(True))
        with self.assertRaises(ValueError):
            CategorizedExecution(WEND, "")

    def test_result_has_no_order_or_recommendation_fields(self):
        # 退行検知: 結果に銘柄・数量・価格・注文の推奨が混入すると赤
        names = {f.name for f in fields(run([]))}
        for bad in ("symbol", "code", "quantity", "qty", "price", "order",
                    "side", "recommend"):
            self.assertFalse(any(bad in n for n in names), bad)


if __name__ == "__main__":
    unittest.main()
