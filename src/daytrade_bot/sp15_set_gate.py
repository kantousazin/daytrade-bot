"""SP-15 L2: Stage 2→3 候補集合ゲートの純粋選抜計算。

台帳・実データ・リプレイには一切触れず、呼び出し側 (L3 ランナー) が
再計算した注入値だけから、候補別コードと選抜順位を返す。戻り値に
PF・往復数・損益等の数値は載せない (Validation が混ざる集計値の
情報遮断、SP-13／SP-15 L1 と同じ)。

規則 (2026-12-17 SP-15 技術裁定＋司令塔是正3点):
  - 資格 = Stage 2 4キー completed (eligible_stage2) かつ分類別規則合格。
    filter_derived は RG-3①② (既存 evaluate_filter_candidate)、
    CAND1-E0／E4 は NONORB 重複判定 (既存 overlap_decision)。
    適用外候補への入力、適用候補の入力欠落はどちらも ValueError。
  - minimax_pf が None の資格候補は sp15_minimax_not_evaluated で
    選抜対象外 (合格値を捏造しない)。
  - 選抜は minimax_pf 降順 (同値は rule_spec_hash 昇順で決定論) の
    上位から最大2件、K-2 残り枠 (全体・系統) に収まる限り。
    枠に収まらない候補が出たらそこで打ち切り、下位を繰り上げない。
  - 選抜境界をまたぐ minimax_pf 同点は ValueError (fail-closed)。
  - E0／E4 外れ日除外逆転 (PLAN V-2追補2) は一律遮断しない。
    未配線の逆転ペアが渡され、 tentative 選抜がペアの片方だけを
    含む場合 (配分に影響する場合) のみ ValueError とする。

分類の凍結表 (候補ID→分類・系統・rule_spec_hash) は本モジュールに
置かない。NONORB の rule_spec_hash／系統名が既存コードに無く、
CAND1 はグリッド9試行で候補ID単位の単一ハッシュを持たないため、
発明せず別ステップで確定する。未実装分類の実データ遮断は L3 責務。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal

from .nonorb_preregistry import overlap_decision
from .rg3_gate import (
    REASON_DSR_NOT_ABOVE,
    REASON_DSR_NOT_EVALUATED,
    REASON_PREDICTED_TRIPS,
    evaluate_filter_candidate,
)
from .trial_ledger import (
    SP15_DIAG_RANK_INVERSION,
    SP15_INELIGIBLE,
    SP15_SELECTED,
    STAGE2_SET_CODES,
    validate_stage2_set_codes,
)

CLASSES = ("baseline_orb", "filter_derived", "orb_range_variant",
           "nonorb_independent")
MAX_SELECTED = 2
_OVERLAP_IDS = frozenset({"CAND1-E0", "CAND1-E4"})
_RG3_CODE = {
    REASON_PREDICTED_TRIPS: "sp15_rg3_round_trips_failed",
    REASON_DSR_NOT_ABOVE: "sp15_rg3_dsr_failed",
    REASON_DSR_NOT_EVALUATED: "sp15_rg3_not_evaluated",
}


@dataclass(frozen=True)
class Rg3Inputs:
    """RG-3 の注入値。DSR は台帳 IS-Train Sharpe 基準 (裁定論点3)。"""
    is_round_trips: int
    is_period_days: int
    oos_period_days: int
    candidate_dsr_after_addition: Decimal | None
    baseline_dsr: Decimal | None


@dataclass(frozen=True)
class OverlapInputs:
    overlap_ratio: Decimal
    nonoverlap_net_pnl: Decimal


@dataclass(frozen=True)
class MemberEval:
    rule_spec_hash: str
    candidate_id: str
    strategy_family: str
    classification: str
    eligible_stage2: bool
    minimax_pf: Decimal | None = None
    rg3: Rg3Inputs | None = None
    overlap: OverlapInputs | None = None
    rank_inversion: bool = False


@dataclass(frozen=True)
class SetGateMember:
    rule_spec_hash: str
    candidate_id: str
    codes: tuple[str, ...]


@dataclass(frozen=True)
class SetGateResult:
    members: tuple[SetGateMember, ...]   # 入力順
    selected: tuple[str, ...]            # 順位順の rule_spec_hash、0〜2件


def _nonneg_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _check_member(m: MemberEval) -> None:
    for name in ("rule_spec_hash", "candidate_id", "strategy_family"):
        v = getattr(m, name)
        if not isinstance(v, str) or not v or v != v.strip():
            raise ValueError(f"{name} must be a non-empty stripped str")
    if m.classification not in CLASSES:
        raise ValueError("unknown candidate classification")
    if not isinstance(m.eligible_stage2, bool) \
            or not isinstance(m.rank_inversion, bool):
        raise ValueError("eligible_stage2 and rank_inversion must be bool")
    if m.minimax_pf is not None and (
            not isinstance(m.minimax_pf, Decimal)
            or not m.minimax_pf.is_finite() or m.minimax_pf < 0):
        raise ValueError("minimax_pf must be a finite non-negative Decimal")
    if not m.eligible_stage2:
        if (m.minimax_pf is not None or m.rg3 is not None
                or m.overlap is not None or m.rank_inversion):
            raise ValueError(
                "ineligible member must not carry evaluation values")
        return
    if (m.classification == "filter_derived") != (m.rg3 is not None):
        raise ValueError("rg3 inputs are required for filter_derived only")
    needs_overlap = (m.classification == "nonorb_independent"
                     and m.candidate_id in _OVERLAP_IDS)
    if needs_overlap != (m.overlap is not None):
        raise ValueError("overlap inputs are required for CAND1 only")


def _failure_codes(m: MemberEval) -> list[str]:
    codes: list[str] = []
    if m.rg3 is not None:
        r = evaluate_filter_candidate(
            candidate_id=m.candidate_id,
            is_round_trips=m.rg3.is_round_trips,
            is_period_days=m.rg3.is_period_days,
            oos_period_days=m.rg3.oos_period_days,
            candidate_dsr_after_addition=m.rg3.candidate_dsr_after_addition,
            baseline_dsr=m.rg3.baseline_dsr)
        codes.extend(_RG3_CODE[reason] for reason in r.reasons)
    if m.overlap is not None and overlap_decision(
            m.overlap.overlap_ratio, m.overlap.nonoverlap_net_pnl):
        codes.append("sp15_nonorb_overlap_skip")
    if m.minimax_pf is None:
        codes.append("sp15_minimax_not_evaluated")
    return codes


def stage2_set_codes(
        members: Sequence[MemberEval], *, remaining_total: int,
        remaining_by_family: Mapping[str, int],
        unresolved_reversal_pairs: Sequence[tuple[str, str]] = (),
) -> SetGateResult:
    """注入値だけから候補別コードと選抜 (最大2件) を決める純粋関数。"""
    members = tuple(members)
    if not members:
        raise ValueError("members must not be empty")
    if not all(isinstance(m, MemberEval) for m in members):
        raise ValueError("members must be MemberEval")
    for m in members:
        _check_member(m)
    hashes = [m.rule_spec_hash for m in members]
    if len(set(hashes)) != len(hashes):
        raise ValueError("members must not repeat rule_spec_hash")
    eligible_ids = [m.candidate_id for m in members if m.eligible_stage2]
    if len(set(eligible_ids)) != len(eligible_ids):
        raise ValueError(
            "multiple completed trials for one candidate_id")
    remaining_total = _nonneg_int(remaining_total, "remaining_total")
    if not isinstance(remaining_by_family, Mapping):
        raise ValueError("remaining_by_family must be a Mapping")
    family_cap = {k: _nonneg_int(v, "remaining_by_family value")
                  for k, v in remaining_by_family.items()}
    pairs = []
    for p in unresolved_reversal_pairs:
        if (not isinstance(p, tuple) or len(p) != 2 or p[0] == p[1]
                or not set(p) <= set(hashes)):
            raise ValueError("unresolved reversal pair must name two members")
        pairs.append(frozenset(p))

    codes: dict[str, list[str]] = {}
    qualified: list[MemberEval] = []
    for m in members:
        if not m.eligible_stage2:
            codes[m.rule_spec_hash] = [SP15_INELIGIBLE]
            continue
        failures = _failure_codes(m)
        codes[m.rule_spec_hash] = failures
        if not failures:
            qualified.append(m)
    for m in qualified:
        if m.strategy_family not in family_cap:
            raise ValueError("remaining_by_family lacks a qualified family")

    ranked = sorted(qualified,
                    key=lambda m: (-m.minimax_pf, m.rule_spec_hash))
    selected: list[MemberEval] = []
    blocked_hash: str | None = None
    total_left = remaining_total
    for m in ranked:
        if len(selected) >= MAX_SELECTED:
            break
        if total_left <= 0 or family_cap[m.strategy_family] <= 0:
            blocked_hash = m.rule_spec_hash
            break  # 繰り上げなし
        selected.append(m)
        total_left -= 1
        family_cap[m.strategy_family] -= 1
    selected_hashes = [m.rule_spec_hash for m in selected]
    unselected = [m for m in ranked if m.rule_spec_hash not in selected_hashes]
    if selected and unselected \
            and selected[-1].minimax_pf == unselected[0].minimax_pf:
        raise ValueError("minimax_pf tie across the selection boundary")
    for pair in pairs:
        if len(pair & set(selected_hashes)) == 1:
            raise ValueError(
                "unresolved E0/E4 reversal affects the allocation")

    for m in ranked:
        if m.rule_spec_hash in selected_hashes:
            codes[m.rule_spec_hash] = [SP15_SELECTED]
        elif m.rule_spec_hash == blocked_hash:
            codes[m.rule_spec_hash] = ["sp15_k2_capacity_blocked"]
        else:
            codes[m.rule_spec_hash] = ["sp15_not_selected_rank"]
    out = []
    for m in members:
        c = codes[m.rule_spec_hash]
        if m.rank_inversion:
            c = [*c, SP15_DIAG_RANK_INVERSION]
        c = sorted(c, key=STAGE2_SET_CODES.index)
        out.append(SetGateMember(m.rule_spec_hash, m.candidate_id,
                                 tuple(validate_stage2_set_codes(c))))
    return SetGateResult(tuple(out), tuple(selected_hashes))
