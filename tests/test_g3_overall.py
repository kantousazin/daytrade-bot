import sys, unittest
from dataclasses import fields, replace
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.g3_early_withdrawal import G3EarlyWithdrawalVerdict
from daytrade_bot.g3_overall import G3OverallVerdict, evaluate_g3_overall
from daytrade_bot.g3_section_a import G3SectionAVerdict
from daytrade_bot.g3_section_b import G3SectionBVerdict
from daytrade_bot.g3_section_c import G3SectionCVerdict

D = Decimal

def a(passed=True, reasons=(), days=40, trips=100):
    return G3SectionAVerdict(passed, reasons, days, trips, D("10000"), "7203",
                             D("8000"), (), D("7000"), 12)

def b(passed=True, reasons=(), trips=100):
    return G3SectionBVerdict(passed, reasons, trips, D("100"), D("50"),
                             D("80"), D("1.5"), D("1000"), D("500"),
                             D("0.55"), D("0.2"), D("20"))

def c(passed=True, reasons=(), days=40, trips=100):
    return G3SectionCVerdict(passed, reasons, (), False, (), False, (), (),
                             None, (), (), trips, days, trips)

def early(action="continue", reasons=()):
    return G3EarlyWithdrawalVerdict(action, reasons, True, D("10000"))


class TestG3Overall(unittest.TestCase):
    def test_all_pass(self):
        # A〜C合格＋早期撤退非抵触でだけ合格になることの退行検知
        v = evaluate_g3_overall(a(), b(), c(), [early(), early()])
        self.assertTrue(v.passed); self.assertEqual(v.reasons, ())
        self.assertEqual((v.operating_days, v.round_trips, v.early_verdict_count), (40, 100, 2))
        self.assertFalse(v.terminal)

    def test_each_section_blocks(self):
        # 1節でも不合格なら総合合格にしないことの退行検知
        for args, code in (((a(False, ("x",)), b(), c()), "section_a_not_passed"),
                           ((a(), b(False, ("y",)), c()), "section_b_not_passed"),
                           ((a(), b(), c(False, ("z",))), "section_c_not_passed")):
            v = evaluate_g3_overall(*args, [early()])
            self.assertFalse(v.passed); self.assertEqual(v.reasons, (code,))

    def test_all_blockers_and_reasons_preserved(self):
        # 最初の不合格で打ち切らず全ブロッカーと各節理由を残すことの退行検知
        v = evaluate_g3_overall(a(False, ("a1",)), b(False, ("b1",)),
                                c(False, ("c1",)),
                                [early("stop_phase2", ("e1",))])
        self.assertEqual(v.reasons, ("section_a_not_passed", "section_b_not_passed",
                                     "section_c_not_passed", "early_withdrawal_stop_phase2"))
        self.assertEqual((v.section_a_reasons, v.section_b_reasons,
                          v.section_c_reasons, v.early_withdrawal_reasons),
                         (("a1",), ("b1",), ("c1",), ("e1",)))

    def test_terminal_anywhere_blocks(self):
        # 期間途中の終了判定を末尾の continue で上書きしないことの退行検知
        v = evaluate_g3_overall(a(), b(), c(),
                                [early(), early("stop_phase2"), early()])
        self.assertFalse(v.passed); self.assertTrue(v.terminal)

    def test_period_stop_fails_closed(self):
        # 未明文化の日次／月次停止を寛容に合格させないことの退行検知
        for action in ("stop_new_entries_day", "stop_new_entries_month"):
            v = evaluate_g3_overall(a(), b(), c(), [early(action)])
            self.assertFalse(v.passed); self.assertFalse(v.terminal)
            self.assertEqual(v.reasons, ("early_withdrawal_period_stop_unresolved",))

    def test_inconsistent_evidence_rejected(self):
        # 別期間の判定取り違え（往復数・営業日数の不一致）を遮断することの退行検知
        with self.assertRaises(ValueError):
            evaluate_g3_overall(a(), b(trips=99), c(), [early()])
        with self.assertRaises(ValueError):
            evaluate_g3_overall(a(), b(), c(trips=99), [early()])
        with self.assertRaises(ValueError):
            evaluate_g3_overall(a(), b(), c(days=39), [early()])

    def test_empty_and_wrong_types_rejected(self):
        # 早期撤退証拠なし・型取り違え・未知アクションを通さないことの退行検知
        with self.assertRaises(ValueError):
            evaluate_g3_overall(a(), b(), c(), [])
        with self.assertRaises(ValueError):
            evaluate_g3_overall(b(), b(), c(), [early()])
        with self.assertRaises(ValueError):
            evaluate_g3_overall(a(), b(), c(), [early("resume")])
        with self.assertRaises(ValueError):
            evaluate_g3_overall(replace(a(), passed=1), b(), c(), [early()])

    def test_no_capital_fields(self):
        # 未決定のフェーズ3資金額・枠を出力しないことの退行検知
        names = {f.name for f in fields(G3OverallVerdict)}
        self.assertFalse(any(k in n for n in names
                             for k in ("capital", "c3", "limit", "yen")))


if __name__ == "__main__":
    unittest.main()
