import ast
import hashlib
import unittest
from decimal import Decimal
from pathlib import Path

from daytrade_bot import ucap2_mother_set as ucap2
from daytrade_bot.subuniverse_selector import (
    MAX_SUBUNIVERSE_SYMBOLS,
    SubuniverseSelection,
    select_preopen_subuniverse,
)
from daytrade_bot.ucap2_mother_set import (
    assert_within_mother,
    mother_codes,
    mother_digest,
    validate_control_picks,
)

PMAX = Decimal("1500")
SRC_DIR = Path(__file__).resolve().parents[1] / "src" / "daytrade_bot"


def _codes(n, start=1300):
    # 合成コード（形式 [0-9A-Z]{4}0）。並びはコード順と逆にして再ソート退行を検出可能にする。
    return [f"{start + i:04d}0" for i in range(n)][::-1]


def _select(ranked, closes=None, carryover=()):
    if closes is None:
        closes = {code: Decimal("1000") for code in ranked}
    return select_preopen_subuniverse(ranked, closes, PMAX, carryover_codes=carryover)


def _sel(**fields):
    base = dict(close_only=(), new_codes=(), eligible_before_cap=(), capped_out=(),
                pmax_missing_close=(), pmax_excluded=())
    base.update(fields)
    return SubuniverseSelection(**base)


class TestMotherCodes(unittest.TestCase):
    def test_cap_constant_matches_ucap1(self):
        # 退行: 複製した45上限が UCAP-1 確定値とずれると赤
        self.assertEqual(ucap2._REGISTRATION_CAP, MAX_SUBUNIVERSE_SYMBOLS)

    def test_mother_is_first_45_in_pit_order(self):
        # 退行: 再ソート・上限漏れ・46位以降の混入で母集合が PiT 先頭45件とずれると赤
        ranked = _codes(48)
        sel = _select(ranked)
        mother = mother_codes(sel)
        self.assertEqual(mother, tuple(ranked[:45]))
        for code in ranked[45:]:
            self.assertNotIn(code, mother)
        self.assertEqual(sel.capped_out, tuple(ranked[45:]))

    def test_close_only_excluded_and_consumes_slots(self):
        # 退行: 母集合に close_only を含めたり持ち越し分の枠消費を無視すると赤
        ranked = _codes(48)
        carry = (ranked[0], ranked[5])
        sel = _select(ranked, carryover=carry)
        mother = mother_codes(sel)
        for code in carry:
            self.assertNotIn(code, mother)
        self.assertEqual(len(mother), 45 - len(carry))
        expected = tuple(c for c in ranked if c not in carry)[:43]
        self.assertEqual(mother, expected)

    def test_carryover_two_plus_48_eligible_passes(self):
        # 退行: 持ち越しが枠を消費する正当な形（new 43・capped 5）を誤拒否すると赤
        ranked = _codes(48)
        sel = _select(ranked, carryover=("99900", "99910"))
        self.assertEqual(len(sel.new_codes), 43)
        self.assertEqual(len(sel.capped_out), 5)
        self.assertEqual(mother_codes(sel), tuple(ranked[:43]))

    def test_rejects_non_selection_types(self):
        # 退行: サブクラス・別型・None を母集合として受理すると赤
        class Sub(SubuniverseSelection):
            pass

        sub = Sub((), (), (), (), (), ())
        for bad in (None, sub, {"new_codes": ()}, ("10000",)):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    mother_codes(bad)

    def test_rejects_inconsistent_selections(self):
        # 退行: 手作りの不整合 selection を fail-closed で拒否しないと赤
        a, b, c = "10000", "10010", "10020"
        many = _codes(46)
        cases = {
            "eligible_order": _sel(new_codes=(a, b), eligible_before_cap=(b, a)),
            "registered_46": _sel(close_only=(many[0],), new_codes=tuple(many[1:46]),
                                  eligible_before_cap=tuple(many[1:46])),
            "capped_but_under_45": _sel(new_codes=(a, b), capped_out=(c,),
                                        eligible_before_cap=(a, b, c)),
            "dup_in_field": _sel(new_codes=(a, a), eligible_before_cap=(a, a)),
            "list_field": _sel(new_codes=[a], eligible_before_cap=(a,)),
            "close_only_overlap": _sel(close_only=(a,), new_codes=(a,),
                                       eligible_before_cap=(a,)),
            "bad_format": _sel(new_codes=("1001",), eligible_before_cap=("1001",)),
            "bad_format_aux": _sel(pmax_excluded=("abcd0",)),
        }
        for name, sel in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    mother_codes(sel)


