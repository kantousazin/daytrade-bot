"""SOR-2: 公開OpenAPI照合結果 (SOR2_API_SPEC.md) の固定。

退行検知: 執行先フィールド「未提供 (UNAVAILABLE)」の確定が消えると赤化する。
退行検知: 約定価格 double (小数許容) の確定が消えると赤化する。
退行検知: 失効=RecType 7 / 約定=RecType 8 と OrderQty 非ゼロ化注意が消えると赤化する。
"""
import unittest
from pathlib import Path

SPEC = Path(__file__).resolve().parent.parent / "SOR2_API_SPEC.md"


class TestSor2Spec(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = SPEC.read_text(encoding="utf-8")

    def test_venue_unavailable_conclusion_present(self):
        self.assertIn("UNAVAILABLE", self.text)
        self.assertIn("実執行先", self.text)
        self.assertIn("ExchangeID", self.text)

    def test_price_type_double_present(self):
        self.assertIn("double", self.text)
        self.assertIn("704.5", self.text)

    def test_rectype_expiry_and_fill_present(self):
        self.assertIn("RecType=7", self.text)
        self.assertIn("RecType=8", self.text)
        self.assertIn("OrderQty", self.text)
        self.assertIn("ゼロにならない", self.text)

    def test_partial_fill_residual_derivation_present(self):
        self.assertIn("CumQty", self.text)
        self.assertIn("OrderQty", self.text)


if __name__ == "__main__":
    unittest.main()
