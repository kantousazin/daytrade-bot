"""U-4: PiT ユニバース生成器のテスト.

各テストは「どの退行で赤になるか」を docstring 先頭行に明記する。
"""
import unittest

from daytrade_bot.pit_universe import (CALENDAR_START, MINUTE_ERA_MONTH,
                                       RollSpec, _load_calendar, _select_specs,
                                       build_roll, month_roll_specs, union_codes)

ASOF = "2025-06-30"
DATES = ["2025-06-26", "2025-06-27", ASOF]  # liquidity_days=2 で使う


def master(code, name="X", mkt="0111", prod="011", dt=ASOF):
    return {"Date": dt, "Code": code, "CoName": name, "Mkt": mkt, "ProdCat": prod,
            "ScaleCat": "TOPIX Mid400"}


def bar(code, va, close=1000.0, dt=ASOF):
    return {"Date": dt, "Code": code, "Va": va, "C": close, "Vo": 1000,
            "AdjC": close / 2}  # AdjC は使わせない


def window(codes_va, dates=DATES):
    return {d: [bar(c, va, dt=d) for c, va in codes_va] for d in dates}


class TestMonthRollSpecs(unittest.TestCase):
    def test_month_boundaries(self):
        """退行: 月初第一営業日/asof(t-1) の対応がずれると未来参照になる"""
        days = ["2025-05-29", "2025-05-30", "2025-06-02", "2025-06-03", "2025-07-01"]
        specs = month_roll_specs(days)
        self.assertEqual([(s.roll_date, s.asof) for s in specs],
                         [("2025-06-02", "2025-05-30"), ("2025-07-01", "2025-06-03")])

    def test_first_day_has_no_roll(self):
        """退行: 先頭日に asof 無しロールを作ると t-1 が存在せず落ちる/捏造する"""
        self.assertEqual(month_roll_specs(["2025-06-02"]), [])


class TestBuildRoll(unittest.TestCase):
    def test_delisted_after_asof_is_selected(self):
        """退行: 現時点マスタで母集団を作ると、asof 後に上場廃止した銘柄が
        過去ロールから消えてサバイバーシップバイアスが戻る"""
        rows = [master("11110", "廃止予定"), master("22220", "存続")]
        w = window([("11110", 9e9), ("22220", 1e9)])
        roll = build_roll(rows, w, top_n=100, liquidity_days=2, warmup_days=3, warmup_lookback_days=3, asof=ASOF)
        self.assertEqual([e["code"] for e in roll["selected"]], ["11110", "22220"])

    def test_blacklist_excluded_before_ranking(self):
        """退行: ブラックリスト (9984 ソフトバンクG) がランキングに混入する"""
        rows = [master("99840", "SBG"), master("22220", "存続")]
        w = window([("99840", 9e11), ("22220", 1e9)])
        roll = build_roll(rows, w, top_n=100, liquidity_days=2, warmup_days=3, warmup_lookback_days=3, asof=ASOF)
        self.assertEqual([e["code"] for e in roll["selected"]], ["22220"])
        self.assertIn("9984", roll["blacklisted_dropped"])

    def test_ipo_warmup_excluded(self):
        """退行: バー実在営業日数が warmup_days 未満の新規上場銘柄が選出される"""
        rows = [master("11110", "新規上場"), master("22220", "存続")]
        w = window([("22220", 1e9)])
        w[ASOF].append(bar("11110", 9e11))  # 最終日だけ出現 = 実在1日
        roll = build_roll(rows, w, top_n=100, liquidity_days=2, warmup_days=3, warmup_lookback_days=3, asof=ASOF)
        self.assertEqual([e["code"] for e in roll["selected"]], ["22220"])
        self.assertEqual(roll["warmup_excluded"], ["1111"])

    def test_non_prime_and_foreign_excluded(self):
        """退行: プライム内国株以外の母集団混入 (グロース/外国株)"""
        rows = [master("11110", mkt="0112"), master("22220", prod="021"),
                master("33330", "対象")]
        w = window([("11110", 9e11), ("22220", 9e11), ("33330", 1e9)])
        roll = build_roll(rows, w, top_n=100, liquidity_days=2, warmup_days=3, warmup_lookback_days=3, asof=ASOF)
        self.assertEqual([e["code"] for e in roll["selected"]], ["33330"])

    def test_tie_break_deterministic_by_code(self):
        """退行: 同一 Va の並びが入力順依存になり再現性が崩れる"""
        rows = [master("33330"), master("11110"), master("22220")]
        w = window([("33330", 5e9), ("11110", 5e9), ("22220", 5e9)])
        roll = build_roll(rows, w, top_n=2, liquidity_days=2, warmup_days=3, warmup_lookback_days=3, asof=ASOF)
        self.assertEqual([e["code"] for e in roll["selected"]], ["11110", "22220"])

    def test_master_date_mismatch_rejected(self):
        """退行: asof と異なる日付のマスタ (未来マスタ) を黙って使う"""
        rows = [master("11110", dt="2025-07-01")]
        with self.assertRaises(ValueError):
            build_roll(rows, window([("11110", 1e9)]),
                       top_n=100, liquidity_days=2, warmup_days=3, warmup_lookback_days=3, asof=ASOF)

    def test_pmax_uses_raw_close_not_adjusted(self):
        """退行: Pmax 判定に AdjC (=C/2) を使うと分割銘柄が過大に通る (P-1)"""
        rows = [master("11110"), master("22220")]
        w = {d: [bar("11110", 9e9, close=3000.0, dt=d), bar("22220", 1e9, close=1000.0, dt=d)]
             for d in DATES}
        roll = build_roll(rows, w, top_n=100, liquidity_days=2, warmup_days=3, warmup_lookback_days=3, asof=ASOF,
                          pmax=2000.0)
        # 生値 3000 > 2000 は除外。AdjC 1500 で判定すると誤って入る
        self.assertEqual(roll["subuniverse_pmax"], ["2222"])

    def test_future_window_date_shifts_asof_and_master_check_fails(self):
        """退行: asof より後の窓データ混入を検出できない (未来参照)"""
        rows = [master("11110")]
        w = window([("11110", 1e9)])
        w["2025-07-01"] = [bar("11110", 1e9)]  # 未来日が最大日付になり master と不一致
        with self.assertRaises(ValueError):
            build_roll(rows, w, top_n=100, liquidity_days=2, warmup_days=3, warmup_lookback_days=3, asof=ASOF)


