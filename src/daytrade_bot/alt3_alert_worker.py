"""ALT-3: 独立配送ワーカ (smtplib)・人間 ack CLI・上限付き再送運用定数。

確定仕様 (PLAN ALT-3 / 2026-12-14 日次自己改善・agy Carbon High 判定):
- 配送ワーカは bot と独立した OS プロセスとして動き、ALT-2 の永続
  アウトボックスだけを入力にする。bot プロセスが終了しても、ワーカは
  PENDING を読み直して配送を完遂できる (状態はアウトボックスと
  ワーカ状態ファイルに永続化され、メモリに閉じない)。
- 送信受付 (TRANSPORT_ACCEPTED) と人間の確認 (HUMAN_ACKED) は分離する。
  ワーカは決して HUMAN_ACKED へ遷移させない。ack はローカル CLI の
  明示操作 (ack_via_cli) だけで行い、再起動・再読込による暗黙 ack は
  存在しない。
- 再送の間隔・上限は固定運用定数 (本モジュール冒頭) で、設定ファイル
  や引数で緩められない。未 ack の再通知は REMINDER_INTERVAL ごとに
  最大 MAX_REMINDERS 回まで。単独宛先で上限に達したら REMINDER_CAPPED
  へ落として NO_SECONDARY_CONFIGURED を記録し、それ以上送らない。
  secondary が設定されている場合に限り、上限到達時に secondary へ
  昇格して再通知を再開する (secondary 側でも上限で REMINDER_CAPPED)。
- SMTP アダプタは明示 timeout 付きで smtplib を使う。接続先・宛先・
  差出人の値は本人設定 (呼び出し側) が渡すもので、コード内に既定値を
  置かない (未設定は ValueError で fail-closed)。
- ワーカの1パスは例外でハング・崩壊しない: TimeoutError / OSError /
  SMTPException は配送失敗として記録し、指数バックオフ (上限付き)
  で次回試行を先送りする。時刻は全て呼び出し側が aware datetime で
  渡す決定論方式 (内部で壁時計を読まない)。

外部通信はテストでは一切行わない (トランスポート注入 / モック)。
新規戦略パラメータ 0 個・DSR 計上 0 試行。
"""

from __future__ import annotations

import json
import os
import smtplib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from pathlib import Path
from typing import Callable, Dict, List, Optional

from .alt2_alert_outbox import (
    STATE_HUMAN_ACKED,
    STATE_PENDING,
    STATE_REMINDER_CAPPED,
    STATE_TRANSPORT_ACCEPTED,
    PersistentAlertOutbox,
    render_external,
)

# --- 固定運用定数 (緩和不可) -------------------------------------------
SMTP_TIMEOUT_SECONDS = 10.0
BACKOFF_BASE_SECONDS = 60
BACKOFF_FACTOR = 2
BACKOFF_MAX_SECONDS = 900
REMINDER_INTERVAL_SECONDS = 1800  # 未 ack 再通知間隔: 30分
MAX_REMINDERS = 3  # 宛先ごとの未 ack 再通知上限

EVENT_NO_SECONDARY_CONFIGURED = "NO_SECONDARY_CONFIGURED"
EVENT_ESCALATED_TO_SECONDARY = "ESCALATED_TO_SECONDARY"
EVENT_TRANSPORT_FAILED = "TRANSPORT_FAILED"
EVENT_REMINDER_SENT = "REMINDER_SENT"
EVENT_TRANSPORT_ACCEPTED = "TRANSPORT_ACCEPTED"
EVENT_HUMAN_ACKED_VIA_CLI = "HUMAN_ACKED_VIA_CLI"

_WORKER_STATE_FILE = "worker_state.json"


def _require_aware(now: datetime) -> datetime:
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now must be an aware datetime")
    return now


def backoff_seconds(failures: int) -> int:
    """失敗回数に対する指数バックオフ (上限付き)。failures>=1 前提。"""
    if isinstance(failures, bool) or not isinstance(failures, int) or failures < 1:
        raise ValueError("failures must be a positive int")
    return min(
        BACKOFF_BASE_SECONDS * (BACKOFF_FACTOR ** (failures - 1)),
        BACKOFF_MAX_SECONDS,
    )


@dataclass(frozen=True)
class SmtpConfig:
    """本人設定の接続情報。値の既定はコードに置かない。"""

    host: str
    port: int
    sender: str
    recipient: str
    use_tls: bool = True

    def __post_init__(self) -> None:
        for name in ("host", "sender", "recipient"):
            v = getattr(self, name)
            if not isinstance(v, str) or not v.strip():
                raise ValueError(f"smtp config {name} must be a non-empty string")
        if isinstance(self.port, bool) or not isinstance(self.port, int) or not (1 <= self.port <= 65535):
            raise ValueError("smtp config port must be an int in 1..65535")