class TestMotherDigest(unittest.TestCase):
    def test_digest_stable_and_order_sensitive(self):
        # 退行: digest が順序非依存（ソート・集合化）になったり非決定的になると赤
        ranked = _codes(10)
        d1 = mother_digest(_select(ranked))
        d2 = mother_digest(_select(list(ranked)))
        self.assertEqual(d1, d2)
        self.assertRegex(d1, r"\A[0-9a-f]{64}\Z")
        self.assertEqual(
            d1, hashlib.sha256("\n".join(ranked).encode("utf-8")).hexdigest())
        swapped = [ranked[1], ranked[0]] + ranked[2:]
        self.assertNotEqual(d1, mother_digest(_select(swapped)))

    def test_digest_validates_selection(self):
        # 退行: digest が不整合 selection を検証せずに指紋化すると赤
        with self.assertRaises(ValueError):
            mother_digest(_sel(new_codes=("10000",), eligible_before_cap=()))


class TestAssertWithinMother(unittest.TestCase):
    def setUp(self):
        ranked = _codes(48)
        closes = {code: Decimal("1000") for code in ranked}
        self.missing = "88800"
        self.excluded = "88810"
        closes[self.excluded] = Decimal("9999")
        self.carry = "99900"
        self.ranked = ranked
        self.sel = _select([self.missing, self.excluded] + ranked, closes,
                           carryover=(self.carry,))
        self.mother = mother_codes(self.sel)

    def test_passes_and_keeps_input_order(self):
        # 退行: 通過時に並べ替え・型変換漏れ（tuple 以外）をすると赤
        picked = [self.mother[10], self.mother[0], self.mother[3]]
        out = assert_within_mother(iter(picked), self.sel, purpose="baseline")
        self.assertEqual(out, tuple(picked))
        self.assertIs(type(out), tuple)

    def test_empty_passes_but_selection_still_validated(self):
        # 退行: 空列で母集合検証を省略したり空列を誤拒否すると赤
        self.assertEqual(assert_within_mother((), self.sel, purpose="p"), ())
        with self.assertRaises(ValueError):
            assert_within_mother((), _sel(new_codes=["10000"]), purpose="p")

    def test_rejects_codes_outside_mother(self):
        # 退行: capped_out・close_only・欠落欄のコードを母集合内として通すと赤
        self.assertEqual(self.sel.pmax_missing_close, (self.missing,))
        self.assertEqual(self.sel.pmax_excluded, (self.excluded,))
        outsiders = {
            "capped_out": self.sel.capped_out[0],
            "close_only": self.carry,
            "pmax_missing_close": self.missing,
            "pmax_excluded": self.excluded,
        }
        for name, code in outsiders.items():
            with self.subTest(field=name):
                with self.assertRaises(ValueError) as ctx:
                    assert_within_mother((self.mother[0], code), self.sel,
                                         purpose="stratify")
                self.assertIn("stratify", str(ctx.exception))
                self.assertIn(code, str(ctx.exception))

    def test_rejects_bad_inputs(self):
        # 退行: 重複・不正形式・文字列/bytes・非反復・空/非str purpose を受理すると赤
        m0 = self.mother[0]
        cases = {
            "dup": lambda: assert_within_mother((m0, m0), self.sel, purpose="p"),
            "bad_format": lambda: assert_within_mother(("1300",), self.sel, purpose="p"),
            "lowercase": lambda: assert_within_mother(("abcd0",), self.sel, purpose="p"),
            "str_input": lambda: assert_within_mother(m0, self.sel, purpose="p"),
            "bytes_input": lambda: assert_within_mother(m0.encode(), self.sel, purpose="p"),
            "non_iterable": lambda: assert_within_mother(13000, self.sel, purpose="p"),
            "non_str_elem": lambda: assert_within_mother((13000,), self.sel, purpose="p"),
            "empty_purpose": lambda: assert_within_mother((m0,), self.sel, purpose=""),
            "none_purpose": lambda: assert_within_mother((m0,), self.sel, purpose=None),
        }
        for name, call in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    call()


