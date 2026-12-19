"""PRO-3: Pre-G2/G2開始前「確定維持ホライズン」ゲートと台帳規律。

2026-12-13 agy 判定（PRO節）で確定した開始前ゲートを、PRO-2 の後継
として独立モジュールで実装する。既存モジュールは変更しない。

- 確定扱いの条件: 入力が全て確認済みの時だけ維持ホライズンを数値で
 返す。未確認入力（inputs_confirmed でない／記録不完全／口座前提が
 True でない／期限なし）が1つでもあればホライズンは None（確定
 扱いしない）で開始をブロックする。
- ホライズン: 営業日カレンダー上の [as_of, deadline) の営業日数
 （PRO-2 の _signed_business_days と同一規約）。as_of はカレンダー
 内の営業日でなければならず、カレンダーが deadline を覆わない
 （deadline 以降の営業日が無い）場合は数え切れないため ValueError
 で fail-closed。
- 開始ブロック: pre_g2 は必要 5営業日、g2 は必要 20営業日（境界
 余裕を含む運用定数）。ちょうど必要日数は許可、未満はブロック。
- 終了コード: allowed=0／insufficient_horizon=2／
 unconfirmed_inputs=3／deadline_passed=4 を固定で分ける。
- G2途中規律: 計画休止は禁止（ValueError）。途中停止は障害として
 のみ扱い、リセット記録なしの再開は ValueError。同一凍結戦略
 （フィンガープリント一致・変更なし）の再走のみ DSR +0、変更を
 伴えば +1。

通知・判定専用である。銘柄・数量・価格・発注・推奨フィールドは
持たない。評価関数は注入データのみで純粋、台帳クラスだけが明示
パスへ追記する。標準ライブラリのみ。DSR計上0試行。
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Optional, Sequence, Tuple

REQUIRED_BUSINESS_DAYS = {"pre_g2": 5, "g2": 20}

STATUS_ALLOWED = "allowed"
STATUS_INSUFFICIENT = "blocked_insufficient_horizon"
STATUS_UNCONFIRMED = "blocked_unconfirmed_inputs"
STATUS_PASSED = "blocked_deadline_passed"

EXIT_ALLOWED = 0
EXIT_INSUFFICIENT = 2
EXIT_UNCONFIRMED = 3
EXIT_PASSED = 4

_EXIT_BY_STATUS = {
    STATUS_ALLOWED: EXIT_ALLOWED,
    STATUS_INSUFFICIENT: EXIT_INSUFFICIENT,
    STATUS_UNCONFIRMED: EXIT_UNCONFIRMED,
    STATUS_PASSED: EXIT_PASSED,
}

R_CONFIRMED = "all_inputs_confirmed"
R_UNCONFIRMED = "unconfirmed_input_present_horizon_not_fixed"
R_RECORDS_INCOMPLETE = "execution_records_incomplete"
R_PREREQ = "account_prerequisite_not_satisfied"
R_NO_DEADLINE = "no_deadline_supplied"
R_SUFFICIENT = "horizon_meets_requirement"
R_INSUFFICIENT = "horizon_below_requirement"
R_PASSED = "deadline_already_passed"

_FORBIDDEN_FIELDS = {
    "token", "password", "secret", "api_key", "account", "account_id",
    "balance", "symbol", "code", "quantity", "qty", "price",
}


def _date(name: str, v: object) -> date:
    if isinstance(v, datetime) or not isinstance(v, date):
        raise ValueError(f"{name} must be a date (not datetime)")
    return v


def _bool(name: str, v: object) -> bool:
    if not isinstance(v, bool):
        raise ValueError(f"{name} must be a bool")
    return v


@dataclass(frozen=True)
class HorizonGateResult:
    phase: str
    required_business_days: int
    horizon_business_days: Optional[int]
    status: str
    exit_code: int
    deadline: Optional[date]
    reasons: Tuple[str, ...]

    def __post_init__(self) -> None:
        if self.phase not in REQUIRED_BUSINESS_DAYS:
            raise ValueError("unknown phase")
        if self.required_business_days != REQUIRED_BUSINESS_DAYS[self.phase]:
            raise ValueError("required_business_days does not match phase")
        if self.status not in _EXIT_BY_STATUS:
            raise ValueError("unknown status")
        if self.exit_code != _EXIT_BY_STATUS[self.status]:
            raise ValueError("exit_code does not match status")
        if self.status == STATUS_UNCONFIRMED:
            if self.horizon_business_days is not None:
                raise ValueError(
                    "unconfirmed result must not carry a fixed horizon")
        elif self.horizon_business_days is None:
            raise ValueError("confirmed result must carry a horizon")
        if self.deadline is not None:
            _date("deadline", self.deadline)


def evaluate_horizon_gate(
    *,
    phase: str,
    as_of: date,
    business_days: Sequence[date],
    deadline: Optional[date],
    inputs_confirmed: bool,
    records_complete: bool,
    account_prerequisite_met: Optional[bool],
) -> HorizonGateResult:
    """開始可否を判定する純関数（ドライラン兼用・副作用なし）。"""
    if phase not in REQUIRED_BUSINESS_DAYS:
        raise ValueError("phase must be 'pre_g2' or 'g2'")
    required = REQUIRED_BUSINESS_DAYS[phase]
    as_of = _date("as_of", as_of)
    _bool("inputs_confirmed", inputs_confirmed)
    _bool("records_complete", records_complete)
    if account_prerequisite_met is not None:
        _bool("account_prerequisite_met", account_prerequisite_met)
    if deadline is not None:
        deadline = _date("deadline", deadline)
    cal = tuple(_date("business_days[]", d) for d in business_days)
    if any(a >= b for a, b in zip(cal, cal[1:])):
        raise ValueError("business_days must be strictly increasing")
    if as_of not in set(cal):
        raise ValueError("as_of must be a business day in the calendar")
    if deadline is not None and cal and deadline > cal[-1]:
        raise ValueError(
            "calendar does not cover deadline; horizon cannot be fixed")

    reasons = []
    unconfirmed = False
    if not inputs_confirmed:
        unconfirmed = True
        reasons.append(R_UNCONFIRMED)
    if not records_complete:
        unconfirmed = True
        reasons.append(R_RECORDS_INCOMPLETE)
    if account_prerequisite_met is not True:
        unconfirmed = True
        reasons.append(R_PREREQ)
    if deadline is None:
        unconfirmed = True
        reasons.append(R_NO_DEADLINE)
    if unconfirmed:
        return HorizonGateResult(
            phase=phase, required_business_days=required,
            horizon_business_days=None, status=STATUS_UNCONFIRMED,
            exit_code=EXIT_UNCONFIRMED, deadline=deadline,
            reasons=tuple(reasons))

    reasons.append(R_CONFIRMED)
    horizon = sum(1 for d in cal if as_of <= d < deadline)
    if deadline <= as_of:
        horizon = -sum(1 for d in cal if deadline <= d < as_of)
        reasons.append(R_PASSED)
        return HorizonGateResult(
            phase=phase, required_business_days=required,
            horizon_business_days=horizon, status=STATUS_PASSED,
            exit_code=EXIT_PASSED, deadline=deadline,
            reasons=tuple(reasons))
    if horizon < required:
        reasons.append(R_INSUFFICIENT)
        status, code = STATUS_INSUFFICIENT, EXIT_INSUFFICIENT
    else:
        reasons.append(R_SUFFICIENT)
        status, code = STATUS_ALLOWED, EXIT_ALLOWED
    return HorizonGateResult(
        phase=phase, required_business_days=required,
        horizon_business_days=horizon, status=status, exit_code=code,
        deadline=deadline, reasons=tuple(reasons))


def dsr_delta_for_rerun(*, strategy_changed: bool,
                        frozen_fingerprint_same: bool) -> int:
    """再走のDSR計上: 同一凍結戦略のみ +0、変更を伴えば +1。"""
    _bool("strategy_changed", strategy_changed)
    _bool("frozen_fingerprint_same", frozen_fingerprint_same)
    if strategy_changed or not frozen_fingerprint_same:
        return 1
    return 0


@dataclass(frozen=True)
class InterruptionOutcome:
    kind: str
    reset_recorded: bool
    rerun_allowed: bool
    dsr_delta: int


def classify_interruption(
    *,
    kind: str,
    reset_recorded: bool,
    strategy_changed: bool,
    frozen_fingerprint_same: bool,
) -> InterruptionOutcome:
    """G2途中の停止の扱い。計画休止は禁止、障害はリセット記録必須。"""
    _bool("reset_recorded", reset_recorded)
    if kind == "planned_pause":
        raise ValueError("planned pause during G2 is prohibited")
    if kind != "disruption":
        raise ValueError("kind must be 'disruption' or 'planned_pause'")
    if not reset_recorded:
        raise ValueError(
            "disruption restart requires a recorded gate reset")
    return InterruptionOutcome(
        kind=kind, reset_recorded=True, rerun_allowed=True,
        dsr_delta=dsr_delta_for_rerun(
            strategy_changed=strategy_changed,
            frozen_fingerprint_same=frozen_fingerprint_same))


@dataclass(frozen=True)
class HorizonGateRecord:
    business_day: date
    phase: str
    status: str
    exit_code: int
    horizon_business_days: Optional[int]
    required_business_days: int

    _FIELDS = ("business_day", "phase", "status", "exit_code",
               "horizon_business_days", "required_business_days")

    def __post_init__(self) -> None:
        _date("business_day", self.business_day)
        # ステータスと終了コードの整合はゲート結果側の規約を再利用する。
        HorizonGateResult(
            phase=self.phase,
            required_business_days=self.required_business_days,
            horizon_business_days=self.horizon_business_days,
            status=self.status, exit_code=self.exit_code,
            deadline=None, reasons=())

    def to_dict(self) -> dict:
        return {
            "business_day": self.business_day.isoformat(),
            "phase": self.phase,
            "status": self.status,
            "exit_code": self.exit_code,
            "horizon_business_days": self.horizon_business_days,
            "required_business_days": self.required_business_days,
        }

    @classmethod
    def from_dict(cls, data: object) -> "HorizonGateRecord":
        if not isinstance(data, dict):
            raise ValueError("record must be a dict")
        keys = set(data)
        if keys & _FORBIDDEN_FIELDS:
            raise ValueError("record contains a forbidden field")
        if keys != set(cls._FIELDS):
            raise ValueError("record fields must match the whitelist")
        day = date.fromisoformat(data["business_day"])
        return cls(
            business_day=day, phase=data["phase"], status=data["status"],
            exit_code=data["exit_code"],
            horizon_business_days=data["horizon_business_days"],
            required_business_days=data["required_business_days"])


class HorizonGateLedger:
    """追記専用JSONL台帳。同日・同フェーズの重複記録は拒否する。"""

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
                        HorizonGateRecord.from_dict(json.loads(line)))
            seen = [(r.business_day, r.phase) for r in self._records]
            if len(seen) != len(set(seen)):
                raise ValueError("ledger contains duplicate day/phase")

    @property
    def records(self) -> Tuple[HorizonGateRecord, ...]:
        return tuple(self._records)

    def record(self, result: HorizonGateResult, *,
               business_day: date) -> HorizonGateRecord:
        _date("business_day", business_day)
        rec = HorizonGateRecord(
            business_day=business_day, phase=result.phase,
            status=result.status, exit_code=result.exit_code,
            horizon_business_days=result.horizon_business_days,
            required_business_days=result.required_business_days)
        if any(r.business_day == business_day and r.phase == result.phase
               for r in self._records):
            raise ValueError("duplicate record for day/phase")
        line = json.dumps(rec.to_dict(), ensure_ascii=False,
                          sort_keys=True) + "\n"
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with open(self._path, "a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
            os.fsync(fh.fileno())
        self._records.append(rec)
        return rec
