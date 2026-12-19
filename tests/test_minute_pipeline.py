"""分足取得基盤 (minute_pipeline) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (プロジェクト規約)。
"""
import gzip
import json
import os
import tempfile
import unittest
from unittest import mock
from datetime import date
from decimal import Decimal
from pathlib import Path

from daytrade_bot.minute_pipeline import (
    EXPECTED_BARS_PER_DAY,
    SchemaError,
    convert_row,
    dataset_digest,
    expected_bar_times,
    load_day,
    load_manifest,
    missing_stats,
    run_minute_pipeline,
    save_manifest,
    write_day,
)


def api_row(time_str="09:00", **over):
    row = {"Date": "2026-12-04", "Time": time_str, "Code": "72030",
           "O": 3410.0, "H": 3418.0, "L": 3401.0, "C": 3413.0,
           "Vo": 1428700.0, "Va": 4871562600.0}
    row.update(over)
    return row


class TestConvertRow(unittest.TestCase):
    def test_valid_row_becomes_unadjusted_record_with_turnover(self):
        # 退行: 価格が調整済み化したり Va (turnover) が落ちると赤
        r = convert_row(api_row())
        self.assertEqual(r["code"], "72030")
        self.assertEqual(r["ts"], "2026-12-04T09:00:00+09:00")
        self.assertEqual(r["open"], "3410")
        self.assertEqual(r["volume"], 1428700)
        self.assertEqual(r["turnover"], "4871562600")

    def test_half_yen_price_keeps_decimal_precision(self):
        # 退行: 0.5円刻みが float 誤差で崩れると赤
        r = convert_row(api_row(O=2629.0, H=2637.0, L=2628.5, C=2632.0))
        self.assertEqual(r["low"], "2628.5")

    def test_inconsistent_ohlc_is_schema_error(self):
        # 退行: high < close の不整合レコードを黙って補完・保存すると赤
        with self.assertRaises(SchemaError):
            convert_row(api_row(H=3400.0))

    def test_zero_volume_is_schema_error(self):
        # 退行: 出来高ゼロ分を0埋めレコードとして保存すると赤 (欠損は「不在」で表す設計)
        with self.assertRaises(SchemaError):
            convert_row(api_row(Vo=0.0))

    def test_missing_turnover_becomes_null(self):
        # 退行: Va 未提供時に例外や 0 埋めになると赤
        row = api_row()
        del row["Va"]
        self.assertIsNone(convert_row(row)["turnover"])

    def test_out_of_session_time_is_schema_error(self):
        # 退行: 昼休み/クロージング中/立会外の異常時刻バーが隔離されず保存されると赤
        for t in ("11:31", "12:29", "15:25", "08:59", "15:31"):
            with self.assertRaises(SchemaError, msg=t):
                convert_row(api_row(t))

    def test_nonpositive_turnover_is_schema_error(self):
        # 退行: Va<=0 の不整合行が turnover=0 として保存されると赤
        with self.assertRaises(SchemaError):
            convert_row(api_row(Va=0.0))

    def test_bad_code_and_time_formats_are_schema_errors(self):
        # 退行: パストラバーサル可能な Code や緩い Time 形式が通ると赤
        with self.assertRaises(SchemaError):
            convert_row(api_row(Code="../ab"))
        with self.assertRaises(SchemaError):
            convert_row(api_row(Time="9:000"))
        with self.assertRaises(SchemaError):
            convert_row(api_row(Time=None))


class TestExpectedBars(unittest.TestCase):
    def test_expected_bar_times_match_measured_session_shape(self):
        # 退行: 11:30 独立バー / 15:30 大引けを落としたり 15:25-15:29 を作ると赤
        times = [t.strftime("%H:%M") for t in expected_bar_times()]
        self.assertEqual(len(times), EXPECTED_BARS_PER_DAY)
        self.assertEqual(len(times), 327)
        self.assertIn("11:30", times)
        self.assertIn("15:30", times)
        self.assertNotIn("15:25", times)
        self.assertNotIn("11:31", times)