class SmtpTransport:
    """明示 timeout 付き smtplib アダプタ。smtp_factory はテスト注入点。"""

    def __init__(self, config: SmtpConfig, smtp_factory: Optional[Callable] = None,
                 timeout: float = SMTP_TIMEOUT_SECONDS) -> None:
        if not isinstance(config, SmtpConfig):
            raise ValueError("config must be SmtpConfig")
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ValueError("timeout must be a positive number")
        self._config = config
        self._factory = smtp_factory or smtplib.SMTP
        self.timeout = float(timeout)

    def send(self, text: str) -> None:
        if not isinstance(text, str) or not text:
            raise ValueError("text must be a non-empty string")
        msg = EmailMessage()
        msg["From"] = self._config.sender
        msg["To"] = self._config.recipient
        msg["Subject"] = "daytrade-bot alert"
        msg.set_content(text)
        with self._factory(self._config.host, self._config.port, timeout=self.timeout) as smtp:
            if self._config.use_tls:
                smtp.starttls()
            smtp.send_message(msg)


@dataclass
class _DeliveryState:
    attempts: int = 0
    failures: int = 0
    reminders_primary: int = 0
    reminders_secondary: int = 0
    escalated: bool = False
    next_attempt_at: Optional[str] = None  # ISO aware
    next_reminder_at: Optional[str] = None  # ISO aware

    def to_dict(self) -> dict:
        return dict(vars(self))

    @classmethod
    def from_dict(cls, d: dict) -> "_DeliveryState":
        known = {f for f in cls.__dataclass_fields__}
        if set(d) - known:
            raise ValueError(f"unknown worker state fields: {sorted(set(d) - known)!r}")
        return cls(**d)


@dataclass(frozen=True)
class PollReport:
    attempted: int
    accepted: int
    failed: int
    reminders_sent: int
    escalated: int
    capped: int
    skipped_not_due: int


