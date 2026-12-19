"""Pre-G2: 確定したリアルタイム分足の永続化（フェーズ1、ローカルファイルのみ）。

分足ビルダー（preg2_minute_builder）はメモリ内だけに確定バーを保持するため、
引け後・17:00の日次照合までにプロセスが再起動すると、その日の
リアルタイム分足が失われて照合入力を作れない。本モジュールは
``advance()`` が返した確定バーだけを受け取る append-only JSONL
ジャーナルを担う。未確定バーの復元・板取得・シグナル記録・照合・
ネットワーク・実口座・発注には触れない。

- 1ストア＝1営業日。対象日外・公式分足と同一でない開始時刻・
  OHLC不整合・出来高0以下・観測数0以下は書き込み前に fail-closed。
- 同一（銘柄, 開始時刻）の二重記録は、同一バッチ内でも既存分でも拒否し、
  確定バーを後から差し替えられない。検証を全件終えてから flock 内で
  追記し flush+fsync する。
- 読み戻しは破損行・空行・重複キー・未知キー・対象日違い・重複バーを
  fail-closed で拒否する。欠落ファイルだけを「まだ確定バーなし」として
  空に読む。価格は文字列で保持し Decimal のまま往復する。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterable
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Tuple

from .minute_pipeline import expected_bar_times
from .preg2_minute_builder import MinuteBar

JST = timezone(timedelta(hours=9))
SCHEMA_VERSION = 1
_BAR_TIMES = frozenset(expected_bar_times())
_KEYS = frozenset({"schema_version", "type", "business_date", "code", "start",
                   "open", "high", "low", "close", "volume", "observation_count"})


def _price(name: str, v: object) -> Decimal:
    if isinstance(v, bool) or not isinstance(v, (Decimal, int)):
        raise ValueError(f"{name} must be a Decimal or int")
    d = Decimal(v)
    if not d.is_finite() or d <= 0:
        raise ValueError(f"{name} must be finite and positive")
    return d


def _positive_int(name: str, v: object) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        raise ValueError(f"{name} must be a positive int")
    return v


def _validate(day: date, bar: object) -> MinuteBar:
    if not isinstance(bar, MinuteBar):
        raise ValueError("bars must contain MinuteBar")
    if not isinstance(bar.code, str) or not bar.code or bar.code != bar.code.strip():
        raise ValueError("code must be a non-blank string")
    if (not isinstance(bar.start, datetime) or bar.start.tzinfo is None
            or bar.start.utcoffset() is None):
        raise ValueError("start must be a tz-aware datetime")
    start = bar.start.astimezone(JST)
    if start.date() != day or start.second or start.microsecond \
            or start.time() not in _BAR_TIMES:
        raise ValueError("bar start is outside the official bar times for business_date")
    o, h, l, c = (_price(n, getattr(bar, n)) for n in ("open", "high", "low", "close"))
    if not (l <= min(o, c) <= max(o, c) <= h):
        raise ValueError("OHLC are inconsistent")
    return MinuteBar(bar.code, start, o, h, l, c,
                     _positive_int("volume", bar.volume),
                     _positive_int("observation_count", bar.observation_count))


def _parse_line(day: date, line: str) -> MinuteBar:
    def no_duplicates(pairs):
        obj = {}
        for key, val in pairs:
            if key in obj:
                raise ValueError("duplicate key in realtime bar journal")
            obj[key] = val
        return obj
    try:
        r = json.loads(line, object_pairs_hook=no_duplicates)
    except json.JSONDecodeError:
        raise ValueError("corrupt realtime bar journal line") from None
    if not isinstance(r, dict) or set(r) != _KEYS:
        raise ValueError("realtime bar journal record has wrong keys")
    if r["schema_version"] != SCHEMA_VERSION or isinstance(r["schema_version"], bool) \
            or r["type"] != "finalized_bar" or r["business_date"] != day.isoformat():
        raise ValueError("unsupported or wrong-date realtime bar journal record")
    try:
        start = datetime.fromisoformat(r["start"])
        if not all(isinstance(r[n], str) for n in ("open", "high", "low", "close")):
            raise ValueError("prices must be strings")
        prices = [Decimal(r[n]) for n in ("open", "high", "low", "close")]
    except (ValueError, TypeError, InvalidOperation):
        raise ValueError("corrupt realtime bar journal values") from None
    return _validate(day, MinuteBar(r["code"], start, *prices,
                                    r["volume"], r["observation_count"]))


class RealtimeBarJournal:
    """1営業日分の確定分足ジャーナル。パスと対象日は明示必須。"""

    def __init__(self, path: Path, business_date: date) -> None:
        if not isinstance(path, Path):
            raise ValueError("path must be a pathlib.Path")
        if not isinstance(business_date, date) or isinstance(business_date, datetime):
            raise ValueError("business_date must be a date")
        self._path, self._day = path, business_date

    @property
    def business_date(self) -> date:
        return self._day

    def _read(self, handle) -> Tuple[MinuteBar, ...]:
        handle.seek(0)
        bars = []
        for line in handle:
            if not line.strip():
                raise ValueError("blank line in realtime bar journal")
            bars.append(_parse_line(self._day, line))
        keys = [(b.code, b.start) for b in bars]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate bar in realtime bar journal")
        return tuple(sorted(bars, key=lambda b: (b.code, b.start)))

    def bars(self) -> Tuple[MinuteBar, ...]:
        if not self._path.exists():
            return ()
        with self._path.open("r", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return self._read(handle)

    def record_finalized(self, bars: Iterable[MinuteBar]) -> None:
        if isinstance(bars, (str, bytes)) or not isinstance(bars, Iterable):
            raise ValueError("bars must be an iterable of MinuteBar")
        new = tuple(_validate(self._day, b) for b in bars)  # 全件検証してから書く
        keys = [(b.code, b.start) for b in new]
        if len(set(keys)) != len(keys):
            raise ValueError("duplicate bar in batch")
        if not new:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            existing = {(b.code, b.start) for b in self._read(handle)}
            if existing & set(keys):
                raise ValueError("finalized bar already recorded")
            handle.seek(0, os.SEEK_END)
            for b in new:
                handle.write(json.dumps({
                    "schema_version": SCHEMA_VERSION, "type": "finalized_bar",
                    "business_date": self._day.isoformat(), "code": b.code,
                    "start": b.start.isoformat(),
                    "open": str(b.open), "high": str(b.high),
                    "low": str(b.low), "close": str(b.close),
                    "volume": b.volume, "observation_count": b.observation_count,
                }, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
