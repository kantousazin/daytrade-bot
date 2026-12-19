"""Paper 日次監査サマリの永続化（フェーズ1、ローカルファイルのみ）。

PLAN「Paper運用20営業日：日次監査サマリ自動生成」のうち、生成コア
（paper_daily_audit）がメモリ内だけに返す日次結果を再起動後も失わない
append-only JSONL ジャーナルだけを担う。実板観測・20営業日の合否判定・
ネットワーク・実口座・発注・壁時計には触れない。

- 同一営業日の二重記録は拒否する（violation／incomplete の日を後から
  clean な結果で差し替えられない）。追記は flock 内検証＋flush+fsync。
- 書き込み時も読み戻し時も、verdict・divergence_status・残建玉株数合計・
  残建玉区分と引け後株数の対応・乖離値の有無が、生成コアと同じ規則で
  他の項目から導かれる値と一致するかを再検証する。手で書き換えた
  clean 判定や破損行・重複／未知キー・空行・重複日は fail-closed。
  欠落ファイルだけを「まだ1日も記録なし」として空に読む。
- 乖離 bps は文字列で Decimal のまま往復し、浮動小数へ落とさない。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import fcntl
import json
import os
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Tuple

from .paper_daily_audit import (
    RESIDUAL_NO_CLOSE_EVIDENCE,
    RESIDUAL_SPECIAL_RESOLVED,
    RESIDUAL_SPECIAL_UNRESOLVED,
    RESIDUAL_SYSTEM_OR_UNKNOWN,
    VERDICT_CLEAN,
    VERDICT_INCOMPLETE,
    VERDICT_SPECIAL_QUOTE_RESOLVED,
    VERDICT_VIOLATION,
    PaperDailyAudit,
    ResidualFinding,
)

SCHEMA_VERSION = 1
_KEYS = frozenset({
    "schema_version", "type", "trading_day", "verdict", "fill_count",
    "board_missing_count", "divergence_status", "mean_adverse_bps",
    "max_adverse_bps", "mean_abs_bps", "residuals", "residual_shares_1523",
})
_RESIDUAL_KEYS = frozenset({"symbol", "qty_1523", "qty_at_close", "classification"})
_CLASSIFICATIONS = frozenset({
    RESIDUAL_SPECIAL_RESOLVED, RESIDUAL_SPECIAL_UNRESOLVED,
    RESIDUAL_SYSTEM_OR_UNKNOWN, RESIDUAL_NO_CLOSE_EVIDENCE,
})


def _count(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _validate(audit: object) -> PaperDailyAudit:
    if not isinstance(audit, PaperDailyAudit):
        raise ValueError("audit must be a PaperDailyAudit")
    if not isinstance(audit.trading_day, date) or isinstance(audit.trading_day, datetime):
        raise ValueError("trading_day must be a date")
    fills = _count("fill_count", audit.fill_count)
    missing = _count("board_missing_count", audit.board_missing_count)
    if missing > fills:
        raise ValueError("board_missing_count must not exceed fill_count")
    expected_status = ("not_evaluated" if not fills else
                       "partial" if missing else "evaluated")
    if audit.divergence_status != expected_status:
        raise ValueError("divergence_status does not match the fill counts")
    bps = (audit.mean_adverse_bps, audit.max_adverse_bps, audit.mean_abs_bps)
    if fills - missing == 0:
        if any(v is not None for v in bps):
            raise ValueError("divergence values must be None when nothing was evaluated")
    else:
        if any(not isinstance(v, Decimal) or not v.is_finite() for v in bps):
            raise ValueError("divergence values must be finite Decimals")
        mean, maximum, mean_abs = bps
        if mean > maximum or mean_abs < abs(mean):
            raise ValueError("divergence values are mutually inconsistent")
    if not isinstance(audit.residuals, tuple):
        raise ValueError("residuals must be a tuple")
    symbols = []
    for r in audit.residuals:
        if not isinstance(r, ResidualFinding):
            raise ValueError("residuals must be ResidualFinding items")
        if not isinstance(r.symbol, str) or not r.symbol or r.symbol != r.symbol.strip():
            raise ValueError("residual symbol must be a non-blank string")
        if _count("qty_1523", r.qty_1523) == 0:
            raise ValueError("qty_1523 must be positive for a residual")
        if not isinstance(r.classification, str) or r.classification not in _CLASSIFICATIONS:
            raise ValueError(f"unknown residual classification: {r.classification!r}")
        if r.qty_at_close is None:
            if r.classification != RESIDUAL_NO_CLOSE_EVIDENCE:
                raise ValueError("missing close evidence must be classified as such")
        else:
            _count("qty_at_close", r.qty_at_close)
            if r.classification == RESIDUAL_NO_CLOSE_EVIDENCE:
                raise ValueError("close evidence present but classified as missing")
            if r.classification == RESIDUAL_SPECIAL_RESOLVED and r.qty_at_close != 0:
                raise ValueError("resolved special quote must be 0 shares at close")
            if r.classification == RESIDUAL_SPECIAL_UNRESOLVED and r.qty_at_close == 0:
                raise ValueError("unresolved special quote must remain at close")
        symbols.append(r.symbol)
    if symbols != sorted(set(symbols)):
        raise ValueError("residuals must be unique and sorted by symbol")
    if _count("residual_shares_1523", audit.residual_shares_1523) != sum(
            r.qty_1523 for r in audit.residuals):
        raise ValueError("residual_shares_1523 does not match the residuals")
    if any(r.classification != RESIDUAL_SPECIAL_RESOLVED for r in audit.residuals):
        expected = VERDICT_VIOLATION
    elif missing:
        expected = VERDICT_INCOMPLETE
    elif audit.residuals:
        expected = VERDICT_SPECIAL_QUOTE_RESOLVED
    else:
        expected = VERDICT_CLEAN
    if audit.verdict != expected:
        raise ValueError("verdict does not match the audit contents")
    return audit


def _decimal(value: object) -> Decimal | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError("divergence values must be decimal strings or null")
    try:
        return Decimal(value)
    except InvalidOperation:
        raise ValueError("divergence value is not a decimal") from None


def _parse_line(line: str) -> PaperDailyAudit:
    def no_duplicates(pairs):
        obj = {}
        for key, val in pairs:
            if key in obj:
                raise ValueError("duplicate key in paper audit journal")
            obj[key] = val
        return obj

    try:
        record = json.loads(line, object_pairs_hook=no_duplicates)
    except json.JSONDecodeError:
        raise ValueError("corrupt paper audit journal line") from None
    if not isinstance(record, dict) or set(record) != _KEYS:
        raise ValueError("paper audit journal record has wrong keys")
    if record["schema_version"] != SCHEMA_VERSION or isinstance(
            record["schema_version"], bool):
        raise ValueError("unsupported paper audit journal schema")
    if record["type"] != "paper_daily_audit":
        raise ValueError("unknown paper audit journal record type")
    raw_day = record["trading_day"]
    if not isinstance(raw_day, str):
        raise ValueError("trading_day must be YYYY-MM-DD")
    try:
        day = date.fromisoformat(raw_day)
    except ValueError:
        raise ValueError("trading_day is not a real date") from None
    if day.isoformat() != raw_day:
        raise ValueError("trading_day must be YYYY-MM-DD")
    if not isinstance(record["residuals"], list):
        raise ValueError("residuals must be a list")
    residuals = []
    for item in record["residuals"]:
        if not isinstance(item, dict) or set(item) != _RESIDUAL_KEYS:
            raise ValueError("residual record has wrong keys")
        residuals.append(ResidualFinding(
            symbol=item["symbol"], qty_1523=item["qty_1523"],
            qty_at_close=item["qty_at_close"],
            classification=item["classification"]))
    return _validate(PaperDailyAudit(
        trading_day=day, verdict=record["verdict"],
        fill_count=record["fill_count"],
        board_missing_count=record["board_missing_count"],
        divergence_status=record["divergence_status"],
        mean_adverse_bps=_decimal(record["mean_adverse_bps"]),
        max_adverse_bps=_decimal(record["max_adverse_bps"]),
        mean_abs_bps=_decimal(record["mean_abs_bps"]),
        residuals=tuple(residuals),
        residual_shares_1523=record["residual_shares_1523"]))


def _read(handle) -> Tuple[PaperDailyAudit, ...]:
    handle.seek(0)
    audits = []
    for line in handle:
        if not line.strip():
            raise ValueError("blank line in paper audit journal")
        audits.append(_parse_line(line))
    days = [a.trading_day for a in audits]
    if len(set(days)) != len(days):
        raise ValueError("duplicate date in paper audit journal")
    return tuple(sorted(audits, key=lambda a: a.trading_day))


class PaperDailyAuditJournal:
    """日次監査結果の append-only ジャーナル。パスは明示必須。"""

    def __init__(self, path: Path) -> None:
        if not isinstance(path, Path):
            raise ValueError("path must be a pathlib.Path")
        self._path = path

    def audits(self) -> Tuple[PaperDailyAudit, ...]:
        if not self._path.exists():
            return ()
        with self._path.open("r", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_SH)
            return _read(handle)

    def record(self, audit: PaperDailyAudit) -> None:
        audit = _validate(audit)
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a+", encoding="utf-8") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            if any(a.trading_day == audit.trading_day for a in _read(handle)):
                raise ValueError("trading day already recorded in paper audit journal")
            handle.seek(0, os.SEEK_END)
            handle.write(json.dumps({
                "schema_version": SCHEMA_VERSION,
                "type": "paper_daily_audit",
                "trading_day": audit.trading_day.isoformat(),
                "verdict": audit.verdict,
                "fill_count": audit.fill_count,
                "board_missing_count": audit.board_missing_count,
                "divergence_status": audit.divergence_status,
                "mean_adverse_bps": None if audit.mean_adverse_bps is None
                else str(audit.mean_adverse_bps),
                "max_adverse_bps": None if audit.max_adverse_bps is None
                else str(audit.max_adverse_bps),
                "mean_abs_bps": None if audit.mean_abs_bps is None
                else str(audit.mean_abs_bps),
                "residuals": [{
                    "symbol": r.symbol, "qty_1523": r.qty_1523,
                    "qty_at_close": r.qty_at_close,
                    "classification": r.classification,
                } for r in audit.residuals],
                "residual_shares_1523": audit.residual_shares_1523,
            }, ensure_ascii=False, sort_keys=True) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
