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
from daytrade_bot.preg2_journal_reconciliation import journal_reconciler
from daytrade_bot.preg2_minute_builder import MinuteBar as RtBar
from daytrade_bot.preg2_realtime_bar_journal import RealtimeBarJournal
from daytrade_bot.preg2_realtime_signal_journal import RealtimeSignalJournal

JST = timezone(timedelta(hours=9))
D1 = date(2026, 12, 10)
D2 = date(2026, 12, 11)
MAP = {"7203": "72030", "285A": "285A0"}


def at(h, m, day=D1):
    return datetime(day.year, day.month, day.day, h, m, tzinfo=JST)


def rt(code, h, m, day=D1):
    return RtBar(code, at(h, m, day), Decimal("1000"), Decimal("1010"), Decimal("990"),
                 Decimal("1005"), 500, 3)


def row(code, day, hhmm):
    return minute_pipeline.convert_row({"Code": code, "Date": day.isoformat(), "Time": hhmm,
                                        "O": "1000", "H": "1010", "L": "990", "C": "1005",
                                        "Vo": 500})


def sig(code, h, m, kind="entry", day=D1):
    return SignalKey(code, at(h, m, day), kind)


class TestJournalReconciler(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        root = Path(self._tmp.name)
        self.cache = root / "cache"
        self.journals = root / "journals"
        self.fetch_calls = []
        self.official_calls = []
        self.resolver_calls = []
        self.preflight = {D1: True, D2: True}

    def tearDown(self):
        self._tmp.cleanup()

    def bar_path(self, day):
        self.resolver_calls.append(("bar", day))
        return self.journals / f"bars-{day.isoformat()}.jsonl"

    def signal_path(self, day):
        self.resolver_calls.append(("signal", day))
        return self.journals / f"signals-{day.isoformat()}.jsonl"

    def fetch(self, day, codes):
        self.fetch_calls.append((day, codes))
        for code in codes:
            minute_pipeline.write_day(self.cache, code, day, [row(code, day, "09:00")])

    def official_signals(self, day, bars):
        self.official_calls.append((day, bars))
        return [SignalKey(b.code, b.start, "entry") for b in bars]

    def wire(self, **kw):
        args = dict(bar_journal_path_for=self.bar_path, signal_journal_path_for=self.signal_path,
                    code_map=MAP, official_cache_dir=self.cache, fetch_official=self.fetch,
                    official_signals_from_bars=self.official_signals,
                    preflight_ok_for=lambda day: self.preflight[day])
        args.update(kw)
        return journal_reconciler(**args)

    def journal(self, day, bars, signals):
        RealtimeBarJournal(self.journals / f"bars-{day.isoformat()}.jsonl", day) \
            .record_finalized(bars)
        RealtimeSignalJournal(self.journals / f"signals-{day.isoformat()}.jsonl", day) \
            .record(signals)

    def test_journaled_signals_reach_result_not_recomputed(self):
        # 退行: リアルタイムシグナルを分足から再計算・ジャーナル分足を渡さないと赤
        odd = sig("285A", 10, 0, "exit")  # 分足からは決して出てこない記録シグナル
        self.journal(D1, [rt("7203", 9, 0), rt("285A", 9, 0), rt("7203", 9, 1)],
                     [sig("7203", 9, 0), odd])
        r = self.wire()(D1)
        self.assertEqual(self.fetch_calls, [(D1, ("285A0", "72030"))])
        self.assertEqual(r.extra_signals, (odd,))
        self.assertEqual(r.missing_signals, (sig("285A", 9, 0),))
        self.assertEqual(r.matched_signals, 1)
        self.assertEqual(r.extra_bars, (("7203", at(9, 1)),))
        self.assertEqual(r.missing_bars, ())
        self.assertEqual(r.status, "fail")
        # 公式シグナル計算は公式分足だけに1回適用される
        self.assertEqual(len(self.official_calls), 1)
        self.assertEqual([(b.code, b.start) for b in self.official_calls[0][1]],
                         [("285A", at(9, 0)), ("7203", at(9, 0))])

    def test_corrupt_or_wrong_date_journal_raises_before_fetch(self):
        # 退行: 破損・別日ジャーナルを読む前に公式取得が走る／空扱いで照合を通すと赤
        self.journal(D1, [rt("7203", 9, 0)], [sig("7203", 9, 0)])
        sig_file = self.journals / f"signals-{D1.isoformat()}.jsonl"
        sig_file.write_text(sig_file.read_text() + "{broken\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.wire()(D1)
        # D2 の解決先に D1 の分足ジャーナルを返す（別日ジャーナル）
        wrong = self.wire(bar_journal_path_for=lambda day: self.journals /
                          f"bars-{D1.isoformat()}.jsonl")
        with self.assertRaises(ValueError):
            wrong(D2)
        self.assertEqual(self.fetch_calls, [])
        self.assertEqual(self.official_calls, [])

    def test_bad_resolved_paths_rejected_without_fetch(self):
        # 退行: 1ファイルを両ジャーナルとして読む・Path 以外の解決結果を受け入れると赤
        same = self.journals / "both.jsonl"
        for kw in (dict(bar_journal_path_for=lambda d: same, signal_journal_path_for=lambda d: same),
                   dict(signal_journal_path_for=lambda d: str(self.signal_path(d)))):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.wire(**kw)(D1)
        self.assertEqual(self.fetch_calls, [])

    def test_paths_and_preflight_resolved_per_day(self):
        # 退行: 配線時のパスや preflight 値を別の日へ持ち越すと赤
        self.journal(D1, [rt("7203", 9, 0), rt("285A", 9, 0)],
                     [sig("7203", 9, 0), sig("285A", 9, 0)])
        self.journal(D2, [rt("7203", 9, 0, D2), rt("285A", 9, 0, D2)],
                     [sig("7203", 9, 0, day=D2)])
        self.preflight = {D1: True, D2: False}
        run = self.wire()
        r1, r2 = run(D1), run(D2)
        self.assertEqual((r1.trade_date, r1.status, r1.preflight_ok, r1.signal_match_rate),
                         (D1, "pass", True, Fraction(1)))
        self.assertEqual((r2.trade_date, r2.preflight_ok), (D2, False))
        self.assertIn("preflight_not_ok", r2.reasons)
        self.assertEqual(r2.missing_signals, (sig("285A", 9, 0, day=D2),))
        self.assertEqual(self.resolver_calls,
                         [("bar", D1), ("signal", D1), ("bar", D2), ("signal", D2)])

    def test_code_map_mutation_after_wiring_ignored(self):
        # 退行: 配線後の code_map 変更で照合対象銘柄が変わると赤
        live = dict(MAP)
        run = self.wire(code_map=live)
        live.pop("285A")
        live["6758"] = "67580"
        self.journal(D1, [rt("7203", 9, 0), rt("285A", 9, 0)],
                     [sig("7203", 9, 0), sig("285A", 9, 0)])
        r = run(D1)
        self.assertEqual(self.fetch_calls, [(D1, ("285A0", "72030"))])
        self.assertEqual(r.status, "pass")

    def test_missing_journals_read_empty_without_invented_gate(self):
        # 退行: 欠落ジャーナルで独自の最低件数ゲートを作り例外にする／欠落を隠すと赤
        r = self.wire()(D1)
        self.assertEqual(len(self.fetch_calls), 1)
        self.assertEqual(r.extra_signals, ())
        self.assertEqual(r.matched_signals, 0)
        self.assertEqual(set(r.missing_signals), {sig("7203", 9, 0), sig("285A", 9, 0)})
        self.assertEqual(set(r.missing_bars), {("7203", at(9, 0)), ("285A", at(9, 0))})
        self.assertNotEqual(r.status, "pass")
        self.assertFalse(self.journals.exists())

    def test_wiring_and_day_validation(self):
        # 退行: 非 callable・str の cache・非 Mapping・datetime の日を黙って受け入れると赤
        for kw in (dict(bar_journal_path_for=None), dict(signal_journal_path_for="x"),
                   dict(fetch_official=None), dict(official_signals_from_bars=1),
                   dict(preflight_ok_for=True), dict(official_cache_dir=str(self.cache)),
                   dict(code_map=[("7203", "72030")])):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                self.wire(**kw)
        with self.assertRaises(ValueError):
            self.wire()(at(9, 0))
        self.assertEqual(self.resolver_calls, [])
        self.assertEqual(self.fetch_calls, [])


if __name__ == "__main__":
    unittest.main()
