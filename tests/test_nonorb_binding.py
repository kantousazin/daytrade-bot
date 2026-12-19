"""SP-19 N1: nonorb_binding (rule_spec_hash -> パラメータ) のテスト。"""
from __future__ import annotations

import unittest
from decimal import Decimal

from daytrade_bot.nonorb_binding import (NonOrbBinding, all_bindings,
                                         binding_for_hash, binding_for_selection)
from daytrade_bot.nonorb_preregistry import NONORB_REGISTRY
from daytrade_bot.session_momentum import SessionMomentumParams
from daytrade_bot.sp15_candidate_classes import candidate_class_table
from daytrade_bot.trial_ledger import compute_rule_spec_hash
from daytrade_bot.vwap_pullback import VwapPullbackParams

IDS = ("CAND1-E0", "CAND1-E4", "CAND3-E0")


def _flip(h: str) -> str:
    c = h[-1]
    return h[:-1] + ("0" if c != "0" else "1")


class TestCounts(unittest.TestCase):
    def test_counts_per_candidate(self):
        # 回帰: CAND1 は ID ごと 9 点、CAND3 は固定 1 点 (DSR planned と一致)
        self.assertEqual(len(all_bindings("CAND1-E0")), 9)
        self.assertEqual(len(all_bindings("CAND1-E4")), 9)
        self.assertEqual(len(all_bindings("CAND3-E0")), 1)

    def test_hashes_match_sp15_table_in_order(self):
        # 回帰: SP-15 凍結分類表の許容ハッシュ集合と同順で一致 (ハッシュ仕様のずれ検知)
        table = candidate_class_table()
        for cid in IDS:
            got = tuple(b.rule_spec_hash for b in all_bindings(cid))
            self.assertEqual(got, tuple(table[cid].rule_spec_hashes))

    def test_all_hashes_distinct(self):
        # 回帰: 全19ハッシュが候補をまたいで重複しない
        hashes = [b.rule_spec_hash for cid in IDS for b in all_bindings(cid)]
        self.assertEqual(len(hashes), 19)
        self.assertEqual(len(set(hashes)), 19)

    def test_cand1_grid_order(self):
        # 回帰: 台帳順 (theta_rvol 外側, m_stop 内側) で列挙
        sel = [b.grid_selection for b in all_bindings("CAND1-E0")]
        expected = [(("theta_rvol", t), ("m_stop", m))
                    for t in ("2.0", "3.0", "4.0") for m in ("1.0", "1.5", "2.0")]
        self.assertEqual(sel, expected)


class TestRoundTrip(unittest.TestCase):
    def test_every_binding_round_trips(self):
        # 回帰: どのハッシュからも同じバインディングが返り、params がグリッド選択と一致
        for cid in IDS:
            for b in all_bindings(cid):
                got = binding_for_hash(cid, b.rule_spec_hash)
                self.assertIsInstance(got, NonOrbBinding)
                self.assertEqual(got, b)
                self.assertEqual(got.candidate_id, cid)
                self.assertEqual(got.spec.candidate_id, cid)

    def test_cand1_params_fields(self):
        # 回帰: CAND1 params は Decimal のグリッド値と固定 L_rvol=20 / N_warm=15
        for cid in ("CAND1-E0", "CAND1-E4"):
            for b in all_bindings(cid):
                p = b.params
                self.assertIsInstance(p, VwapPullbackParams)
                sel = dict(b.grid_selection)
                self.assertEqual(p.candidate_id, cid)
                self.assertIsInstance(p.theta_rvol, Decimal)
                self.assertIsInstance(p.m_stop, Decimal)
                self.assertEqual(p.theta_rvol, Decimal(sel["theta_rvol"]))
                self.assertEqual(p.m_stop, Decimal(sel["m_stop"]))
                self.assertEqual(str(p.theta_rvol), sel["theta_rvol"])
                self.assertEqual(str(p.m_stop), sel["m_stop"])
                self.assertEqual(p.l_rvol, 20)
                self.assertEqual(p.n_warm, 15)

    def test_cand3_params_fields(self):
        # 回帰: CAND3 は固定4値、grid_selection は空
        (b,) = all_bindings("CAND3-E0")
        self.assertEqual(b.grid_selection, ())
        p = b.params
        self.assertIsInstance(p, SessionMomentumParams)
        self.assertEqual(p.theta_min, Decimal("0.015"))
        self.assertEqual(p.theta_max, Decimal("0.060"))
        self.assertEqual(p.window_pm_minutes, 30)
        self.assertEqual(p.k_stop, Decimal("0.50"))


