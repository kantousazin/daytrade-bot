"""ALT-2: 事前割当緊急スロット付き永続アウトボックス・冪等キー・秘匿レンダラ。

確定仕様 (PLAN ALT-2 / 2026-12-14 日次自己改善・agy Carbon High 判定):
- 永続アウトボックスは UNIQUE(idempotency_key) を持ち、状態は
  PENDING / TRANSPORT_ACCEPTED / HUMAN_ACKED / REMINDER_CAPPED /
  STALE_EXPIRED のみ。二重登録は既存レコードを返し新規書込をしない。
- 起動時に CRITICAL/HARD_STOP 用の緊急リングスロットを事前割当する
  (固定長スロットをゼロ埋めで確保し fsync する)。通常書込が ENOSPC 等で
  失敗しても、事前割当済みスロットへの退避は新規領域確保を要しない。
  DSK-1〜4 の再設計はしない (本モジュールは独立した新規ファイルのみ)。
- 書込 OSError 時は非ブロッキングに退避し、呼び出し側へは
  ENTRY_HALT 推奨 (新規買いの遮断) だけを返す。決済系 (決済売り・取消) は
  通知書込の成否にかかわらず常時通過する。本モジュールは売買判定を
  行わず、その契約を gate_decision() の戻り値として明示するだけである。
- 外部向け文字列はホワイトリスト定型文レンダラだけが生成する。
  レンダラの入力は severity / reason_code (ホワイトリスト内) /
  runbook_id / 初動コード / 営業日 のみで、秘密・repr(exc)・個別銘柄
  コード・数量は入力欄自体が存在しない (余分なキーワード引数は拒否)。
- 宛先は静的な許可リストのみ。シークレットファイルは 0600 検証を通した
  ものだけを使う (内容は読まない・保持しない)。
- 日跨ぎの大量リプレイ防止: claim_for_delivery は当営業日の PENDING
  だけを返し、前日以前の PENDING は STALE_EXPIRED へ落として配送しない。

実送信は行わない (配送ワーカは ALT-3)。新規戦略パラメータ 0 個・
DSR 計上 0 試行。
"""

from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Callable, Dict, Optional

SEVERITY_CRITICAL = "CRITICAL"
SEVERITY_HARD_STOP = "HARD_STOP"
SEVERITY_WARN = "WARN"
SEVERITY_INFO = "INFO"
EMERGENCY_SEVERITIES = frozenset({SEVERITY_CRITICAL, SEVERITY_HARD_STOP})
ALL_SEVERITIES = frozenset(
    {SEVERITY_CRITICAL, SEVERITY_HARD_STOP, SEVERITY_WARN, SEVERITY_INFO}
)

STATE_PENDING = "PENDING"
STATE_TRANSPORT_ACCEPTED = "TRANSPORT_ACCEPTED"
STATE_HUMAN_ACKED = "HUMAN_ACKED"
STATE_REMINDER_CAPPED = "REMINDER_CAPPED"
STATE_STALE_EXPIRED = "STALE_EXPIRED"
ALL_STATES = frozenset(
    {
        STATE_PENDING,
        STATE_TRANSPORT_ACCEPTED,
        STATE_HUMAN_ACKED,
        STATE_REMINDER_CAPPED,
        STATE_STALE_EXPIRED,
    }
)
# 許可される遷移。終端 (HUMAN_ACKED / REMINDER_CAPPED / STALE_EXPIRED)
# からは戻らない。
_TRANSITIONS = {
    STATE_PENDING: frozenset(
        {STATE_TRANSPORT_ACCEPTED, STATE_REMINDER_CAPPED, STATE_STALE_EXPIRED}
    ),
    STATE_TRANSPORT_ACCEPTED: frozenset(
        {STATE_HUMAN_ACKED, STATE_REMINDER_CAPPED, STATE_STALE_EXPIRED}
    ),
    STATE_HUMAN_ACKED: frozenset(),
    STATE_REMINDER_CAPPED: frozenset(),
    STATE_STALE_EXPIRED: frozenset(),
}

