"""Pre-G2 日次照合の実行期限判定（フェーズ1、純粋コア）。

PLAN.md Pre-G2「毎営業日17:00に当日16:30公開のJ-Quants公式分足と
自動突合する」のうち、明示された営業日カレンダー・完了済み日・現在時刻
だけから「いま照合すべき日」と次回時刻を決める部分を先行実装する。
データ取得、タイマー、壁時計、ネットワーク、実口座には触れない。

17:00ちょうどは実行可とする。過去営業日の未完了分は落とさず古い順に
全て期限到来として返し、未来日や当日の17:00前を完了済みと主張する
入力は、照合していない日を完了扱いにしないため fail-closed で拒否する。
カレンダー外の日を営業日と推測しない。標準ライブラリのみ。
現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from typing import Iterable, Optional, Sequence, Tuple

JST = timezone(timedelta(hours=9))
RECONCILIATION_TIME = time(17, 0)


@dataclass(frozen=True)
class ReconciliationSchedule:
    due_dates: Tuple[date, ...]
    next_run_at: Optional[datetime]


def _date(name: str, value: object) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError(f"{name} must contain dates")
    return value


def reconciliation_schedule(
    business_days: Sequence[date],
    *,
    completed_dates: Iterable[date],
    now: datetime,
) -> ReconciliationSchedule:
    """期限到来した未完了営業日と、次に起動すべき時刻を返す。

    期限到来分がある場合の next_run_at は now（JST換算）であり、
    翌営業日まで先送りしない。無い場合は未完了営業日のうち最も早い
    17:00 JST、カレンダー内に未完了日が残っていなければ None。
    """
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be a tz-aware datetime")
    now_jst = now.astimezone(JST)

    days = [_date("business_days", d) for d in business_days]
    if not days:
        raise ValueError("business_days must not be empty")
    if days != sorted(days) or len(set(days)) != len(days):
        raise ValueError("business_days must be strictly increasing")

    completed_list = [_date("completed_dates", d) for d in completed_dates]
    if len(set(completed_list)) != len(completed_list):
        raise ValueError("completed_dates contains a duplicate")
    completed = set(completed_list)
    if not completed.issubset(days):
        raise ValueError("completed date outside business-day calendar")

    run_at = {d: datetime.combine(d, RECONCILIATION_TIME, tzinfo=JST) for d in days}
    if any(run_at[d] > now_jst for d in completed):
        raise ValueError("completed date is not due yet")

    due = tuple(d for d in days if d not in completed and run_at[d] <= now_jst)
    if due:
        return ReconciliationSchedule(due, now_jst)
    upcoming = [run_at[d] for d in days if d not in completed]
    return ReconciliationSchedule((), min(upcoming) if upcoming else None)
