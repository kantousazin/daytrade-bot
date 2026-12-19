"""PLM-3: price_limit_guard の誤前提コメント修正の固定と判定不変の確認。

退行検知: docstring が再び「常に保守側」式の単純化へ戻ること、コメント
修正に紛れて計算式・1R境界が変わることを検出する。
"""
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import price_limit_guard as g


class TestPlm3GuardComment(unittest.TestCase):
    def test_docstring_states_limits_not_always_conservative(self):
        doc = g.__doc__ or ""
        # 下限拡大の存在が明記されていること
        self.assertIn("下限拡大の存在", doc)
        # 基準値段が前日終値より低い日のガード漏れが明記されていること
        self.assertIn("基準値段が前日終値より低い日", doc)
        self.assertIn("ガード漏れ", doc)
        # 真の上限が高い日の見送りバイアスが明記されていること
        self.assertIn("見送りバイアス", doc)
        self.assertIn("真の上限が高い日", doc)
        # 旧来の単純化 (拡大は広がる方向のみで保守側) が残っていないこと
        self.assertNotIn("拡大は上限が広がる方向のみで", doc)

    def test_guard_io_unchanged_at_1r_boundary(self):
        # prev_close=1000 -> 標準値幅300 -> 上限1300。残余==R は通過、
        # 残余<R は棄却という既存境界がコメント修正後も不変であること。
        ok = g.evaluate_entry(Decimal("1000"), Decimal("1200"), Decimal("1100"))
        self.assertTrue(ok.allowed)
        self.assertEqual(ok.remaining, Decimal("100"))
        self.assertEqual(ok.risk_r, Decimal("100"))
        ng = g.evaluate_entry(Decimal("1000"), Decimal("1201"), Decimal("1100"))
        self.assertFalse(ng.allowed)
        self.assertEqual(ng.reason, "insufficient_remaining_limit_width")

    def test_table_values_unchanged(self):
        self.assertEqual(g.daily_price_limit(Decimal("999")), Decimal("150"))
        self.assertEqual(g.daily_price_limit(Decimal("1000")), Decimal("300"))
        self.assertEqual(g.upper_limit(Decimal("1000")), Decimal("1300"))
        self.assertEqual(g.lower_limit(Decimal("1000")), Decimal("700"))


if __name__ == "__main__":
    unittest.main()
