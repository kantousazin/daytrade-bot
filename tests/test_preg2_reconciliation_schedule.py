import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.preg2_reconciliation_schedule import reconciliation_schedule

JST = timezone(timedelta(hours=9))
DAYS = [date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11), date(2026, 12, 14)]


def at(day, hour, minute=0, second=0):
    return datetime(day.year, day.month, day.day, hour, minute, second, tzinfo=JST)


class TestSchedule(unittest.TestCase):
    def test_before_1700_today_not_due(self):
        # 退行: 16:30公開直後など17:00前に当日照合を期限到来にすると赤
        r = reconciliation_schedule(DAYS, completed_dates=DAYS[:2], now=at(DAYS[2], 16, 59, 59))
        self.assertEqual(r.due_dates, ())
        self.assertEqual(r.next_run_at, at(DAYS[2], 17))

    def test_exactly_1700_due(self):
        # 退行: 境界を > 判定にして17:00ちょうどの起動で当日を落とすと赤
        r = reconciliation_schedule(DAYS, completed_dates=DAYS[:2], now=at(DAYS[2], 17))
        self.assertEqual(r.due_dates, (DAYS[2],))
        self.assertEqual(r.next_run_at, at(DAYS[2], 17))

    def test_backlog_kept_oldest_first_and_runs_now(self):
        # 退行: 休止中に溜まった過去営業日を最新日だけに畳む／先送りすると赤
        now = at(date(2026, 12, 13), 8)
        r = reconciliation_schedule(DAYS, completed_dates=[DAYS[0]], now=now)
        self.assertEqual(r.due_dates, (DAYS[1], DAYS[2]))
        self.assertEqual(r.next_run_at, now)

    def test_utc_now_converted_to_jst(self):
        # 退行: UTCの壁時計値をJSTとして比べ、期限を9時間ずらすと赤
        now = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)  # 17:00 JST
        r = reconciliation_schedule(DAYS, completed_dates=DAYS[:2], now=now)
        self.assertEqual(r.due_dates, (DAYS[2],))
        self.assertEqual(r.next_run_at, at(DAYS[2], 17))

    def test_all_completed_has_no_next_run(self):
        # 退行: カレンダー外の営業日を推測して次回時刻を捏造すると赤
        r = reconciliation_schedule(DAYS, completed_dates=DAYS, now=at(DAYS[3], 18))
        self.assertEqual(r.due_dates, ()); self.assertIsNone(r.next_run_at)

    def test_premature_or_unknown_completion_rejected(self):
        # 退行: 未照合の未来日・17:00前の当日・カレンダー外を完了扱いにすると赤
        for completed in ([DAYS[3]], [DAYS[2]], [date(2026, 12, 12)]):
            with self.assertRaises(ValueError):
                reconciliation_schedule(DAYS, completed_dates=completed, now=at(DAYS[2], 16))

    def test_invalid_inputs_rejected(self):
        # 退行: 順序崩れ・重複・空カレンダーやnaive時刻を黙って受けると赤
        bad = [
            ([], [], at(DAYS[0], 17)),
            ([DAYS[1], DAYS[0]], [], at(DAYS[0], 17)),
            ([DAYS[0], DAYS[0]], [], at(DAYS[0], 17)),
            (DAYS, [DAYS[0], DAYS[0]], at(DAYS[0], 17)),
            (DAYS, [], datetime(2026, 12, 9, 17)),
            ([datetime(2026, 12, 9)], [], at(DAYS[0], 17)),
        ]
        for days, completed, now in bad:
            with self.assertRaises(ValueError):
                reconciliation_schedule(days, completed_dates=completed, now=now)


if __name__ == "__main__":
    unittest.main()
