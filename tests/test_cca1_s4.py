"""CCA-1 S4: EIN-1 スキーマ監査への ExRT 整合追加の単体テスト (合成データのみ)。

裁定 D7: ex_rt_invalid (文字列 "1"/"2"/"3"/null 以外。int 形式も在庫形式の
変化として invalid) は schema_ok へ含め、ex_rt_missing_for_ca
(AdjFactor != 1 かつ ExRT=null) は診断件数として schema_ok へ含めない。
digest は既存列の読み取り追加では変わらない (再凍結なし)。
"""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from daytrade_bot.ein1_aux_freeze import (audit_aux_schema,  # noqa: E402
                                          build_freeze_manifest,
                                          verify_freeze_manifest)
from test_ein1_aux_freeze import make_span_root  # noqa: E402


def _set_daily(root: Path, day: str, code: str, **updates) -> None:
    p = root / f"data/raw/daily_all/{day}.json"
    rows = json.loads(p.read_text())
    for r in rows:
        if r["Code"] == code:
            r.update(updates)
    p.write_text(json.dumps(rows))


class TestCca1S4(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_span_root(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_valid_ex_rt_forms(self):
        # 退行: 文字列 "1"/"2"/"3" と null を invalid と数えると正常在庫で停止する
        _set_daily(self.root, "2024-12-10", "11110", ExRT="1")
        _set_daily(self.root, "2024-12-10", "33330", ExRT="2")
        _set_daily(self.root, "2024-12-10", "44440", ExRT="3")
        _set_daily(self.root, "2024-12-11", "11110", ExRT=None)
        a = audit_aux_schema(self.root)
        self.assertEqual(a["daily"]["ex_rt_invalid"], 0)
        self.assertEqual(a["daily"]["ex_rt_missing_for_ca"], 0)
        self.assertTrue(a["schema_ok"])

    def test_missing_key_is_none(self):
        # 退行: ExRT キー欠落 (既存フィクスチャ形式) を invalid 化すると後方互換が壊れる
        a = audit_aux_schema(self.root)
        self.assertEqual(a["daily"]["ex_rt_invalid"], 0)
        self.assertTrue(a["schema_ok"])

    def test_invalid_ex_rt_values(self):
        # 退行: "0"/"4"/""/int/float/bool を素通りすると在庫形式の変化を検知できない
        for bad in ("0", "4", "", 1, 2, 3, 2.0, True, False):
            with self.subTest(bad=bad), tempfile.TemporaryDirectory() as t:
                root = make_span_root(Path(t))
                _set_daily(root, "2024-12-10", "11110", ExRT=bad)
                a = audit_aux_schema(root)
                self.assertEqual(a["daily"]["ex_rt_invalid"], 1)
                self.assertFalse(a["schema_ok"])

    def test_missing_for_ca_is_diagnostic_only(self):
        # 退行: adj!=1+ExRT null を schema_ok へ含めると診断と全体停止が混線する
        _set_daily(self.root, "2024-12-10", "11110", AdjFactor=2.0, ExRT=None)
        a = audit_aux_schema(self.root)
        self.assertEqual(a["daily"]["ex_rt_missing_for_ca"], 1)
        self.assertEqual(a["daily"]["ex_rt_invalid"], 0)
        self.assertTrue(a["schema_ok"])

    def test_missing_for_ca_not_counted_when_adj_is_one_or_ex_rt_present(self):
        # 退行: adj=1 や ExRT 実在でも数えると診断件数が水増しされる
        _set_daily(self.root, "2024-12-10", "11110", AdjFactor=1.0, ExRT=None)
        _set_daily(self.root, "2024-12-10", "33330", AdjFactor=0.5, ExRT="1")
        a = audit_aux_schema(self.root)
        self.assertEqual(a["daily"]["ex_rt_missing_for_ca"], 0)
        self.assertTrue(a["schema_ok"])

    def test_missing_for_ca_skips_non_numeric_adj(self):
        # 退行: AdjFactor が数値として読めない行は ≠1 を確定できないため数えない
        _set_daily(self.root, "2024-12-10", "11110", AdjFactor=None, ExRT=None)
        a = audit_aux_schema(self.root)
        self.assertEqual(a["daily"]["ex_rt_missing_for_ca"], 0)
        self.assertEqual(a["daily"]["adj_factor_invalid"], 1)
        self.assertFalse(a["schema_ok"])

    def test_digest_unchanged_by_audit(self):
        # 退行: 監査への列追加で凍結 digest が変わると再凍結が必要になってしまう
        _set_daily(self.root, "2024-12-10", "11110", AdjFactor=2.0, ExRT="1")
        a = build_freeze_manifest(self.root, frozen_at="x")
        b = build_freeze_manifest(self.root, frozen_at="y")
        self.assertEqual(a["aux_dataset_digest"], b["aux_dataset_digest"])
        self.assertTrue(verify_freeze_manifest(self.root, a)["ok"])
        audit_aux_schema(self.root)
        c = build_freeze_manifest(self.root, frozen_at="z")
        self.assertEqual(a["aux_dataset_digest"], c["aux_dataset_digest"])


if __name__ == "__main__":
    unittest.main()
