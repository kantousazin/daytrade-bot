"""SP-17 L1: filter_derived／NONORB 集合ゲートの注入値ビルダー (純粋計算)。

本モジュールは SP-17 L1 の純粋ビルダーであり、台帳は読み取りのみ
(trial_states の戻り値と rg3_gate.dsr_after_trial_addition の読み取り)、
リプレイは行わない。リプレイ結果 (トレード列) と日付列は呼び出し側
(L2 ランナー) が渡す。L2 ランナー配線は本モジュールの範囲外。

未確定3点は最小案で実装し、未確定であることをここに明記する
(2026-12-18 SP-17 技術裁定):
  (1) 期間日数は g1_runner.split_layers の営業日数とする (IS 側＝
      Train+Validation、OOS 側とも同じ単位)。OOS 窓が凍結窓と一致するか
      の照合はしない (L3 レビュー送り)。
  (2) baseline の outcome は問わず、is_sharpe があれば使う。
  (3) 重複相手 baseline の台帳試行要求は L2／L3 責務であり、本モジュール
      では要求しない。

DSR 基準は台帳の IS-Train Sharpe (SP-15 裁定どおり)。再リプレイの
IS 全域 Sharpe は使わない。observed_sharpe=None で
dsr_after_trial_addition を呼ぶと台帳の最大 Sharpe に化けるため、
Sharpe が無い場合は呼ばずに None とする。

数値 (往復数・DSR・重複率・損益) の情報遮断は L2 責務だが、本モジュールの
例外メッセージにも具体的な損益額・DSR 値は入れない。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal

from . import sp15_candidate_classes as classes
from .g1_runner import LAYER_OOS, LAYER_TRAIN, LAYER_VALIDATION, split_layers
from .rg3_gate import dsr_after_trial_addition
from .sp15_candidate_classes import CandidateClassEntry
from .sp15_set_gate import OverlapInputs, Rg3Inputs

FILTER_DERIVED = "filter_derived"


def _classify(state, table) -> CandidateClassEntry:
    if not isinstance(state, Mapping):
        raise ValueError("trial state must be a Mapping")
    kw = {k: state.get(k) for k in (
        "candidate_id", "rule_spec_hash", "strategy_family", "exit_variant")}
    if table is None:
        return classes.classify_trial(**kw)
    # 差し替え表でも classify_trial と同じ照合を行う (fail-closed)。
    cid = kw["candidate_id"]
    if not isinstance(cid, str) or cid not in table:
        raise ValueError("candidate_id is not in the frozen class table")
    entry = table[cid]
    if kw["rule_spec_hash"] not in entry.rule_spec_hashes:
        raise ValueError("rule_spec_hash does not match the frozen table")
    if kw["strategy_family"] != entry.strategy_family:
        raise ValueError("strategy_family does not match the frozen table")
    if kw["exit_variant"] != entry.exit_variant:
        raise ValueError("exit_variant does not match the frozen table")
    return entry


def filter_k(states, *, table: Mapping[str, CandidateClassEntry] | None = None
             ) -> int:
    """RG-3② の k = filter_derived の planned 合計 - 計上済み件数。

    分類できない state は ValueError を伝播させる (黙って数えない)。
    table を渡した場合は分類も planned 合計もその表で行う。
    """
    if states is None or isinstance(states, (str, bytes, Mapping)):
        raise ValueError("states must be a sequence of trial states")
    counted = sum(1 for s in states
                  if _classify(s, table).classification == FILTER_DERIVED)
    if table is None:
        planned = classes.classification_planned_trials(FILTER_DERIVED)
    else:
        planned = sum(e.planned_trials for e in table.values()
                      if e.classification == FILTER_DERIVED)
    k = planned - counted
    if k < 0:
        raise ValueError(
            "counted filter_derived trials exceed the planned trials")
    return k


def period_days(dates) -> tuple[int, int]:
    """(IS 営業日数=Train+Validation, OOS 営業日数) を split_layers から返す。"""
    layers = split_layers(dates)
    return (len(layers[LAYER_TRAIN]) + len(layers[LAYER_VALIDATION]),
            len(layers[LAYER_OOS]))


def _is_seq(value) -> bool:
    return isinstance(value, Sequence) and not isinstance(value, (str, bytes))


def _single_state(states, pred, what: str):
    found = [s for s in states if pred(s)]
    if len(found) > 1:
        raise ValueError(f"multiple ledger trials match the {what}")
    return found[0] if found else None


def _dsr(ledger, dataset_digest: str, state, additional_trials: int
         ) -> Decimal | None:
    if state is None or state.get("is_sharpe") is None:
        return None  # observed_sharpe=None で呼ぶと最大 Sharpe に化けるため呼ばない
    r = dsr_after_trial_addition(ledger, dataset_digest,
                                 additional_trials=additional_trials,
                                 observed_sharpe=state["is_sharpe"])
    if r.get("status") != "evaluated":
        return None
    return Decimal(r["dsr"])


def build_rg3_inputs(*, candidate_trades, dates, ledger, dataset_digest: str,
                     candidate_entry: CandidateClassEntry, states) -> Rg3Inputs:
    """filter_derived 候補の RG-3 注入値を組み立てる。

    states は集合ゲートランナー (sp15_set_runner) のスナップショットを前提と
    する (同一 dataset/evaluator・終端・sharpe_basis 固定はランナーが検証済み
    で、本関数は再検証しない)。
    """
    if not isinstance(candidate_entry, CandidateClassEntry) \
            or candidate_entry.classification != FILTER_DERIVED:
        raise ValueError("candidate_entry must be a filter_derived entry")
    if candidate_entry.baseline_id is None:
        raise ValueError("filter_derived candidate_entry lacks baseline_id")
    if not _is_seq(candidate_trades):
        raise ValueError("candidate_trades must be a sequence")
    if not _is_seq(states):
        raise ValueError("states must be a sequence of trial states")
    is_round_trips = len(candidate_trades)
    is_days, oos_days = period_days(dates)
    k = filter_k(states)

    cand_state = _single_state(
        states,
        lambda s: (s.get("candidate_id") == candidate_entry.candidate_id
                   and s.get("rule_spec_hash")
                   in candidate_entry.rule_spec_hashes),
        "candidate")
    base_state = _single_state(
        states, lambda s: s.get("candidate_id") == candidate_entry.baseline_id,
        "baseline")
    return Rg3Inputs(
        is_round_trips=is_round_trips,
        is_period_days=is_days,
        oos_period_days=oos_days,
        candidate_dsr_after_addition=_dsr(ledger, dataset_digest,
                                          cand_state, k),
        baseline_dsr=_dsr(ledger, dataset_digest, base_state, 0),
    )


_TRADE_FIELDS = ("trading_date", "code", "net_pnl")


def _trade_key_pnl(trade) -> tuple[tuple[date, str], Decimal]:
    if isinstance(trade, Mapping):
        if any(f not in trade for f in _TRADE_FIELDS):
            raise ValueError("trade mapping lacks a required key")
        d, code, pnl = (trade[f] for f in _TRADE_FIELDS)
    else:
        if any(not hasattr(trade, f) for f in _TRADE_FIELDS):
            raise ValueError("trade lacks a required attribute")
        d, code, pnl = (getattr(trade, f) for f in _TRADE_FIELDS)
    if not isinstance(d, date) or isinstance(d, datetime):
        raise ValueError("trade trading_date must be a date")
    if not isinstance(code, str) or not code:
        raise ValueError("trade code must be a non-empty str")
    if not isinstance(pnl, Decimal) or not pnl.is_finite():
        raise ValueError("trade net_pnl must be a finite Decimal")
    return (d, code), pnl


def build_overlap_inputs(*, candidate_trades, partner_trades) -> OverlapInputs:
    """CAND1 の重複判定注入値。重複キーは (trading_date, code)。"""
    if not _is_seq(candidate_trades) or not _is_seq(partner_trades):
        raise ValueError("trades must be sequences")
    cand = [_trade_key_pnl(t) for t in candidate_trades]
    partner_keys = {_trade_key_pnl(t)[0] for t in partner_trades}
    if not cand:
        raise ValueError("candidate_trades must not be empty")
    overlapped = sum(1 for key, _ in cand if key in partner_keys)
    nonoverlap = sum((pnl for key, pnl in cand if key not in partner_keys),
                     Decimal("0"))
    return OverlapInputs(
        overlap_ratio=Decimal(overlapped) / Decimal(len(cand)),
        nonoverlap_net_pnl=nonoverlap)
