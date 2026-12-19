"""Pre-G2 日次照合のタイマー駆動（フェーズ1、注入依存のみ）。

PLAN.md Pre-G2「毎営業日17:00に当日16:30公開のJ-Quants公式分足と
自動突合する」のうち、期限判定（preg2_reconciliation_schedule）を
繰り返し評価して期限到来日を古い順に1日ずつ呼び出し側の照合処理へ
渡す駆動だけを担う。公式分足の取得・照合そのもの・完了状態の永続化は
呼び出し側の責務であり、本モジュールはネットワーク・実口座・発注に
触れない。

- 壁時計・sleep・停止要求は全て呼び出し側注入。sleep の1回上限も
  本番既定値を捏造せず明示必須とし、次回17:00までを上限で刻んで
  停止要求を再確認する（長時間 sleep で停止を握り潰さない）。
- 照合処理が例外を上げたら再送・握り潰しをせずそのまま伝播し、
  その日を完了扱いにしない。成功した日だけを完了集合へ加える。
- 時計の逆行は例外で止める。カレンダー内に未完了日が残っていなければ
  終了し、カレンダー外の営業日は推測しない。
- 停止要求後は追加の照合も sleep も行わない。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime
from typing import Callable, Iterable, Sequence, Tuple

from .preg2_reconciliation_schedule import reconciliation_schedule


@dataclass(frozen=True)
class ReconciliationTimerResult:
    reconciled_dates: Tuple[date, ...]
    stopped: bool  # True=停止要求で終了 / False=カレンダー消化で終了


def run_reconciliation_timer(
    business_days: Sequence[date],
    *,
    completed_dates: Iterable[date],
    reconcile: Callable[[date], None],
    now: Callable[[], datetime],
    sleep: Callable[[float], None],
    should_stop: Callable[[], bool],
    max_sleep_seconds: float,
) -> ReconciliationTimerResult:
    """期限到来日を古い順に照合し、無ければ次回17:00まで刻んで待つ。"""
    for name, fn in (("reconcile", reconcile), ("now", now),
                     ("sleep", sleep), ("should_stop", should_stop)):
        if not callable(fn):
            raise ValueError(f"{name} must be callable")
    if (isinstance(max_sleep_seconds, bool)
            or not isinstance(max_sleep_seconds, (int, float))
            or not math.isfinite(max_sleep_seconds)
            or max_sleep_seconds <= 0):
        raise ValueError("max_sleep_seconds must be a positive finite number")

    days = tuple(business_days)
    completed = set(completed_dates)
    done: list[date] = []
    last_seen: datetime | None = None

    while True:
        if should_stop():
            return ReconciliationTimerResult(tuple(done), stopped=True)
        current = now()
        if not isinstance(current, datetime) or current.tzinfo is None \
                or current.utcoffset() is None:
            raise ValueError("now() must return a tz-aware datetime")
        if last_seen is not None and current < last_seen:
            raise ValueError("clock moved backwards")
        last_seen = current

        schedule = reconciliation_schedule(
            days, completed_dates=completed, now=current)
        if schedule.due_dates:
            for due in schedule.due_dates:
                if should_stop():
                    return ReconciliationTimerResult(tuple(done), stopped=True)
                reconcile(due)  # 例外は伝播し、その日は完了にしない
                completed.add(due)
                done.append(due)
            continue
        if schedule.next_run_at is None:
            return ReconciliationTimerResult(tuple(done), stopped=False)
        wait = (schedule.next_run_at - current).total_seconds()
        if wait <= 0:  # 期限判定との不整合は黙って回し続けず止める
            raise ValueError("next_run_at is not in the future")
        sleep(min(wait, float(max_sleep_seconds)))
