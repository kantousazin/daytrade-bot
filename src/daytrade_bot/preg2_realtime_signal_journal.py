"""Pre-G2: 当日実際に記録したリアルタイムシグナルの永続化（フェーズ1、ローカルファイルのみ）。

17:00 の日次照合（preg2_reconciliation_job）は「リアルタイムシグナルは当日
実際に記録されたものを使い、リアルタイム分足から再計算しない」と定める。
プロセスが引け後・照合前に再起動してもその記録を失わないよう、本モジュールは
SignalKey だけを受け取る append-only JSONL ジャーナルを担う。シグナル計算・
分足・照合・ネットワーク・実口座・発注・壁時計には触れず、削除や上書きの
API も持たない。

- 1ストア＝1営業日。パスと対象日（datetime ではない date）は明示必須。
- 書き込みはバッチ全件を検証してから行う：str/bytes でない反復可能な
  SignalKey のみ、各 at が JST で business_date 当日であること。
  SignalKey が定義しない kind の列挙・銘柄コード書式・取引時間帯・
  分境界ルールは本モジュールでも作らず、code/kind/at をそのまま保存する
  （at の JST 正規化と空文字拒否は SignalKey 側が行う）。code_map への
  所属確認は照合ジョブの責務。
- 同一 SignalKey の二重記録は、同一バッチ内でも既存分でも拒否し、記録済み
  シグナルを再記録・差し替えできない。このため、曖昧なクラッシュ後の
  再試行は重複として fail-closed で失敗し、黙って二重計上はしない。
- 空バッチは何もせずファイルも作らない。追記は flock 内で既存分を
  読み直してから行い、flush+fsync する。
- 読み戻しは欠落ファイルだけを空として読む。これは「シグナルが1件も
  記録されていない」ことを意味するだけで、リアルタイム処理が稼働した
  証明ではない（プリフライト・バッチ健全性は別所で判定する）。空行・
  破損 JSON・重複 JSON キー・過不足キー・schema_version（bool 含む）／
  type／business_date の不一致・文字列でない／naive／対象日外の at・
  不正な code/kind・ファイル内の重複シグナルは ValueError で fail-closed。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import fcntl
import json
import os
from collections.abc import Iterable
from datetime import date, datetime
from pathlib import Path
from typing import Tuple

from .preg2_daily_reconciliation import SignalKey

SCHEMA_VERSION = 1
_TYPE = "realtime_signal"
_KEYS = frozenset({"schema_version", "type", "business_date", "code", "at", "kind"})


def _sort_key(s: SignalKey):
    return (s.at, s.code, s.kind)


def _validate(day: date, s: object) -> SignalKey:
    if not isinstance(s, SignalKey):
        raise ValueError("signals must contain SignalKey")
    if s.at.date() != day:  # SignalKey.at は JST 正規化済み
        raise ValueError(f"signal outside business_date: {s!r}")
    return s


def _parse_line(day: date, line: str) -> SignalKey:
    def no_duplicates(pairs):
        obj = {}
        for key, val in pairs:
            if key in obj:
                raise ValueError("duplicate key in realtime signal journal")
            obj[key] = val
        return obj
    try:
        r = json.loads(line, object_pairs_hook=no_duplicates)
    except json.JSONDecodeError:
        raise ValueError("corrupt realtime signal journal line") from None
    if not isinstance(r, dict) or set(r) != _KEYS:
        raise ValueError("realtime signal journal record has wrong keys")
    if isinstance(r["schema_version"], bool) or r["schema_version"] != SCHEMA_VERSION \
            or r["type"] != _TYPE or r["business_date"] != day.isoformat():
        raise ValueError("unsupported or wrong-date realtime signal journal record")
    if not isinstance(r["at"], str):
        raise ValueError("at must be an ISO datetime string")
    try:
        at = datetime.fromisoformat(r["at"])
    except ValueError:
        raise ValueError("corrupt realtime signal journal at") from None
    # naive at・不正な code/kind は SignalKey が ValueError で拒否する
    return _validate(day, SignalKey(r["code"], at, r["kind"]))


class RealtimeSignalJournal:
    """1営業日分のリアルタイムシグナルジャーナル。パスと対象日は明示必須。"""

    def __init__(self, path: Path, business_date: date) -> None:
        if not isinstance(path, Path):
            raise ValueError("path must be a pathlib.Path")
        if not isinstance(business_date, date) or isinstance(business_date, datetime):
            raise ValueError("business_date must be a date")
        self._path, self._day = path, business_date

    def _read(self, handle) -> Tuple[SignalKey, ...]:
        handle.seek(0)
        out = []
        for line in handle:
            if not line.strip():
                raise ValueError("blank line in realtime signal journal")
            out.append(_parse_line(self._day, line))
        if len(set(out)) != len(out):
            raise ValueError("duplicate signal in realtime signal journal")
        return tuple(sorted(out, key=_sort_key))

    def signals(self) -> Tuple[SignalKey, ...]:
        """記録済みシグナルを (at, code, kind) 順で返す。欠落ファイルは空（＝記録なし）。"""
        if not self._path.exists():
            return ()
        with self._path.open("r", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return self._read(handle)

    def record(self, signals: Iterable[SignalKey]) -> None:
        """全件検証後に追記する。重複（バッチ内・既存分）は拒否し、再試行も重複で失敗する。"""
        if isinstance(signals, (str, bytes)) or not isinstance(signals, Iterable):
            raise ValueError("signals must be an iterable of SignalKey")
        new = tuple(_validate(self._day, s) for s in signals)  # 全件検証してから書く
        if len(set(new)) != len(new):
            raise ValueError("duplicate signal in batch")
        if not new:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            if set(self._read(handle)) & set(new):
                raise ValueError("signal already recorded")
            handle.seek(0, os.SEEK_END)
            for s in new:
                handle.write(json.dumps({
                    "schema_version": SCHEMA_VERSION, "type": _TYPE,
                    "business_date": self._day.isoformat(), "code": s.code,
                    "at": s.at.isoformat(), "kind": s.kind,
                }, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