class TestWriteLoadRoundTrip(unittest.TestCase):
    def test_roundtrip_preserves_bars_and_digest_is_stable(self):
        # 退行: gzip JSONL の読み書きでバーが欠けたり digest が毎回変わると赤
        records = [convert_row(api_row("09:00")), convert_row(api_row("09:01"))]
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            info1 = write_day(cache, "72030", date(2026, 12, 4), records)
            bars = load_day(cache, "72030", date(2026, 12, 4))
            self.assertEqual(len(bars), 2)
            self.assertEqual(bars[0].open, Decimal("3410"))
            self.assertEqual(bars[0].ts.hour, 9)
            d1 = dataset_digest({"72030/2026-12-04": info1})
            info2 = write_day(cache, "72030", date(2026, 12, 4), records)
            self.assertEqual(d1, dataset_digest({"72030/2026-12-04": info2}))

    def test_empty_day_writes_empty_file_distinct_from_missing(self):
        # 退行: 終日0バーの日を「ファイルなし=未取得」と混同すると赤
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            write_day(cache, "72030", date(2026, 12, 4), [])
            path = cache / "72030" / "2026-12-04.jsonl.gz"
            self.assertTrue(path.exists())
            self.assertEqual(load_day(cache, "72030", date(2026, 12, 4)), [])
            with gzip.open(path, "rt") as f:
                self.assertEqual(f.read(), "")

    def test_gzip_header_is_deterministic(self):
        # 退行: gzip ヘッダに現在時刻/ファイル名が入り sha256 が非決定的になると赤
        records = [convert_row(api_row("09:00"))]
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            write_day(cache, "72030", date(2026, 12, 4), records)
            blob = (cache / "72030" / "2026-12-04.jsonl.gz").read_bytes()
            self.assertEqual(blob[4:8], b"\x00\x00\x00\x00")  # MTIME=0
            self.assertEqual(blob[3] & 0x08, 0)  # FNAME フラグなし

    def test_write_rejects_duplicate_timestamps(self):
        # 退行: 同一時刻の重複バーがそのまま保存され二重評価になると赤
        records = [convert_row(api_row("09:00")), convert_row(api_row("09:00"))]
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SchemaError):
                write_day(Path(td), "72030", date(2026, 12, 4), records)

    def test_write_rejects_record_of_other_code(self):
        # 退行: 別銘柄レコードが混入したまま保存されると赤
        records = [convert_row(api_row())]
        records[0] = dict(records[0], code="99999")
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SchemaError):
                write_day(Path(td), "72030", date(2026, 12, 4), records)

    def test_fsyncs_file_before_replace_and_directory_after(self):
        # 退行: fsync なしの os.replace だけに戻ると、電源断後に
        # 後続の状態だけ残って分足が空・旧内容になりうるため赤
        events = []
        real_replace = os.replace

        def recording_replace(src, dst):
            events.append("replace")
            return real_replace(src, dst)

        records = [convert_row(api_row("09:00"))]
        with tempfile.TemporaryDirectory() as td:
            with mock.patch("daytrade_bot.minute_pipeline.os.fsync",
                            side_effect=lambda fd: events.append("fsync")), \
                    mock.patch("daytrade_bot.minute_pipeline.os.replace",
                               side_effect=recording_replace):
                write_day(Path(td), "72030", date(2026, 12, 4), records)
            self.assertEqual(events, ["fsync", "replace", "fsync"])
            self.assertEqual(
                len(load_day(Path(td), "72030", date(2026, 12, 4))), 1)


class TestSaveManifestDurability(unittest.TestCase):
    def test_fsyncs_file_before_replace_and_directory_after(self):
        # 退行: save_manifest が fsync なしの os.replace だけに戻ると、
        # 電源断後に分足だけ残ってマニフェストが空・旧内容になりうるため赤
        events = []
        real_replace = os.replace

        def recording_replace(src, dst):
            events.append("replace")
            return real_replace(src, dst)

        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            manifest = load_manifest(cache)
            manifest["files"] = {"72030/2026-12-04": {"sha256": "abc"}}
            with mock.patch("daytrade_bot.minute_pipeline.os.fsync",
                            side_effect=lambda fd: events.append("fsync")), \
                    mock.patch("daytrade_bot.minute_pipeline.os.replace",
                               side_effect=recording_replace):
                save_manifest(cache, manifest)
            self.assertEqual(events, ["fsync", "replace", "fsync"])
            loaded = load_manifest(cache)
            self.assertEqual(loaded["files"], manifest["files"])
            self.assertEqual(loaded["dataset_digest"],
                             dataset_digest(manifest["files"]))


