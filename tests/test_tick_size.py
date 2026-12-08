"""JPX公式呼値テーブルのテスト。各テスト冒頭が「どの退行で赤になるか」。"""
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.config import is_topix500_scale_category, tick_size


class TestTickSize(unittest.TestCase):
    """JPX公式呼値テーブルおよび TOPIX500 ScaleCat 判定のユニットテスト。"""

    # (上限値[以下], TOPIX500呼値, その他呼値) の公式表期待値
    EXPECTED_BRACKETS: tuple[tuple[Decimal, Decimal, Decimal], ...] = (
        (Decimal("1000"), Decimal("0.1"), Decimal("1")),
        (Decimal("3000"), Decimal("0.5"), Decimal("1")),
        (Decimal("5000"), Decimal("1"), Decimal("5")),
        (Decimal("10000"), Decimal("1"), Decimal("10")),
        (Decimal("30000"), Decimal("5"), Decimal("10")),
        (Decimal("50000"), Decimal("10"), Decimal("50")),
        (Decimal("100000"), Decimal("10"), Decimal("100")),
        (Decimal("300000"), Decimal("50"), Decimal("100")),
        (Decimal("500000"), Decimal("100"), Decimal("500")),
        (Decimal("1000000"), Decimal("100"), Decimal("1000")),
        (Decimal("3000000"), Decimal("500"), Decimal("1000")),
        (Decimal("5000000"), Decimal("1000"), Decimal("5000")),
        (Decimal("10000000"), Decimal("1000"), Decimal("10000")),
        (Decimal("30000000"), Decimal("5000"), Decimal("10000")),
        (Decimal("50000000"), Decimal("10000"), Decimal("50000")),
    )
    OVER_50M_TOPIX500 = Decimal("10000")
    OVER_50M_OTHER = Decimal("100000")

    def test_topix500_all_brackets_upper_boundaries(self) -> None:
        # 退行検知: TOPIX500表の各価格帯の呼値誤り、または「以下(<=)」が「未満(<)」へ変わった場合に赤になる
        for upper, expected_topix500, _ in self.EXPECTED_BRACKETS:
            with self.subTest(price=upper):
                actual = tick_size(upper, is_topix500=True)
                self.assertIsInstance(actual, Decimal)
                self.assertEqual(actual, expected_topix500)

    def test_other_all_brackets_upper_boundaries(self) -> None:
        # 退行検知: その他銘柄表の各価格帯の呼値誤り、または「以下(<=)」が「未満(<)」へ変わった場合に赤になる
        for upper, _, expected_other in self.EXPECTED_BRACKETS:
            with self.subTest(price=upper):
                actual = tick_size(upper, is_topix500=False)
                self.assertIsInstance(actual, Decimal)
                self.assertEqual(actual, expected_other)

    def test_topix500_all_brackets_just_above_boundaries_and_representatives(self) -> None:
        # 退行検知: TOPIX500表で境界直上(例: 1000.1, 3000.1, 50000000.1)が次価格帯へ遷移しない、または中間価格の判定が崩れた場合に赤になる
        self.assertEqual(tick_size(Decimal("0.1"), is_topix500=True), Decimal("0.1"))
        self.assertEqual(tick_size(Decimal("500"), is_topix500=True), Decimal("0.1"))

        for idx, (upper, _, _) in enumerate(self.EXPECTED_BRACKETS):
            next_price = upper + Decimal("0.1")
            expected = (
                self.EXPECTED_BRACKETS[idx + 1][1]
                if idx + 1 < len(self.EXPECTED_BRACKETS)
                else self.OVER_50M_TOPIX500
            )
            with self.subTest(price=next_price):
                self.assertEqual(tick_size(next_price, is_topix500=True), expected)

        # 50,000,000円超の代表値
        self.assertEqual(tick_size(Decimal("50000001"), is_topix500=True), self.OVER_50M_TOPIX500)
        self.assertEqual(tick_size(Decimal("100000000"), is_topix500=True), self.OVER_50M_TOPIX500)

    def test_other_all_brackets_just_above_boundaries_and_representatives(self) -> None:
        # 退行検知: その他銘柄表で境界直上が次価格帯へ遷移しない、または50,000,000円超の100,000円返却が壊れた場合に赤になる
        self.assertEqual(tick_size(Decimal("1"), is_topix500=False), Decimal("1"))
        self.assertEqual(tick_size(Decimal("500"), is_topix500=False), Decimal("1"))

        for idx, (upper, _, _) in enumerate(self.EXPECTED_BRACKETS):
            next_price = upper + Decimal("0.1")
            expected = (
                self.EXPECTED_BRACKETS[idx + 1][2]
                if idx + 1 < len(self.EXPECTED_BRACKETS)
                else self.OVER_50M_OTHER
            )
            with self.subTest(price=next_price):
                self.assertEqual(tick_size(next_price, is_topix500=False), expected)

        # 50,000,000円超の代表値
        self.assertEqual(tick_size(Decimal("50000001"), is_topix500=False), self.OVER_50M_OTHER)
        self.assertEqual(tick_size(Decimal("100000000"), is_topix500=False), self.OVER_50M_OTHER)

    def test_default_argument_matches_other_table_and_keyword_only(self) -> None:
        # 退行検知: 位置引数1つの後方互換呼び出しが「その他の銘柄」からズレた場合、または is_topix500 が位置引数化された場合に赤になる
        sample_prices = (
            Decimal("1000"),
            Decimal("1000.1"),
            Decimal("3000"),
            Decimal("5000"),
            Decimal("50000"),
            Decimal("50000000"),
            Decimal("50000001"),
        )
        for price in sample_prices:
            with self.subTest(price=price):
                self.assertEqual(tick_size(price), tick_size(price, is_topix500=False))

        with self.assertRaises(TypeError):
            tick_size(Decimal("1000"), True)  # type: ignore[misc]

    def test_decimal_precision_exact_values(self) -> None:
        # 退行検知: float経由のDecimal生成などで 0.1 / 0.5 に浮動小数点誤差が混入した場合に赤になる
        self.assertEqual(str(tick_size(Decimal("1000"), is_topix500=True)), "0.1")
        self.assertEqual(str(tick_size(Decimal("3000"), is_topix500=True)), "0.5")

    def test_invalid_prices_raise_value_error(self) -> None:
        # 退行検知: 0以下または非有限値(NaN/Infinity)に対して ValueError を送出せず呼値を返してしまった場合に赤になる
        invalid_prices = (
            Decimal("0"),
            Decimal("-0.0"),
            Decimal("-0.1"),
            Decimal("-1"),
            Decimal("-1000"),
            Decimal("NaN"),
            Decimal("Infinity"),
            Decimal("-Infinity"),
        )
        for price in invalid_prices:
            for is_topix500 in (False, True):
                with self.subTest(price=price, is_topix500=is_topix500):
                    with self.assertRaises(ValueError):
                        tick_size(price, is_topix500=is_topix500)

    def test_is_topix500_scale_category(self) -> None:
        # 退行検知: TOPIX500該当3カテゴリの取りこぼし、または None・Small系・未知文字列を誤って True 判定した場合に赤になる
        for cat in ("TOPIX Core30", "TOPIX Large70", "TOPIX Mid400"):
            with self.subTest(scale_cat=cat):
                self.assertTrue(is_topix500_scale_category(cat))

        for cat in (
            None,
            "",
            "-",
            "TOPIX Small 1",
            "TOPIX Small 2",
            "TOPIX500",
            "topix core30",
            " TOPIX Core30 ",
        ):
            with self.subTest(scale_cat=cat):
                self.assertFalse(is_topix500_scale_category(cat))


if __name__ == "__main__":
    unittest.main()
