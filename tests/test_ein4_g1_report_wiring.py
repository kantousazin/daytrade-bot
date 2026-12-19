"""EIN-4 SP-2評価記録(G1Report)配線テスト。各テストに退行条件を明記。"""
from __future__ import annotations
import sys, unittest
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.ein4_digest_gate import EvaluationDigests
from daytrade_bot.g1_runner import (G1Check, G1Report, LayerMetrics,
    REQUIRED_G1_GATE_NAMES, evaluate_g1)
D="a"*64; AUX="b"*64; ROLLS="c"*64
KW=dict(capital_c2=Decimal(1000000), oos=None, oos_cost2x=None, sensitivity=None)
METRICS=LayerMetrics(round_trips=200, net_profit=Decimal(10000),
    profit_factor=Decimal("1.5"), max_drawdown=Decimal(1000),
    win_rate=Decimal("0.5"), ambiguous_ratio=Decimal("0.05"),
    trimmed_net_profit=Decimal(5000), top_symbol_contribution=Decimal("0.2"),
    net_excluding_top3_days=Decimal(3000))
def open_record(**over):
    rec=dict(kind="oos_unseal", strategy_family="orb", open_index_total=2,
        open_index_family=1, opened_at="2026-12-16T00:00:00+09:00",
        dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
        evaluator_hash="e", rule_spec_hash="r", candidate_id=None)
    rec.update(over); return rec
# EIN-5①: 開封記録を渡す evaluate_g1 は試行キーの明示が必須。
IDN=dict(evaluator_hash="e", rule_spec_hash="r")