class TestMissingStats(unittest.TestCase):
    def test_missing_ratio_uses_wall_clock_denominator(self):
        # 退行: 分母を実在バー数にして欠損率が常に0になると赤
        records = [convert_row(api_row("09:00"))]
        stats = missing_stats(records)
        self.assertAlmostEqual(stats["missing_bar_ratio"], 1 - 1 / 327, places=4)
        self.assertEqual(stats["opening_15m_present"], 1)

    def test_full_day_has_zero_missing(self):
        # 退行: 327本そろった日を欠損ありと誤判定すると赤
        records = []
        for t in expected_bar_times():
            records.append(convert_row(api_row(t.strftime("%H:%M"))))
        stats = missing_stats(records)
        self.assertEqual(stats["missing_bar_ratio"], 0.0)
        self.assertFalse(stats["is_zero_bar_day"])


class FakeFetcher:
    def __init__(self, rows_by_key):
        self.rows_by_key = rows_by_key
        self.calls = 0

    def fetch_day(self, code, day):
        self.calls += 1
        return [convert_row(r) for r in self.rows_by_key[(code, day.isoformat())]]


class TestRunPipelineIdempotent(unittest.TestCase):
    def test_second_run_skips_fetch_and_manifest_has_digest(self):
        # 退行: 再実行で全件再取得したり manifest の digest が欠けると赤
        rows = {(("72030"), "2026-12-04"): [api_row("09:00"), api_row("09:01")]}
        fetcher = FakeFetcher(rows)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "data").mkdir(parents=True)
            r1 = run_minute_pipeline(root=root, codes=["72030"],
                                     days=[date(2026, 12, 4)], fetcher=fetcher)
            self.assertEqual(r1["fetched"], 1)
            r2 = run_minute_pipeline(root=root, codes=["72030"],
                                     days=[date(2026, 12, 4)], fetcher=fetcher)
            self.assertEqual(r2["skipped"], 1)
            self.assertEqual(fetcher.calls, 1)
            manifest = json.loads((root / "data/cache/minute/manifest.json").read_text())
            self.assertEqual(manifest["dataset_digest"], r1["dataset_digest"])
            self.assertEqual(manifest["price_adjustment"], "UNADJUSTED")


class SchemaErrorFetcher:
    def fetch_day(self, code, day):
        raise SchemaError("inconsistent record (test)")


class TestRunPipelineGuards(unittest.TestCase):
    def _root(self, td):
        root = Path(td)
        (root / "data").mkdir(parents=True)
        return root

    def test_schema_error_on_refetch_quarantines_existing_cache(self):
        # 退行: 再取得時の SchemaError で旧ファイル/旧エントリが残り次回素通りすると赤
        rows = {(("72030"), "2026-12-04"): [api_row("09:00")]}
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td)
            run_minute_pipeline(root=root, codes=["72030"], days=[date(2026, 12, 4)],
                                fetcher=FakeFetcher(rows))
            path = root / "data/cache/minute/72030/2026-12-04.jsonl.gz"
            self.assertTrue(path.exists())
            r = run_minute_pipeline(root=root, codes=["72030"], days=[date(2026, 12, 4)],
                                    force=True, fetcher=SchemaErrorFetcher())
            self.assertEqual(len(r["errors"]), 1)
            self.assertFalse(path.exists())
            manifest = json.loads(
                (root / "data/cache/minute/manifest.json").read_text())
            self.assertNotIn("72030/2026-12-04", manifest["files"])
            self.assertEqual(len(manifest["quarantined"]), 1)

    def test_corrupted_cache_is_refetched(self):
        # 退行: sha256 不一致の破損ファイルを正常としてスキップすると赤
        rows = {(("72030"), "2026-12-04"): [api_row("09:00")]}
        fetcher = FakeFetcher(rows)
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td)
            run_minute_pipeline(root=root, codes=["72030"], days=[date(2026, 12, 4)],
                                fetcher=fetcher)
            path = root / "data/cache/minute/72030/2026-12-04.jsonl.gz"
            path.write_bytes(b"corrupted")
            r = run_minute_pipeline(root=root, codes=["72030"], days=[date(2026, 12, 4)],
                                    fetcher=fetcher)
            self.assertEqual(r["fetched"], 1)
            self.assertEqual(fetcher.calls, 2)

    def test_future_and_pre_boundary_dates_rejected(self):
        # 退行: 未確定日/収録境界外の日が取得され不完全データが固定化すると赤
        fetcher = FakeFetcher({})
        with tempfile.TemporaryDirectory() as td:
            root = self._root(td)
            r = run_minute_pipeline(root=root, codes=["72030"],
                                    days=[date(2024, 12, 6), date(2999, 1, 4)],
                                    fetcher=fetcher)
            self.assertEqual(len(r["errors"]), 2)
            self.assertEqual(fetcher.calls, 0)


if __name__ == "__main__":
    unittest.main()
