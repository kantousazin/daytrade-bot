"""SP-15 凍結分類表: 候補ID -> 分類・系統・許容 rule_spec_hash。

2026-12-17 SP-15 技術裁定の論点2を実装する。分類は候補IDがどの
事前登録台帳に属するかだけで決め、成績には一切依存させない。
未登録候補 (IMP-1 等) は表に無いため呼び出し側で fail-closed になる。

既存コードに無かった点の最小技術裁定 (2026-12-17 自己ループ。
VM内Claude Code は5時間上限で未着手のため司令塔直接確定):
  - strategy_family: ORB は entry_system そのままの "ORB"、NONORB は
    nonorb_preregistry の entry_system (CAND1 の E0/E4 は同系統、
    CAND3 は別系統)。NATR／RW は既存定数 DERIVED_FAMILY／
    STRATEGY_FAMILY を使う。K-2 の系統枠はエントリー系統単位になる。
  - NONORB の rule_spec_hash: 試行ごとの仕様
    {candidate_id, entry_system, exit_variant, fixed_params,
     grid_params (選んだグリッド値。グリッドなしは {})}
    の compute_rule_spec_hash。stage1_priority／dsr_planned_trials は
    運用上の属性であってルールではないため入れない。CAND1 は候補ID
    ごとに 3x3=9 試行あるため、単一ハッシュに潰さず許容集合で持つ。
  - planned_trials は候補ID単位の試行数 (= 許容ハッシュ数)。
    RG-3(2) の k (同じ分類系の未計上 planned) は分類単位の合計から
    計上済みを引いて L3 が求める。

本モジュールは台帳・実データ・リプレイに触れない。未実装分類の
実データ遮断、再リプレイ、+0行、既存行再利用は L3 責務。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from itertools import product
from types import MappingProxyType

from . import natr_filter, nonorb_preregistry, preregistry
from . import range_window_candidates as range_window
from .sp15_set_gate import CLASSES
from .trial_ledger import compute_rule_spec_hash


@dataclass(frozen=True)
class CandidateClassEntry:
    candidate_id: str
    classification: str
    strategy_family: str
    exit_variant: str
    rule_spec_hashes: tuple[str, ...]   # 許容集合。グリッド候補は複数
    baseline_id: str | None             # filter_derived のみ
    overlap_partner_id: str | None      # CAND1 のみ
    planned_trials: int


def _nonorb_hashes(spec) -> tuple[str, ...]:
    names = [name for name, _ in spec.grid_params]
    choices = [vals for _, vals in spec.grid_params]
    hashes = []
    for combo in product(*choices) if choices else [()]:
        hashes.append(compute_rule_spec_hash({
            "candidate_id": spec.candidate_id,
            "entry_system": spec.entry_system,
            "exit_variant": spec.exit_variant,
            "fixed_params": dict(spec.fixed_params),
            "grid_params": dict(zip(names, combo)),
        }))
    return tuple(hashes)


def _entries() -> tuple[CandidateClassEntry, ...]:
    out = []
    for c in preregistry.REGISTRY:
        out.append(CandidateClassEntry(
            c.candidate_id, "baseline_orb", c.entry_system, c.exit_variant,
            (compute_rule_spec_hash(c.as_dict()),), None, None, 1))
    for c in natr_filter.REGISTRY:
        out.append(CandidateClassEntry(
            c.candidate_id, "filter_derived", natr_filter.DERIVED_FAMILY,
            c.exit_variant, (c.rule_spec_hash(),),
            f"ORB-{c.exit_variant}", None, 1))
    for c in range_window.REGISTRY:
        out.append(CandidateClassEntry(
            c.candidate_id, "orb_range_variant",
            range_window.STRATEGY_FAMILY, c.exit_variant,
            (c.rule_spec_hash(),), None, None, 1))
    for c in nonorb_preregistry.NONORB_REGISTRY:
        hashes = _nonorb_hashes(c)
        out.append(CandidateClassEntry(
            c.candidate_id, "nonorb_independent", c.entry_system,
            c.exit_variant, hashes, None,
            f"ORB-{c.exit_variant}" if c.system_prefix == "CAND1" else None,
            c.dsr_planned_trials))
    return tuple(out)


def _registry_ids() -> tuple[str, ...]:
    return tuple(c.candidate_id for c in (
        *preregistry.REGISTRY, *natr_filter.REGISTRY,
        *range_window.REGISTRY, *nonorb_preregistry.NONORB_REGISTRY))


def validate_class_table(
        table: Mapping[str, CandidateClassEntry] | None = None) -> None:
    """全事前登録台帳との過不足なし・重複なし・参照整合を検証する。"""
    if table is None:
        table = candidate_class_table()
    expected = _registry_ids()
    if len(set(expected)) != len(expected):
        raise ValueError("candidate_id repeats across registries")
    if set(table) != set(expected):
        raise ValueError("class table must cover every registry exactly")
    seen_hashes: set[str] = set()
    for candidate_id, e in table.items():
        if e.candidate_id != candidate_id or e.classification not in CLASSES:
            raise ValueError("class table entry identity mismatch")
        if not e.rule_spec_hashes \
                or len(set(e.rule_spec_hashes)) != len(e.rule_spec_hashes) \
                or e.planned_trials != len(e.rule_spec_hashes):
            raise ValueError("planned_trials must equal distinct hashes")
        if seen_hashes & set(e.rule_spec_hashes):
            raise ValueError("rule_spec_hash repeats across candidates")
        seen_hashes.update(e.rule_spec_hashes)
        for ref in (e.baseline_id, e.overlap_partner_id):
            if ref is not None and (
                    ref not in table
                    or table[ref].classification != "baseline_orb"
                    or table[ref].exit_variant != e.exit_variant):
                raise ValueError("baseline/overlap reference must be "
                                 "the same-variant baseline ORB")
        if (e.classification == "filter_derived") != (e.baseline_id is not None):
            raise ValueError("baseline_id is required for filter_derived only")
        if (e.candidate_id in ("CAND1-E0", "CAND1-E4")) \
                != (e.overlap_partner_id is not None):
            raise ValueError("overlap_partner_id is required for CAND1 only")


def candidate_class_table() -> Mapping[str, CandidateClassEntry]:
    entries = _entries()
    table = {e.candidate_id: e for e in entries}
    if len(table) != len(entries):
        raise ValueError("duplicate candidate_id in class table")
    validate_class_table(table)
    return MappingProxyType(table)


def classification_planned_trials(classification: str) -> int:
    if classification not in CLASSES:
        raise ValueError("unknown candidate classification")
    return sum(e.planned_trials for e in candidate_class_table().values()
               if e.classification == classification)


def classify_trial(*, candidate_id, rule_spec_hash, strategy_family,
                   exit_variant) -> CandidateClassEntry:
    """台帳試行の属性を凍結表と照合する。不一致・未知・None は拒否。"""
    table = candidate_class_table()
    if not isinstance(candidate_id, str) or candidate_id not in table:
        raise ValueError("candidate_id is not in the frozen class table")
    entry = table[candidate_id]
    if rule_spec_hash not in entry.rule_spec_hashes:
        raise ValueError("rule_spec_hash does not match the frozen table")
    if strategy_family != entry.strategy_family:
        raise ValueError("strategy_family does not match the frozen table")
    if exit_variant != entry.exit_variant:
        raise ValueError("exit_variant does not match the frozen table")
    return entry