class TestRejects(unittest.TestCase):
    def setUp(self):
        self.h = all_bindings("CAND1-E0")[0].rule_spec_hash

    def test_unknown_candidate(self):
        # 回帰: 未登録候補 (除外済み CAND3-E4 や ORB) は fail-closed
        for cid in ("CAND3-E4", "CAND2-E0", "ORB-E0", "cand1-e0"):
            with self.assertRaises(ValueError):
                all_bindings(cid)
            with self.assertRaises(ValueError):
                binding_for_hash(cid, self.h)

    def test_non_str_inputs(self):
        # 回帰: 非文字列は正規化せず拒否
        for bad in (None, 1, b"CAND1-E0", ("CAND1-E0",)):
            with self.assertRaises(ValueError):
                all_bindings(bad)
            with self.assertRaises(ValueError):
                binding_for_hash(bad, self.h)
        for bad in (None, 1, self.h.encode()):
            with self.assertRaises(ValueError):
                binding_for_hash("CAND1-E0", bad)

    def test_empty_and_whitespace(self):
        # 回帰: 空・前後空白は strip せず拒否
        for bad in ("", " ", " " + self.h, self.h + " ", self.h + "\n"):
            with self.assertRaises(ValueError):
                binding_for_hash("CAND1-E0", bad)
        for bad in ("", " CAND1-E0", "CAND1-E0 "):
            with self.assertRaises(ValueError):
                binding_for_hash(bad, self.h)

    def test_uppercase_hash(self):
        # 回帰: 大文字小文字の畳み込みをしない (完全一致のみ)
        checked = 0
        for cid in IDS:
            for b in all_bindings(cid):
                up = b.rule_spec_hash.upper()
                if up == b.rule_spec_hash:
                    continue
                checked += 1
                with self.assertRaises(ValueError):
                    binding_for_hash(cid, up)
        self.assertGreater(checked, 0)

    def test_tampered_hash(self):
        # 回帰: 1文字改ざんしたハッシュはどの候補にも結び付かない
        for cid in IDS:
            for b in all_bindings(cid):
                with self.assertRaises(ValueError):
                    binding_for_hash(cid, _flip(b.rule_spec_hash))

    def test_hash_of_other_candidate(self):
        # 回帰: 他候補の正規ハッシュを流用しても結び付かない
        for cid in IDS:
            for other in IDS:
                if other == cid:
                    continue
                for b in all_bindings(other):
                    with self.assertRaises(ValueError):
                        binding_for_hash(cid, b.rule_spec_hash)

    def test_changed_fixed_param_does_not_bind(self):
        # 回帰: 固定パラメータを書き換えた仕様のハッシュは結び付かない (グリッド改ざん検知)
        spec = next(s for s in NONORB_REGISTRY if s.candidate_id == "CAND1-E0")
        fixed = dict(spec.fixed_params)
        fixed["L_rvol"] = "21"
        h = compute_rule_spec_hash({
            "candidate_id": spec.candidate_id,
            "entry_system": spec.entry_system,
            "exit_variant": spec.exit_variant,
            "fixed_params": fixed,
            "grid_params": {"theta_rvol": "2.0", "m_stop": "1.0"},
        })
        with self.assertRaises(ValueError):
            binding_for_hash("CAND1-E0", h)
        spec3 = next(s for s in NONORB_REGISTRY if s.candidate_id == "CAND3-E0")
        fixed3 = dict(spec3.fixed_params)
        fixed3["k_stop"] = "0.5"
        h3 = compute_rule_spec_hash({
            "candidate_id": spec3.candidate_id,
            "entry_system": spec3.entry_system,
            "exit_variant": spec3.exit_variant,
            "fixed_params": fixed3,
            "grid_params": {},
        })
        with self.assertRaises(ValueError):
            binding_for_hash("CAND3-E0", h3)

    def test_off_grid_value_does_not_bind(self):
        # 回帰: 登録外のグリッド値 (表記ゆれ含む) から作ったハッシュは結び付かない
        spec = next(s for s in NONORB_REGISTRY if s.candidate_id == "CAND1-E4")
        for grid in ({"theta_rvol": "2.5", "m_stop": "1.0"},
                     {"theta_rvol": "2", "m_stop": "1.0"},
                     {"m_stop": "1.0", "theta_rvol": "2.0", "extra": "1"}):
            h = compute_rule_spec_hash({
                "candidate_id": spec.candidate_id,
                "entry_system": spec.entry_system,
                "exit_variant": spec.exit_variant,
                "fixed_params": dict(spec.fixed_params),
                "grid_params": grid,
            })
            with self.assertRaises(ValueError):
                binding_for_hash("CAND1-E4", h)


class TestSelection(unittest.TestCase):
    def test_selection_round_trip(self):
        # 回帰: grid_selection から同じバインディングが引ける (str / Decimal)
        for cid in IDS:
            for b in all_bindings(cid):
                sel = dict(b.grid_selection)
                self.assertEqual(binding_for_selection(cid, sel), b)
                dec = {k: Decimal(v) for k, v in sel.items()}
                self.assertEqual(binding_for_selection(cid, dec), b)
        (b3,) = all_bindings("CAND3-E0")
        self.assertEqual(binding_for_selection("CAND3-E0", None), b3)

    def test_selection_rejects(self):
        # 回帰: 余分/不足キー・float/int・登録外値・表記ゆれ文字列は fail-closed
        bad = (
            {"theta_rvol": "2.0"},
            {"theta_rvol": "2.0", "m_stop": "1.0", "x": "1"},
            {"theta_rvol": 2.0, "m_stop": "1.0"},
            {"theta_rvol": 2, "m_stop": "1.0"},
            {"theta_rvol": "2", "m_stop": "1.0"},
            {"theta_rvol": "2.5", "m_stop": "1.0"},
            {"theta_rvol": Decimal("2.5"), "m_stop": "1.0"},
            {"theta_rvol": " 2.0", "m_stop": "1.0"},
            None,
        )
        for sel in bad:
            with self.assertRaises(ValueError):
                binding_for_selection("CAND1-E0", sel)
        with self.assertRaises(ValueError):
            binding_for_selection("CAND3-E0", {"theta_rvol": "2.0"})
        with self.assertRaises(ValueError):
            binding_for_selection("CAND1-E0", [("theta_rvol", "2.0"), ("m_stop", "1.0")])


class TestDeterminism(unittest.TestCase):
    def test_repeated_calls_equal(self):
        # 回帰: 同一入力に同一出力 (純粋関数)
        for cid in IDS:
            first = all_bindings(cid)
            self.assertEqual(first, all_bindings(cid))
            for b in first:
                self.assertEqual(binding_for_hash(cid, b.rule_spec_hash),
                                 binding_for_hash(cid, b.rule_spec_hash))


if __name__ == "__main__":
    unittest.main()
