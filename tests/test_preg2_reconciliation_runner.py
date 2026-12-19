import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.preg2_daily_reconciliation import SignalKey, reconcile_day
from daytrade_bot.preg2_reconciliation_results import ReconciliationResultStore
from daytrade_bot.preg2_reconciliation_runner import (
    durable_reconcile, pending_completion_dates)
from daytrade_bot.preg2_reconciliation_state import ReconciliationStateStore

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 11)
AFTER = datetime(2026, 12, 11, 17, 5, tzinfo=JST)


def passing(day):
    signals = [SignalKey("7203", datetime(day.year, day.month, day.day, 9, m,
                                          tzinfo=JST), "entry")
               for m in range(10)]
    return reconcile_day(day, realtime_signals=signals,
                         official_signals=signals,
                         preflight_ok=True, batch_ok=True)


class TestReconciliationRunner(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.state = ReconciliationStateStore(root / "state.jsonl")
        self.results = ReconciliationResultStore(root / "results.jsonl")
        self.calls = []

    def tearDown(self):
        self.tmp.cleanup()

    def runner(self, fn=None):
        def reconcile(day):
            self.calls.append(day)
            return fn(day) if fn else passing(day)
        return durable_reconcile(self.state, self.results, reconcile,
                                 now=lambda: AFTER)

    def test_result_recorded_before_completion_and_rerun_is_noop(self):
        # 退行: 完了だけ先に書き結果欠落日を作る／再実行で二重照合する
        seen = []
        def now():
            seen.append([r.trade_date for r in self.results.results()])
            return AFTER
        run = durable_reconcile(self.state, self.results,
                                lambda d: self.calls.append(d) or passing(d),
                                now=now)
        run(DAY)
        self.assertEqual(seen, [[DAY]])  # 完了記録時点で結果は記録済み
        self.assertEqual([r.trade_date for r in self.results.results()], [DAY])
        self.assertEqual(self.state.completed_dates(), (DAY,))
        run(DAY)
        self.assertEqual(self.calls, [DAY])

    def test_crash_between_writes_recovers_without_reconciling_again(self):
        # 退行: 結果記録直後のクラッシュで二重記録拒否に詰まり再開できない
        failed = reconcile_day(DAY, realtime_signals=[], official_signals=[],
                               preflight_ok=False, batch_ok=True)
        self.results.record_result(failed)
        self.assertEqual(pending_completion_dates(self.state, self.results),
                         (DAY,))
        self.runner()(DAY)  # 合格結果を返す照合でも呼ばれてはならない
        self.assertEqual(self.calls, [])
        self.assertEqual(self.results.results(), (failed,))
        self.assertEqual(self.state.completed_dates(), (DAY,))

    def test_completion_without_result_fails_closed(self):
        # 退行: 結果の無い完了日を黙認し5営業日判定の欠落を隠す
        self.state.record_completed(DAY, completed_at=AFTER)
        with self.assertRaises(ValueError):
            pending_completion_dates(self.state, self.results)
        with self.assertRaises(ValueError):
            self.runner()(DAY)
        self.assertEqual(self.calls, [])

    def test_reconcile_exception_records_nothing(self):
        # 退行: 取得失敗した日を完了扱いにしてタイマーが二度と拾わない
        def boom(day):
            raise RuntimeError("fetch failed")
        with self.assertRaises(RuntimeError):
            self.runner(boom)(DAY)
        self.assertEqual(self.results.results(), ())
        self.assertEqual(self.state.completed_dates(), ())

    def test_wrong_day_or_type_rejected_before_any_write(self):
        # 退行: 別日の結果を当日分として記録し両ジャーナルがずれる
        with self.assertRaises(ValueError):
            self.runner(lambda day: passing(date(2026, 12, 10)))(DAY)
        with self.assertRaises(ValueError):
            self.runner(lambda day: "pass")(DAY)
        with self.assertRaises(ValueError):
            self.runner()(datetime(2026, 12, 11, tzinfo=JST))
        self.assertEqual(self.results.results(), ())
        self.assertEqual(self.state.completed_dates(), ())


if __name__ == "__main__":
    unittest.main()
