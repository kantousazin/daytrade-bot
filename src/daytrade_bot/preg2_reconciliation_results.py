"""Pre-G2 日次照合結果の永続化（フェーズ1、ローカルファイルのみ）。

PLAN.md Pre-G2「5営業日連続でシグナル一致率>=99.5%を確認してから
G2の20営業日カウントを開始する」には、各日の DailyReconciliation が
再起動後も残っている必要がある。完了日のジャーナル
（preg2_reconciliation_state）は日付しか持たないため、本モジュールが
結果そのものを append-only JSONL に保存し、5営業日判定へそのまま
渡せる形で読み戻す。公式分足の取得・照合そのもの・タイマー・
ネットワーク・実口座・発注には触れない。

- 一致率は Fraction の分子・分母で保存し、浮動小数へ落とさない。
- 読み戻し時は記録の内部整合を照合コアと同じ規則で再検証する:
  一致率が一致／欠落／余分シグナル件数から導かれる値と違う、
  status・理由コードがプリフライト／バッチ／一致率から導かれる値と
  違う、といった記録は ValueError で fail-closed とし、書き換えた
  「pass」を合格日に数えない。
- 破損行・重複キー・未知キー・重複日・対象日外のシグナル／バー・
  重複したシグナル／バーも同様に拒否する。欠落ファイルだけを
  「まだ1日も照合していない」として空に読む。
- 追記は flock 内で既存ジャーナルを検証してから行い flush+fsync
  する。同一営業日の二重記録は拒否する（やり直しで不利な結果を
  上書きできない）。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import fcntl
import json
import os
from datetime import date, datetime
from fractions import Fraction
from pathlib import Path
from typing import Tuple

from .preg2_daily_reconciliation import (
    JST, MATCH_RATE_THRESHOLD, DailyReconciliation, SignalKey)

SCHEMA_VERSION = 1
_KEYS = frozenset({
    "schema_version", "type", "trade_date", "status", "preflight_ok",
    "batch_ok", "signal_match_rate", "matched_signals", "missing_signals",
    "extra_signals", "missing_bars", "extra_bars", "differing_bars",
    "reasons"})
_SIGNAL_KEYS = frozenset({"code", "at", "kind"})
_BAR_KEYS = frozenset({"code", "start"})


def _expected_status_and_reasons(preflight_ok, batch_ok, rate):
    """preg2_daily_reconciliation.reconcile_day と同じ導出。"""
    reasons = []
    if not preflight_ok:
        reasons.append("preflight_not_ok")
    if not batch_ok:
        reasons.append("reconciliation_batch_not_ok")
    if rate is None:
        reasons.append("no_signals_not_evaluated")
        status = ("not_evaluated"
                  if not (set(reasons) - {"no_signals_not_evaluated"})
                  else "fail")
    elif rate < MATCH_RATE_THRESHOLD:
        reasons.append("signal_match_rate_below_99_5")
        status = "fail"
    else:
        status = "fail" if reasons else "pass"
    return status, tuple(reasons)


def _validate(result: DailyReconciliation) -> DailyReconciliation:
    if not isinstance(result, DailyReconciliation):
        raise ValueError("result must be a DailyReconciliation")
    day = result.trade_date
    if not isinstance(day, date) or isinstance(day, datetime):
        raise ValueError("trade_date must be a date")
    for name in ("preflight_ok", "batch_ok"):
        if not isinstance(getattr(result, name), bool):
            raise ValueError(f"{name} must be a bool")
    if (isinstance(result.matched_signals, bool)
            or not isinstance(result.matched_signals, int)
            or result.matched_signals < 0):
        raise ValueError("matched_signals must be a non-negative int")
    for name in ("missing_signals", "extra_signals"):
        items = getattr(result, name)
        if any(not isinstance(s, SignalKey) for s in items):
            raise ValueError(f"{name} must contain SignalKey")
        if len(set(items)) != len(items):
            raise ValueError(f"{name} contains a duplicate signal")
        if any(s.at.date() != day for s in items):
            raise ValueError(f"{name} contains a signal outside trade_date")
    if set(result.missing_signals) & set(result.extra_signals):
        raise ValueError("a signal cannot be both missing and extra")
    for name in ("missing_bars", "extra_bars", "differing_bars"):
        items = getattr(result, name)
        for item in items:
            if (not isinstance(item, tuple) or len(item) != 2
                    or not isinstance(item[0], str) or not item[0]
                    or item[0] != item[0].strip()
                    or not isinstance(item[1], datetime)
                    or item[1].tzinfo is None or item[1].utcoffset() is None):
                raise ValueError(f"{name} must contain (code, aware datetime)")
            if item[1].date() != day:
                raise ValueError(f"{name} contains a bar outside trade_date")
        if len(set(items)) != len(items):
            raise ValueError(f"{name} contains a duplicate bar")
    bar_sets = [set(getattr(result, n)) for n in
                ("missing_bars", "extra_bars", "differing_bars")]
    if bar_sets[0] & bar_sets[1] or bar_sets[0] & bar_sets[2] \
            or bar_sets[1] & bar_sets[2]:
        raise ValueError("a bar cannot be in two difference classes")
    union = (result.matched_signals + len(result.missing_signals)
             + len(result.extra_signals))
    expected_rate = Fraction(result.matched_signals, union) if union else None
    if result.signal_match_rate != expected_rate or (
            expected_rate is not None
            and not isinstance(result.signal_match_rate, Fraction)):
        raise ValueError("signal_match_rate disagrees with signal counts")
    status, reasons = _expected_status_and_reasons(
        result.preflight_ok, result.batch_ok, expected_rate)
    if result.status != status or tuple(result.reasons) != reasons:
        raise ValueError("status/reasons disagree with the recorded evidence")
    return result


def _to_record(r: DailyReconciliation) -> dict:
    sig = lambda s: {"code": s.code, "at": s.at.isoformat(), "kind": s.kind}
    bar = lambda b: {"code": b[0], "start": b[1].isoformat()}
    return {
        "schema_version": SCHEMA_VERSION,
        "type": "daily_reconciliation",
        "trade_date": r.trade_date.isoformat(),
        "status": r.status,
        "preflight_ok": r.preflight_ok,
        "batch_ok": r.batch_ok,
        "signal_match_rate": None if r.signal_match_rate is None else {
            "numerator": r.signal_match_rate.numerator,
            "denominator": r.signal_match_rate.denominator},
        "matched_signals": r.matched_signals,
        "missing_signals": [sig(s) for s in r.missing_signals],
        "extra_signals": [sig(s) for s in r.extra_signals],
        "missing_bars": [bar(b) for b in r.missing_bars],
        "extra_bars": [bar(b) for b in r.extra_bars],
        "differing_bars": [bar(b) for b in r.differing_bars],
        "reasons": list(r.reasons),
    }


def _aware(value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError("timestamp must be an ISO datetime string")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError("timestamp is not a real datetime") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("timestamp must be tz-aware")
    return parsed.astimezone(JST)


def _parse_line(line: str) -> DailyReconciliation:
    def no_duplicates(pairs):
        obj = {}
        for key, val in pairs:
            if key in obj:
                raise ValueError("duplicate key in reconciliation results")
            obj[key] = val
        return obj

    try:
        record = json.loads(line, object_pairs_hook=no_duplicates)
    except json.JSONDecodeError:
        raise ValueError("corrupt reconciliation result line") from None
    if not isinstance(record, dict) or set(record) != _KEYS:
        raise ValueError("reconciliation result record has wrong keys")
    if record["schema_version"] != SCHEMA_VERSION or isinstance(
            record["schema_version"], bool):
        raise ValueError("unsupported reconciliation result schema")
    if record["type"] != "daily_reconciliation":
        raise ValueError("unknown reconciliation result record type")
    raw_day = record["trade_date"]
    if not isinstance(raw_day, str):
        raise ValueError("trade_date must be YYYY-MM-DD")
    try:
        day = date.fromisoformat(raw_day)
    except ValueError:
        raise ValueError("trade_date is not a real date") from None
    if day.isoformat() != raw_day:
        raise ValueError("trade_date must be YYYY-MM-DD")

    def signals(name):
        items = record[name]
        if not isinstance(items, list):
            raise ValueError(f"{name} must be a list")
        out = []
        for item in items:
            if not isinstance(item, dict) or set(item) != _SIGNAL_KEYS:
                raise ValueError(f"{name} record has wrong keys")
            out.append(SignalKey(item["code"], _aware(item["at"]),
                                 item["kind"]))
        return tuple(out)

    def bars(name):
        items = record[name]
        if not isinstance(items, list):
            raise ValueError(f"{name} must be a list")
        out = []
        for item in items:
            if not isinstance(item, dict) or set(item) != _BAR_KEYS:
                raise ValueError(f"{name} record has wrong keys")
            out.append((item["code"], _aware(item["start"])))
        return tuple(out)

    raw_rate = record["signal_match_rate"]
    if raw_rate is None:
        rate = None
    elif isinstance(raw_rate, dict) and set(raw_rate) == {
            "numerator", "denominator"} and all(
            isinstance(raw_rate[k], int) and not isinstance(raw_rate[k], bool)
            for k in raw_rate) and raw_rate["denominator"] > 0 \
            and raw_rate["numerator"] >= 0:
        rate = Fraction(raw_rate["numerator"], raw_rate["denominator"])
    else:
        raise ValueError("signal_match_rate must be null or an exact fraction")
    if not isinstance(record["reasons"], list) or any(
            not isinstance(x, str) for x in record["reasons"]):
        raise ValueError("reasons must be a list of strings")
    return _validate(DailyReconciliation(
        trade_date=day, status=record["status"],
        preflight_ok=record["preflight_ok"], batch_ok=record["batch_ok"],
        signal_match_rate=rate, matched_signals=record["matched_signals"],
        missing_signals=signals("missing_signals"),
        extra_signals=signals("extra_signals"),
        missing_bars=bars("missing_bars"), extra_bars=bars("extra_bars"),
        differing_bars=bars("differing_bars"),
        reasons=tuple(record["reasons"])))


def _read(handle) -> Tuple[DailyReconciliation, ...]:
    handle.seek(0)
    results = []
    for line in handle:
        if not line.strip():
            raise ValueError("blank line in reconciliation results")
        results.append(_parse_line(line))
    days = [r.trade_date for r in results]
    if len(set(days)) != len(days):
        raise ValueError("duplicate date in reconciliation results")
    return tuple(sorted(results, key=lambda r: r.trade_date))


class ReconciliationResultStore:
    """日次照合結果の append-only ジャーナル。パスは明示必須。"""

    def __init__(self, path: Path) -> None:
        if not isinstance(path, Path):
            raise ValueError("path must be a pathlib.Path")
        self._path = path

    def results(self) -> Tuple[DailyReconciliation, ...]:
        if not self._path.exists():
            return ()
        with self._path.open("r", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return _read(handle)

    def record_result(self, result: DailyReconciliation) -> None:
        result = _validate(result)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            if result.trade_date in {r.trade_date for r in _read(handle)}:
                raise ValueError("trade date already has a reconciliation result")
            handle.seek(0, os.SEEK_END)
            handle.write(json.dumps(_to_record(result), ensure_ascii=False,
                                    sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