class TestEin4G1ReportWiring(unittest.TestCase):
    def test_triple_recorded_without_changing_judgment(self):
        # 退行: 三つ組がレポートから落ちる、または記録が合否・項目を変えると赤
        plain=evaluate_g1(**KW, dataset_digest="d"*64, aux_dataset_digest="e"*64, rolls_digest="f"*64)
        rep=evaluate_g1(**KW, dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS)
        self.assertEqual(rep.to_dict()["evaluation_digests"],
            {"dataset_digest":D,"aux_dataset_digest":AUX,"rolls_digest":ROLLS})
        self.assertEqual(rep.checks, plain.checks)
        self.assertEqual((rep.passed,rep.has_unevaluated),(plain.passed,plain.has_unevaluated))
    def test_digest_triple_does_not_change_all_gates_passing_judgment(self):
        # 退行: 全gate合格時だけdigest条件で不合格へ倒す、または項目を変えると赤
        kw=dict(KW, oos=METRICS, oos_cost2x=METRICS)
        rep=evaluate_g1(**kw, dataset_digest=D, aux_dataset_digest=AUX,
                        rolls_digest=ROLLS, oos_open_record=open_record(), **IDN)
        other=evaluate_g1(
            **kw, dataset_digest="d"*64, aux_dataset_digest="e"*64,
            rolls_digest="f"*64, **IDN,
            oos_open_record=open_record(dataset_digest="d"*64,
                                        aux_dataset_digest="e"*64,
                                        rolls_digest="f"*64))
        self.assertTrue(rep.passed)
        self.assertTrue(other.passed)
        self.assertFalse(rep.has_unevaluated)
        self.assertEqual(rep.checks, other.checks)
        self.assertNotEqual(rep.evaluation_digests, other.evaluation_digests)
    def test_partial_triple_rejected(self):
        # 退行: 一部だけのdigestで評価記録が作れると赤
        for kw in (dict(dataset_digest=D), dict(aux_dataset_digest=AUX,rolls_digest=ROLLS),
                   dict(dataset_digest=D,rolls_digest=ROLLS), dict(dataset_digest=D,aux_dataset_digest=AUX)):
            with self.assertRaises(TypeError): evaluate_g1(**KW, **kw)
    def test_invalid_digest_rejected(self):
        # 退行: 短縮・大文字等の不正sha256が記録されると赤
        for bad in ("a"*63, "A"*64, "z"*64):
            with self.assertRaises(ValueError):
                evaluate_g1(**KW, dataset_digest=D, aux_dataset_digest=bad, rolls_digest=ROLLS)
    def test_omission_and_direct_construction_rejected(self):
        # 退行: 三つ組なしで評価・直接構築できる、Noneや生dictを受けると赤
        with self.assertRaises(TypeError): evaluate_g1(**KW)
        with self.assertRaises(TypeError): G1Report(checks=())
        with self.assertRaises(ValueError):
            evaluate_g1(**KW, dataset_digest=None, aux_dataset_digest=AUX, rolls_digest=ROLLS)
        with self.assertRaises(ValueError):
            G1Report(checks=(), evaluation_digests={"dataset_digest":D})
        with self.assertRaises(ValueError):
            G1Report(checks=(), evaluation_digests=None)
    def test_oos_indexes_come_from_vault_record(self):
        # 退行: 金庫記録の開封番号がレポートへ載らない、番号だけで合格すると赤
        kw=dict(KW, oos=METRICS, oos_cost2x=METRICS,
                dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS)
        rep=evaluate_g1(**kw, oos_open_record=open_record(), **IDN)
        check=next(c for c in rep.checks if c.name=="oos_open_recorded")
        self.assertTrue(check.passed)
        self.assertEqual((rep.oos_open_index_total,rep.oos_open_index_family),(2,1))
        numbers_only=evaluate_g1(**kw, oos_open_index_total=2,
                                 oos_open_index_family=1)
        self.assertFalse(next(c for c in numbers_only.checks
                              if c.name=="oos_open_recorded").passed)
    def test_oos_record_digest_and_index_mismatch_rejected(self):
        # 退行: aux=Aで開封した記録をaux=Bの評価へ付け替えられる、番号を差し替えられると赤
        kw=dict(KW, oos=METRICS, oos_cost2x=METRICS,
                dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS)
        with self.assertRaisesRegex(ValueError, "evaluation digests do not match"):
            evaluate_g1(**kw, oos_open_record=open_record(aux_dataset_digest="e"*64), **IDN)
        for explicit in (dict(oos_open_index_total=1),
                         dict(oos_open_index_family=2),
                         dict(oos_open_index_family=True)):
            with self.assertRaisesRegex(ValueError, "does not match oos_open_record"):
                evaluate_g1(**kw, oos_open_record=open_record(), **explicit, **IDN)
    def test_malformed_oos_record_rejected(self):
        # 退行: 別種・必須欄欠落・三つ組欠落の記録で開封済みにできると赤
        kw=dict(KW, oos=METRICS, dataset_digest=D,
                aux_dataset_digest=AUX, rolls_digest=ROLLS)
        missing=open_record(); del missing["opened_at"]
        no_aux=open_record(); del no_aux["aux_dataset_digest"]
        for rec in ("record", open_record(kind="note"),
                    open_record(strategy_family=" orb"), missing, no_aux):
            with self.assertRaises(ValueError):
                evaluate_g1(**kw, oos_open_record=rec, **IDN)
    def test_direct_construction_requires_exact_gate_set(self):
        # 退行: 任意gate・必須項目の欠落/重複/余分/診断付け替えで合格になると赤
        digests=EvaluationDigests(D,AUX,ROLLS)
        gates=tuple(G1Check(n,True,"","") for n in REQUIRED_G1_GATE_NAMES)
        self.assertTrue(G1Report(checks=gates,evaluation_digests=digests).passed)
        bad=((G1Check("x",True,"",""),), gates[:-1],
             gates[:-1]+(gates[0],), gates+(G1Check("x",True,"",""),),
             gates[:-1]+(G1Check(gates[-1].name,True,"","",kind="diagnostic"),),
             gates[:-1]+(G1Check(gates[-1].name,None,"",""),))
        for checks in bad:
            self.assertFalse(G1Report(checks=checks,
                                      evaluation_digests=digests).passed)
        # evaluate_g1 自体の gate 集合が定数とずれても赤
        rep=evaluate_g1(**KW,dataset_digest=D,aux_dataset_digest=AUX,
                        rolls_digest=ROLLS)
        self.assertEqual(tuple(c.name for c in rep.checks if c.kind=="gate"),
                         REQUIRED_G1_GATE_NAMES)
if __name__=="__main__": unittest.main()
