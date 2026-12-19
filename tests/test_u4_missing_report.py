"""U-4: 分足キャッシュ欠損レポート (u4_missing_report) のテスト。

各テスト冒頭のコメントが「どの退行で赤になるか」。
すべて合成データ。実キャッシュ・ネットワークには触れない。
"""
import copy
import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.minute_pipeline import (
    EXPECTED_BARS_PER_DAY,
    dataset_digest,
    day_file_path,
)
from daytrade_bot.u4_missing_report import (
    build_missing_report,
    build_report_from_root,
    dumps_report,
    main,
)

CODES = ["61460", "70110"]
DAYS = ["2024-12-09", "2024-12-10", "2024-12-11"]


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _entry(code, day, rc=EXPECTED_BARS_PER_DAY, op=15, sha=None):
    return {
        "code": code, "date": day, "record_count": rc,
        "expected_bars": EXPECTED_BARS_PER_DAY, "opening_15m_present": op,
        "is_zero_bar_day": rc == 0, "sha256": sha or _sha(f"{code}/{day}"),
        # 保存済みの丸め比率 (レポートは使わないことを確認するため、わざと嘘の値)
        "missing_bar_ratio": 0.9999, "opening_15m_missing_ratio": 0.9999,
        "fetched_at": "2026-12-08T00:00:00+09:00",
    }


def _manifest(entries=None, quarantined=None, codes=CODES, days=DAYS):
    if entries is None:
        entries = [_entry(c, d) for c in codes for d in days]
    files = {f"{e['code']}/{e['date']}": e for e in entries}
    return _seal({"schema_version": 1, "price_adjustment": "UNADJUSTED",
                  "files": files, "quarantined": list(quarantined or [])})


def _seal(m):
    """dataset_digest を files から再計算して整合させる。"""
    try:
        m["dataset_digest"] = dataset_digest(m["files"])
    except Exception:
        m["dataset_digest"] = "0" * 64
    return m