class TestReviewFixes(unittest.TestCase):
    KW = dict(top_n=100, liquidity_days=2, warmup_days=3, warmup_lookback_days=3, asof=ASOF)

    def test_master_empty_or_date_missing_rejected(self):
        """退行: マスタ空/Date欠損行で未来参照チェックが素通りする (B-1)"""
        with self.assertRaises(ValueError):
            build_roll([], window([("11110", 1e9)]), **self.KW)
        row = master("11110"); del row["Date"]
        with self.assertRaises(ValueError):
            build_roll([row], window([("11110", 1e9)]), **self.KW)

    def test_bar_row_date_mismatch_rejected(self):
        """退行: 窓キーと異なる日付のバー行が混入しても検出できない (B-1)"""
        w = window([("11110", 1e9)])
        w[DATES[0]][0]["Date"] = "2025-07-01"
        with self.assertRaises(ValueError):
            build_roll([master("11110")], w, **self.KW)

    def test_window_shorter_than_warmup_lookback_rejected(self):
        """退行: 60営業日未満の窓でウォームアップ判定が静かに通る (B-2)"""
        with self.assertRaises(ValueError):
            build_roll([master("11110")], window([("11110", 1e9)]),
                       top_n=100, liquidity_days=2, warmup_days=3,
                       warmup_lookback_days=60, asof=ASOF)

    def test_warmup_ignores_days_outside_lookback(self):
        """退行: ルックバック外の古いバーでウォームアップを通過する (B-2)"""
        dates = ["2025-06-24", "2025-06-25", "2025-06-26", "2025-06-27", ASOF]
        rows = [master("11110", "古参"), master("22220", "存続")]
        w = {d: [bar("22220", 1e9, dt=d)] for d in dates}
        for d in dates[:2]:  # 11110 はルックバック (直近3日) 外でのみ出現
            w[d].append(bar("11110", 9e11, dt=d))
        roll = build_roll(rows, w, top_n=100, liquidity_days=2, warmup_days=3,
                          warmup_lookback_days=3, asof=ASOF)
        self.assertEqual([e["code"] for e in roll["selected"]], ["22220"])
        self.assertEqual(roll["warmup_excluded"], ["1111"])

    def test_avg_va_fixed_denominator(self):
        """退行: Va欠損日を分母から除くと売買停止銘柄が過大評価される (M-1)"""
        rows = [master("11110", "単日大商い"), master("22220", "通常")]
        w = window([("22220", 2e9)])
        w[DATES[0]].append(bar("11110", 1e9, dt=DATES[0]))    # ウォームアップ用 (窓外)
        w[DATES[-1]].append(bar("11110", 3e9, dt=ASOF))       # 流動性窓2日のうち1日だけ
        w[DATES[-2]].append(bar("11110", None, dt=DATES[-2]))  # もう1日は Va 欠損=0円
        roll = build_roll(rows, w, **self.KW)
        avgs = {e["code"]: e["avg_trading_value_yen"] for e in roll["selected"]}
        self.assertEqual(avgs["11110"], 1.5e9)  # (3e9+0)/2 で 22220 の 2e9 未満
        self.assertEqual(roll["selected"][0]["code"], "22220")

    def test_duplicate_bar_and_master_rejected(self):
        """退行: 同一(date,code)重複やマスタ重複で二重計上・重複選出する (M-2)"""
        w = window([("11110", 1e9)])
        w[ASOF].append(bar("11110", 1e9, dt=ASOF))
        with self.assertRaises(ValueError):
            build_roll([master("11110")], w, **self.KW)
        with self.assertRaises(ValueError):
            build_roll([master("11110"), master("11110")],
                       window([("11110", 1e9)]), **self.KW)

    def test_nan_and_invalid_params_rejected(self):
        """退行: NaN Va が順序決定性を壊す/liquidity_days=0 が全期間化する (M-4)"""
        w = window([("11110", float("nan"))])
        with self.assertRaises(ValueError):
            build_roll([master("11110")], w, **self.KW)
        with self.assertRaises(ValueError):
            build_roll([master("11110")], window([("11110", 1e9)]),
                       top_n=100, liquidity_days=0, warmup_days=3,
                       warmup_lookback_days=3, asof=ASOF)

    def test_untraded_day_not_counted_as_present(self):
        """退行: 値付かず (Vo=0) の日がバー実在としてウォームアップに数わる (M-5)"""
        rows = [master("11110", "値付かず"), master("22220", "存続")]
        w = window([("22220", 1e9)])
        for d in DATES:
            b = bar("11110", 9e11, dt=d); b["Vo"] = 0
            w[d].append(b)
        roll = build_roll(rows, w, **self.KW)
        self.assertEqual(roll["warmup_excluded"], ["1111"])

    def test_pmax_missing_close_recorded(self):
        """退行: asof終値欠損の除外が価格超過と区別できない (m-1)"""
        rows = [master("11110"), master("22220")]
        w = window([("11110", 9e9), ("22220", 1e9)])
        for b in w[ASOF]:
            if b["Code"] == "11110":
                b["C"] = None
        roll = build_roll(rows, w, pmax=2000.0, **{**self.KW, "warmup_days": 2})
        self.assertEqual(roll["pmax_missing_close"], ["1111"])
        self.assertEqual(roll["subuniverse_pmax"], ["2222"])


