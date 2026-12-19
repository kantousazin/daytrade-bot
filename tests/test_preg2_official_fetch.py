import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import minute_pipeline
from daytrade_bot.minute_pipeline import SchemaError
from daytrade_bot.preg2_official_fetch import make_official_fetch

JST = timezone(timedelta(hours=9))
D = date(2026, 12, 10)


def row(code, hhmm, day=D):
    return minute_pipeline.convert_row({"Code": code, "Date": day.isoformat(), "Time": hhmm,
                                        "O": "1000", "H": "1010", "L": "990", "C": "1005",
                                        "Vo": 500})


def now_at(h, m, s=0, day=D, tz=JST):
    return lambda: datetime(day.year, day.month, day.day, h, m, s, tzinfo=tz)


class FakeFetcher:
    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail or {}  # code -> exception
        self.data = {}  # code -> records (default: one 09:00 bar)

    def fetch_day(self, code, day):
        self.calls.append((code, day))
        if code in self.fail:
            raise self.fail[code]
        return self.data.get(code, [row(code, "09:00", day)])


class TestOfficialFetch(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self._tmp.name) / "minute"
        self.fetcher = FakeFetcher()

    def tearDown(self):
        self._tmp.cleanup()

    def make(self, now=None, fetcher=None):
        return make_official_fetch(self.cache, fetcher=fetcher or self.fetcher,
                                   now_provider=now or now_at(17, 0))

    def manifest(self):
        return minute_pipeline.load_manifest(self.cache)

    def test_happy_path_same_day_at_1700(self):
        # 退行: 17:00ちょうどの当日取得拒否・コード順不定・manifest/digest 未更新で赤
        self.assertIsNone(self.make()(D, ("72030", "285A0")))
        self.assertEqual(self.fetcher.calls, [("285A0", D), ("72030", D)])
        for code in ("285A0", "72030"):
            self.assertEqual(len(minute_pipeline.load_day(self.cache, code, D)), 1)
        m = self.manifest()
        self.assertEqual(set(m["files"]), {"285A0/2026-12-10", "72030/2026-12-10"})
        self.assertEqual(m["files"]["72030/2026-12-10"]["missing_bar_ratio"], round(1 - 1 / 327, 4))
        self.assertEqual(m["dataset_digest"], minute_pipeline.dataset_digest(m["files"]))
        self.assertEqual(m["symbols"]["72030"], {"days": 1, "total_bars": 1, "zero_bar_days": 0})

    def test_time_gate(self):
        # 退行: 公開前(16:59:59)・未来日の取得を許す、過去日を時刻で拒否すると赤
        with self.assertRaises(ValueError):
            self.make(now_at(16, 59, 59))(D, ("72030",))
        with self.assertRaises(ValueError):
            self.make(now_at(18, 0))(D + timedelta(days=1), ("72030",))
        self.assertEqual(self.fetcher.calls, [])
        self.make(now_at(9, 0))(D - timedelta(days=1), ("72030",))
        self.assertEqual(self.fetcher.calls, [("72030", D - timedelta(days=1))])

    def test_now_timezone(self):
        # 退行: UTC の now を JST へ換算しない・naive な now を受け入れると赤
        utc_17_jst = lambda: datetime(2026, 12, 10, 8, 0, tzinfo=timezone.utc)
        self.make(utc_17_jst)(D, ("72030",))
        self.assertEqual(len(self.fetcher.calls), 1)
        with self.assertRaises(ValueError):
            self.make(lambda: datetime(2026, 12, 10, 17, 0))(D, ("285A0",))
        self.assertEqual(len(self.fetcher.calls), 1)

    def test_bad_inputs_rejected_before_fetch(self):
        # 退行: 不正コード・datetime・境界前日付を正規化/素通しして取得が走ると赤
        fetch = self.make()
        for codes in ((), ("72030", "72030"), ("7203a",), ("7203",), "72030", ("72030", 72030)):
            with self.subTest(codes=codes), self.assertRaises(ValueError):
                fetch(D, codes)
        for day in (date(2024, 12, 6), datetime(2026, 12, 10, 17, 0, tzinfo=JST)):
            with self.subTest(day=day), self.assertRaises(ValueError):
                fetch(day, ("72030",))
        self.assertEqual(self.fetcher.calls, [])

    def test_idempotent_and_tamper_refetch(self):
        # 退行: 再実行で再取得する・sha 不一致ファイルを信じてスキップすると赤
        fetch = self.make()
        fetch(D, ("72030", "285A0"))
        fetch(D, ("72030", "285A0"))
        self.assertEqual(len(self.fetcher.calls), 2)
        path = minute_pipeline.day_file_path(self.cache, "72030", D)
        path.write_bytes(b"tampered")
        fetch(D, ("72030", "285A0"))
        self.assertEqual(self.fetcher.calls[2:], [("72030", D)])
        self.assertEqual(len(minute_pipeline.load_day(self.cache, "72030", D)), 1)

    def test_partial_failure_then_retry(self):
        # 退行: 途中失敗を握りつぶす・先行コードの進捗を失う・再試行で全件再取得すると赤
        bad = FakeFetcher(fail={"72030": RuntimeError("http 500")})
        with self.assertRaisesRegex(RuntimeError, "http 500"):
            self.make(fetcher=bad)(D, ("72030", "285A0"))
        self.assertEqual(bad.calls, [("285A0", D), ("72030", D)])
        self.assertEqual(set(self.manifest()["files"]), {"285A0/2026-12-10"})
        self.make()(D, ("72030", "285A0"))
        self.assertEqual(self.fetcher.calls, [("72030", D)])
        self.assertEqual(len(self.manifest()["files"]), 2)

    def test_schema_error_quarantine_and_clear(self):
        # 退行: 不整合データを残す/隔離しない/例外を変える、成功後に隔離が残ると赤
        self.make()(D, ("285A0",))  # 旧ファイルがある状態から隔離されること
        err = SchemaError("OHLC inconsistent")
        bad = FakeFetcher(fail={"285A0": err})
        self.cache.joinpath("285A0", "2026-12-10.jsonl.gz").write_bytes(b"stale")
        with self.assertRaises(SchemaError) as cm:
            self.make(fetcher=bad)(D, ("72030", "285A0"))
        self.assertIs(cm.exception, err)
        self.assertEqual(bad.calls, [("285A0", D)])  # 昇順先頭で落ち、後続へ進まない
        m = self.manifest()
        self.assertNotIn("285A0/2026-12-10", m["files"])
        self.assertFalse(minute_pipeline.day_file_path(self.cache, "285A0", D).exists())
        self.assertEqual(m["quarantined"],
                         [{"code": "285A0", "date": "2026-12-10", "error": "OHLC inconsistent"}])
        self.make()(D, ("72030", "285A0"))
        m = self.manifest()
        self.assertEqual(m["quarantined"], [])
        self.assertEqual(len(m["files"]), 2)

    def test_zero_bar_day(self):
        # 退行: 17:00以降の空応答をファイル不在扱いにする・再実行で再取得すると赤
        self.fetcher.data["72030"] = []
        fetch = self.make()
        fetch(D, ("72030",))
        self.assertEqual(minute_pipeline.load_day(self.cache, "72030", D), [])
        info = self.manifest()["files"]["72030/2026-12-10"]
        self.assertTrue(info["is_zero_bar_day"])
        fetch(D, ("72030",))
        self.assertEqual(len(self.fetcher.calls), 1)


if __name__ == "__main__":
    unittest.main()