class TestCoverage(unittest.TestCase):
    def test_complete_synthetic_cache(self):
        # 退行: 全ペア揃いなのに incomplete になる / 検証未実施を検証済みと装うと赤
        r = build_missing_report(_manifest(), CODES, DAYS)
        self.assertEqual(r["status"], "complete")
        self.assertEqual(r["reasons"], [])
        self.assertEqual(r["overall"]["expected_pairs"], 6)
        self.assertEqual(r["overall"]["present_pairs"], 6)
        self.assertEqual(r["overall"]["absent_pairs"], 0)
        self.assertEqual(r["file_verification"], {"status": "not_evaluated"})
        self.assertEqual(r["completeness_basis"], "manifest_only")
        self.assertEqual(r["inputs"]["trading_day_first"], "2024-12-09")
        self.assertEqual(r["inputs"]["trading_day_last"], "2024-12-11")
        self.assertEqual(r["inputs"]["union_code_count"], 2)
        self.assertEqual(r["inputs"]["trading_day_count"], 3)
        json.loads(dumps_report(r))  # JSON 化可能

    def test_absent_earliest_date_is_incomplete_not_zero_bar(self):
        # 退行: files にキーごと無い最古日 (API 窓外へ転落) を 0バー日扱いしたり
        #       完了扱いしたりすると赤 (absent と zero-bar の混同)
        entries = [_entry(c, d) for c in CODES for d in DAYS if (c, d) != ("61460", DAYS[0])]
        r = build_missing_report(_manifest(entries), CODES, DAYS)
        self.assertEqual(r["status"], "incomplete")
        self.assertEqual(r["reasons"], [{"code": "absent_pairs", "count": 1}])
        pc = r["per_code"]["61460"]
        self.assertEqual(pc["absent_dates"], [DAYS[0]])
        self.assertEqual(pc["absent_pairs"], 1)
        self.assertEqual(pc["present_pairs"], 2)
        self.assertEqual(pc["zero_bar_days"], 0)
        self.assertEqual(pc["zero_bar_dates"], [])
        self.assertEqual(r["overall"]["zero_bar_days"], 0)
        self.assertEqual(r["overall"]["absent_by_date"], {DAYS[0]: 1})
        self.assertEqual(r["overall"]["codes_with_absent_pairs"], ["61460"])
        self.assertEqual(r["per_code"]["70110"]["absent_dates"], [])
        # 不在日は存在日ベースの期待バー数に入らない
        self.assertEqual(pc["expected_bars_over_present_days"], 2 * EXPECTED_BARS_PER_DAY)

    def test_zero_bar_day_present_is_complete(self):
        # 退行: 0バー日 (取得済み・record_count=0) を不在扱いして完了を阻むと赤
        entries = [_entry(c, d, rc=0, op=0) if (c, d) == ("70110", DAYS[1]) else _entry(c, d)
                   for c in CODES for d in DAYS]
        r = build_missing_report(_manifest(entries), CODES, DAYS)
        self.assertEqual(r["status"], "complete")
        pc = r["per_code"]["70110"]
        self.assertEqual(pc["zero_bar_dates"], [DAYS[1]])
        self.assertEqual(pc["absent_dates"], [])
        self.assertEqual(pc["present_pairs"], 3)
        self.assertEqual(pc["missing_bars_over_present_days"], EXPECTED_BARS_PER_DAY)
        self.assertEqual(r["overall"]["absent_by_date"], {})

    def test_quarantine_blocks_complete(self):
        # 退行: 期待ペアの隔離 (files に有っても無くても) が完了を阻まなくなると赤
        entries = [_entry(c, d) for c in CODES for d in DAYS if (c, d) != ("70110", DAYS[2])]
        q = [{"code": "70110", "date": DAYS[2], "error": "OHLC inconsistent"},
             {"code": "61460", "date": DAYS[0], "error": "old quarantine, refetched later"}]
        r = build_missing_report(_manifest(entries, q), CODES, DAYS)
        self.assertEqual(r["status"], "incomplete")
        self.assertEqual(r["reasons"], [{"code": "absent_pairs", "count": 1},
                                        {"code": "quarantined_expected_pairs", "count": 2}])
        self.assertEqual(r["per_code"]["61460"]["quarantined_dates"], [DAYS[0]])
        self.assertEqual(r["overall"]["quarantined_expected_present_in_files"], 1)
        self.assertEqual(r["overall"]["quarantined_expected_absent_from_files"], 1)
        # 隔離のみ (全ペア present) でも完了しない
        r2 = build_missing_report(_manifest(None, q[1:]), CODES, DAYS)
        self.assertEqual(r2["status"], "incomplete")
        self.assertEqual(r2["reasons"], [{"code": "quarantined_expected_pairs", "count": 1}])

    def test_stale_symbols_ignored(self):
        # 退行: manifest.symbols (マージ後に古くなり得る) を読んで集計すると赤
        entries = [_entry(c, d) for c in CODES for d in DAYS if (c, d) != ("61460", DAYS[0])]
        m = _manifest(entries)
        base = dumps_report(build_missing_report(m, CODES, DAYS))
        m2 = copy.deepcopy(m)
        m2["symbols"] = {"61460": {"days": 3, "total_bars": 999999, "zero_bar_days": 0},
                         "99990": {"days": 500, "total_bars": 1, "zero_bar_days": 7}}
        r2 = build_missing_report(m2, CODES, DAYS)
        self.assertEqual(dumps_report(r2), base)
        self.assertEqual(r2["status"], "incomplete")
        self.assertFalse(r2["manifest_symbols_used"])

    def test_extra_entry_listed_and_excluded(self):
        # 退行: 期待集合外のエントリが分子に混入して不在を相殺する / 列挙されないと赤
        entries = [_entry(c, d) for c in CODES for d in DAYS]
        entries.append(_entry("99990", DAYS[0], rc=100, op=1))      # union 外
        entries.append(_entry("61460", "2024-12-12", rc=200, op=2))  # trading_days 外
        r = build_missing_report(_manifest(entries), CODES, DAYS)
        self.assertEqual(r["status"], "complete")  # extra は完了を阻まない (仕様)
        self.assertEqual([e["key"] for e in r["extra_entries"]],
                         ["61460/2024-12-12", "99990/2024-12-09"])
        self.assertEqual(r["extra_entries"][0]["reasons"], ["date_not_in_trading_days"])
        self.assertEqual(r["extra_entries"][1]["reasons"], ["code_not_in_union"])
        self.assertEqual(r["overall"]["present_pairs"], 6)
        self.assertEqual(r["overall"]["total_record_count"], 6 * EXPECTED_BARS_PER_DAY)
        self.assertNotIn("99990", r["per_code"])
        self.assertEqual(r["inputs"]["manifest_file_entries"], 8)
        # 期待集合外の隔離も列挙のみ
        m = _manifest(entries, [{"code": "99990", "date": DAYS[0], "error": "x"}])
        r2 = build_missing_report(m, CODES, DAYS)
        self.assertEqual(r2["status"], "complete")
        self.assertEqual(r2["extra_quarantined"][0]["key"], "99990/2024-12-09")

    def test_exact_missing_and_opening_ratios(self):
        # 退行: 比率を manifest の丸め値や float から作る / 分母に不在日を含めると赤
        entries = [_entry(c, d) for c in CODES for d in DAYS if c == "70110"]
        entries.append(_entry("61460", DAYS[0], rc=300, op=10))
        entries.append(_entry("61460", DAYS[1], rc=327, op=15))
        # 61460/DAYS[2] は不在 → 分母に含めない
        r = build_missing_report(_manifest(entries), CODES, DAYS)
        pc = r["per_code"]["61460"]
        self.assertEqual(pc["total_record_count"], 627)
        self.assertEqual(pc["expected_bars_over_present_days"], 654)
        self.assertEqual(pc["missing_bars_over_present_days"], 27)
        self.assertEqual(pc["missing_bar_ratio_over_present_days"],
                         {"numerator": 27, "denominator": 654, "ratio": "0.0412844037"})
        self.assertEqual(pc["opening_15m_present"], 25)
        self.assertEqual(pc["opening_15m_expected_over_present_days"], 30)
        self.assertEqual(pc["opening_15m_missing"], 5)
        self.assertEqual(pc["opening_15m_missing_ratio_over_present_days"],
                         {"numerator": 5, "denominator": 30, "ratio": "0.1666666667"})
        ov = r["overall"]
        self.assertEqual(ov["missing_bar_ratio_over_present_days"]["numerator"], 27)
        self.assertEqual(ov["missing_bar_ratio_over_present_days"]["denominator"], 5 * 327)
        self.assertEqual(ov["opening_15m_missing_ratio_over_present_days"],
                         {"numerator": 5, "denominator": 75, "ratio": "0.0666666667"})

    def test_ratio_none_when_no_present_days(self):
        # 退行: 存在日ゼロの銘柄で ZeroDivisionError になる / 0 と誤表示すると赤
        entries = [_entry("70110", d) for d in DAYS]
        r = build_missing_report(_manifest(entries), CODES, DAYS)
        pc = r["per_code"]["61460"]
        self.assertEqual(pc["missing_bar_ratio_over_present_days"],
                         {"numerator": 0, "denominator": 0, "ratio": None})
        self.assertEqual(pc["absent_dates"], DAYS)

    def test_deterministic_regardless_of_insertion_order(self):
        # 退行: dict 挿入順・union_codes 順で出力が揺れる / 壁時計時刻が混入すると赤
        entries = [_entry(c, d) for c in CODES for d in DAYS if (c, d) != ("70110", DAYS[1])]
        q = [{"code": "61460", "date": DAYS[2], "error": "a"},
             {"code": "70110", "date": DAYS[0], "error": "b"}]
        m1 = _manifest(entries, q)
        m2 = _manifest(list(reversed(entries)), list(reversed(q)))
        self.assertNotEqual(list(m1["files"]), list(m2["files"]))
        a = dumps_report(build_missing_report(m1, CODES, DAYS))
        b = dumps_report(build_missing_report(m2, list(reversed(CODES)),
                                              [date.fromisoformat(d) for d in DAYS]))
        self.assertEqual(a, b)
        self.assertNotIn("generated_at", a)
        self.assertNotIn("2026-12-08T", a)  # entry の fetched_at も持ち込まない