class TestValidateControlPicks(unittest.TestCase):
    def setUp(self):
        self.sel = _select(_codes(48))
        self.mother = mother_codes(self.sel)

    def test_counts_all_and_allows_repeats(self):
        # 退行: 異なる反復・異なる時刻での同一置換先を重複として誤拒否したり件数を誤ると赤
        m = self.mother
        picks = [
            [m[0], m[1], m[0]],  # 同一反復内・異なる時刻の再出現
            (m[0], m[44]),       # 別反復での再出現と45位の境界
            [],
        ]
        self.assertEqual(validate_control_picks(picks, self.sel), 5)

    def test_one_capped_out_rejects_all(self):
        # 退行: 46位以降の capped_out が1件混ざっても全体を拒否しないと赤
        m = self.mother
        picks = [[m[0], m[1]], [m[2], self.sel.capped_out[0]], [m[3]]]
        with self.assertRaises(ValueError) as ctx:
            validate_control_picks(picks, self.sel)
        self.assertIn(self.sel.capped_out[0], str(ctx.exception))

    def test_empty_returns_zero(self):
        # 退行: 空入力で件数を捏造したり誤拒否すると赤
        self.assertEqual(validate_control_picks([], self.sel), 0)
        self.assertEqual(validate_control_picks([[], ()], self.sel), 0)

    def test_rejects_bad_types(self):
        # 退行: 文字列・非反復・列でない要素・不正形式・不整合 selection を受理すると赤
        m0 = self.mother[0]
        cases = {
            "str_picks": lambda: validate_control_picks(m0, self.sel),
            "non_iterable": lambda: validate_control_picks(5, self.sel),
            "str_iteration": lambda: validate_control_picks([m0], self.sel),
            "int_iteration": lambda: validate_control_picks([5], self.sel),
            "bad_code": lambda: validate_control_picks([["1300"]], self.sel),
            "bad_selection": lambda: validate_control_picks([], None),
        }
        for name, call in cases.items():
            with self.subTest(case=name):
                with self.assertRaises(ValueError):
                    call()


def _imported_modules(path):
    tree = ast.parse(path.read_text(encoding="utf-8"))
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.extend((alias.name, None) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            found.extend((node.module or "", alias.name) for alias in node.names)
    return found


class TestNotWired(unittest.TestCase):
    def test_existing_consumers_do_not_import_module(self):
        # 退行: 本ステップの範囲外で既存部品へ配線（import）すると赤
        for stem in ("replay", "desk_forward_test", "v1_control",
                     "v2_stratification", "s1_supplement"):
            path = SRC_DIR / f"{stem}.py"
            with self.subTest(module=stem):
                self.assertTrue(path.is_file())
                for module, name in _imported_modules(path):
                    self.assertNotIn("ucap2_mother_set", module)
                    self.assertNotEqual(name, "ucap2_mother_set")

    def test_module_imports_only_selection_and_stdlib(self):
        # 退行: 許可外（selector の他シンボルや第三者・自作モジュール）を import すると赤
        import sys
        for module, name in _imported_modules(SRC_DIR / "ucap2_mother_set.py"):
            with self.subTest(module=module, name=name):
                if module == "subuniverse_selector":
                    self.assertEqual(name, "SubuniverseSelection")
                else:
                    self.assertIn(module.split(".")[0], sys.stdlib_module_names)


if __name__ == "__main__":
    unittest.main()
