"""SP-15 L2: 候補集合ゲート純粋選抜 (sp15_set_gate) のテスト。合成値のみ。
各テストは退行検知を1行で明記する。"""
from __future__ import annotations

import dataclasses
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.sp15_set_gate import (  # noqa: E402
    MemberEval, OverlapInputs, Rg3Inputs, stage2_set_codes)

D = Decimal


def m(h, cid="ORB-E0", fam="ORB", cls="baseline_orb", pf="1.5", **kw):
    return MemberEval(h, cid, fam, cls, kw.pop("eligible", True),
                      None if pf is None else D(pf), **kw)


def run(members, total=4, caps=None, pairs=()):
    if caps is None:
        caps = {x.strategy_family: 2 for x in members}
    return stage2_set_codes(members, remaining_total=total,
                            remaining_by_family=caps,
                            unresolved_reversal_pairs=pairs)


def codes(r):
    return {x.rule_spec_hash: x.codes for x in r.members}


class TestSelection(unittest.TestCase):
    def test_zero_qualified(self):
        # 退行: 資格0件で選抜を捏造する
        r = run([m("a", eligible=False, pf=None)])
        self.assertEqual(r.selected, ())
        self.assertEqual(codes(r)["a"], ("sp15_ineligible_stage2",))

    def test_one_and_two_and_rank(self):
        # 退行: minimax降順・最大2件・3位の枠外コードが崩れる
        r = run([m("a", pf="1.2"), m("b", "ORB-E4", pf="1.9"),
                 m("c", "ORB-W05-E0", "ORB-RANGE-WINDOW",
                   "orb_range_variant", "1.5")])
        self.assertEqual(r.selected, ("b", "c"))
        self.assertEqual(codes(r)["a"], ("sp15_not_selected_rank",))
        self.assertEqual(run([m("a")]).selected, ("a",))

    def test_boundary_tie_fails_closed(self):
        # 退行: 境界同点をハッシュ順で黙って切る
        with self.assertRaises(ValueError):
            run([m("a", pf="1.9"), m("b", "ORB-E4", pf="1.5"),
                 m("c", "ORB-W05-E0", "W", "orb_range_variant", "1.5")])

    def test_tie_inside_selection_is_deterministic(self):
        # 退行: 選抜内の同点まで遮断する／順序が入力順依存になる
        r = run([m("b", "ORB-E4", pf="1.5"), m("a", pf="1.5")])
        self.assertEqual(r.selected, ("a", "b"))

    def test_capacity_block_no_skip(self):
        # 退行: 枠不足候補を飛ばして下位を繰り上げる
        r = run([m("a", pf="1.9"), m("b", "ORB-W05-E0", "W",
                                     "orb_range_variant", "1.5")],
                caps={"ORB": 0, "W": 2})
        self.assertEqual(r.selected, ())
        self.assertEqual(codes(r)["a"], ("sp15_k2_capacity_blocked",))
        self.assertEqual(codes(r)["b"], ("sp15_not_selected_rank",))

    def test_family_capacity_consumed(self):
        # 退行: 系統枠1で同系統2件を選ぶ
        r = run([m("a", pf="1.9"), m("b", "ORB-E4", pf="1.5")],
                caps={"ORB": 1})
        self.assertEqual(r.selected, ("a",))
        self.assertEqual(codes(r)["b"], ("sp15_k2_capacity_blocked",))

    def test_minimax_none_and_diag(self):
        # 退行: minimax未評価を選抜する／診断コードを落とす
        r = run([m("a", pf=None), m("b", "ORB-E4", rank_inversion=True)])
        self.assertEqual(codes(r)["a"], ("sp15_minimax_not_evaluated",))
        self.assertEqual(codes(r)["b"],
                         ("sp15_selected", "sp15_diag_rank_inversion"))

    def test_reversal_only_when_allocation_affected(self):
        # 退行: E0/E4逆転を一律遮断する、または配分影響時も通す
        both = [m("a", pf="1.9"), m("b", "ORB-E4", pf="1.5")]
        self.assertEqual(run(both, pairs=[("a", "b")]).selected, ("a", "b"))
        with self.assertRaises(ValueError):
            run(both, caps={"ORB": 1}, pairs=[("a", "b")])


class TestClassRules(unittest.TestCase):
    def _natr(self, trips=600, cand="0.9", base="0.8"):
        return m("n", "ORB-NATR14-E0", "ORB-NATR14", "filter_derived",
                 "1.9", rg3=Rg3Inputs(trips, 360, 120,
                                      None if cand is None else D(cand),
                                      D(base)))

    def test_rg3_pass_and_failures(self):
        # 退行: RG-3①180／②DSR超／未評価のコード写像が崩れる
        self.assertEqual(run([self._natr()]).selected, ("n",))
        self.assertIn("sp15_rg3_round_trips_failed",
                      codes(run([self._natr(trips=300)]))["n"])
        self.assertIn("sp15_rg3_dsr_failed",
                      codes(run([self._natr(cand="0.8")]))["n"])
        self.assertIn("sp15_rg3_not_evaluated",
                      codes(run([self._natr(cand=None)]))["n"])

    def test_overlap_cand1_only(self):
        # 退行: 重複>0.5かつ非重複<=0を通す／CAND3へ適用する
        c1 = m("c", "CAND1-E0", "C1", "nonorb_independent", "1.9",
               overlap=OverlapInputs(D("0.6"), D("0")))
        self.assertEqual(codes(run([c1]))["c"],
                         ("sp15_nonorb_overlap_skip",))
        c3 = m("d", "CAND3-E0", "C3", "nonorb_independent", "1.9")
        self.assertEqual(run([c3]).selected, ("d",))
        with self.assertRaises(ValueError):
            run([dataclasses.replace(
                c3, overlap=OverlapInputs(D("0.6"), D("0")))])

    def test_missing_or_extra_inputs_fail_closed(self):
        # 退行: 分類別入力の欠落・余分を黙って無視する
        with self.assertRaises(ValueError):
            run([m("n", "ORB-NATR14-E0", "ORB-NATR14", "filter_derived")])
        with self.assertRaises(ValueError):
            run([m("a", rg3=Rg3Inputs(1, 1, 1, D("0.9"), D("0.1")))])


class TestValidation(unittest.TestCase):
    def test_duplicates_and_ineligible_values(self):
        # 退行: ハッシュ重複・同ID completed複数・資格なし数値を通す
        for members in ([m("a"), m("a", "ORB-E4")],
                        [m("a"), m("b")],
                        [m("a", eligible=False)]):
            with self.assertRaises(ValueError):
                run(members)

    def test_bad_capacity_and_class(self):
        # 退行: 負の枠・枠欠落・未知分類を通す
        with self.assertRaises(ValueError):
            run([m("a")], total=-1)
        with self.assertRaises(ValueError):
            run([m("a")], caps={})
        with self.assertRaises(ValueError):
            run([m("a", cls="imp1")])

    def test_result_has_no_numbers(self):
        # 退行: 戻り値へPF等の数値が漏れる
        r = run([m("a"), m("b", "ORB-E4", pf="1.2")])

        def walk(v):
            self.assertNotIsInstance(v, (int, float, Decimal))
            if dataclasses.is_dataclass(v):
                [walk(getattr(v, f.name)) for f in dataclasses.fields(v)]
            elif isinstance(v, (tuple, list)):
                [walk(x) for x in v]
        walk(r)


if __name__ == "__main__":
    unittest.main()
