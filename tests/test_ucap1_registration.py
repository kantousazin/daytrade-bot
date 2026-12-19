"""UCAP-1 実運用登録入力への共有テスト（合成データのみ）。各テストに退行条件を明記する。"""
from __future__ import annotations

import inspect
import sys
import unittest
from dataclasses import replace
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import FALLBACK_CODES, Blacklist
from daytrade_bot.preg2_registration import (
    StartupRegistration, startup_registration_from_selection,
)
from daytrade_bot.subuniverse_selector import (
    SubuniverseSelection, select_preopen_subuniverse,
)

BL = Blacklist(codes=FALLBACK_CODES, source="fallback")
PMAX = Decimal("1250")
# ランキング順＝コード降順。sorted() するとランキング順と食い違う並び。
RANKED = tuple(f"{8999 - i}0" for i in range(48))


def closes(codes, value="1000"):
    return {c: Decimal(value) for c in codes}


def four(codes):
    return tuple(c[:4] for c in codes)


def base(**kw):
    fields = dict(close_only=(), new_codes=("72030", "67580"),
                  eligible_before_cap=("72030", "67580"), capped_out=(),
                  pmax_missing_close=(), pmax_excluded=())
    fields.update(kw)
    return SubuniverseSelection(**fields)


def entry(selection):
    return startup_registration_from_selection(selection, BL)


class TestUcap1RegistrationOrder(unittest.TestCase):
    def test_targets_follow_selection_order_and_exclude_46th(self):
        # 退行: 入口が登録順を再ソートする／46位以降を登録すると赤
        sel = select_preopen_subuniverse(RANKED, closes(RANKED), PMAX)
        targets = entry(sel).targets
        self.assertEqual(targets, four(sel.registered))
        self.assertEqual(targets, four(RANKED[:45]))
        self.assertNotEqual(targets, tuple(sorted(targets)))
        for code in four(RANKED[45:]):
            self.assertNotIn(code, targets)

    def test_close_only_first_and_consumes_slots(self):
        # 退行: close_only が先頭から外れる（sorted化含む）／枠を消費せず46件以上になると赤
        out_of_rank, low_rank = "95000", RANKED[47]
        prev = closes(RANKED); prev[low_rank] = Decimal("2000")  # Pmax 超過の持ち越し
        sel = select_preopen_subuniverse(RANKED, prev, PMAX,
                                         carryover_codes=(out_of_rank, low_rank))
        targets = entry(sel).targets
        self.assertEqual(targets[:2], ("9500", "8952"))
        self.assertEqual(targets[2:], four(RANKED[:43]))
        self.assertEqual(len(targets), 45)
        self.assertNotIn(RANKED[43][:4], targets)
        self.assertNotEqual(targets, tuple(sorted(targets)))

    def test_missing_close_pmax_excluded_capped_not_registered(self):
        # 退行: 終値欠落・Pmax超過・capped_out のいずれかが登録へ漏れると赤
        prev = closes(RANKED)
        del prev[RANKED[1]]
        prev[RANKED[2]] = Decimal("1300")
        sel = select_preopen_subuniverse(RANKED, prev, PMAX)
        self.assertEqual(sel.pmax_missing_close, (RANKED[1],))
        self.assertEqual(sel.pmax_excluded, (RANKED[2],))
        self.assertTrue(sel.capped_out)
        targets = entry(sel).targets
        for code in sel.pmax_missing_close + sel.pmax_excluded + sel.capped_out:
            self.assertNotIn(code[:4], targets)
        self.assertEqual(targets, four(sel.new_codes))

    def test_entry_takes_no_intraday_inputs(self):
        # 退行: 入口に当日バー・当日価格・再ランキング用の引数が足されると赤
        params = tuple(inspect.signature(startup_registration_from_selection).parameters)
        self.assertEqual(params, ("selection", "blacklist"))


