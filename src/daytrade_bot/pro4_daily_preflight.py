"""PRO-4: 日次定期確認・プリフライト注入の配線（通知専用）。

2026-12-13 agy 判定（PRO節）の PRO-4 を、PRO-2／PRO-3 の後継として
独立モジュールで実装する。既存モジュールは変更しない。

- 注入のみ: 営業日カレンダー・保守境界・約定記録・口座前提は全て
 引数またはプロバイダ（呼び出し可能オブジェクト）で注入する。
 壁時計・ネットワーク・口座・発注系APIには触れず、発注系モジュール
 の import 自体を行わない。
- 欠損時は unknown 強制＋G2新規開始ブロック: カレンダー欠損／空、
 記録欠損、口座前提欠損、プロバイダの None 返却／例外のいずれでも
 status=unknown とし g2_new_start_allowed=False にする。不足した
 値を捏造・補完しない。欠損種別は理由コードで全件列挙する。
- 欠損でない場合: PRO-2 で Professional 判定を行い、その deadline
 を PRO-3 のホライズンゲート（phase=g2）へ渡す。G2新規開始は
 「PRO-2 satisfied かつ PRO-3 allowed」の時のみ許可する。
- 型不正（datetime混入・非bool等）は ValueError で fail-closed し、
 unknown へは倒さない。PRO-2／PRO-3 がデータ不足で ValueError を
 返す場合は unknown へ倒してブロックする。

通知専用である。銘柄・数量・価格・発注・推奨フィールドは持たない。
標準ライブラリのみ。DSR計上0試行。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional, Sequence, Tuple

from .pro2_professional_plan import (
    AccountPrerequisites,
    CategorizedExecution,
    ProfessionalPlanResult,
    evaluate_professional_plan_v2,
)
from .pro3_horizon_gate import (
    HorizonGateResult,
    evaluate_horizon_gate,
)

STATUS_OK = "ok"
STATUS_BLOCKED = "blocked"
STATUS_UNKNOWN = "unknown"

EXIT_OK = 0
EXIT_BLOCKED = 2
EXIT_UNKNOWN = 3

_EXIT_BY_STATUS = {
    STATUS_OK: EXIT_OK,
    STATUS_BLOCKED: EXIT_BLOCKED,
    STATUS_UNKNOWN: EXIT_UNKNOWN,
}

R_ALL_PRESENT = "all_inputs_present"
R_CALENDAR_MISSING = "calendar_missing"
R_CALENDAR_EMPTY = "calendar_empty"
R_RECORDS_MISSING = "execution_records_missing"
R_RECORDS_FLAG_MISSING = "records_complete_flag_missing"
R_PREREQ_MISSING = "account_prerequisites_missing"
R_PROVIDER_FAILED = "injected_provider_failed_or_returned_none"
R_EVALUATION_UNAVAILABLE = "evaluation_unavailable_insufficient_data"
R_PLAN_SATISFIED = "professional_plan_satisfied"
R_PLAN_NOT_SATISFIED = "professional_plan_not_satisfied"
R_HORIZON_ALLOWED = "horizon_gate_allowed"
R_HORIZON_BLOCKED = "horizon_gate_blocked"

_FORBIDDEN_FIELDS = {
    "token", "password", "secret", "api_key", "account", "account_id",
    "balance", "symbol", "code", "quantity", "qty", "price",
}


def _date(name: str, v: object) -> date:
    if isinstance(v, datetime) or not isinstance(v, date):
        raise ValueError(f"{name} must be a date (not datetime)")
    return v


def _bool_or_none(name: str, v: object) -> Optional[bool]:
    if v is not None and not isinstance(v, bool):
        raise ValueError(f"{name} must be a bool or None")
    return v  # type: ignore[return-value]


@dataclass(frozen=True)
class DailyPreflightResult:
    business_day: date
    status: str
    exit_code: int
    g2_new_start_allowed: bool
    plan_current_status: Optional[str]
    plan_continuation_status: Optional[str]
    reminder_stage: Optional[str]
    reminder_due: Optional[bool]
    horizon_status: Optional[str]
    horizon_business_days: Optional[int]
    reasons: Tuple[str, ...]

    def __post_init__(self) -> None:
        _date("business_day", self.business_day)
        if self.status not in _EXIT_BY_STATUS:
            raise ValueError("unknown status")
        if self.exit_code != _EXIT_BY_STATUS[self.status]:
            raise ValueError("exit_code does not match status")
        if not isinstance(self.g2_new_start_allowed, bool):
            raise ValueError("g2_new_start_allowed must be a bool")
        if self.status == STATUS_UNKNOWN:
            if self.g2_new_start_allowed:
                raise ValueError("unknown must block G2 new start")
            if self.plan_current_status is not None:
                raise ValueError("unknown must not carry a plan status")
            if self.horizon_status is not None:
                raise ValueError("unknown must not carry a horizon status")
        if self.status == STATUS_OK and not self.g2_new_start_allowed:
            raise ValueError("ok must allow G2 new start")
        if self.status == STATUS_BLOCKED and self.g2_new_start_allowed:
            raise ValueError("blocked must not allow G2 new start")


def _unknown(business_day: date,
             reasons: Sequence[str]) -> DailyPreflightResult:
    return DailyPreflightResult(
        business_day=business_day, status=STATUS_UNKNOWN,
        exit_code=EXIT_UNKNOWN, g2_new_start_allowed=False,
        plan_current_status=None, plan_continuation_status=None,
        reminder_stage=None, reminder_due=None,
        horizon_status=None, horizon_business_days=None,
        reasons=tuple(reasons))


def evaluate_daily_preflight(
    *,
    business_day: date,
    business_days: Optional[Sequence[date]],
    executions: Optional[Sequence[CategorizedExecution]],
    records_complete: Optional[bool],
    prerequisites: Optional[AccountPrerequisites],
    boundary_confirmed: bool = False,
    official_window_start: Optional[date] = None,
    official_window_end: Optional[date] = None,
    initial_period_end: Optional[date] = None,
    initial_period_confirmed: bool = False,
) -> DailyPreflightResult:
    """日次定期確認の純関数。欠損は unknown、型不正は ValueError。"""
    business_day = _date("business_day", business_day)
    _bool_or_none("records_complete", records_complete)
    if not isinstance(boundary_confirmed, bool) or not isinstance(
            initial_period_confirmed, bool):
        raise ValueError("confirmation flags must be bool")
    if prerequisites is not None and not isinstance(
            prerequisites, AccountPrerequisites):
        raise ValueError("prerequisites must be AccountPrerequisites")
    if executions is not None:
        for i, ex in enumerate(executions):
            if not isinstance(ex, CategorizedExecution):
                raise ValueError(
                    f"executions[{i}] must be a CategorizedExecution")
    if official_window_start is not None:
        official_window_start = _date(
            "official_window_start", official_window_start)
    if official_window_end is not None:
        official_window_end = _date(
            "official_window_end", official_window_end)
    if initial_period_end is not None:
        initial_period_end = _date("initial_period_end", initial_period_end)

    reasons = []
    if business_days is None:
        reasons.append(R_CALENDAR_MISSING)
        cal: Tuple[date, ...] = ()
    else:
        cal = tuple(_date("business_days[]", d) for d in business_days)
        if any(a >= b for a, b in zip(cal, cal[1:])):
            raise ValueError("business_days must be strictly increasing")
        if not cal:
            reasons.append(R_CALENDAR_EMPTY)
    if executions is None:
        reasons.append(R_RECORDS_MISSING)
    if records_complete is None:
        reasons.append(R_RECORDS_FLAG_MISSING)
    if prerequisites is None:
        reasons.append(R_PREREQ_MISSING)
    if reasons:
        return _unknown(business_day, reasons)

    reasons.append(R_ALL_PRESENT)
    try:
        plan: ProfessionalPlanResult = evaluate_professional_plan_v2(
            business_day, cal, executions, records_complete, prerequisites,
            boundary_confirmed=boundary_confirmed,
            official_window_start=official_window_start,
            official_window_end=official_window_end,
            initial_period_end=initial_period_end,
            initial_period_confirmed=initial_period_confirmed)
        horizon: HorizonGateResult = evaluate_horizon_gate(
            phase="g2", as_of=business_day, business_days=cal,
            deadline=plan.deadline, inputs_confirmed=True,
            records_complete=bool(records_complete),
            account_prerequisite_met=(
                prerequisites.account_open
                if prerequisites is not None else None))
    except ValueError:
        # 型は上で担保済みのため、ここでの ValueError はデータ不足
        # （事前営業日不足・as_of のカレンダー外・カレンダーの期限
        # 未被覆等）として unknown へ倒し、開始をブロックする。
        reasons.append(R_EVALUATION_UNAVAILABLE)
        return _unknown(business_day, reasons)

    if plan.satisfied:
        reasons.append(R_PLAN_SATISFIED)
    else:
        reasons.append(R_PLAN_NOT_SATISFIED)
    if horizon.status == "allowed":
        reasons.append(R_HORIZON_ALLOWED)
    else:
        reasons.append(R_HORIZON_BLOCKED)
    allowed = bool(plan.satisfied and horizon.status == "allowed")
    return DailyPreflightResult(
        business_day=business_day,
        status=STATUS_OK if allowed else STATUS_BLOCKED,
        exit_code=EXIT_OK if allowed else EXIT_BLOCKED,
        g2_new_start_allowed=allowed,
        plan_current_status=plan.current_status,
        plan_continuation_status=plan.continuation_status,
        reminder_stage=plan.reminder_stage,
        reminder_due=plan.reminder_due,
        horizon_status=horizon.status,
        horizon_business_days=horizon.horizon_business_days,
        reasons=tuple(reasons))


def _call_provider(provider: Optional[Callable[[], object]],
                   reasons: list) -> object:
    if provider is None:
        reasons.append(R_PROVIDER_FAILED)
        return None
    try:
        value = provider()
    except Exception:
        # 例外内容（秘密値を含みうる）は結果へ出さない。
        reasons.append(R_PROVIDER_FAILED)
        return None
    if value is None:
        reasons.append(R_PROVIDER_FAILED)
    return value


def run_preflight(
    *,
    business_day: date,
    calendar_provider: Optional[Callable[[], object]],
    records_provider: Optional[Callable[[], object]],
    prerequisites_provider: Optional[Callable[[], object]],
    boundary_confirmed: bool = False,
    official_window_start: Optional[date] = None,
    official_window_end: Optional[date] = None,
    initial_period_end: Optional[date] = None,
    initial_period_confirmed: bool = False,
) -> DailyPreflightResult:
    """プロバイダ注入経路。records_provider は (executions,
    records_complete) の組を返す。None／例外は欠損として unknown。"""
    business_day = _date("business_day", business_day)
    reasons: list = []
    cal = _call_provider(calendar_provider, reasons)
    rec = _call_provider(records_provider, reasons)
    prereq = _call_provider(prerequisites_provider, reasons)
    if reasons:
        return _unknown(business_day, reasons)
    executions, records_complete = rec  # type: ignore[misc]
    return evaluate_daily_preflight(
        business_day=business_day,
        business_days=cal,  # type: ignore[arg-type]
        executions=executions, records_complete=records_complete,
        prerequisites=prereq,  # type: ignore[arg-type]
        boundary_confirmed=boundary_confirmed,
        official_window_start=official_window_start,
        official_window_end=official_window_end,
        initial_period_end=initial_period_end,
        initial_period_confirmed=initial_period_confirmed)


@dataclass(frozen=True)
class DailyPreflightRecord:
    business_day: date
    status: str
    exit_code: int
    g2_new_start_allowed: bool
    horizon_status: Optional[str]

    _FIELDS = ("business_day", "status", "exit_code",
               "g2_new_start_allowed", "horizon_status")

    def __post_init__(self) -> None:
        _date("business_day", self.business_day)
        if self.status not in _EXIT_BY_STATUS:
            raise ValueError("unknown status")
        if self.exit_code != _EXIT_BY_STATUS[self.status]:
            raise ValueError("exit_code does not match status")
        if self.status == STATUS_UNKNOWN and self.horizon_status is not None:
            raise ValueError("unknown record must not carry horizon status")
        if self.g2_new_start_allowed and self.status != STATUS_OK:
            raise ValueError("only ok may allow G2 new start")

    def to_dict(self) -> dict:
        return {
            "business_day": self.business_day.isoformat(),
            "status": self.status,
            "exit_code": self.exit_code,
            "g2_new_start_allowed": self.g2_new_start_allowed,
            "horizon_status": self.horizon_status,
        }

    @classmethod
    def from_dict(cls, data: object) -> "DailyPreflightRecord":
        if not isinstance(data, dict):
            raise ValueError("record must be a dict")
        keys = set(data)
        if keys & _FORBIDDEN_FIELDS:
            raise ValueError("record contains a forbidden field")
        if keys != set(cls._FIELDS):
            raise ValueError("record fields must match the whitelist")
        return cls(
            business_day=date.fromisoformat(data["business_day"]),
            status=data["status"], exit_code=data["exit_code"],
            g2_new_start_allowed=data["g2_new_start_allowed"],
            horizon_status=data["horizon_status"])


class DailyPreflightLedger:
    """追記専用JSONL台帳。同日の重複記録は拒否する。"""

    def __init__(self, path: object) -> None:
        self._path = Path(path)  # type: ignore[arg-type]
        self._records: list = []
        if self._path.exists():
            raw = self._path.read_bytes()
            if raw and not raw.endswith(b"\n"):
                raise ValueError(
                    "ledger file does not end with a newline; "
                    "refusing to auto-repair")
            for line in raw.decode("utf-8").splitlines():
                if line.strip():
                    self._records.append(
                        DailyPreflightRecord.from_dict(json.loads(line)))
            days = [r.business_day for r in self._records]
            if len(days) != len(set(days)):
                raise ValueError("ledger contains duplicate day")

    @property
    def records(self) -> Tuple[DailyPreflightRecord, ...]:
        return tuple(self._records)

    def record(self, result: DailyPreflightResult) -> DailyPreflightRecord:
        rec = DailyPreflightRecord(
            business_day=result.business_day, status=result.status,
            exit_code=result.exit_code,
            g2_new_start_allowed=result.g2_new_start_allowed,
            horizon_status=result.horizon_status)
        if any(r.business_day == result.business_day
               for r in self._records):
            raise ValueError("duplicate record for day")
        line = json.dumps(rec.to_dict(), ensure_ascii=False,
                          sort_keys=True) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        self._records.append(rec)
        return rec
