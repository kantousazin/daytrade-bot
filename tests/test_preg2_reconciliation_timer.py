import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.preg2_reconciliation_timer import run_reconciliation_timer

JST = timezone(timedelta(hours=9))
DAYS = [date(2026, 12, 9), date(2026, 12, 10), date(2026, 12, 11)]


def at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=JST)


class FakeClock:
    def __init__(self, start):
        self.current = start
        self.sleeps = []

    def now(self):
        return self.current

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.current += timedelta(seconds=seconds)


def run(clock, *, completed=(), reconcile=None, should_stop=lambda: False,
        max_sleep_seconds=3600, days=DAYS):
    seen = []
    result = run_reconciliation_timer(
        days, completed_dates=completed,
        reconcile=reconcile or seen.append, now=clock.now,
        sleep=clock.sleep, should_stop=should_stop,
        max_sleep_seconds=max_sleep_seconds)
    return result, seen


class TestTimer(unittest.TestCase):
    def test_due_days_oldest_first_then_waits_for_next_1700(self):
        # 退行: 休止中に溜まった日を落とす／当日を17:00前に照合すると赤
        clock = FakeClock(at(DAYS[2], 16))
        times = []
        result, _ = run(clock, reconcile=lambda d: times.append((d, clock.current)))
        self.assertEqual(result.reconciled_dates, tuple(DAYS))
        self.assertFalse(result.stopped)
        self.assertEqual([d for d, _ in times], DAYS)
        self.assertEqual(times[2][1], at(DAYS[2], 17))

    def test_sleep_chunked_by_explicit_cap(self):
        # 退行: 次回17:00まで一括sleepして停止要求の再確認を失うと赤
        clock = FakeClock(at(DAYS[2], 9))
        run(clock, completed=DAYS[:2], max_sleep_seconds=3600)
        self.assertTrue(clock.sleeps)
        self.assertTrue(all(s <= 3600 for s in clock.sleeps))
        self.assertEqual(sum(clock.sleeps), 8 * 3600)

    def test_failure_propagates_without_retry_or_completion(self):
        # 退行: 照合失敗を握り潰して再送／完了扱いにすると赤
        clock = FakeClock(at(DAYS[2], 18))
        calls = []

        def boom(day):
            calls.append(day)
            if len(calls) == 2:
                raise RuntimeError("fetch failed")

        with self.assertRaises(RuntimeError):
            run(clock, reconcile=boom)
        self.assertEqual(calls, DAYS[:2])

    def test_stop_request_ends_without_further_work(self):
        # 退行: 停止要求後も照合やsleepを続けると赤
        clock = FakeClock(at(DAYS[2], 18))
        state = {"n": 0}

        def stop_after_first():
            state["n"] += 1
            return state["n"] > 2  # 起動時+1日目直前は継続、2日目直前で停止

        result, seen = run(clock, should_stop=stop_after_first)
        self.assertTrue(result.stopped)
        self.assertEqual(seen, DAYS[:1])
        self.assertEqual(clock.sleeps, [])

    def test_calendar_exhausted_finishes_without_guessing(self):
        # 退行: カレンダー外の営業日を推測して待ち続けると赤
        clock = FakeClock(at(DAYS[2], 18))
        result, seen = run(clock, completed=DAYS)
        self.assertEqual((result.reconciled_dates, result.stopped, seen), ((), False, []))
        self.assertEqual(clock.sleeps, [])

    def test_clock_regression_and_bad_inputs_fail_closed(self):
        # 退行: 時計逆行・naive時刻・不正なsleep上限で回り続けると赤
        clock = FakeClock(at(DAYS[2], 9))
        clock.sleep = lambda s: setattr(clock, "current", at(DAYS[2], 8))
        with self.assertRaises(ValueError):
            run(clock, completed=DAYS[:2])
        naive = FakeClock(datetime(2026, 12, 11, 9))
        with self.assertRaises(ValueError):
            run(naive)
        for bad in (0, -1, float("inf"), float("nan"), True, "60"):
            with self.assertRaises(ValueError):
                run(FakeClock(at(DAYS[2], 18)), max_sleep_seconds=bad)


if __name__ == "__main__":
    unittest.main()
