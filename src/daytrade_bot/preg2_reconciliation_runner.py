"""Pre-G2 日次照合の結果ジャーナルと完了ジャーナルの配線（フェーズ1）。

PLAN.md Pre-G2「毎営業日17:00に当日16:30公開のJ-Quants公式分足と
自動突合する」のうち、照合結果（preg2_reconciliation_results）と完了日
（preg2_reconciliation_state）の2ジャーナルを、途中クラッシュでも
詰まらず・結果を差し替えられずに再開できる順序で書く配線だけを担う。
公式分足の実取得・照合そのものは呼び出し側注入であり、本モジュールは
ネットワーク・実口座・発注に触れない。

書き込み順序と再開規則：
- 結果を先に fsync 記録してから完了日を記録する。逆順だと「完了済み
  だが結果が無い」日が生まれ、タイマーは二度とその日を照合せず
  5営業日判定が永久に欠落する。
- 結果だけあって完了記録が無い日（両書き込み間のクラッシュ）は、
  照合をやり直さず完了記録だけを補う。やり直すと同一日の二重記録
  拒否で詰まるうえ、不合格結果を別結果で置き換える経路になりうる。
- 完了記録だけあって結果が無い日は本配線では生じえないため、外部の
  改変・旧経路の混入として ValueError で fail-closed に止める。
- 照合処理の例外は伝播し、何も記録しない。対象日と違う日の結果や
  DailyReconciliation 以外の戻り値も記録前に拒否する。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

from datetime import date, datetime
from typing import Callable, Tuple

from .preg2_daily_reconciliation import DailyReconciliation
from .preg2_reconciliation_results import ReconciliationResultStore
from .preg2_reconciliation_state import ReconciliationStateStore


def _check_stores(state: object, results: object) -> None:
    if not isinstance(state, ReconciliationStateStore):
        raise ValueError("state must be a ReconciliationStateStore")
    if not isinstance(results, ReconciliationResultStore):
        raise ValueError("results must be a ReconciliationResultStore")


def pending_completion_dates(
    state: ReconciliationStateStore,
    results: ReconciliationResultStore,
) -> Tuple[date, ...]:
    """起動時照合：結果だけある回復可能日を返し、完了だけある日は拒否。"""
    _check_stores(state, results)
    completed = set(state.completed_dates())
    recorded = {r.trade_date for r in results.results()}
    orphaned = sorted(completed - recorded)
    if orphaned:
        raise ValueError(
            "reconciliation journal marks days complete without a result: "
            + ", ".join(d.isoformat() for d in orphaned))
    return tuple(sorted(recorded - completed))


def durable_reconcile(
    state: ReconciliationStateStore,
    results: ReconciliationResultStore,
    reconcile: Callable[[date], DailyReconciliation],
    *,
    now: Callable[[], datetime],
) -> Callable[[date], None]:
    """タイマーへ渡す照合コールバック：結果→完了の順で永続化する。"""
    _check_stores(state, results)
    if not callable(reconcile) or not callable(now):
        raise ValueError("reconcile and now must be callable")

    def run(day: date) -> None:
        if not isinstance(day, date) or isinstance(day, datetime):
            raise ValueError("business_date must be a date")
        completed = set(state.completed_dates())
        recorded = {r.trade_date for r in results.results()}
        if day in completed:
            if day not in recorded:
                raise ValueError(
                    "reconciliation journal marks the day complete "
                    "without a result")
            return  # 記録済み。照合も追記も繰り返さない
        if day not in recorded:
            result = reconcile(day)  # 例外は伝播し、何も記録しない
            if not isinstance(result, DailyReconciliation):
                raise ValueError("reconcile must return a DailyReconciliation")
            if result.trade_date != day:
                raise ValueError("reconciliation result is for another day")
            results.record_result(result)
        # 結果だけあった日はここへ直行し、完了記録だけを補う
        state.record_completed(day, completed_at=now())

    return run