class TestUnion(unittest.TestCase):
    def test_union_sorted_unique(self):
        """退行: 和集合に重複・順序非決定が混入し分足取得対象が再現不能になる"""
        rolls = [{"selected": [{"code": "22220"}, {"code": "11110"}]},
                 {"selected": [{"code": "11110"}, {"code": "33330"}]}]
        self.assertEqual(union_codes(rolls), ["11110", "22220", "33330"])


class _FakeFetcher:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    def fetch(self, path, params):
        self.calls.append((path, params))
        return list(self.rows)


class TestFullRollExpansion(unittest.TestCase):
    def test_select_specs_defaults_to_minute_era(self):
        """退行: 全期間実行で分足の無い月のロールまで作り warmup 不足で全損する"""
        specs = [RollSpec("2024-11-01", "2024-10-31"),
                 RollSpec("2024-12-02", "2024-11-29"),
                 RollSpec("2025-01-06", "2024-12-30")]
        selected, skipped = _select_specs(specs, None)
        self.assertEqual([s.roll_date for s in selected],
                         ["2024-12-02", "2025-01-06"])
        self.assertEqual(skipped, ["2024-11"])

    def test_select_specs_requested_missing_month_raises(self):
        """退行: 指定月が欠けても黙って部分実行し再現不能なユニバースになる"""
        specs = [RollSpec("2025-01-06", "2024-12-30")]
        with self.assertRaises(ValueError):
            _select_specs(specs, ["2025-02"])

    def test_calendar_cache_starting_after_calendar_start_refetched(self):
        """退行: 2024-10開始の旧キャッシュを再利用し最古ロールの窓が不足する"""
        import tempfile
        from datetime import date, timedelta
        from pathlib import Path
        today = date(2025, 1, 10)
        biz = []
        all_rows = []
        d = date(2024, 7, 1)
        while d <= today:
            all_rows.append({"Date": d.isoformat(),
                             "HolDiv": "1" if d.weekday() < 5 else "0"})
            if d.weekday() < 5:
                biz.append(d.isoformat())
            d += timedelta(days=1)
        fresh = all_rows
        fetcher = _FakeFetcher(fresh)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cal.json"
            path.write_text(__import__("json").dumps(
                [{"Date": "2024-10-01", "HolDiv": "1"}]), encoding="utf-8")
            days = _load_calendar(fetcher, path, today=today)
            self.assertEqual(days, biz)
            self.assertEqual(len(fetcher.calls), 1)
            # today は実当日より過去日のため MAJOR-3 仕様で保存せず再取得する
            # (当日キャッシュの再利用は実当日での運用経路で担保される)
            days2 = _load_calendar(fetcher, path, today=today)
            self.assertEqual(days2, days)
            self.assertEqual(len(fetcher.calls), 2)

    def test_calendar_holdiv_non_business_excluded(self):
        """退行: HolDiv '3' (祝日) を営業日に含め祝日を asof に誤認する"""
        from daytrade_bot.pit_universe import _business_days
        rows = [{"Date": "2024-07-12", "HolDiv": "1"},
                {"Date": "2024-07-13", "HolDiv": "0"},
                {"Date": "2024-07-15", "HolDiv": "3"},
                {"Date": "2024-07-16", "HolDiv": "1"}]
        self.assertEqual(_business_days(rows), ["2024-07-12", "2024-07-16"])
        with self.assertRaises(ValueError):
            _business_days([{"Date": "2024-07-12"}])

    def test_calendar_stale_end_refetched(self):
        """退行: 終端の古いキャッシュを黙って再利用し最新月群が抜ける (fail-open)"""
        import tempfile
        from datetime import date, timedelta
        from pathlib import Path
        today = date(2025, 1, 10)
        biz = []
        all_rows = []
        d = date(2024, 7, 1)
        while d <= today:
            all_rows.append({"Date": d.isoformat(),
                             "HolDiv": "1" if d.weekday() < 5 else "0"})
            if d.weekday() < 5:
                biz.append(d.isoformat())
            d += timedelta(days=1)
        fresh = all_rows
        fetcher = _FakeFetcher(fresh)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cal.json"
            # 前日取得・終端が古いメタ付きキャッシュは再利用しない
            path.write_text(__import__("json").dumps({
                "requested_from": CALENDAR_START, "requested_to": "2024-12-31",
                "fetched_on": "2025-01-09",
                "rows": fresh[:100]}), encoding="utf-8")
            days = _load_calendar(fetcher, path, today=today)
            self.assertEqual(days, biz)
            self.assertEqual(len(fetcher.calls), 1)
            self.assertEqual(fetcher.calls[0][0], "/v2/markets/calendar")

    def test_calendar_insufficient_history_rejected(self):
        """退行: 最古ロールの warmup 営業日数が不足するカレンダーを通してしまう"""
        import tempfile
        from datetime import date
        from pathlib import Path
        fetcher = _FakeFetcher([{"Date": "2024-12-02", "HolDiv": "1"},
                                {"Date": "2024-12-03", "HolDiv": "1"}])
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                _load_calendar(fetcher, Path(td) / "cal.json",
                               today=date(2024, 12, 3))

    def _biz_rows(self, today):
        # 実 API と同じく全暦日を行として返し、平日のみ HolDiv='1' とする
        from datetime import timedelta
        rows, d = [], __import__("datetime").date(2024, 7, 1)
        while d <= today:
            rows.append({"Date": d.isoformat(),
                         "HolDiv": "1" if d.weekday() < 5 else "0"})
            d += timedelta(days=1)
        return rows

    def test_calendar_meta_none_or_empty_refetched(self):
        """退行: requested_to=None/ requested_from='' のメタが str 化比較で素通りし壊れたキャッシュを再利用する"""
        import tempfile
        from datetime import date
        from pathlib import Path
        today = date(2025, 1, 10)
        fresh = self._biz_rows(today)
        for bad_meta in ({"requested_from": "", "requested_to": None, "fetched_on": "2025-01-10"},
                         {"requested_from": None, "requested_to": "2025-01-10", "fetched_on": "2025-01-10"}):
            fetcher = _FakeFetcher(fresh)
            with tempfile.TemporaryDirectory() as td:
                path = Path(td) / "cal.json"
                path.write_text(__import__("json").dumps({**bad_meta, "rows": fresh[:10]}), encoding="utf-8")
                days = _load_calendar(fetcher, path, today=today)
                self.assertEqual(len(fetcher.calls), 1)
                self.assertEqual(days[-1], "2025-01-10")

    def test_calendar_future_business_day_rejected(self):
        """退行: 未来の営業日が混入し未確定日を asof にする未来参照が起きる"""
        from datetime import date
        fetcher = _FakeFetcher(self._biz_rows(date(2025, 1, 10)) + [{"Date": "2025-01-13", "HolDiv": "1"}])
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                _load_calendar(fetcher, Path(td) / "cal.json", today=date(2025, 1, 10))

    def test_calendar_rows_not_reaching_today_rejected(self):
        """退行: 全行が today に達しないカレンダーで月跨ぎの最新ロールが黙って欠落する"""
        from datetime import date
        fetcher = _FakeFetcher(self._biz_rows(date(2025, 1, 9)))
        import tempfile
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                _load_calendar(fetcher, Path(td) / "cal.json", today=date(2025, 1, 10))

    def test_calendar_unknown_holdiv_and_duplicate_date_rejected(self):
        """退行: 未知 HolDiv を非営業日として黙って落とす/同一 Date 重複で営業日が勝手に決まる"""
        from daytrade_bot.pit_universe import _business_days
        with self.assertRaises(ValueError):
            _business_days([{"Date": "2024-07-12", "HolDiv": "9"}])
        with self.assertRaises(ValueError):
            _business_days([{"Date": "2024-07-12", "HolDiv": None}])
        with self.assertRaises(ValueError):
            _business_days([{"Date": "2024-07-12", "HolDiv": "1"},
                            {"Date": "2024-07-12", "HolDiv": "0"}])
        with self.assertRaises(ValueError):
            _business_days([{"Date": "2024-07-12T00:00:00", "HolDiv": "1"}])

    def test_minute_era_month_is_december_2024(self):
        """退行: 分足開始月の定数がずれ取得対象期間が変わる"""
        self.assertEqual(MINUTE_ERA_MONTH, "2024-12")


