"""ブラックリスト鮮度監視＋銘柄マスタ差分の自動隔離 (U-3追補).

規約 (PLAN.md タスク U-3追補):
  - config/blacklist.yaml の meta に last_verified_at / expires_after_days /
    verification_sources を保持し、鮮度を3段階で判定する:
      age <= expires_after_days            -> "fresh"
      expires < age <= 2 * expires         -> "warning" (警告・更新要求)
      age > 2 * expires                    -> "hold" (ユニバース確定保留)
    メタデータが読めない・日付が不正な場合は "unknown" ではなく fail-closed
    として "hold" 扱いにする (鮮度不明のまま確定させない)。
  - 日次マスタ同期時の差分 (前回スナップショットとの比較) で、
      * 未審査の新規上場コード (reviewed_codes に無い新規コード)
      * 商号変更後の名称にソフトバンク関連語彙を含む銘柄 (未審査の場合)
    を月次突合完了まで一時除外 (隔離) する。隔離は恒常ブラックリストへの
    追加ではなく、呼び出し側が Blacklist へマージして使う一時集合であり、
    本モジュールは blacklist.yaml を書き換えない (削除もしない)。
  - 隔離集合をマージした Blacklist を使えば、ユニバース選定
    (universe.filter_universe) と risk_gate の双方で拒否される (二重防御)。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Mapping

from .blacklist import Blacklist, default_blacklist_path

# 商号変更の関連語彙 (部分一致)。SBG・SB・LY 系の主要な表記ゆれを列挙する。
RELATED_VOCABULARY: tuple[str, ...] = (
    "ソフトバンク",
    "SoftBank",
    "SOFTBANK",
    "LINEヤフー",
    "LY Corporation",
    "Zホールディングス",
    "Z Holdings",
    "PayPay",
)

_HARD_LIMIT_MULTIPLIER = 2

_META_STR_RE = {
    "last_verified_at": re.compile(r'^\s+last_verified_at:\s*"?(\d{4}-\d{2}-\d{2})"?'),
}
_META_INT_RE = re.compile(r"^\s+expires_after_days:\s*(\d+)\s*$")
_SOURCE_RE = re.compile(r'^\s+-\s+"([^"]+)"\s*$')


@dataclass(frozen=True)
class BlacklistMeta:
    last_verified_at: date | None
    expires_after_days: int | None
    verification_sources: tuple[str, ...]


@dataclass(frozen=True)
class FreshnessStatus:
    status: str  # "fresh" | "warning" | "hold"
    age_days: int | None
    expires_after_days: int | None
    last_verified_at: date | None


@dataclass(frozen=True)
class MasterDiff:
    new_codes: tuple[str, ...]
    removed_codes: tuple[str, ...]
    renamed: tuple[tuple[str, str, str], ...]  # (code, old_name, new_name)


@dataclass(frozen=True)
class QuarantineEntry:
    code: str
    reason: str  # "unreviewed_new_listing" | "related_vocabulary_rename" | "related_vocabulary_new_listing"


def load_blacklist_meta(path: str | Path | None = None) -> BlacklistMeta:
    """blacklist.yaml の meta だけを読む最小パーサ。読めなければ None 項目で返す。"""
    p = Path(path) if path is not None else default_blacklist_path()
    if not p.exists():
        return BlacklistMeta(None, None, ())
    verified: date | None = None
    expires: int | None = None
    sources: list[str] = []
    in_meta = False
    in_sources = False
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.startswith("meta:"):
            in_meta = True
            continue
        if in_meta and line and not line.startswith((" ", "#")):
            break  # meta セクション終了
        if not in_meta:
            continue
        if "verification_sources:" in line:
            in_sources = True
            continue
        if in_sources:
            m = _SOURCE_RE.match(line)
            if m:
                sources.append(m.group(1))
                continue
            in_sources = False
        m = _META_STR_RE["last_verified_at"].match(line)
        if m:
            try:
                verified = date.fromisoformat(m.group(1))
            except ValueError:
                verified = None
            continue
        m = _META_INT_RE.match(line)
        if m:
            expires = int(m.group(1))
    return BlacklistMeta(verified, expires, tuple(sources))


def freshness_status(meta: BlacklistMeta, today: date) -> FreshnessStatus:
    """鮮度3段階判定。メタ欠落・未来日付は fail-closed で "hold"。"""
    if meta.last_verified_at is None or meta.expires_after_days is None \
            or meta.expires_after_days <= 0:
        return FreshnessStatus("hold", None, meta.expires_after_days,
                               meta.last_verified_at)
    age = (today - meta.last_verified_at).days
    if age < 0:
        return FreshnessStatus("hold", age, meta.expires_after_days,
                               meta.last_verified_at)
    if age <= meta.expires_after_days:
        status = "fresh"
    elif age <= _HARD_LIMIT_MULTIPLIER * meta.expires_after_days:
        status = "warning"
    else:
        status = "hold"
    return FreshnessStatus(status, age, meta.expires_after_days,
                           meta.last_verified_at)


def universe_may_proceed(status: FreshnessStatus) -> bool:
    """ユニバース確定可否。"hold" の時だけ保留 (確定させない)。"""
    return status.status != "hold"


def diff_master_snapshots(previous: Mapping[str, str],
                          current: Mapping[str, str]) -> MasterDiff:
    """銘柄マスタのスナップショット差分 (code -> 商号)。"""
    prev_codes = set(previous)
    curr_codes = set(current)
    renamed = tuple(
        (code, previous[code], current[code])
        for code in sorted(prev_codes & curr_codes)
        if previous[code] != current[code]
    )
    return MasterDiff(
        new_codes=tuple(sorted(curr_codes - prev_codes)),
        removed_codes=tuple(sorted(prev_codes - curr_codes)),
        renamed=renamed,
    )


def _contains_related_vocabulary(name: str) -> bool:
    return any(vocab in name for vocab in RELATED_VOCABULARY)


def compute_quarantine(diff: MasterDiff,
                       current: Mapping[str, str],
                       reviewed_codes: frozenset[str] | set[str],
                       ) -> tuple[QuarantineEntry, ...]:
    """差分から一時除外 (隔離) 集合を算出する。

    - 新規コード: 未審査なら隔離。名称に関連語彙を含む場合は理由を
      related_vocabulary_new_listing として優先記録する。
    - 商号変更: 変更後の名称に関連語彙を含み未審査なら隔離。
    - reviewed_codes に含まれるコードは審査済みとして隔離しない。
    - 削除 (removed) は隔離対象にしない (存在しない銘柄は発注できない)。
    """
    reviewed = set(reviewed_codes)
    entries: dict[str, QuarantineEntry] = {}
    for code in diff.new_codes:
        if code in reviewed:
            continue
        reason = ("related_vocabulary_new_listing"
                  if _contains_related_vocabulary(current.get(code, ""))
                  else "unreviewed_new_listing")
        entries[code] = QuarantineEntry(code, reason)
    for code, _old, new_name in diff.renamed:
        if code in reviewed:
            continue
        if _contains_related_vocabulary(new_name):
            entries[code] = QuarantineEntry(code, "related_vocabulary_rename")
    return tuple(entries[code] for code in sorted(entries))


def merge_quarantine(base: Blacklist,
                     quarantine: tuple[QuarantineEntry, ...]) -> Blacklist:
    """隔離集合を Blacklist へマージする。恒常リストは変更せず新しい
    Blacklist を返すため、universe / risk_gate の双方が同じ入口で拒否する。"""
    codes = frozenset(base.codes | {e.code for e in quarantine})
    return Blacklist(codes=codes, source=base.source + "+quarantine")
