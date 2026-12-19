"""MKT-3: 停止日監査規律と外部障害5点証拠バンドル（純粋判定コア）。

PLAN MKT-3 の内容:
- g2_checklist / g3_section_c は 15:23残建玉>0 への自動免除を持たない
  まま維持する（本モジュールも免除を新設しない。即停止/HALT+リセット、
  実損失は15,000円上限へ100%通算）。
- 15:23残建玉==0 かつ無障害の市場停止日は「数えず延長」する
  （営業日・往復数に0算入し、クリーンランを切断も水増しもしない）。
- 15:23残建玉>0 の無過失時は、5点証拠バンドルが揃い、本番ロジック
  無変更＋再現回帰テスト追加のときだけ「修正要件充足」とする。
  それでも合格・免除にはならない（HALT+リセットは維持）。
- Pre-G2: 終日0バー停止日を合格に算入しない（0/0水増し拒否）。
  過去日補填はせず前方向へ延長する。
- 記録済 trading_halted マスクを注入したリプレイは決定論的で、
  入力順に依存しない。
- 単発失敗日の事後除外は禁止。検証不能時は復旧後連続5営業日の
  再走を要求する。

注入データのみの純粋コア。実口座・ネットワーク・壁時計に触れない。
新規戦略パラメータ0。現物限定・ブラックリストは変更しない。
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable, Optional, Tuple

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
REQUIRED_RERUN_DAYS_UNVERIFIABLE = 5
LOSS_CAP_YEN = 15_000


def _is_date(v) -> bool:
    return isinstance(v, date) and not isinstance(v, datetime)


def _bool(name, v):
    if not isinstance(v, bool):
        raise ValueError(f"{name} must be a bool")
    return v


def _count(name, v):
    if isinstance(v, bool) or not isinstance(v, int) or v < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return v


def _sha(name, v):
    if not isinstance(v, str) or not _SHA256_RE.match(v):
        raise ValueError(f"{name} must be a lowercase sha256 hex string")
    return v


# ---------------------------------------------------------------- 5点証拠
@dataclass(frozen=True)
class EvidenceBundle:
    """外部障害5点証拠。ハッシュは保存済み証拠のsha256（捏造防止）。"""
    jpx_announcement_sha256: str          # 1 JPX公式発表ハッシュ保存
    cross_halt_board_log_sha256: str      # 2 横断停止板ログ
    api_responses_1518_1520_sha256: str   # 3 15:18/15:20 API応答完全ログ
    three_point_reconciliation_ok: bool   # 4 前後三点照合
    user_approved: bool                   # 5 ユーザー承認

    def __post_init__(self):
        _sha("jpx_announcement_sha256", self.jpx_announcement_sha256)
        _sha("cross_halt_board_log_sha256", self.cross_halt_board_log_sha256)
        _sha("api_responses_1518_1520_sha256", self.api_responses_1518_1520_sha256)
        _bool("three_point_reconciliation_ok", self.three_point_reconciliation_ok)
        _bool("user_approved", self.user_approved)

    def missing_points(self) -> Tuple[str, ...]:
        out = []
        if not self.three_point_reconciliation_ok:
            out.append("three_point_reconciliation_missing")
        if not self.user_approved:
            out.append("user_approval_missing")
        return tuple(out)

    def is_complete(self) -> bool:
        return not self.missing_points()


# ------------------------------------------------------- 15:23残建玉の判定
@dataclass(frozen=True)
class ResidualVerdict:
    passed: bool                 # 残建玉>0 では常に False（自動免除なし）
    halt_required: bool
    reset_required: bool
    counted_loss_yen: int        # 実損失は100%通算（上限は別途判定側）
    remedy_satisfied: bool       # 5点証拠+無変更+回帰テスト時のみ True
    reasons: Tuple[str, ...]


def evaluate_residual_1523(*, residual_shares: int, realized_loss_yen: int,
                           evidence: Optional[EvidenceBundle] = None,
                           production_logic_unchanged: bool = False,
                           regression_test_added: bool = False) -> ResidualVerdict:
    _count("residual_shares", residual_shares)
    _count("realized_loss_yen", realized_loss_yen)
    _bool("production_logic_unchanged", production_logic_unchanged)
    _bool("regression_test_added", regression_test_added)
    if evidence is not None and not isinstance(evidence, EvidenceBundle):
        raise ValueError("evidence must be EvidenceBundle or None")
    if residual_shares == 0:
        return ResidualVerdict(True, False, False, realized_loss_yen, False, ())
    reasons = ["residual_position_1523_no_auto_exemption", "halt_and_reset_required"]
    remedy = bool(
        evidence is not None and evidence.is_complete()
        and production_logic_unchanged and regression_test_added)
    if remedy:
        reasons.append("remedy_satisfied_by_evidence_bundle_logic_unchanged")
    else:
        if evidence is None:
            reasons.append("evidence_bundle_missing")
        elif not evidence.is_complete():
            reasons.extend(evidence.missing_points())
        if not production_logic_unchanged:
            reasons.append("production_logic_changed")
        if not regression_test_added:
            reasons.append("regression_test_not_added")
    # 免除ではない: remedy充足でも passed=False / HALT+リセット維持
    return ResidualVerdict(False, True, True, realized_loss_yen, remedy, tuple(reasons))


# ----------------------------------------------------- 停止日の数えず延長
@dataclass(frozen=True)
class HaltDayRecord:
    trade_date: date
    is_market_halt_day: bool
    residual_shares_1523: int
    has_fault: bool
    round_trips: int

    def __post_init__(self):
        if not _is_date(self.trade_date):
            raise ValueError("trade_date must be a date")
        _bool("is_market_halt_day", self.is_market_halt_day)
        _bool("has_fault", self.has_fault)
        _count("residual_shares_1523", self.residual_shares_1523)
        _count("round_trips", self.round_trips)


@dataclass(frozen=True)
class EffectiveDays:
    counted_dates: Tuple[date, ...]    # 営業日として数える日
    extended_dates: Tuple[date, ...]   # 数えず延長する停止日
    counted_round_trips: int


def count_effective_days(records: Iterable[HaltDayRecord]) -> EffectiveDays:
    counted, extended, trips = [], [], 0
    seen = set()
    for r in records:
        if not isinstance(r, HaltDayRecord):
            raise ValueError("records must contain HaltDayRecord")
        if r.trade_date in seen:
            raise ValueError("duplicate record date")
        seen.add(r.trade_date)
        extendable = (r.is_market_halt_day and r.residual_shares_1523 == 0
                      and not r.has_fault)
        if extendable:
            if r.round_trips != 0:
                raise ValueError("halt extension day must have 0 round trips")
            extended.append(r.trade_date)
        else:
            counted.append(r.trade_date)
            trips += r.round_trips
    return EffectiveDays(tuple(counted), tuple(extended), trips)


# ------------------------------------------------------------- Pre-G2監査
@dataclass(frozen=True)
class Preg2DayRecord:
    trade_date: date
    total_bars: int
    claimed_as_pass: bool

    def __post_init__(self):
        if not _is_date(self.trade_date):
            raise ValueError("trade_date must be a date")
        _count("total_bars", self.total_bars)
        _bool("claimed_as_pass", self.claimed_as_pass)


@dataclass(frozen=True)
class Preg2Audit:
    passed: bool
    counted_dates: Tuple[date, ...]
    extended_dates: Tuple[date, ...]
    reasons: Tuple[str, ...]


def audit_preg2_days(records: Iterable[Preg2DayRecord]) -> Preg2Audit:
    counted, extended, reasons = [], [], []
    seen = set()
    for r in records:
        if not isinstance(r, Preg2DayRecord):
            raise ValueError("records must contain Preg2DayRecord")
        if r.trade_date in seen:
            raise ValueError("duplicate record date")
        seen.add(r.trade_date)
        if r.total_bars == 0:
            # 終日0バー日は合格算入禁止。数えず前方向へ延長するだけ。
            extended.append(r.trade_date)
            if r.claimed_as_pass:
                reasons.append("zero_bar_day_pass_claim_rejected")
        else:
            counted.append(r.trade_date)
    return Preg2Audit(not reasons, tuple(counted), tuple(extended), tuple(reasons))


# ------------------------------------------- trading_haltedマスク注入リプレイ
@dataclass(frozen=True)
class ReplayEvent:
    trade_date: date
    code: str
    is_exit: bool  # False=新規, True=決済（決済はマスク中でも通過）

    def __post_init__(self):
        if not _is_date(self.trade_date):
            raise ValueError("trade_date must be a date")
        if not isinstance(self.code, str) or not self.code:
            raise ValueError("code must be a non-empty str")
        _bool("is_exit", self.is_exit)


def replay_with_halt_mask(events: Iterable[ReplayEvent],
                          halt_mask: Iterable[Tuple[date, str]]) -> Tuple[ReplayEvent, ...]:
    """(date, code) が halt マスクにある新規イベントだけを遮断する決定論的リプレイ。

    入力順に依存しないよう (date, code, is_exit) で安定ソートしてから処理する。
    同一入力では何度実行しても同一出力を返す。
    """
    mask = set()
    for item in halt_mask:
        if (not isinstance(item, tuple) or len(item) != 2
                or not _is_date(item[0]) or not isinstance(item[1], str) or not item[1]):
            raise ValueError("halt_mask entries must be (date, code) tuples")
        mask.add(item)
    evs = []
    for e in events:
        if not isinstance(e, ReplayEvent):
            raise ValueError("events must contain ReplayEvent")
        evs.append(e)
    evs.sort(key=lambda e: (e.trade_date, e.code, e.is_exit))
    out = tuple(e for e in evs
                if e.is_exit or (e.trade_date, e.code) not in mask)
    return out


def replay_output_digest(output: Iterable[ReplayEvent]) -> str:
    h = hashlib.sha256()
    for e in output:
        h.update(f"{e.trade_date.isoformat()}|{e.code}|{int(e.is_exit)}\n".encode())
    return h.hexdigest()


# --------------------------------------------------------- 事後除外の禁止
@dataclass(frozen=True)
class ExclusionVerdict:
    allowed: bool
    required_rerun_days: int
    reasons: Tuple[str, ...]


def request_posthoc_exclusion(*, is_single_failure_day: bool,
                              verifiable: bool) -> ExclusionVerdict:
    _bool("is_single_failure_day", is_single_failure_day)
    _bool("verifiable", verifiable)
    if is_single_failure_day:
        return ExclusionVerdict(
            False,
            0 if verifiable else REQUIRED_RERUN_DAYS_UNVERIFIABLE,
            ("single_day_posthoc_exclusion_forbidden",)
            + (() if verifiable else ("unverifiable_requires_5_consecutive_rerun_days",)))
    # 単発でない場合でも本モジュールは除外を許可しない（除外経路を持たない）
    return ExclusionVerdict(False, 0, ("posthoc_exclusion_not_supported",))
