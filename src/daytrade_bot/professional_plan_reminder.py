"""kabuステーション Professional プラン維持リマインダーの純粋判定コア。

PLAN.md: Professional の維持には「前々々月〜前営業日」に少なくとも1回の
約定実績が要り、途切れると API が停止するため、Paper 期間中は状態を定期的に
確認しリマインドする。この維持条件のためであっても信用取引は絶対に使わず、
必要な約定は現物取引の範囲だけで扱う。

このモジュールは通知専用である。銘柄・数量・価格・注文を推奨せず、発注も
取消もしない。口座開設と実際の約定はユーザー本人の操作である。入力は注入
データのみで、壁時計・ファイル・ネットワーク・口座には触れない。標準ライブラリのみ。

重要（境界の扱い）: PLAN は「前々々月」の正確な暦上の開始日を定義していない。
本モジュールはその境界を推測も計算もしない。呼び出し側が window_start を
明示的に渡すこと。運用で使う前に、その値は証券会社の公式ルールと照合して
検証されていなければならない。window_end は注入された営業日カレンダー上で
as_of より厳密に前の最新営業日とし、as_of 当日の約定はまだ数えない。

判定:
- satisfied: 窓内の現物約定があり、最新の経過営業日数 < warn_age_business_days
- at_risk:   窓内の現物約定があるが、経過営業日数 >= warn_age_business_days
- lapsed:    窓内の現物約定がなく、records_complete=True
- unknown:   窓内の現物約定がなく、records_complete=False
経過営業日数 = カレンダー上で最新適格約定日より後〜window_end（含む）の営業日数。
信用約定は決して数えず、窓内にあれば別の理由コードで可視化し、現物で充足していても通知対象にする。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Optional, Sequence, Tuple

CASH = "cash"
MARGIN = "margin"
ACTION_NOTIFY = "notify_user"
ACTION_NONE = "none"

R_QUALIFIED = "qualifying_cash_execution_in_window"
R_AGING = "latest_qualifying_execution_at_or_over_warn_age"
R_LAPSED = "no_qualifying_execution_records_complete"
R_UNKNOWN = "no_qualifying_execution_records_incomplete"
R_INCOMPLETE = "execution_records_incomplete"
R_MARGIN = "margin_execution_in_window_never_counts_cash_only"
R_BEFORE = "cash_execution_before_window_start_not_counted"
R_AFTER = "cash_execution_after_window_end_not_yet_counted"


def _date(name: str, v: object) -> date:
    if isinstance(v, datetime) or not isinstance(v, date):
        raise ValueError(f"{name} must be a date (not datetime)")
    return v


@dataclass(frozen=True)
class ExecutionRecord:
    executed_on: date
    account_type: str

    def __post_init__(self) -> None:
        _date("executed_on", self.executed_on)
        if self.account_type not in (CASH, MARGIN):
            raise ValueError(f"unknown account_type: {self.account_type!r}")


@dataclass(frozen=True)
class ReminderResult:
    status: str
    reminder_due: bool
    action: str
    window_start: date
    window_end: date
    latest_qualifying_date: Optional[date]
    qualifying_count: int
    age_business_days: Optional[int]
    reasons: Tuple[str, ...]


def evaluate_professional_plan(
    as_of: date,
    business_days: Sequence[date],
    window_start: date,
    executions: Sequence[ExecutionRecord],
    records_complete: bool,
    warn_age_business_days: int,
) -> ReminderResult:
    as_of = _date("as_of", as_of)
    window_start = _date("window_start", window_start)
    cal = tuple(_date("business_days[]", d) for d in business_days)
    if any(a >= b for a, b in zip(cal, cal[1:])):
        raise ValueError("business_days must be strictly increasing")
    if not isinstance(records_complete, bool):
        raise ValueError("records_complete must be a bool")
    if isinstance(warn_age_business_days, bool) or not isinstance(
            warn_age_business_days, int) or warn_age_business_days <= 0:
        raise ValueError("warn_age_business_days must be a positive int")

    prior = [d for d in cal if d < as_of]
    if not prior:
        raise ValueError("no business day strictly before as_of in calendar")
    window_end = prior[-1]
    if window_start > window_end:
        raise ValueError("window_start is after window_end")

    cal_set = set(cal)
    qualifying = []
    margin_in_window = before = after = False
    for i, ex in enumerate(executions):
        if not isinstance(ex, ExecutionRecord):
            raise ValueError(f"executions[{i}] must be an ExecutionRecord")
        d = ex.executed_on
        if d > as_of:
            raise ValueError(f"execution dated after as_of: {d}")
        in_window = window_start <= d <= window_end
        if ex.account_type == MARGIN:
            margin_in_window |= in_window
            continue
        if in_window:
            if d not in cal_set:
                raise ValueError(f"cash execution on non-business day: {d}")
            qualifying.append(d)
        elif d < window_start:
            before = True
        else:
            after = True

    reasons = []
    if qualifying:
        latest = max(qualifying)
        age = sum(1 for d in cal if latest < d <= window_end)
        if age >= warn_age_business_days:
            status = "at_risk"
            reasons += [R_QUALIFIED, R_AGING]
        else:
            status = "satisfied"
            reasons.append(R_QUALIFIED)
    else:
        latest, age = None, None
        status = "lapsed" if records_complete else "unknown"
        reasons.append(R_LAPSED if records_complete else R_UNKNOWN)
    if not records_complete:
        reasons.append(R_INCOMPLETE)
    if margin_in_window:
        reasons.append(R_MARGIN)
    if before:
        reasons.append(R_BEFORE)
    if after:
        reasons.append(R_AFTER)

    due = status != "satisfied" or margin_in_window
    return ReminderResult(
        status=status,
        reminder_due=due,
        action=ACTION_NOTIFY if due else ACTION_NONE,
        window_start=window_start,
        window_end=window_end,
        latest_qualifying_date=latest,
        qualifying_count=len(qualifying),
        age_business_days=age,
        reasons=tuple(reasons),
    )
