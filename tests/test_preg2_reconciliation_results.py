import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.preg2_daily_reconciliation import (
    BarSnapshot, SignalKey, evaluate_five_consecutive_days, reconcile_day)
from daytrade_bot.preg2_reconciliation_results import ReconciliationResultStore

JST = timezone(timedelta(hours=9))
DAYS = [date(2026, 12, d) for d in (7, 8, 9, 10, 11)]


def at(day, minute=0):
    return datetime(day.year, day.month, day.day, 9, minute, tzinfo=JST)


def passing(day):
    signals = [SignalKey("7203", at(day, m), "entry") for m in range(10)]
    bar = BarSnapshot("7203", at(day), 100, 101, 99, 100, 1000)
    return reconcile_day(day, realtime_signals=signals,
                         official_signals=signals, realtime_bars=[bar],
                         official_bars=[bar], preflight_ok=True, batch_ok=True)


class TestReconciliationResults(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "sub" / "results.jsonl"
        self.store = ReconciliationResultStore(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip_survives_restart_and_feeds_five_day_verdict(self):
        # 退行: 再起動で照合結果を失い5営業日判定が欠落日扱いになる
        self.assertEqual(self.store.results(), ())
        for day in reversed(DAYS):
            self.store.record_result(passing(day))
        loaded = ReconciliationResultStore(self.path).results()
        self.assertEqual([r.trade_date for r in loaded], DAYS)
        self.assertEqual(loaded[0], passing(DAYS[0]))
        self.assertTrue(evaluate_five_consecutive_days(
            DAYS, loaded).ready_for_g2_count)

    def test_exact_fraction_and_differences_roundtrip(self):
        # 退行: 一致率を浮動小数へ落として99.5%境界や差分明細を失う
        day = DAYS[0]
        matched = [SignalKey("7203", at(day, m % 60), f"k{m}")
                   for m in range(199)]
        missing = SignalKey("6758", at(day), "entry")
        official_bar = BarSnapshot("6758", at(day), 100, 101, 99, 100, 5)
        result = reconcile_day(
            day, realtime_signals=matched,
            official_signals=matched + [missing],
            official_bars=[official_bar], preflight_ok=True, batch_ok=True)
        self.assertEqual(result.signal_match_rate, Fraction(199, 200))
        self.store.record_result(result)
        self.assertEqual(self.store.results(), (result,))

    def test_duplicate_date_cannot_overwrite_unfavourable_result(self):
        # 退行: 同じ日のやり直しで不合格結果を合格へ差し替えられる
        day = DAYS[0]
        failed = reconcile_day(day, realtime_signals=[], official_signals=[],
                               preflight_ok=False, batch_ok=True)
        self.store.record_result(failed)
        with self.assertRaises(ValueError):
            self.store.record_result(passing(day))
        self.assertEqual(self.store.results(), (failed,))

    def test_tampered_pass_fails_closed_on_read_and_append(self):
        # 退行: ジャーナルのstatusや一致率だけ書き換えたpassを合格に数える
        day = DAYS[0]
        failed = reconcile_day(
            day, realtime_signals=[],
            official_signals=[SignalKey("7203", at(day), "entry")],
            preflight_ok=True, batch_ok=True)
        self.store.record_result(failed)
        record = json.loads(self.path.read_text(encoding="utf-8"))
        for tamper in ({"status": "pass", "reasons": []},
                       {"signal_match_rate": {"numerator": 1,
                                              "denominator": 1},
                        "status": "pass", "reasons": []}):
            self.path.write_text(json.dumps({**record, **tamper}) + "\n",
                                 encoding="utf-8")
            with self.assertRaises(ValueError):
                self.store.results()
            with self.assertRaises(ValueError):
                self.store.record_result(passing(DAYS[1]))

    def test_inconsistent_or_corrupt_inputs_rejected(self):
        # 退行: 破損行・対象日外シグナル・証拠と食い違う結果を通す
        with self.assertRaises(ValueError):
            self.store.record_result(replace(passing(DAYS[0]), status="fail"))
        with self.assertRaises(ValueError):
            ReconciliationResultStore("results.jsonl")
        self.path.parent.mkdir(parents=True)
        self.path.write_text('{"schema_version": 1, "schema_version": 1}\n',
                             encoding="utf-8")
        with self.assertRaises(ValueError):
            self.store.results()


if __name__ == "__main__":
    unittest.main()
