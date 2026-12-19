"""Pre-G2 日次照合の完了状態の永続化（フェーズ1、ローカルファイルのみ）。

PLAN.md Pre-G2「毎営業日17:00に当日16:30公開のJ-Quants公式分足と
自動突合する」のうち、照合が成功した営業日を再起動後も失わないための
append-only JSONL ジャーナルだけを担う。公式分足の取得・照合そのもの、
タイマー駆動（preg2_reconciliation_timer）、ネットワーク・実口座・
発注には触れない。

- 記録は照合成功後にのみ行う。`recorded_reconcile` は照合処理が例外を
  上げたら記録せず伝播し、未照合の日を完了扱いにしない。
- 追記は fcntl.flock 内で既存ジャーナルを検証してから行い、
  flush+fsync する。同一営業日の二重記録は拒否する。
- 破損行・重複キー・未知キー・naive 時刻・重複日・17:00 JST より前の
  完了主張は ValueError で fail-closed。欠落ファイルだけを「まだ1日も
  完了していない」として空に読む。
- 時刻は明示引数（tz-aware）。壁時計は読まない。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import fcntl
import json
import os
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Tuple

from .preg2_reconciliation_schedule import JST, RECONCILIATION_TIME

SCHEMA_VERSION = 1
_KEYS = frozenset({"schema_version", "type", "business_date", "completed_at"})


def _business_date(value: object) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError("business_date must be a date")
    return value


def _check_completed_at(day: date, value: object) -> datetime:
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.utcoffset() is None):
        raise ValueError("completed_at must be a tz-aware datetime")
    due = datetime.combine(day, RECONCILIATION_TIME, tzinfo=JST)
    if value.astimezone(JST) < due:
        raise ValueError("completed_at is before the 17:00 JST due time")
    return value


def _parse_line(line: str) -> date:
    def no_duplicates(pairs):
        obj = {}
        for key, val in pairs:
            if key in obj:
                raise ValueError("duplicate key in reconciliation journal")
            obj[key] = val
        return obj

    try:
        record = json.loads(line, object_pairs_hook=no_duplicates)
    except json.JSONDecodeError:
        raise ValueError("corrupt reconciliation journal line") from None
    if not isinstance(record, dict) or set(record) != _KEYS:
        raise ValueError("reconciliation journal record has wrong keys")
    if record["schema_version"] != SCHEMA_VERSION or isinstance(
            record["schema_version"], bool):
        raise ValueError("unsupported reconciliation journal schema")
    if record["type"] != "reconciled":
        raise ValueError("unknown reconciliation journal record type")
    raw_day = record["business_date"]
    if not isinstance(raw_day, str):
        raise ValueError("business_date must be YYYY-MM-DD")
    try:
        day = date.fromisoformat(raw_day)
    except ValueError:
        raise ValueError("business_date is not a real date") from None
    if day.isoformat() != raw_day:
        raise ValueError("business_date must be YYYY-MM-DD")
    raw_at = record["completed_at"]
    if not isinstance(raw_at, str):
        raise ValueError("completed_at must be an ISO datetime string")
    try:
        completed_at = datetime.fromisoformat(raw_at)
    except ValueError:
        raise ValueError("completed_at is not a real datetime") from None
    _check_completed_at(day, completed_at)
    return day


def _read(handle) -> Tuple[date, ...]:
    handle.seek(0)
    days = []
    for line in handle:
        if not line.strip():
            raise ValueError("blank line in reconciliation journal")
        days.append(_parse_line(line))
    if len(set(days)) != len(days):
        raise ValueError("duplicate date in reconciliation journal")
    return tuple(sorted(days))


class ReconciliationStateStore:
    """照合完了日の append-only ジャーナル。パスは明示必須。"""

    def __init__(self, path: Path) -> None:
        if not isinstance(path, Path):
            raise ValueError("path must be a pathlib.Path")
        self._path = path

    def completed_dates(self) -> Tuple[date, ...]:
        if not self._path.exists():
            return ()
        with self._path.open("r", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return _read(handle)

    def record_completed(self, day: date, *, completed_at: datetime) -> None:
        day = _business_date(day)
        _check_completed_at(day, completed_at)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            if day in _read(handle):
                raise ValueError("business date already recorded as reconciled")
            handle.seek(0, os.SEEK_END)
            handle.write(json.dumps({
                "schema_version": SCHEMA_VERSION,
                "type": "reconciled",
                "business_date": day.isoformat(),
                "completed_at": completed_at.isoformat(),
            }, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())


def recorded_reconcile(
    store: ReconciliationStateStore,
    reconcile: Callable[[date], None],
    *,
    now: Callable[[], datetime],
) -> Callable[[date], None]:
    """タイマーへ渡す照合コールバック：成功した日だけを記録する。"""
    if not isinstance(store, ReconciliationStateStore):
        raise ValueError("store must be a ReconciliationStateStore")
    if not callable(reconcile) or not callable(now):
        raise ValueError("reconcile and now must be callable")

    def run(day: date) -> None:
        _business_date(day)
        reconcile(day)  # 例外は伝播し、その日は記録しない
        store.record_completed(day, completed_at=now())

    return run
