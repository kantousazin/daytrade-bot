import unittest
from decimal import Decimal

from daytrade_bot.subuniverse_selector import select_preopen_subuniverse


class TestPreopenSubuniverseSelector(unittest.TestCase):
    def test_caps_in_ranked_order_without_resorting(self):
        # 退行: set化・コード順ソート・上限漏れでPiT上位45銘柄が変わると赤
        ranked = [f"C{i:02d}" for i in range(49, -1, -1)]
        result = select_preopen_subuniverse(
            ranked, {code: Decimal("1000") for code in ranked}, Decimal("1500"))
        self.assertEqual(result.new_codes, tuple(ranked[:45]))
        self.assertEqual(result.capped_out, tuple(ranked[45:]))
        self.assertEqual(result.registered, tuple(ranked[:45]))

    def test_carryover_is_close_only_first_and_consumes_slots(self):
        # 退行: Pmax超・ランキング下位の持ち越しが落ちる/新規枠を消費しないと赤
        ranked = [f"C{i:02d}" for i in range(50)]
        closes = {code: Decimal("1000") for code in ranked}
        closes["C49"] = Decimal("9999")
        result = select_preopen_subuniverse(
            ranked, closes, Decimal("1500"), carryover_codes=("C49", "OUTSIDE"))
        self.assertEqual(result.close_only, ("C49", "OUTSIDE"))
        self.assertEqual(result.new_codes, tuple(ranked[:43]))
        self.assertEqual(len(result.registered), 45)
        self.assertNotIn("C49", result.eligible_before_cap)

    def test_missing_and_above_pmax_are_separated_before_cap(self):
        # 退行: 終値欠落を適格扱いしたりPmax境界を除外したりすると赤
        result = select_preopen_subuniverse(
            ("MISSING", "NONE", "HIGH", "EDGE", "OK"),
            {"NONE": None, "HIGH": Decimal("1500.01"),
             "EDGE": Decimal("1500"), "OK": Decimal("1")},
            Decimal("1500"))
        self.assertEqual(result.new_codes, ("EDGE", "OK"))
        self.assertEqual(result.pmax_missing_close, ("MISSING", "NONE"))
        self.assertEqual(result.pmax_excluded, ("HIGH",))

    def test_invalid_inputs_fail_closed(self):
        # 退行: 重複・文字列・float終値・持ち越し46件を黙って受理すると赤
        cases = [
            lambda: select_preopen_subuniverse("ABC", {}, Decimal("1")),
            lambda: select_preopen_subuniverse(("A", "A"), {}, Decimal("1")),
            lambda: select_preopen_subuniverse(("A",), {"A": 1.0}, Decimal("2")),
            lambda: select_preopen_subuniverse(
                (), {}, Decimal("1"), carryover_codes=tuple(str(i) for i in range(46))),
            lambda: select_preopen_subuniverse((), {}, Decimal("NaN")),
        ]
        for call in cases:
            with self.subTest(call=call):
                with self.assertRaises(ValueError):
                    call()


if __name__ == "__main__":
    unittest.main()