# ホワイトリスト定型文: reason_code -> (runbook_id, 初動コード, 定型文)
# 定型文に埋め込めるのは runbook_id / 初動コード / 営業日だけ。
TEMPLATES = {
    "hard_stop": (
        "RB-HARD-STOP",
        "STOP_AND_CALL",
        "ALERT {runbook} first_action={action} day={day} action_required",
    ),
    "overnight_carryover": (
        "RB-CARRYOVER",
        "CHECK_POSITIONS",
        "ALERT {runbook} first_action={action} day={day} action_required",
    ),
    "liquidation_failed_or_unknown": (
        "RB-LIQUIDATION",
        "CHECK_POSITIONS",
        "ALERT {runbook} first_action={action} day={day} action_required",
    ),
    "alert_channel_unavailable": (
        "RB-ALERT-CHANNEL",
        "CHECK_WORKER",
        "ALERT {runbook} first_action={action} day={day} action_required",
    ),
    "generic_critical": (
        "RB-GENERIC",
        "CHECK_RUNBOOK",
        "ALERT {runbook} first_action={action} day={day} action_required",
    ),
}

STATIC_DESTINATIONS = frozenset({"primary_local", "secondary_local"})

SLOT_SIZE = 512
_SLOT_HEADER = 16  # 先頭: 使用中フラグ(1) + payload 長(4, big-endian) + 予備


def render_external(severity: str, reason_code: str, trading_day: date, **extra) -> str:
    """ホワイトリスト定型文だけを返す。秘密・銘柄・数量の入力欄は無い。"""
    if extra:
        raise ValueError(f"renderer accepts no extra fields: {sorted(extra)!r}")
    if severity not in ALL_SEVERITIES:
        raise ValueError(f"unknown severity: {severity!r}")
    if reason_code not in TEMPLATES:
        raise ValueError(f"reason_code not in whitelist: {reason_code!r}")
    if not isinstance(trading_day, date):
        raise ValueError("trading_day must be a date")
    runbook_id, action, template = TEMPLATES[reason_code]
    return template.format(runbook=runbook_id, action=action, day=trading_day.isoformat())


def validate_secret_file(path) -> bool:
    """シークレットファイルの権限が 0600 ちょうどであることだけを検証する。

    内容は読まない。存在しない・通常ファイルでない・権限が広い場合は拒否。
    """
    p = Path(path)
    st = p.stat()  # FileNotFoundError はそのまま fail-closed として伝播
    if not stat.S_ISREG(st.st_mode):
        raise ValueError("secret path is not a regular file")
    mode = stat.S_IMODE(st.st_mode)
    if mode != 0o600:
        raise ValueError(f"secret file must be mode 0600, got {oct(mode)}")
    return True