class TestFailClosed(unittest.TestCase):
    def _bad_entry(self, **over):
        # キーは "61460/2024-12-09" のまま中身だけ差し替える (code/date 不一致の検査用)
        m = _manifest()
        key = "61460/2024-12-09"
        m["files"][key] = {**m["files"][key], **over}
        return _seal(m)

    def test_digest_mismatch_rejected(self):
        # 退行: dataset_digest が files と食い違う (改ざん・部分マージ) のを通すと赤
        m = _manifest()
        m["files"]["61460/2024-12-09"]["sha256"] = "f" * 64  # 再 seal しない
        with self.assertRaisesRegex(ValueError, "dataset_digest mismatch"):
            build_missing_report(m, CODES, DAYS)
        m2 = _manifest()
        del m2["dataset_digest"]
        with self.assertRaisesRegex(ValueError, "dataset_digest missing"):
            build_missing_report(m2, CODES, DAYS)

    def test_malformed_counts_rejected(self):
        # 退行: 件数の型・範囲・整合チェックのどれかが抜けると赤 (bool を int として通す等)
        cases = [
            ({"record_count": True}, "record_count is not an int"),
            ({"record_count": 300.0}, "record_count is not an int"),
            ({"record_count": -1}, "record_count is negative"),
            ({"record_count": 328}, "record_count 328 > expected_bars"),
            ({"expected_bars": 326, "record_count": 300}, "expected_bars 326"),
            ({"expected_bars": False}, "expected_bars is not an int"),
            ({"opening_15m_present": 16}, "opening_15m_present 16 > 15"),
            ({"opening_15m_present": -1}, "opening_15m_present is negative"),
            ({"record_count": 5, "opening_15m_present": 6}, "> record_count 5"),
            ({"is_zero_bar_day": True}, "inconsistent with record_count"),
            ({"record_count": 0, "opening_15m_present": 0, "is_zero_bar_day": False},
             "inconsistent with record_count"),
            ({"is_zero_bar_day": 0}, "is_zero_bar_day is not a bool"),
            ({"sha256": "ABC"}, "malformed sha256"),
            ({"sha256": "A" * 64}, "malformed sha256"),
            ({"code": "70110"}, "code mismatch"),
            ({"date": "2024-12-10"}, "date mismatch"),
        ]
        for over, msg in cases:
            with self.subTest(over=over):
                with self.assertRaisesRegex(ValueError, msg):
                    build_missing_report(self._bad_entry(**over), CODES, DAYS)
        m = self._bad_entry()
        del m["files"]["61460/2024-12-09"]["opening_15m_present"]
        _seal(m)
        with self.assertRaisesRegex(ValueError, "missing opening_15m_present"):
            build_missing_report(m, CODES, DAYS)

    def test_malformed_keys_rejected(self):
        # 退行: キー形式不正 (4桁コード・不正日付) をそのまま集計すると赤
        for key, code, day in [("6146/2024-12-09", "6146", "2024-12-09"),
                               ("61460/2024-02-30", "61460", "2024-02-30"),
                               ("61460-2024-12-09", "61460", "2024-12-09"),
                               ("61460/20241209", "61460", "20241209")]:
            with self.subTest(key=key):
                m = _manifest()
                e = _entry(code, day)
                m["files"][key] = e
                _seal(m)
                with self.assertRaises(ValueError):
                    build_missing_report(m, CODES, DAYS)

    def test_schema_and_adjustment_rejected(self):
        # 退行: schema_version / price_adjustment の不一致 (True==1 の抜け穴含む) を通すと赤
        for over, msg in [({"schema_version": 2}, "schema_version"),
                          ({"schema_version": True}, "schema_version"),
                          ({"price_adjustment": "ADJUSTED"}, "price_adjustment")]:
            with self.subTest(over=over):
                m = {**_manifest(), **over}
                with self.assertRaisesRegex(ValueError, msg):
                    build_missing_report(m, CODES, DAYS)
        m = _manifest()
        del m["quarantined"]
        with self.assertRaisesRegex(ValueError, "quarantined missing"):
            build_missing_report(m, CODES, DAYS)

    def test_quarantine_malformed_or_duplicate_rejected(self):
        # 退行: 隔離リストの重複・形式不正を黙って通すと赤
        cases = [
            ([{"code": "61460", "date": DAYS[0]}, {"code": "61460", "date": DAYS[0]}],
             "duplicate entry"),
            ([{"code": "6146", "date": DAYS[0]}], "malformed code"),
            ([{"code": "61460", "date": "2024/12/09"}], "not a YYYY-MM-DD"),
            ([{"code": "61460", "date": DAYS[0], "error": 1}], "error is not a string"),
            (["61460/2024-12-09"], "is not an object"),
        ]
        for q, msg in cases:
            with self.subTest(q=q):
                with self.assertRaisesRegex(ValueError, msg):
                    build_missing_report(_manifest(None, q), CODES, DAYS)
        m = _manifest()
        m["quarantined"] = {}
        with self.assertRaisesRegex(ValueError, "not a list"):
            build_missing_report(m, CODES, DAYS)

    def test_duplicate_or_bad_inputs_rejected(self):
        # 退行: union_codes / trading_days の空・重複・未ソート・不正値を通すと赤
        m = _manifest()
        bad = [
            ([], DAYS, "union_codes is empty"),
            (["61460", "61460"], DAYS, "duplicate code"),
            (["6146"], DAYS, "malformed code"),
            ("61460", DAYS, "sequence"),
            (CODES, [], "trading_days is empty"),
            (CODES, [DAYS[0], DAYS[0]], "duplicate date"),
            (CODES, [DAYS[1], DAYS[0]], "not sorted"),
            (CODES, ["2024-02-30"], "invalid date"),
            (CODES, ["20241209"], "not a YYYY-MM-DD"),
            (CODES, [datetime(2024, 12, 9)], "datetime is not accepted"),
        ]
        for codes, days, msg in bad:
            with self.subTest(codes=codes, days=days):
                with self.assertRaisesRegex(ValueError, msg):
                    build_missing_report(m, codes, days)