class TestCalendarFixReview2(unittest.TestCase):
    def _all_rows(self, today):
        from datetime import timedelta
        rows, d = [], __import__("datetime").date(2024, 7, 1)
        while d <= today:
            rows.append({"Date": d.isoformat(),
                         "HolDiv": "1" if d.weekday() < 5 else "0"})
            d += timedelta(days=1)
        return rows

    def test_calendar_middle_gap_rejected(self):
        """退行: 中間の月群が欠けたカレンダーが通過しロールが黙って抜ける (MAJOR-1)"""
        import tempfile
        from datetime import date
        from pathlib import Path
        today = date(2025, 1, 10)
        rows = [r for r in self._all_rows(today) if not r["Date"].startswith("2024-10")]
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                _load_calendar(_FakeFetcher(rows), Path(td) / "cal.json", today=today)

    def test_is_date_str_rejects_nonexistent_dates(self):
        """退行: '2026-02-30'/'0000-00-00' が形式一致だけで通過する (MINOR-1)"""
        from daytrade_bot.pit_universe import _is_date_str
        self.assertFalse(_is_date_str("2026-02-30"))
        self.assertFalse(_is_date_str("0000-00-00"))
        self.assertTrue(_is_date_str("2025-01-10"))

    def test_datetime_today_rejected(self):
        """退行: datetime の today で isoformat 形式が変わり誤判定する (MINOR-2)"""
        import tempfile
        from datetime import datetime
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(TypeError):
                _load_calendar(_FakeFetcher([]), Path(td) / "cal.json",
                               today=datetime(2025, 1, 10, 9, 0))

    def test_past_today_does_not_overwrite_shared_cache(self):
        """退行: 過去日 today の再現実行が当日キャッシュを上書き破壊する (MAJOR-3)"""
        import json
        import tempfile
        from datetime import date
        from pathlib import Path
        past = date(2025, 1, 10)
        rows = self._all_rows(date(2025, 6, 30))
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cal.json"
            original = json.dumps({"requested_from": CALENDAR_START,
                                   "requested_to": "2025-06-30",
                                   "fetched_on": "2025-06-30", "rows": rows})
            path.write_text(original, encoding="utf-8")
            days = _load_calendar(_FakeFetcher(rows), path, today=past)
            self.assertEqual(days[-1], "2025-01-10")
            self.assertEqual(path.read_text(encoding="utf-8"), original)

    def test_past_today_fetch_is_not_saved(self):
        """退行: 過去日 today の取得結果が fetched_on=過去日で保存される (MAJOR-3)"""
        import tempfile
        from datetime import date
        from pathlib import Path
        past = date(2025, 1, 10)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cal.json"
            days = _load_calendar(_FakeFetcher(self._all_rows(past)), path, today=past)
            self.assertEqual(days[-1], "2025-01-10")
            self.assertFalse(path.exists())

    def test_validate_calendar_unsorted_and_empty_all_dates(self):
        """退行: 未ソート days で未来日チェックをすり抜ける/空 all_dates を素通りする (MINOR-3)"""
        from datetime import date
        from daytrade_bot.pit_universe import _validate_calendar
        with self.assertRaises(ValueError):
            _validate_calendar(["2024-12-02", "2999-01-01", "2024-12-03"],
                                date(2025, 1, 10))
        with self.assertRaises(ValueError):
            _validate_calendar(["2024-12-02"], date(2025, 1, 10), all_dates=[])

    def test_specs_not_future_guard(self):
        """退行: asof=today のロールが未確定日データを窓に含める (MAJOR-2)"""
        from datetime import date
        from daytrade_bot.pit_universe import _check_specs_not_future
        _check_specs_not_future([RollSpec("2025-02-03", "2025-01-31")], date(2025, 2, 3))
        with self.assertRaises(ValueError):
            _check_specs_not_future([RollSpec("2025-02-03", "2025-02-03")], date(2025, 2, 3))


