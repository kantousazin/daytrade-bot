"""U-3追補: ブラックリスト鮮度監視＋マスタ差分の自動隔離のテスト。

各テスト冒頭のコメントが「どの退行で赤になるか」。
"""
import sys
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import Blacklist, load_blacklist
from daytrade_bot.blacklist_freshness import (
    BlacklistMeta,
    compute_quarantine,
    diff_master_snapshots,
    freshness_status,
    load_blacklist_meta,
    merge_quarantine,
    universe_may_proceed,
)
from daytrade_bot.config import RiskConfig
from daytrade_bot.risk_gate import AccountState, OrderIntent, RiskGate
from daytrade_bot.universe import filter_universe

NOW = datetime(2026, 12, 10, 10, 0)


def _meta(verified="2026-12-07", expires=35):
    return BlacklistMeta(
        last_verified_at=date.fromisoformat(verified) if verified else None,
        expires_after_days=expires, verification_sources=())


class TestFreshness(unittest.TestCase):
    def test_real_yaml_meta_is_fresh(self):
        # 退行: blacklist.yaml のメタ追加がパーサに届かず鮮度不明 (hold) になったら赤
        meta = load_blacklist_meta()
        self.assertEqual(meta.last_verified_at, date(2026, 12, 7))
        self.assertEqual(meta.expires_after_days, 35)
        self.assertTrue(any("softbank" in s for s in meta.verification_sources))
        st = freshness_status(meta, date(2026, 12, 10))
        self.assertEqual(st.status, "fresh")
        self.assertTrue(universe_may_proceed(st))

    def test_warning_band(self):
        # 退行: 期限超過 (36〜70日) が fresh のまま or いきなり hold になったら赤
        st = freshness_status(_meta(), date(2027, 1, 20))  # age 44
        self.assertEqual(st.status, "warning")
        self.assertTrue(universe_may_proceed(st))

    def test_hold_beyond_double_expiry(self):
        # 退行: 2倍超過でもユニバースを確定させてしまったら赤
        st = freshness_status(_meta(), date(2027, 3, 1))  # age 84 > 70
        self.assertEqual(st.status, "hold")
        self.assertFalse(universe_may_proceed(st))

    def test_missing_meta_is_fail_closed_hold(self):
        # 退行: メタ欠落を fresh 扱いにすると鮮度不明のまま運用が進むため赤
        st = freshness_status(_meta(verified=None), date(2026, 12, 10))
        self.assertEqual(st.status, "hold")
        st2 = freshness_status(_meta(expires=None), date(2026, 12, 10))
        self.assertEqual(st2.status, "hold")

    def test_future_verified_date_is_hold(self):
        # 退行: 未来日付の last_verified_at を受け入れると期限監視が無効化されるため赤
        st = freshness_status(_meta(verified="2027-01-01"), date(2026, 12, 10))
        self.assertEqual(st.status, "hold")


class TestQuarantine(unittest.TestCase):
    PREV = {"72030": "トヨタ自動車", "11110": "旧商号ホールディングス",
            "22220": "通常商事"}
    CURR = {"72030": "トヨタ自動車", "11110": "ソフトバンク関連ホールディングス",
            "22220": "通常商事", "33330": "新規上場テクノロジー",
            "44440": "PayPayフィナンシャル"}

    def test_diff_extracts_new_and_renamed(self):
        # 退行: 差分抽出が新規上場・商号変更を取りこぼすと隔離が発動しないため赤
        diff = diff_master_snapshots(self.PREV, self.CURR)
        self.assertEqual(diff.new_codes, ("33330", "44440"))
        self.assertEqual(diff.renamed,
                         (("11110", "旧商号ホールディングス",
                           "ソフトバンク関連ホールディングス"),))
        self.assertEqual(diff.removed_codes, ())

    def test_unreviewed_new_and_related_rename_quarantined(self):
        # 退行: 未審査IPO・関連語彙への商号変更が隔離されず素通りしたら赤
        diff = diff_master_snapshots(self.PREV, self.CURR)
        q = compute_quarantine(diff, self.CURR, reviewed_codes=frozenset())
        by_code = {e.code: e.reason for e in q}
        self.assertEqual(by_code["33330"], "unreviewed_new_listing")
        self.assertEqual(by_code["44440"], "related_vocabulary_new_listing")
        self.assertEqual(by_code["11110"], "related_vocabulary_rename")
        self.assertNotIn("22220", by_code)
        self.assertNotIn("72030", by_code)

    def test_reviewed_codes_not_quarantined(self):
        # 退行: 審査済みコードまで隔離すると月次突合後の再開ができないため赤
        diff = diff_master_snapshots(self.PREV, self.CURR)
        q = compute_quarantine(diff, self.CURR,
                               reviewed_codes=frozenset({"33330", "11110"}))
        codes = {e.code for e in q}
        self.assertNotIn("33330", codes)
        self.assertNotIn("11110", codes)
        self.assertIn("44440", codes)  # 未審査の関連語彙新規は残る

    def test_unrelated_rename_not_quarantined(self):
        # 退行: 関連語彙を含まない通常の商号変更まで隔離すると過剰除外になるため赤
        diff = diff_master_snapshots({"55550": "甲商事"}, {"55550": "乙商事"})
        q = compute_quarantine(diff, {"55550": "乙商事"}, frozenset())
        self.assertEqual(q, ())


class TestBothLayersReject(unittest.TestCase):
    def test_universe_and_risk_gate_reject_quarantined(self):
        # 退行: 隔離が片層だけに効くと二重防御が崩れるため赤 (universe と risk_gate 双方)
        base = load_blacklist()
        diff = diff_master_snapshots({"72030": "トヨタ自動車"},
                                     {"72030": "トヨタ自動車",
                                      "33330": "新規上場テクノロジー"})
        q = compute_quarantine(diff, {"33330": "新規上場テクノロジー"},
                               frozenset())
        merged = merge_quarantine(base, q)
        kept, dropped = filter_universe(["72030", "33330"], blacklist=merged)
        self.assertEqual(kept, ["72030"])
        self.assertEqual(dropped, ["33330"])
        gate = RiskGate(RiskConfig(equity=Decimal("500000")), blacklist=merged)
        intent = OrderIntent(symbol="33330", side="buy", qty=100,
                             ref_price=Decimal("2000"),
                             stop_price=Decimal("1975"))
        d = gate.check(intent, AccountState(exited_today=frozenset()), NOW)
        self.assertFalse(d.allowed)
        self.assertTrue(any("blacklisted" in r for r in d.reasons))
        # 恒常リスト自体は書き換わらない (隔離は一時集合)
        self.assertFalse(base.contains("33330"))
        self.assertIsInstance(merged, Blacklist)


if __name__ == "__main__":
    unittest.main()
