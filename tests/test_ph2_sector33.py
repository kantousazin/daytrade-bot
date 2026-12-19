"""PH-2: 東証33業種コードの PiT 受け渡しと業種構成比診断のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.pit_universe import build_roll  # noqa: E402
from daytrade_bot.sector33 import (  # noqa: E402
    build_sector_map, roll_sector_report, sector_distribution, sector_for)

ASOF = "2025-06-30"
DATES = ["2025-06-26", "2025-06-27", ASOF]


def master(code, s33="3050", s33nm="食料品", name="X", dt=ASOF):
    row = {"Date": dt, "Code": code, "CoName": name, "Mkt": "0111", "ProdCat": "011",
           "ScaleCat": "TOPIX Mid400"}
    if s33 is not ...:
        row["S33"] = s33
    if s33nm is not ...:
        row["S33Nm"] = s33nm
    return row


def bar(code, va, close=1000.0, dt=ASOF):
    return {"Date": dt, "Code": code, "Va": va, "C": close, "Vo": 1000, "AdjC": close / 2}


def window(codes_va_close, dates=DATES):
    return {d: [bar(c, va, close, dt=d) for c, va, close in codes_va_close] for d in dates}


def roll_of(rows, w, pmax=None):
    return build_roll(rows, w, asof=ASOF, top_n=100, liquidity_days=2, warmup_days=3,
                      warmup_lookback_days=3, pmax=pmax)


def entry(code_local, s33, s33nm=None):
    return {"code_local": code_local, "sector33": s33, "sector33_name": s33nm}


class TestBuildRollSector(unittest.TestCase):
    def test_sector33_passed_through_from_master(self):
        # 退行: build_roll が S33/S33Nm をパススルーしない・別銘柄の業種を付けると赤
        rows = [master("11110", "7050", "銀行業"), master("22220", "3600", "機械")]
        roll = roll_of(rows, window([("11110", 9e9, 1000.0), ("22220", 1e9, 1000.0)]))
        got = [(e["code_local"], e["sector33"], e["sector33_name"]) for e in roll["selected"]]
        self.assertEqual(got, [("1111", "7050", "銀行業"), ("2222", "3600", "機械")])

    def test_missing_s33_kept_with_none(self):
        # 退行: S33 欠損/空の銘柄を選定から落とす (選定ロジック変更) か空文字のまま残すと赤
        rows = [master("11110", ..., ...), master("22220", "  ", ""),
                master("33330", "7050", "銀行業")]
        roll = roll_of(rows, window([("11110", 9e9, 1000.0), ("22220", 5e9, 1000.0),
                                     ("33330", 1e9, 1000.0)]))
        self.assertEqual([e["code_local"] for e in roll["selected"]], ["1111", "2222", "3333"])
        self.assertIsNone(roll["selected"][0]["sector33"])
        self.assertIsNone(roll["selected"][0]["sector33_name"])
        self.assertIsNone(roll["selected"][1]["sector33"])
        self.assertIsNone(roll["selected"][1]["sector33_name"])


class TestSectorFor(unittest.TestCase):
    def test_unknown_and_missing_are_independent_keys(self):
        # 退行: 未知/欠損銘柄を共通の "UNKNOWN" へ潰し同一クラスター扱いすると赤
        smap = build_sector_map([master("11110", None), master("22220", ""),
                                 master("33330", "7050", "銀行業")])
        self.assertEqual(sector_for(smap, "1111"), "UNKNOWN:1111")
        self.assertEqual(sector_for(smap, "2222"), "UNKNOWN:2222")
        self.assertEqual(sector_for(smap, "9999"), "UNKNOWN:9999")  # マップに無いコード
        self.assertEqual(sector_for(smap, "3333"), "7050")
        self.assertNotEqual(sector_for(smap, "1111"), sector_for(smap, "2222"))


class TestBuildSectorMap(unittest.TestCase):
    def test_duplicate_code_raises(self):
        # 退行: 重複コードを後勝ちで無言上書きし別業種で評価すると赤 (m:1 崩壊)
        with self.assertRaises(ValueError):
            build_sector_map([master("11110", "7050"), master("11110", "3600")])


class TestSectorDistribution(unittest.TestCase):
    def test_shares_sum_to_one_and_sorted_deterministically(self):
        # 退行: 構成比の分母誤り・並びが入力順依存 (非決定論) になると赤
        entries = [entry("4444", "3600", "機械"), entry("1111", "7050", "銀行業"),
                   entry("2222", None), entry("3333", "7050", "銀行業"),
                   entry("5555", "3600", "機械"), entry("6666", "5250", "情報・通信業")]
        dist = sector_distribution(entries)
        self.assertEqual([(d["sector33"], d["count"]) for d in dist],
                         [("3600", 2), ("7050", 2), ("5250", 1), ("UNKNOWN:2222", 1)])
        self.assertEqual(dist[0]["sector33_name"], "機械")
        self.assertIsNone(dist[3]["sector33_name"])
        self.assertTrue(math.isclose(sum(d["share"] for d in dist), 1.0))
        self.assertTrue(math.isclose(dist[0]["share"], 2 / 6))
        self.assertEqual(sector_distribution(list(reversed(entries))), dist)

    def test_empty_raises(self):
        # 退行: 空入力で空分布/ゼロ除算を黙って返すと赤
        with self.assertRaises(ValueError):
            sector_distribution([])


class TestRollSectorReport(unittest.TestCase):
    def test_pmax_subuniverse_only(self):
        # 退行: Pmax サブユニバース分布に Pmax 超の銘柄が混ざる (selected 全体で集計) と赤
        rows = [master("11110", "7050", "銀行業"), master("22220", "3600", "機械"),
                master("33330", "3600", "機械")]
        w = window([("11110", 9e9, 5000.0), ("22220", 5e9, 800.0), ("33330", 1e9, 900.0)])
        roll = roll_of(rows, w, pmax=1000.0)
        self.assertEqual(roll["subuniverse_pmax"], ["2222", "3333"])
        rep = roll_sector_report(roll)
        self.assertEqual([(d["sector33"], d["count"]) for d in rep["selected"]],
                         [("3600", 2), ("7050", 1)])
        self.assertEqual(rep["subuniverse_pmax"],
                         [{"sector33": "3600", "sector33_name": "機械", "count": 2, "share": 1.0}])

    def test_no_pmax_is_none_and_empty_is_empty(self):
        # 退行: pmax 未指定で分布を捏造する、または空サブユニバースで例外/捏造すると赤
        rows = [master("11110", "7050", "銀行業")]
        w = window([("11110", 9e9, 5000.0)])
        self.assertIsNone(roll_sector_report(roll_of(rows, w))["subuniverse_pmax"])
        self.assertEqual(roll_sector_report(roll_of(rows, w, pmax=1000.0))["subuniverse_pmax"], [])


if __name__ == "__main__":
    unittest.main()