class TestFileVerification(unittest.TestCase):
    def _cache(self, tmp: Path):
        entries = []
        for c in CODES:
            for d in DAYS:
                p = day_file_path(tmp, c, date.fromisoformat(d))
                p.parent.mkdir(parents=True, exist_ok=True)
                blob = f"bars {c} {d}".encode()
                p.write_bytes(blob)
                entries.append(_entry(c, d, sha=hashlib.sha256(blob).hexdigest()))
        return _manifest(entries)

    def test_verification_ok(self):
        # 退行: 実在・sha 一致なのに検証失敗扱い / basis が manifest_only のままだと赤
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            r = build_missing_report(self._cache(tmp), CODES, DAYS, cache_dir=tmp)
        self.assertEqual(r["status"], "complete")
        self.assertEqual(r["completeness_basis"], "manifest_and_files")
        fv = r["file_verification"]
        self.assertEqual((fv["status"], fv["checked"], fv["ok"]), ("ok", 6, 6))

    def test_verification_missing_and_mismatch(self):
        # 退行: ファイル欠落・sha 不一致で例外落ちする / 完了扱いにする / 列挙しないと赤
        with tempfile.TemporaryDirectory() as td:
            tmp = Path(td)
            m = self._cache(tmp)
            day_file_path(tmp, "61460", date(2024, 12, 10)).unlink()
            day_file_path(tmp, "70110", date(2024, 12, 11)).write_bytes(b"tampered")
            r = build_missing_report(m, CODES, DAYS, cache_dir=tmp)
            # 検証なしなら manifest 上は完了 (ただし not_evaluated と明示)
            r0 = build_missing_report(m, CODES, DAYS)
        self.assertEqual(r["status"], "incomplete")
        fv = r["file_verification"]
        self.assertEqual(fv["status"], "failed")
        self.assertEqual(fv["missing"], ["61460/2024-12-10"])
        self.assertEqual([x["key"] for x in fv["sha256_mismatch"]], ["70110/2024-12-11"])
        self.assertEqual(fv["sha256_mismatch"][0]["actual"],
                         hashlib.sha256(b"tampered").hexdigest())
        self.assertEqual(fv["ok"], 4)
        self.assertEqual(r["reasons"], [{"code": "file_missing", "count": 1},
                                        {"code": "file_sha256_mismatch", "count": 1}])
        self.assertEqual(r0["status"], "complete")
        self.assertEqual(r0["file_verification"]["status"], "not_evaluated")


