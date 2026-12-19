"""テスト専用: 正規の stage2_set_gate 行を書くヘルパー (SP-15 L1)。

本番に迂回口は足さない。現在の台帳から fingerprint を計算し、同じ
dataset/evaluator の計上試行全件を members にして、指定候補 (最大2件)
を選抜した行を通常の record 経路で追記する。
"""
from __future__ import annotations


def write_set_gate(ledger, *, dataset_digest, evaluator_hash,
                   aux_dataset_digest, rolls_digest, selected):
    selected = list(selected)
    states = [t for t in ledger.trial_states(dataset_digest)
              if t["evaluator_hash"] == evaluator_hash]
    members = []
    for t in states:
        if t["rule_spec_hash"] in selected:
            codes = ["sp15_selected"]
        elif (t["final_outcome"] == "completed" and t["final_stage"] == 2
              and t["stage2_detail"] is not None):
            codes = ["sp15_not_selected_rank"]
        else:
            codes = ["sp15_ineligible_stage2"]
        members.append({"rule_spec_hash": t["rule_spec_hash"],
                        "candidate_id": t["candidate_id"], "codes": codes})
    return ledger.record(
        "stage2_set_gate", dataset_digest=dataset_digest,
        evaluator_hash=evaluator_hash,
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest,
        stage2_set_gate={
            "set_fingerprint": ledger.stage2_set_fingerprint(dataset_digest),
            "members": members, "selected": selected,
            "set_gate_source_hash": "0" * 64})


def gate_after_seed(ledger, kw):
    """_seed_sp12_candidate 追随用: 種候補と既存の完了候補1件までを選抜する。"""
    states = [t for t in ledger.trial_states(kw["dataset_digest"])
              if t["evaluator_hash"] == kw["evaluator_hash"]]
    selected = [kw["rule_spec_hash"]]
    for t in states:
        if (t["rule_spec_hash"] not in selected
                and t["final_outcome"] == "completed"
                and t["final_stage"] == 2
                and t["stage2_detail"] is not None):
            selected.append(t["rule_spec_hash"])
            break
    return write_set_gate(
        ledger, dataset_digest=kw["dataset_digest"],
        evaluator_hash=kw["evaluator_hash"],
        aux_dataset_digest=kw["aux_dataset_digest"],
        rolls_digest=kw["rolls_digest"], selected=selected)