@dataclass
class OutboxRecord:
    idempotency_key: str
    severity: str
    reason_code: str
    trading_day: str  # ISO
    state: str = STATE_PENDING
    storage: str = "primary"  # primary | emergency_slot
    slot_index: Optional[int] = None

    def to_dict(self) -> dict:
        return {
            "idempotency_key": self.idempotency_key,
            "severity": self.severity,
            "reason_code": self.reason_code,
            "trading_day": self.trading_day,
            "state": self.state,
            "storage": self.storage,
            "slot_index": self.slot_index,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "OutboxRecord":
        if d.get("state") not in ALL_STATES:
            raise ValueError(f"unknown state in stored record: {d.get('state')!r}")
        return cls(
            idempotency_key=d["idempotency_key"],
            severity=d["severity"],
            reason_code=d["reason_code"],
            trading_day=d["trading_day"],
            state=d["state"],
            storage=d.get("storage", "primary"),
            slot_index=d.get("slot_index"),
        )


@dataclass(frozen=True)
class EnqueueResult:
    record: OutboxRecord
    duplicate: bool
    fell_back_to_emergency: bool
    entry_halt_recommended: bool


@dataclass(frozen=True)
class GateDecision:
    """書込失敗時の売買ゲート契約: 新規買いのみ遮断、決済系は常時通過。"""

    new_buy_allowed: bool
    exit_like_allowed: bool
    reason: str


class PersistentAlertOutbox:
    """JSONL 永続アウトボックス + 事前割当緊急リングスロット。

    primary_writer はテスト用の障害注入点 (None なら実ファイルへ追記)。
    """

    def __init__(
        self,
        directory,
        emergency_slots: int = 8,
        destination: str = "primary_local",
        primary_writer: Optional[Callable[[str], None]] = None,
    ) -> None:
        if destination not in STATIC_DESTINATIONS:
            raise ValueError(f"destination not in static list: {destination!r}")
        if (
            isinstance(emergency_slots, bool)
            or not isinstance(emergency_slots, int)
            or emergency_slots < 1
        ):
            raise ValueError("emergency_slots must be a positive int")
        self._dir = Path(directory)
        self._dir.mkdir(parents=True, exist_ok=True)
        self.destination = destination
        self._primary_path = self._dir / "outbox.jsonl"
        self._slots_path = self._dir / "emergency_slots.bin"
        self._primary_writer = primary_writer
        self._records: Dict[str, OutboxRecord] = {}
        self._slot_next = 0
        self.write_failures = 0
        self._preallocate_emergency_slots(emergency_slots)
        self._load_primary()

    # --- 事前割当 -----------------------------------------------------
    def _preallocate_emergency_slots(self, count: int) -> None:
        expected = count * SLOT_SIZE
        if self._slots_path.exists():
            if self._slots_path.stat().st_size != expected:
                raise ValueError("emergency slot file size mismatch (refusing to resize)")
            return
        with open(self._slots_path, "wb") as f:
            f.write(b"\x00" * expected)
            f.flush()
            os.fsync(f.fileno())

    @property
    def emergency_slot_count(self) -> int:
        return self._slots_path.stat().st_size // SLOT_SIZE

    def _write_emergency_slot(self, payload: bytes) -> int:
        if len(payload) + _SLOT_HEADER > SLOT_SIZE:
            raise ValueError("payload too large for emergency slot")
        idx = self._slot_next % self.emergency_slot_count
        self._slot_next += 1
        block = bytearray(SLOT_SIZE)
        block[0] = 1
        block[1:5] = len(payload).to_bytes(4, "big")
        block[_SLOT_HEADER : _SLOT_HEADER + len(payload)] = payload
        with open(self._slots_path, "r+b") as f:
            f.seek(idx * SLOT_SIZE)
            f.write(bytes(block))
            f.flush()
            os.fsync(f.fileno())
        return idx

    def read_emergency_slot(self, idx: int) -> Optional[dict]:
        if not (0 <= idx < self.emergency_slot_count):
            raise ValueError("slot index out of range")
        with open(self._slots_path, "rb") as f:
            f.seek(idx * SLOT_SIZE)
            block = f.read(SLOT_SIZE)
        if block[0] != 1:
            return None
        n = int.from_bytes(block[1:5], "big")
        return json.loads(block[_SLOT_HEADER : _SLOT_HEADER + n].decode("utf-8"))

    # --- 永続化 -------------------------------------------------------
    def _append_primary(self, line: str) -> None:
        if self._primary_writer is not None:
            self._primary_writer(line)
            return
        with open(self._primary_path, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
            os.fsync(f.fileno())

    def _load_primary(self) -> None:
        if not self._primary_path.exists():
            return
        with open(self._primary_path, encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                ev = json.loads(line)
                kind = ev.get("kind")
                if kind == "enqueue":
                    rec = OutboxRecord.from_dict(ev["record"])
                    # UNIQUE(idempotency_key): 先勝ち。重複行は無視する。
                    self._records.setdefault(rec.idempotency_key, rec)
                elif kind == "transition":
                    rec = self._records.get(ev["idempotency_key"])
                    if rec is not None:
                        rec.state = ev["to"]
                else:
                    raise ValueError(f"unknown outbox event kind: {kind!r}")

    def _persist_transition(self, key: str, to_state: str) -> None:
        line = json.dumps(
            {"kind": "transition", "idempotency_key": key, "to": to_state},
            ensure_ascii=True,
            sort_keys=True,
        ) + "\n"
        self._append_primary(line)

    # --- 登録 ---------------------------------------------------------
    def enqueue(
        self,
        *,
        idempotency_key: str,
        severity: str,
        reason_code: str,
        trading_day: date,
        **extra,
    ) -> EnqueueResult:
        if extra:
            raise ValueError(f"enqueue accepts no extra fields: {sorted(extra)!r}")
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise ValueError("idempotency_key must be a non-empty string")
        if severity not in ALL_SEVERITIES:
            raise ValueError(f"unknown severity: {severity!r}")
        # レンダラでホワイトリスト検証を兼ねる (不正 reason は登録前に拒否)。
        render_external(severity, reason_code, trading_day)
        existing = self._records.get(idempotency_key)
        if existing is not None:
            return EnqueueResult(existing, duplicate=True, fell_back_to_emergency=False,
                                 entry_halt_recommended=False)
        rec = OutboxRecord(
            idempotency_key=idempotency_key,
            severity=severity,
            reason_code=reason_code,
            trading_day=trading_day.isoformat(),
        )
        line = json.dumps(
            {"kind": "enqueue", "record": rec.to_dict()}, ensure_ascii=True, sort_keys=True
        ) + "\n"
        try:
            self._append_primary(line)
        except OSError:
            self.write_failures += 1
            if severity in EMERGENCY_SEVERITIES:
                payload = json.dumps(rec.to_dict(), ensure_ascii=True, sort_keys=True).encode()
                slot = self._write_emergency_slot(payload)
                rec.storage = "emergency_slot"
                rec.slot_index = slot
                self._records[idempotency_key] = rec
                return EnqueueResult(rec, duplicate=False, fell_back_to_emergency=True,
                                     entry_halt_recommended=True)
            # 非緊急は退避先を持たない。要約行きとして落とし、遮断は推奨のみ。
            self._records[idempotency_key] = rec
            return EnqueueResult(rec, duplicate=False, fell_back_to_emergency=False,
                                 entry_halt_recommended=True)
        self._records[idempotency_key] = rec
        return EnqueueResult(rec, duplicate=False, fell_back_to_emergency=False,
                             entry_halt_recommended=False)

    # --- 状態遷移 -----------------------------------------------------
    def transition(self, idempotency_key: str, to_state: str) -> OutboxRecord:
        rec = self._records.get(idempotency_key)
        if rec is None:
            raise ValueError(f"unknown idempotency_key: {idempotency_key!r}")
        if to_state not in ALL_STATES:
            raise ValueError(f"unknown state: {to_state!r}")
        if to_state not in _TRANSITIONS[rec.state]:
            raise ValueError(f"illegal transition {rec.state} -> {to_state}")
        if rec.storage != "emergency_slot":
            self._persist_transition(idempotency_key, to_state)
        rec.state = to_state
        return rec

    def get(self, idempotency_key: str) -> Optional[OutboxRecord]:
        return self._records.get(idempotency_key)

    # --- 配送 claim (日跨ぎリプレイ防止) --------------------------------
    def claim_for_delivery(self, trading_day: date) -> list:
        today = trading_day.isoformat()
        claim = []
        for rec in list(self._records.values()):
            if rec.state != STATE_PENDING:
                continue
            if rec.trading_day < today:
                # 前日以前の未配送は配送せず失効させる (大量リプレイ防止)。
                if rec.storage != "emergency_slot":
                    self._persist_transition(rec.idempotency_key, STATE_STALE_EXPIRED)
                rec.state = STATE_STALE_EXPIRED
            elif rec.trading_day == today:
                claim.append(rec)
            else:
                raise ValueError("record trading_day is in the future")
        return claim

    # --- 書込失敗時のゲート契約 ----------------------------------------
    @staticmethod
    def gate_decision(write_failed: bool) -> GateDecision:
        if write_failed:
            # ENTRY_HALT 相当: 新規買いのみ遮断。決済・取消は常時通過。
            return GateDecision(
                new_buy_allowed=False,
                exit_like_allowed=True,
                reason="alert_outbox_write_failed_entry_halt",
            )
        return GateDecision(
            new_buy_allowed=True, exit_like_allowed=True, reason="alert_outbox_ok"
        )
