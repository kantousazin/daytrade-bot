"""PRO-2: Professional プラン維持判定の Fail-Closed 再設計（後継コア）。

既存 ``professional_plan_reminder.py`` は変更しない。本モジュールは
2026-12-13 agy 判定で確定した再設計を独立モジュールとして実装する:

- 保守境界: 未確定の間は窓開始=前々月月初・終端=2営業日前を強制する。
  公式境界が確定した場合のみ ``boundary_confirmed=True`` と公式窓の
  併給を必須とし、その値を使う。未確定なのに公式値を渡す／確定した
  のに公式値が無い、はどちらも ValueError で fail-closed。
- 2軸分離: 現在の適用状態（current_status）と次回判定に向けた継続
  可否（continuation_status）を別フィールドで返す。単一 status へ
  混同しない。
- 口座前提必須: 信用または先物OP口座の開設確認（account_open）が
  True でなければ satisfied は決して返さない（None=未確認・
  False=未充足はどちらも不成立）。
- ホワイトリスト: 適格な約定は国内現物株の通常売買のみ。除外4種
  （品受品渡／SQ決済／TOB／外貨取引）と信用・先物等、それに不明な
  区分は全て不適格として理由コードで可視化する。
- 初回期間: 確認済みの初回適用期間内では「実績なし=lapsed」の誤報を
  抑止し特例適用として返す。初回期間が未確認なら特例なし（安全側）。
- リマインド梯子: 実期限（最新適格約定が窓から外れる日＝約定月の
  翌々々月第1営業日。初回期間中はその終了日の翌営業日）から逆算した
  営業日数で 20/10/5/1/0 の固定段階を返す。任意の warn_age は無い。

通知専用である。銘柄・数量・価格・時期の推奨フィールドは持たず、
発注系の値も返さない。入力は注入データのみで、壁時計・ファイル・
ネットワーク・口座には触れない。標準ライブラリのみ。DSR計上0試行。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional, Sequence, Tuple

ELIGIBLE_CATEGORY = "domestic_cash_stock_normal"
EXCLUDED_CATEGORIES = (
    "receipt_delivery",   # 品受・品渡
    "sq_settlement",      # SQ決済
    "tob_offer",          # TOB
    "foreign_currency",   # 外貨取引
)

REMINDER_RUNGS_BUSINESS_DAYS = (20, 10, 5, 1, 0)

BOUNDARY_CONSERVATIVE = "conservative"
BOUNDARY_OFFICIAL = "official"

CURRENT_INITIAL = "applied_initial_period"
CURRENT_QUALIFIED = "qualified"
CURRENT_NOT_QUALIFIED = "not_qualified"
CURRENT_UNKNOWN = "unknown"

CONT_SECURE = "secure"
CONT_AT_RISK = "at_risk"
CONT_LAPSED = "lapsed"
CONT_UNKNOWN = "unknown"

R_CONSERVATIVE = "conservative_boundary_applied"
R_OFFICIAL = "official_boundary_applied"
R_QUALIFIED = "qualifying_execution_in_window"
R_INITIAL = "initial_period_applies_no_false_lapse"
R_PREREQ_UNCONFIRMED = "account_prerequisite_unconfirmed"
R_PREREQ_UNMET = "account_prerequisite_unmet"
R_INCOMPLETE = "execution_records_incomplete"
R_EXCLUDED = "excluded_category_execution_never_counts"
R_NONWHITELIST = "non_whitelist_execution_never_counts"
R_UNKNOWN_CATEGORY = "unknown_category_execution_never_counts"
R_BEFORE = "eligible_execution_before_window_start_not_counted"
R_AFTER = "eligible_execution_after_window_end_not_counted"


def _date(name: str, v: object) -> date:
    if isinstance(v, datetime) or not isinstance(v, date):
        raise ValueError(f"{name} must be a date (not datetime)")
    return v


def _add_months(year: int, month: int, delta: int) -> Tuple[int, int]:
    total = (year * 12 + (month - 1)) + delta
    return total // 12, total % 12 + 1


@dataclass(frozen=True)
class AccountPrerequisites:
    """口座前提。account_open=None は未確認（satisfied を返さない）。"""

    account_open: Optional[bool]

    def __post_init__(self) -> None:
        if self.account_open is not None and not isinstance(
                self.account_open, bool):
            raise ValueError("account_open must be a bool or None")


@dataclass(frozen=True)
class CategorizedExecution:
    executed_on: date
    category: str

    def __post_init__(self) -> None:
        _date("executed_on", self.executed_on)
        if not isinstance(self.category, str) or not self.category:
            raise ValueError("category must be a non-empty str")


@dataclass(frozen=True)
class ProfessionalPlanResult:
    current_status: str
    continuation_status: str
    satisfied: bool
    applied: bool
    boundary_mode: str
    window_start: date
    window_end: date
    latest_qualifying_date: Optional[date]
    qualifying_count: int
    ineligible_count: int
    deadline: Optional[date]
    business_days_until_deadline: Optional[int]
    reminder_stage: str
    reminder_due: bool
    reasons: Tuple[str, ...]


def _signed_business_days(cal: Sequence[date], start: date,
                          end: date) -> int:
    """[start, end) の営業日数。end < start なら符号反転して数える。"""
    if end >= start:
        return sum(1 for d in cal if start <= d < end)
    return -sum(1 for d in cal if end <= d < start)


def _reminder_stage(days: Optional[int]) -> str:
    if days is None:
        return "unknown"
    if days < 0:
        return "overdue"
    if days > 20:
        return "none"
    if days > 10:
        return "watch_20"
    if days > 5:
        return "warn_10"
    if days > 1:
        return "urgent_5"
    if days == 1:
        return "final_1"
    return "due_0"


def evaluate_professional_plan_v2(
    as_of: date,
    business_days: Sequence[date],
    executions: Sequence[CategorizedExecution],
    records_complete: bool,
    prerequisites: AccountPrerequisites,
    *,
    boundary_confirmed: bool = False,
    official_window_start: Optional[date] = None,
    official_window_end: Optional[date] = None,
    initial_period_end: Optional[date] = None,
    initial_period_confirmed: bool = False,
) -> ProfessionalPlanResult:
    as_of = _date("as_of", as_of)
    cal = tuple(_date("business_days[]", d) for d in business_days)
    if any(a >= b for a, b in zip(cal, cal[1:])):
        raise ValueError("business_days must be strictly increasing")
    if not isinstance(records_complete, bool):
        raise ValueError("records_complete must be a bool")
    if not isinstance(prerequisites, AccountPrerequisites):
        raise ValueError("prerequisites must be AccountPrerequisites")
    if not isinstance(boundary_confirmed, bool) or not isinstance(
            initial_period_confirmed, bool):
        raise ValueError("confirmation flags must be bool")
    if initial_period_end is not None:
        initial_period_end = _date("initial_period_end", initial_period_end)
    if initial_period_end is not None and not initial_period_confirmed:
        # 未確認の初回期間は特例として使わない（安全側）が、値自体は
        # 受け取り無視する。確認済みなのに終了日が無いのは呼び出し側
        # の不整合として扱わない（特例なしと同義）。
        pass

    prior = [d for d in cal if d < as_of]
    if len(prior) < 2:
        raise ValueError("need at least 2 business days before as_of")

    reasons = []
    if boundary_confirmed:
        if official_window_start is None or official_window_end is None:
            raise ValueError(
                "official window is required when boundary_confirmed")
        window_start = _date("official_window_start", official_window_start)
        window_end = _date("official_window_end", official_window_end)
        if window_start > window_end:
            raise ValueError("official window_start is after window_end")
        if window_end >= as_of:
            raise ValueError("official window_end must be before as_of")
        boundary_mode = BOUNDARY_OFFICIAL
        reasons.append(R_OFFICIAL)
    else:
        if official_window_start is not None or (
                official_window_end is not None):
            raise ValueError(
                "official window supplied before boundary is confirmed")
        sy, sm = _add_months(as_of.year, as_of.month, -2)
        window_start = date(sy, sm, 1)
        window_end = prior[-2]  # 保守終端: 2営業日前
        boundary_mode = BOUNDARY_CONSERVATIVE
        reasons.append(R_CONSERVATIVE)

    cal_set = set(cal)
    qualifying = []
    latest_any_eligible: Optional[date] = None
    ineligible = 0
    saw_excluded = saw_nonwhitelist = saw_unknown = False
    before = after = False
    known_noneligible = set(EXCLUDED_CATEGORIES) | {
        "margin_stock", "futures_options", "domestic_cash_stock_other"}
    for i, ex in enumerate(executions):
        if not isinstance(ex, CategorizedExecution):
            raise ValueError(
                f"executions[{i}] must be a CategorizedExecution")
        d = ex.executed_on
        if d > as_of:
            raise ValueError(f"execution dated after as_of: {d}")
        if ex.category == ELIGIBLE_CATEGORY:
            if latest_any_eligible is None or d > latest_any_eligible:
                latest_any_eligible = d
            if window_start <= d <= window_end:
                if d not in cal_set:
                    raise ValueError(
                        f"eligible execution on non-business day: {d}")
                qualifying.append(d)
            elif d < window_start:
                before = True
            else:
                after = True
        else:
            ineligible += 1
            if ex.category in EXCLUDED_CATEGORIES:
                saw_excluded = True
            elif ex.category in known_noneligible:
                saw_nonwhitelist = True
            else:
                saw_unknown = True
    if saw_excluded:
        reasons.append(R_EXCLUDED)
    if saw_nonwhitelist:
        reasons.append(R_NONWHITELIST)
    if saw_unknown:
        reasons.append(R_UNKNOWN_CATEGORY)
    if before:
        reasons.append(R_BEFORE)
    if after:
        reasons.append(R_AFTER)
    if not records_complete:
        reasons.append(R_INCOMPLETE)

    prereq_ok = prerequisites.account_open is True
    if prerequisites.account_open is None:
        reasons.append(R_PREREQ_UNCONFIRMED)
    elif prerequisites.account_open is False:
        reasons.append(R_PREREQ_UNMET)

    in_initial = (
        initial_period_confirmed and initial_period_end is not None
        and as_of <= initial_period_end)

    latest = max(qualifying) if qualifying else None
    deadline: Optional[date] = None
    if in_initial:
        current = CURRENT_INITIAL
        reasons.append(R_INITIAL)
        # 初回期間の実期限は終了日の翌営業日（その日以降は通常判定）。
        later = [d for d in cal if d > initial_period_end]
        deadline = later[0] if later else initial_period_end
    elif qualifying and prereq_ok:
        current = CURRENT_QUALIFIED
        reasons.append(R_QUALIFIED)
    elif qualifying:
        # 実績はあっても口座前提が満たされなければ充足とは言わない。
        current = CURRENT_NOT_QUALIFIED
    elif records_complete:
        current = CURRENT_NOT_QUALIFIED
    else:
        current = CURRENT_UNKNOWN

    if latest_any_eligible is not None:
        dy, dm = _add_months(
            latest_any_eligible.year, latest_any_eligible.month, 3)
        first = date(dy, dm, 1)
        later = [d for d in cal if d >= first]
        # 第1営業日がカレンダー範囲外なら暦日をそのまま期限とする。
        exec_deadline = later[0] if later else first
        deadline = exec_deadline if deadline is None else min(
            deadline, exec_deadline)

    satisfied = current in (CURRENT_QUALIFIED, CURRENT_INITIAL) and prereq_ok
    applied = current in (CURRENT_QUALIFIED, CURRENT_INITIAL)

    if deadline is None:
        days_until = None
        if current == CURRENT_NOT_QUALIFIED and records_complete:
            continuation = CONT_LAPSED
        else:
            continuation = CONT_UNKNOWN
    else:
        days_until = _signed_business_days(cal, as_of, deadline)
        if days_until < 0:
            continuation = CONT_LAPSED
        elif days_until <= 10:
            continuation = CONT_AT_RISK
        else:
            continuation = CONT_SECURE

    stage = _reminder_stage(days_until) if deadline is not None else (
        "overdue" if continuation == CONT_LAPSED else "unknown")
    reminder_due = (
        stage != "none"
        or continuation in (CONT_LAPSED, CONT_AT_RISK)
        or current in (CURRENT_NOT_QUALIFIED, CURRENT_UNKNOWN))

    return ProfessionalPlanResult(
        current_status=current,
        continuation_status=continuation,
        satisfied=satisfied,
        applied=applied,
        boundary_mode=boundary_mode,
        window_start=window_start,
        window_end=window_end,
        latest_qualifying_date=latest,
        qualifying_count=len(qualifying),
        ineligible_count=ineligible,
        deadline=deadline,
        business_days_until_deadline=days_until,
        reminder_stage=stage,
        reminder_due=bool(reminder_due),
        reasons=tuple(reasons),
    )
