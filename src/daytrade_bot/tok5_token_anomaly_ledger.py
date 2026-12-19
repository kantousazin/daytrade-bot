"""TOK-5: G2/G3クリーンラン・障害台帳へのトークン異常計上。

確定仕様 (PLAN TOK-5 / 2026-12-13 日次自己改善・agy Carbon High 判定):
- 場中401、refresh実行、CLOSE_ONLY、HARD_AUTH_HALT、UNKNOWN突合、
  登録50上限エラーのいずれかがある日は、無損失であっても、外部操作
  起因であっても、G2/G3クリーンランには算入しない。
- 再認証が成功して無損失で終わった日も同様に不算入とする
  (成功した復旧は異常が無かったことにはならない)。
- 障害レコードに残すのは時刻・種別・HTTPステータス・世代・
  差分有無のみ。トークン値・APIパスワード等の秘密値は入力欄自体を
  持たず、外部 dict からの取り込みでも秘密系・未知フィールドは
  fail-closed で拒否する。

TOK-1/TOK-2/TOK-3 は変更しない。本モジュールは異常日の台帳と
クリーンラン判定だけを担い、実配線 (G2/G3集計への接続) は Pre-G2。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
新規戦略パラメータ 0 個・DSR 計上 0 試行。秘密値は保持・記録しない。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import date, datetime
from enum import Enum
from pathlib import Path
from typing import Iterable, Optional, Tuple

__all__ = [
    "TokenAnomalyKind",
    "DISQUALIFYING_KINDS",
    "TokenAnomalyRecord",
    "TokenDaySummary",
    "TokenAnomalyLedger",
    "count_clean_run_days",
]

# 秘密系フィールド名 (小文字化して照合)。1つでも含まれれば拒否する。
_SECRET_FIELD_NAMES = frozenset({
    "token", "api_token", "access_token", "refresh_token",
    "password", "api_password", "secret", "api_secret",
    "authorization", "cookie", "credential", "credentials",
})
_ALLOWED_FIELDS = frozenset({
    "trading_day", "occurred_at", "kind", "http_status",
    "generation", "has_diff",
})


class TokenAnomalyKind(Enum):
    INTRADAY_401 = "intraday_401"
    REFRESH_EXECUTED = "refresh_executed"
    CLOSE_ONLY = "close_only"
    HARD_AUTH_HALT = "hard_auth_halt"
    UNKNOWN_RECONCILE = "unknown_reconcile"
    REGISTER_LIMIT_50 = "register_limit_50"


# 現行仕様では6種全てがクリーンランを不成立にする。
DISQUALIFYING_KINDS = frozenset(TokenAnomalyKind)


def _check_trading_day(value: object) -> date:
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError("trading_day must be a date")
    return value


def _check_occurred_at(value: object, trading_day: date) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None \
            or value.utcoffset() is None:
        raise ValueError("occurred_at must be a tz-aware datetime")
    if value.date() != trading_day:
        raise ValueError("occurred_at date must equal trading_day")
    return value


def _check_http_status(value: object) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) \
            or not (100 <= value <= 599):
        raise ValueError("http_status must be an int in [100, 599] or None")
    return value


def _check_generation(value: object) -> Optional[int]:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError("generation must be a non-negative int or None")
    return value


@dataclass(frozen=True)
class TokenAnomalyRecord:
    """トークン異常1件の障害レコード。秘密値フィールドは存在しない。"""

    trading_day: date
    occurred_at: datetime
    kind: TokenAnomalyKind
    http_status: Optional[int] = None
    generation: Optional[int] = None
    has_diff: Optional[bool] = None

    def __post_init__(self) -> None:
        _check_trading_day(self.trading_day)
        _check_occurred_at(self.occurred_at, self.trading_day)
        if not isinstance(self.kind, TokenAnomalyKind):
            raise ValueError("kind must be TokenAnomalyKind")
        _check_http_status(self.http_status)
        _check_generation(self.generation)
        if self.has_diff is not None and not isinstance(self.has_diff, bool):
            raise ValueError("has_diff must be a bool or None")

    def to_dict(self) -> dict:
        return {
            "trading_day": self.trading_day.isoformat(),
            "occurred_at": self.occurred_at.isoformat(),
            "kind": self.kind.value,
            "http_status": self.http_status,
            "generation": self.generation,
            "has_diff": self.has_diff,
        }

    @classmethod
    def from_dict(cls, data: object) -> "TokenAnomalyRecord":
        if not isinstance(data, dict):
            raise ValueError("record must be a dict")
        keys = {str(k).lower() for k in data}
        if keys & _SECRET_FIELD_NAMES:
            raise ValueError("secret fields are forbidden in anomaly records")
        if keys - _ALLOWED_FIELDS:
            raise ValueError("unknown fields are forbidden in anomaly records")
        if not _ALLOWED_FIELDS >= keys or not {"trading_day", "occurred_at", "kind"} <= keys:
            raise ValueError("trading_day, occurred_at and kind are required")
        try:
            trading_day = date.fromisoformat(data["trading_day"])
            occurred_at = datetime.fromisoformat(data["occurred_at"])
            kind = TokenAnomalyKind(data["kind"])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"invalid anomaly record: {exc}") from exc
        return cls(
            trading_day=trading_day,
            occurred_at=occurred_at,
            kind=kind,
            http_status=data.get("http_status"),
            generation=data.get("generation"),
            has_diff=data.get("has_diff"),
        )


@dataclass(frozen=True)
class TokenDaySummary:
    """クリーンラン集計用の1営業日分。損益・起因は判定に使わない。"""

    trading_day: date
    anomaly_kinds: Tuple[TokenAnomalyKind, ...] = ()
    had_loss: bool = False
    external_cause: bool = False
    reauth_succeeded: bool = False

    def __post_init__(self) -> None:
        _check_trading_day(self.trading_day)
        if not isinstance(self.anomaly_kinds, tuple) \
                or any(not isinstance(k, TokenAnomalyKind) for k in self.anomaly_kinds):
            raise ValueError("anomaly_kinds must be a tuple of TokenAnomalyKind")
        for name in ("had_loss", "external_cause", "reauth_succeeded"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a bool")

    @property
    def clean_run_counted(self) -> bool:
        # 異常が1件でもあれば、無損失・外部起因・再認証成功でも不算入。
        return not any(k in DISQUALIFYING_KINDS for k in self.anomaly_kinds)


def count_clean_run_days(summaries: Iterable[TokenDaySummary]) -> Tuple[date, ...]:
    """クリーンランに算入できる営業日だけを返す。重複日は拒否する。"""
    seen = set()
    counted = []
    for s in summaries:
        if not isinstance(s, TokenDaySummary):
            raise ValueError("summaries must contain TokenDaySummary only")
        if s.trading_day in seen:
            raise ValueError(f"duplicate day summary: {s.trading_day}")
        seen.add(s.trading_day)
        if s.clean_run_counted:
            counted.append(s.trading_day)
    return tuple(sorted(counted))


class TokenAnomalyLedger:
    """追記専用のトークン異常台帳 (任意で JSONL へ永続化)。"""

    def __init__(self, path: Optional[Path] = None) -> None:
        if path is not None and not isinstance(path, Path):
            raise ValueError("path must be a Path or None")
        self._path = path
        self._records: list[TokenAnomalyRecord] = []
        if path is not None and path.exists():
            text = path.read_text(encoding="utf-8")
            for line in text.splitlines():
                if line.strip():
                    self._records.append(TokenAnomalyRecord.from_dict(json.loads(line)))

    def record(self, rec: TokenAnomalyRecord) -> TokenAnomalyRecord:
        if not isinstance(rec, TokenAnomalyRecord):
            raise ValueError("rec must be TokenAnomalyRecord")
        if self._path is not None:
            with self._path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec.to_dict(), ensure_ascii=False) + "\n")
                fh.flush()
        self._records.append(rec)
        return rec

    def records(self, trading_day: Optional[date] = None) -> Tuple[TokenAnomalyRecord, ...]:
        if trading_day is None:
            return tuple(self._records)
        _check_trading_day(trading_day)
        return tuple(r for r in self._records if r.trading_day == trading_day)

    def summarize_day(self, trading_day: date, *, had_loss: bool = False,
                      external_cause: bool = False,
                      reauth_succeeded: bool = False) -> TokenDaySummary:
        _check_trading_day(trading_day)
        kinds = tuple(r.kind for r in self.records(trading_day))
        return TokenDaySummary(
            trading_day=trading_day,
            anomaly_kinds=kinds,
            had_loss=had_loss,
            external_cause=external_cause,
            reauth_succeeded=reauth_succeeded,
        )

    def is_clean_run_day(self, trading_day: date) -> bool:
        return self.summarize_day(trading_day).clean_run_counted
