"""BKP-4: 復元後の起動遮断の独立した判定部品。

PLAN.md BKP-4 の確定範囲だけを実装する。復元フラグ付き起動では
(1) 証券会社側と WAL／journal の突合一致、(2) WAL 上の未完了意図
0件（不明な意図も未完了に数え、再送はしない）、(3) 復元WALの
最終連番と記録済みの最終記録点の一致、をすべて満たすまで新規
エントリを許可しない。決済経路は本判定では止めない。

これは実口座・WAL・起動経路へ未接続の純粋な判定であり、突合結果や
件数は呼び出し側が明示する。P-5 ``KillSwitch`` の単調ラッチ
（解除APIなし）を緩めるものではないため、起動経路への配線方法は
凍結期間後に既存規律と照合して決める。復元日・復元後初日の営業日
判定も推測せず、呼び出し側が明示した日付だけを比較する。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Tuple

REASON_RECONCILIATION_MISMATCH = "restore_reconciliation_mismatch"
REASON_INCOMPLETE_INTENTS = "restore_incomplete_wal_intents"
REASON_WAL_SEQUENCE_MISMATCH = "restore_wal_sequence_mismatch"


def _non_negative_int(name, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _plain_date(name, value):
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f"{name} must be a date")
    return value


@dataclass(frozen=True)
class RestoreStartupVerdict:
    entry_allowed: bool
    exit_allowed: bool
    reasons: Tuple[str, ...]


@dataclass(frozen=True)
class RestoredLedgerCount:
    restored_record_count: int
    recorded_high_water: int
    dsr_trial_count: int
    lost_record_count: int


def evaluate_restore_startup(
        *, reconciliation_matched: bool,
        incomplete_wal_intent_count: int,
        restored_wal_final_sequence: int,
        recorded_final_sequence: int) -> RestoreStartupVerdict:
    """復元起動の3条件を fail-closed で判定する。

    ``incomplete_wal_intent_count`` には状態不明の意図も含めること。
    不明な意図を本部品が再送したり完了扱いにしたりすることはない。
    """
    if not isinstance(reconciliation_matched, bool):
        raise ValueError("reconciliation_matched must be a bool")
    incomplete = _non_negative_int(
        "incomplete_wal_intent_count", incomplete_wal_intent_count)
    restored = _non_negative_int(
        "restored_wal_final_sequence", restored_wal_final_sequence)
    recorded = _non_negative_int(
        "recorded_final_sequence", recorded_final_sequence)

    reasons = []
    if not reconciliation_matched:
        reasons.append(REASON_RECONCILIATION_MISMATCH)
    if incomplete != 0:
        reasons.append(REASON_INCOMPLETE_INTENTS)
    if restored != recorded:
        reasons.append(REASON_WAL_SEQUENCE_MISMATCH)
    return RestoreStartupVerdict(
        entry_allowed=not reasons,
        exit_allowed=True,
        reasons=tuple(reasons),
    )


def restored_ledger_count(
        *, restored_record_count: int,
        recorded_high_water: int) -> RestoredLedgerCount:
    """復元台帳が高水位より少なければ、高水位と記録喪失差分を残す。"""
    restored = _non_negative_int("restored_record_count", restored_record_count)
    high_water = _non_negative_int("recorded_high_water", recorded_high_water)
    return RestoredLedgerCount(
        restored_record_count=restored,
        recorded_high_water=high_water,
        dsr_trial_count=max(restored, high_water),
        lost_record_count=max(high_water - restored, 0),
    )


def is_restore_clean_run_excluded(
        *, day: date, restore_day: date,
        first_day_after_restore: date) -> bool:
    """復元日と、呼び出し側が明示した復元後初日だけを除外日とする。"""
    day = _plain_date("day", day)
    restore_day = _plain_date("restore_day", restore_day)
    first = _plain_date("first_day_after_restore", first_day_after_restore)
    if first <= restore_day:
        raise ValueError("first_day_after_restore must be after restore_day")
    return day in (restore_day, first)