class TestCli(unittest.TestCase):
    def _tree(self, root: Path, manifest: dict, days=DAYS):
        (root / "ci" / "inputs").mkdir(parents=True)
        (root / "ci" / "inputs" / "pit_universe.json").write_text(
            json.dumps({"union_codes": CODES, "rolls": []}), encoding="utf-8")
        (root / "ci" / "inputs" / "trading_days.txt").write_text(
            "\n".join(days) + "\n\n", encoding="utf-8")
        cache = root / "data" / "cache" / "minute"
        cache.mkdir(parents=True)
        (cache / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")

    def _run(self, argv):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = main(argv)
        return rc, out.getvalue(), err.getvalue()

    def test_cli_complete_incomplete_and_invalid(self):
        # 退行: CLI の終了コードが状態を反映しない / 入力不正でもレポートを書くと赤
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "a"
            self._tree(root, _manifest())
            out = Path(td) / "out" / "report.json"
            rc, stdout, _ = self._run(["--root", str(root), "--output", str(out)])
            self.assertEqual(rc, 0)
            rep = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(rep["status"], "complete")
            self.assertIn("files=not_evaluated", stdout)
            self.assertEqual(rep, build_report_from_root(root))

            root_b = Path(td) / "b"
            entries = [_entry(c, d) for c in CODES for d in DAYS if d != DAYS[0]]
            self._tree(root_b, _manifest(entries))
            out_b = Path(td) / "b.json"
            rc, _, _ = self._run(["--root", str(root_b), "--output", str(out_b)])
            self.assertEqual(rc, 3)
            self.assertEqual(json.loads(out_b.read_text())["overall"]["absent_by_date"],
                             {DAYS[0]: 2})

            root_c = Path(td) / "c"
            bad = _manifest()
            bad["dataset_digest"] = "0" * 64
            self._tree(root_c, bad)
            out_c = Path(td) / "c.json"
            rc, _, err = self._run(["--root", str(root_c), "--output", str(out_c)])
            self.assertEqual(rc, 2)
            self.assertIn("dataset_digest mismatch", err)
            self.assertFalse(out_c.exists())

    def test_cli_verify_files_flag(self):
        # 退行: --verify-files がファイル検証に届かない (manifest 上の完了で済ませる) と赤
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._tree(root, _manifest())  # ファイル実体は書かない
            out = root / "r.json"
            rc, stdout, _ = self._run(["--root", str(root), "--output", str(out),
                                       "--verify-files"])
            self.assertEqual(rc, 3)
            rep = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(rep["file_verification"]["status"], "failed")
            self.assertEqual(len(rep["file_verification"]["missing"]), 6)
            self.assertIn("files=failed", stdout)

    def test_cli_refuses_to_overwrite_input(self):
        # 退行: --output に manifest を指定して入力を上書きできてしまうと赤
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._tree(root, _manifest())
            mpath = root / "data" / "cache" / "minute" / "manifest.json"
            before = mpath.read_bytes()
            rc, _, err = self._run(["--root", str(root), "--output", str(mpath)])
            self.assertEqual(rc, 2)
            self.assertEqual(mpath.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
