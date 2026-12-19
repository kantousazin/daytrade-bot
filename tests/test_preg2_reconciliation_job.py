import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import minute_pipeline
from daytrade_bot.preg2_daily_reconciliation import SignalKey
from daytrade_bot.preg2_minute_builder import MinuteBar as RtBar
from daytrade_bot.preg2_reconciliation_job import run_reconciliation_day

JST = timezone(timedelta(hours=9))
D = date(2026, 12, 10)
MAP = {"7203": "72030", "285A": "285A0"}


def at(h, m, day=D):
    return datetime(day.year, day.month, day.day, h, m, tzinfo=JST)


def rt(code, h, m):
    return RtBar(code, at(h, m), Decimal("1000"), Decimal("1010"), Decimal("990"),
                 Decimal("1005"), 500, 3)


def row(code, hhmm):
    return minute_pipeline.convert_row({"Code": code, "Date": D.isoformat(), "Time": hhmm,
                                        "O": "1000", "H": "1010", "L": "990", "C": "1005",
                                        "Vo": 500})


SIG_A = SignalKey("7203", at(9, 0), "entry")
SIG_B = SignalKey("285A", at(9, 0), "entry")


class TestReconciliationJob(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self._tmp.name)
        self.fetch_calls = []
        self.signal_calls = []

    def tearDown(self):
        self._tmp.cleanup()

    def write_cache(self):
        minute_pipeline.write_day(self.cache, "72030", D, [row("72030", "09:00")])
        minute_pipeline.write_day(self.cache, "285A0", D, [row("285A0", "09:00")])

    def fetch(self, day, codes):
        self.fetch_calls.append((day, codes))
        self.write_cache()

    def signals(self, result):
        def cb(day, bars):
            self.signal_calls.append((day, bars))
            return list(result)
        return cb

    def run_job(self, **kw):
        args = dict(realtime_bars=[rt("7203", 9, 0), rt("285A", 9, 0)],
                    realtime_signals=[SIG_A, SIG_B], code_map=MAP,
                    official_cache_dir=self.cache, fetch_official=self.fetch,
                    official_signals_from_bars=self.signals([SIG_A, SIG_B]), preflight_ok=True)
        args.update(kw)
        return run_reconciliation_day(D, **args)

    def test_happy_path(self):
        # 退行: 取得の多重呼び出し・コード順不定・公式分足以外への再計算で赤
        r = self.run_job()
        self.assertEqual((r.status, r.batch_ok, r.signal_match_rate), ("pass", True, Fraction(1)))
        self.assertEqual(self.fetch_calls, [(D, ("285A0", "72030"))])
        self.assertEqual(len(self.signal_calls), 1)
        day, bars = self.signal_calls[0]
        self.assertEqual(day, D)
        self.assertIsInstance(bars, tuple)
        self.assertEqual([(b.code, b.start) for b in bars], [("285A", at(9, 0)), ("7203", at(9, 0))])

    def test_bad_input_rejected_before_fetch(self):
        # 退行: 未対応銘柄シグナルを黙って捨てる・不正入力で取得が走ると赤
        cases = [dict(realtime_signals=[SignalKey("6758", at(9, 0), "entry")]),
                 dict(realtime_signals=[SIG_A, SIG_A]),
                 dict(realtime_signals=[SignalKey("7203", at(9, 0, date(2026, 12, 9)), "entry")]),
                 dict(preflight_ok=1),
                 dict(realtime_bars=[rt("6758", 9, 0)]),
                 dict(fetch_official=None)]
        for kw in cases:
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.run_job(**kw)
        with self.assertRaises(ValueError):
            run_reconciliation_day(at(9, 0), realtime_bars=[], realtime_signals=[], code_map=MAP,
                                   official_cache_dir=self.cache, fetch_official=self.fetch,
                                   official_signals_from_bars=self.signals([]), preflight_ok=True)
        self.assertEqual(self.fetch_calls, [])
        self.assertEqual(self.signal_calls, [])

    def test_fetch_exception_propagates(self):
        # 退行: 取得失敗を握りつぶす・batch_ok=False の結果を捏造する・再試行すると赤
        calls = []

        def boom(day, codes):
            calls.append(codes)
            raise RuntimeError("fetch failed")
        with self.assertRaisesRegex(RuntimeError, "fetch failed"):
            self.run_job(fetch_official=boom)
        self.assertEqual(len(calls), 1)
        self.assertEqual(self.signal_calls, [])

    def test_missing_cache_after_fetch(self):
        # 退行: 取得後のキャッシュ欠損を「0本の日」として照合を通すと赤
        with self.assertRaises(FileNotFoundError):
            self.run_job(fetch_official=lambda day, codes: None)
        self.assertEqual(self.signal_calls, [])

    def test_bad_official_signals_rejected(self):
        # 退行: 公式シグナル計算の不正出力（未対応銘柄・重複・別日・型違い）を素通しすると赤
        for bad in ([SignalKey("6758", at(9, 0), "entry")], [SIG_A, SIG_A],
                    [SignalKey("7203", at(9, 0, date(2026, 12, 11)), "entry")], ["x"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.run_job(official_signals_from_bars=self.signals(bad))

    def test_mismatch_uses_recorded_realtime_signals(self):
        # 退行: リアルタイムシグナルを分足から再計算すると一致率が捏造され赤
        extra = SignalKey("285A", at(10, 0), "exit")
        seen = []

        def cb(day, bars):
            seen.append(bars)
            # リアルタイム分足（9:01 のバーを含む）を渡されたら別の集合を返す
            if any(b.start == at(9, 1) for b in bars):
                return [SIG_A, SIG_B]
            return [SIG_A, SIG_B, extra]
        r = self.run_job(realtime_bars=[rt("7203", 9, 0), rt("7203", 9, 1), rt("285A", 9, 0)],
                         realtime_signals=iter([SIG_A, SIG_B]), official_signals_from_bars=cb)
        self.assertEqual(r.status, "fail")
        self.assertEqual(r.missing_signals, (extra,))
        self.assertEqual(r.extra_signals, ())
        self.assertEqual(r.signal_match_rate, Fraction(2, 3))
        self.assertIn("signal_match_rate_below_99_5", r.reasons)
        self.assertEqual(r.extra_bars, (("7203", at(9, 1)),))
        self.assertEqual(len(seen), 1)
        self.assertEqual([(b.code, b.start) for b in seen[0]],
                         [("285A", at(9, 0)), ("7203", at(9, 0))])

    def test_preflight_false_passed_through(self):
        # 退行: preflight 不合格で照合自体を止める・合格扱いにすると赤
        r = self.run_job(preflight_ok=False)
        self.assertEqual(len(self.fetch_calls), 1)
        self.assertFalse(r.preflight_ok)
        self.assertNotEqual(r.status, "pass")
        self.assertIn("preflight_not_ok", r.reasons)


if __name__ == "__main__":
    unittest.main()