class AlertDeliveryWorker:
    """アウトボックスを入力に配送・再通知・昇格を行う独立ワーカ。

    transport_primary / transport_secondary は send(text) を持つ注入可能
    オブジェクト (SmtpTransport またはモック)。secondary が None の
    とき単独宛先モードで、上限到達時は NO_SECONDARY_CONFIGURED を記録
    して REMINDER_CAPPED で停止する。
    """

    def __init__(self, outbox: PersistentAlertOutbox, state_dir,
                 transport_primary, transport_secondary=None) -> None:
        if transport_primary is None or not callable(getattr(transport_primary, "send", None)):
            raise ValueError("transport_primary with send() is required")
        if transport_secondary is not None and not callable(getattr(transport_secondary, "send", None)):
            raise ValueError("transport_secondary must have send() or be None")
        self._outbox = outbox
        self._primary = transport_primary
        self._secondary = transport_secondary
        self._dir = Path(state_dir)
        self._dir.mkdir(parents=True, exist_ok=True)
        self._state_path = self._dir / _WORKER_STATE_FILE
        self._deliveries: Dict[str, _DeliveryState] = {}
        self.events: List[dict] = []
        self._load_state()

    # --- 永続化 (再起動で ack を暗黙に作らない) -------------------------
    def _load_state(self) -> None:
        if not self._state_path.exists():
            return
        data = json.loads(self._state_path.read_text(encoding="utf-8"))
        self._deliveries = {
            k: _DeliveryState.from_dict(v) for k, v in data.get("deliveries", {}).items()
        }
        self.events = list(data.get("events", []))

    def _save_state(self) -> None:
        data = {
            "deliveries": {k: v.to_dict() for k, v in self._deliveries.items()},
            "events": self.events,
        }
        tmp = self._state_path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(json.dumps(data, ensure_ascii=True, sort_keys=True))
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self._state_path)

    def _event(self, kind: str, key: str, now: datetime) -> None:
        self.events.append({"kind": kind, "key": key, "at": now.isoformat()})

    def _state_for(self, key: str) -> _DeliveryState:
        return self._deliveries.setdefault(key, _DeliveryState())

    @staticmethod
    def _parse(ts: Optional[str]) -> Optional[datetime]:
        return datetime.fromisoformat(ts) if ts else None

    # --- 配送パス --------------------------------------------------------
    def poll_once(self, now: datetime) -> PollReport:
        _require_aware(now)
        attempted = accepted = failed = reminders = escalated = capped = skipped = 0
        claim = self._outbox.claim_for_delivery(now.date())
        for rec in claim:
            st = self._state_for(rec.idempotency_key)
            due = self._parse(st.next_attempt_at)
            if due is not None and now < due:
                skipped += 1
                continue
            attempted += 1
            st.attempts += 1
            text = render_external(rec.severity, rec.reason_code, now.date())
            try:
                self._primary.send(text)
            except (TimeoutError, OSError, smtplib.SMTPException):
                failed += 1
                st.failures += 1
                st.next_attempt_at = (
                    now + timedelta(seconds=backoff_seconds(st.failures))
                ).isoformat()
                self._event(EVENT_TRANSPORT_FAILED, rec.idempotency_key, now)
                continue
            self._outbox.transition(rec.idempotency_key, STATE_TRANSPORT_ACCEPTED)
            st.failures = 0
            st.next_attempt_at = None
            st.next_reminder_at = (
                now + timedelta(seconds=REMINDER_INTERVAL_SECONDS)
            ).isoformat()
            accepted += 1
            self._event(EVENT_TRANSPORT_ACCEPTED, rec.idempotency_key, now)
        # 未 ack 再通知は claim (PENDING) とは別に TRANSPORT_ACCEPTED を走査。
        r, e, c = self._run_reminders(now)
        reminders += r
        escalated += e
        capped += c
        self._save_state()
        return PollReport(attempted, accepted, failed, reminders, escalated, capped, skipped)

    def _run_reminders(self, now: datetime):
        sent = escalated = capped = 0
        for key, st in list(self._deliveries.items()):
            rec = self._outbox.get(key)
            if rec is None or rec.state != STATE_TRANSPORT_ACCEPTED:
                continue
            due = self._parse(st.next_reminder_at)
            if due is None or now < due:
                continue
            on_secondary = st.escalated
            used = st.reminders_secondary if on_secondary else st.reminders_primary
            if used >= MAX_REMINDERS:
                if not on_secondary and self._secondary is not None:
                    # 上限到達時のみ secondary へ昇格し、再通知を再開する。
                    text = render_external(rec.severity, rec.reason_code, now.date())
                    try:
                        self._secondary.send(text)
                    except (TimeoutError, OSError, smtplib.SMTPException):
                        st.next_reminder_at = (
                            now + timedelta(seconds=BACKOFF_BASE_SECONDS)
                        ).isoformat()
                        self._event(EVENT_TRANSPORT_FAILED, key, now)
                        continue
                    st.escalated = True
                    st.reminders_secondary = 1
                    st.next_reminder_at = (
                        now + timedelta(seconds=REMINDER_INTERVAL_SECONDS)
                    ).isoformat()
                    escalated += 1
                    sent += 1
                    self._event(EVENT_ESCALATED_TO_SECONDARY, key, now)
                    continue
                if not on_secondary:
                    self._event(EVENT_NO_SECONDARY_CONFIGURED, key, now)
                self._outbox.transition(key, STATE_REMINDER_CAPPED)
                st.next_reminder_at = None
                capped += 1
                continue
            transport = self._secondary if on_secondary else self._primary
            text = render_external(rec.severity, rec.reason_code, now.date())
            try:
                transport.send(text)
            except (TimeoutError, OSError, smtplib.SMTPException):
                st.next_reminder_at = (
                    now + timedelta(seconds=BACKOFF_BASE_SECONDS)
                ).isoformat()
                self._event(EVENT_TRANSPORT_FAILED, key, now)
                continue
            if on_secondary:
                st.reminders_secondary += 1
            else:
                st.reminders_primary += 1
            st.next_reminder_at = (
                now + timedelta(seconds=REMINDER_INTERVAL_SECONDS)
            ).isoformat()
            sent += 1
            self._event(EVENT_REMINDER_SENT, key, now)
        return sent, escalated, capped

    # --- 人間 ack (ローカル CLI 明示のみ) ---------------------------------
    def ack_via_cli(self, idempotency_key: str, now: datetime, *, via_cli: bool) -> None:
        """ack は CLI 明示フラグが無い限り拒否する。暗黙 ack 経路は無い。"""
        _require_aware(now)
        if via_cli is not True:
            raise ValueError("human ack requires explicit local CLI operation")
        rec = self._outbox.get(idempotency_key)
        if rec is None:
            raise ValueError(f"unknown idempotency_key: {idempotency_key!r}")
        # TRANSPORT_ACCEPTED -> HUMAN_ACKED 以外はアウトボックス遷移表が拒否。
        self._outbox.transition(idempotency_key, STATE_HUMAN_ACKED)
        st = self._state_for(idempotency_key)
        st.next_reminder_at = None
        self._event(EVENT_HUMAN_ACKED_VIA_CLI, idempotency_key, now)
        self._save_state()


def ack_from_cli(outbox_dir, state_dir, idempotency_key: str, now: Optional[datetime] = None) -> None:
    """ローカル CLI 専用エントリ: アウトボックスを開き直して明示 ack する。"""
    box = PersistentAlertOutbox(outbox_dir)
    worker = AlertDeliveryWorker(box, state_dir, transport_primary=_NullTransport())
    worker.ack_via_cli(idempotency_key, now or datetime.now(timezone.utc), via_cli=True)


class _NullTransport:
    def send(self, text: str) -> None:  # pragma: no cover - ack 専用経路では送らない
        raise RuntimeError("null transport must not send")


def main(argv: Optional[List[str]] = None) -> int:
    """CLI: `ack --outbox-dir DIR --state-dir DIR --key KEY` のみを提供する。"""
    import argparse

    parser = argparse.ArgumentParser(prog="alt3_alert_worker")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_ack = sub.add_parser("ack")
    p_ack.add_argument("--outbox-dir", required=True)
    p_ack.add_argument("--state-dir", required=True)
    p_ack.add_argument("--key", required=True)
    args = parser.parse_args(argv)
    if args.cmd == "ack":
        ack_from_cli(args.outbox_dir, args.state_dir, args.key)
        return 0
    raise ValueError(f"unknown command: {args.cmd!r}")


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