class TestUcap1RegistrationFormat(unittest.TestCase):
    def test_valid_base_accepted(self):
        # 退行: 正しい5文字selectionまで拒否すると赤（以下の拒否テストの前提）
        self.assertEqual(entry(base()).targets, ("7203", "6758"))

    def test_non_jquants_codes_rejected(self):
        # 退行: 4文字・末尾非0・小文字・6文字・改行付き・非strを5文字境界で通すと赤
        for bad in (("7203", "6758"), ("72031", "67580"), ("299a0", "67580"),
                    ("720300", "67580"), ("72030\n", "67580"), (72030, "67580")):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                entry(base(new_codes=bad, eligible_before_cap=bad))

    def test_bad_code_in_unregistered_field_rejected(self):
        # 退行: 登録しない欄（除外・capped）のコード形式検証を省くと赤
        for name in ("pmax_missing_close", "pmax_excluded", "close_only"):
            with self.subTest(field=name), self.assertRaises(ValueError):
                entry(base(**{name: ("8001",)}))

    def test_list_field_rejected(self):
        # 退行: tuple 以外（list）の欄を受け入れると赤
        for name, value in (("new_codes", ["72030", "67580"]),
                            ("eligible_before_cap", ["72030", "67580"]),
                            ("pmax_excluded", []), ("close_only", [])):
            with self.subTest(field=name), self.assertRaises(ValueError):
                entry(base(**{name: value}))

    def test_non_selection_rejected(self):
        # 退行: SubuniverseSelection 以外（4文字列・同名属性の別型）を入口に通すと赤
        class Fake:
            close_only = (); new_codes = ("72030",); eligible_before_cap = ("72030",)
            capped_out = (); pmax_missing_close = (); pmax_excluded = ()
            registered = ("72030",)
        for bad in (("7203", "6758"), ("72030",), {"new_codes": ("72030",)},
                    Fake(), None):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                entry(bad)


class TestUcap1RegistrationConsistency(unittest.TestCase):
    def test_handmade_inconsistencies_rejected(self):
        # 退行: 手作り selection の欄間不整合（加算・順序・重複・枠）を通すと赤
        many = tuple(f"{1000 + i}0" for i in range(46))
        cases = {
            "eligible_not_new_plus_capped": base(eligible_before_cap=("72030",)),
            "eligible_order_differs": base(eligible_before_cap=("67580", "72030")),
            "close_only_overlaps_eligible": base(close_only=("72030",)),
            "missing_overlaps_excluded": base(pmax_missing_close=("80010",),
                                              pmax_excluded=("80010",)),
            "excluded_overlaps_eligible": base(pmax_excluded=("67580",)),
            "duplicate_within_field": base(pmax_excluded=("80010", "80010")),
            "capped_but_under_45": base(new_codes=("72030",),
                                        capped_out=("67580",)),
            "46_registered": base(new_codes=many, eligible_before_cap=many),
            "46_with_close_only": base(close_only=many[:1], new_codes=many[1:],
                                       eligible_before_cap=many[1:]),
        }
        for name, sel in cases.items():
            with self.subTest(case=name), self.assertRaises(ValueError):
                entry(sel)

    def test_capped_with_exactly_45_accepted(self):
        # 退行: 正しく45枠を埋めた capped_out ありの selection まで拒否すると赤
        many = tuple(f"{1000 + i}0" for i in range(46))
        sel = base(new_codes=many[:45], eligible_before_cap=many,
                   capped_out=many[45:])
        self.assertEqual(entry(sel).targets, four(many[:45]))

    def test_empty_selection_rejected(self):
        # 退行: 登録0件の selection を正常な登録入力として通すと赤
        empty = base(new_codes=(), eligible_before_cap=())
        with self.assertRaises(ValueError):
            entry(empty)

    def test_blacklisted_codes_rejected(self):
        # 退行: 5→4変換後のブラックリスト照合（数字・英字入り）が抜けると赤
        for bad in (("72030", "99840"), ("299A0",)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                entry(base(new_codes=bad, eligible_before_cap=bad))
        with self.assertRaises(ValueError):
            entry(base(close_only=("99840",)))

    def test_blacklist_injection_required(self):
        # 退行: ブラックリスト渡し忘れで入口を素通りすると赤
        with self.assertRaises(ValueError):
            startup_registration_from_selection(base(), None)


class TestUcap1RegistrationFlow(unittest.TestCase):
    def test_entry_flow_ready_with_reordered_observation(self):
        # 退行: 入口経由の登録が状態機械に乗らない／観測順違いで ready にならないと赤
        sel = select_preopen_subuniverse(RANKED, closes(RANKED), PMAX)
        r = entry(sel)
        self.assertIsInstance(r, StartupRegistration)
        r.mark_unregister_all(True)
        r.mark_register(True)
        result = r.verify(tuple(sorted(r.targets)))
        self.assertTrue(result.ready)
        self.assertEqual(result.targets, four(RANKED[:45]))

    def test_direct_construction_preserves_input_order(self):
        # 退行: 直接構築の StartupRegistration が targets を再ソートすると赤
        codes = ("8306", "7203", "6758")
        self.assertEqual(StartupRegistration(codes, BL).targets, codes)


if __name__ == "__main__":
    unittest.main()
