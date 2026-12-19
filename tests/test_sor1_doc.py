"""SOR-1: EV-4 時間優先主張の条件付け (文書のみ・売買ロジック変更なし)。

退行検知: 無条件の「時間優先を保つ／維持する」主張が ev4 docstring に戻ると赤化する。
退行検知: 条件句 (SOR成行の東証直接滞留・非失効が条件) が消えると赤化する。
退行検知: SOR失効時の翌営業日寄前清算フォールバック明記が消えると赤化する。
"""
import unittest
from pathlib import Path

import daytrade_bot.ev4_closing_escalation as ev4


class TestSor1Wording(unittest.TestCase):
    def test_no_unconditional_time_priority_claim(self):
        doc = ev4.__doc__ or ""
        self.assertNotIn("時間優先を保つ", doc)
        self.assertNotIn("時間優先の維持:", doc)

    def test_conditional_phrase_present(self):
        doc = ev4.__doc__ or ""
        self.assertIn("bot起因の取消・再発注による順位放棄をしない", doc)
        self.assertIn("東証直接滞留", doc)
        self.assertIn("非失効", doc)
        self.assertIn("主張しない", doc)

    def test_sor_expiry_fallback_present(self):
        doc = ev4.__doc__ or ""
        self.assertIn("SOR 失効時", doc)
        self.assertIn("翌営業日寄前清算", doc)
        self.assertIn("detect_carryover", doc)


if __name__ == "__main__":
    unittest.main()