class TestCalendarFix2ReviewFindings(unittest.TestCase):
    """pit-calendar-fix2-review (MAJOR 3件/MINOR 3件) の回帰テスト。"""

    def test_future_today_rejected(self):
        """退行: 未来日 today で予定表が検証を通過し未確定日 asof が許される (MAJOR-1)"""
        import tempfile
        from datetime import timedelta
        from pathlib import Path
        from zoneinfo import ZoneInfo
        future = __import__("datetime").datetime.now(
            ZoneInfo("Asia/Tokyo")).date() + timedelta(days=1)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                _load_calendar(_FakeFetcher([]), Path(td) / "cal.json", today=future)

    def test_today_before_calendar_start_rejected(self):
        """退行: today < CALENDAR_START で取得範囲が逆転し空カレンダーが返る (MAJOR-3)"""
        import tempfile
        from datetime import date
        from pathlib import Path
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                _load_calendar(_FakeFetcher([]), Path(td) / "cal.json",
                               today=date(2024, 6, 28))

    def test_validate_calendar_invalid_element_rejected(self):
        """退行: all_dates 中間の存在しない日付と欠損日が同時に素通りする (MAJOR-2)"""
        from datetime import date
        from daytrade_bot.pit_universe import _validate_calendar
        with self.assertRaises(ValueError):
            _validate_calendar(
                ["2026-02-27", "2026-03-02"], date(2026, 3, 2),
                all_dates=["2026-02-27", "2026-02-28", "2026-02-30", "2026-03-02"])
        with self.assertRaises(ValueError):
            _validate_calendar(["2026-02-30"], date(2026, 3, 2))

    def test_validate_calendar_head_truncation_rejected(self):
        """退行: CALENDAR_START 直後が欠けたカレンダーが連続性チェックを通過する (MAJOR-3)"""
        from datetime import date, timedelta
        from daytrade_bot.pit_universe import _validate_calendar
        today = date(2025, 1, 10)
        all_dates, days = [], []
        d = date(2024, 8, 1)
        while d <= today:
            all_dates.append(d.isoformat())
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)
        with self.assertRaises(ValueError):
            _validate_calendar(days, today, all_dates=all_dates)

    def test_before_era_counted_within_returned_range(self):
        """退行: CALENDAR_START より前の営業日で warmup 要件を満たし実効不足になる (MAJOR-3)"""
        from datetime import date, timedelta
        from daytrade_bot.pit_universe import _validate_calendar
        days = []
        d = date(2024, 1, 1)
        while d <= date(2024, 6, 28):  # CALENDAR_START より前だけで 100 日超
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)
        d = date(2024, 11, 20)  # 返却範囲内の era 前は 8 営業日のみ
        while d <= date(2024, 11, 29):
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)
        with self.assertRaises(ValueError):
            _validate_calendar(days, date(2024, 12, 5))

    def test_past_today_corrupt_cache_row_rejected(self):
        """退行: 過去日再利用経路で破損行がサイレントに捨てられ続行する (MINOR-1)"""
        import json
        import tempfile
        from datetime import date, timedelta
        from pathlib import Path
        rows, d = [], date(2024, 7, 1)
        end = date(2025, 6, 30)
        while d <= end:
            rows.append({"Date": d.isoformat(),
                         "HolDiv": "1" if d.weekday() < 5 else "0"})
            d += timedelta(days=1)
        rows.append({"Date": "not-a-date", "HolDiv": "1"})
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cal.json"
            path.write_text(json.dumps({"requested_from": CALENDAR_START,
                                        "requested_to": "2025-06-30",
                                        "fetched_on": "2025-06-30",
                                        "rows": rows}), encoding="utf-8")
            with self.assertRaises(ValueError):
                _load_calendar(_FakeFetcher(rows), path, today=date(2025, 1, 10))

    def test_specs_invalid_format_and_order_rejected(self):
        """退行: 不正形式・asof>=roll_date のスペックが文字列比較で素通りする (MINOR-2)"""
        from datetime import date
        from daytrade_bot.pit_universe import _check_specs_not_future
        with self.assertRaises(ValueError):
            _check_specs_not_future([RollSpec("2025-02-03", "")], date(2025, 2, 3))
        with self.assertRaises(ValueError):
            _check_specs_not_future([RollSpec("2025-01-31", "2025-02-03")],
                                    date(2025, 2, 3))

    def test_validate_calendar_duplicate_business_days_rejected(self):
        """退行: days 重複で before_era が水増しされ warmup 不足が素通りする (fix3 MINOR-1)"""
        from datetime import date, timedelta
        from daytrade_bot.pit_universe import _validate_calendar
        # 返却範囲内の era 前営業日は実質8日しかないが、同一日を繰り返し
        # 渡すと重複カウントで 60 日要件を満たしてしまうケースを遮断する
        days = []
        d = date(2024, 11, 20)
        while d <= date(2024, 11, 29):
            if d.weekday() < 5:
                days.append(d.isoformat())
            d += timedelta(days=1)
        days = days * 10  # 重複で 80 件に水増し
        days.append("2024-12-02")
        with self.assertRaises(ValueError):
            _validate_calendar(days, date(2024, 12, 5))

    def test_past_today_future_fetched_on_cache_not_reused(self):
        """退行: fetched_on が未来日の破損メタキャッシュを過去日再現で再利用する (fix3 MINOR-2)"""
        import json
        import tempfile
        from datetime import date
        from pathlib import Path
        past = date(2025, 1, 10)
        rows = self._all_rows(date(2025, 6, 30)) if hasattr(self, "_all_rows") else None
        # TestCalendarFixReview2._all_rows 相当をここで構築する
        from datetime import timedelta
        rows, d = [], date(2024, 7, 1)
        while d <= date(2025, 6, 30):
            rows.append({"Date": d.isoformat(),
                         "HolDiv": "1" if d.weekday() < 5 else "0"})
            d += timedelta(days=1)
        fresh, d = [], date(2024, 7, 1)
        while d <= past:
            fresh.append({"Date": d.isoformat(),
                          "HolDiv": "1" if d.weekday() < 5 else "0"})
            d += timedelta(days=1)
        fetcher = _FakeFetcher(fresh)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "cal.json"
            path.write_text(json.dumps({"requested_from": CALENDAR_START,
                                        "requested_to": "2025-06-30",
                                        "fetched_on": "2999-01-01",
                                        "rows": rows}), encoding="utf-8")
            days = _load_calendar(fetcher, path, today=past)
            # 再利用されず fetcher から取得し直すこと
            self.assertEqual(len(fetcher.calls), 1)
            self.assertEqual(days[-1], "2025-01-10")


if __name__ == "__main__":
    unittest.main()
