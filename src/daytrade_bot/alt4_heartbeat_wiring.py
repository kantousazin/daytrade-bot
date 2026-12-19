"""ALT-4: 既存ハートビート配線・ワーカ相互死活監視・営業日定時カナリア。

確定仕様 (PLAN ALT-4 / 2026-12-14 日次自己改善):
- 新規ハートビートは作らない。既存の x5 HeartbeatMonitor (相互死活監視)
  の判定を ALT-2 永続アウトボックスへ接続するだけである。
- bot ⇔ ワーカ双方向監視: ワーカ異常は ENTRY_HALT (新規買いのみ遮断、
  決済系は常時通過) とし、場中の bot 無応答はワーカ側から CRITICAL を
  アウトボックスへ登録する。
- 営業日 (呼び出し側が注入する東証営業日集合に含まれる日) 限定で、
  寄前カナリア 1 回と引け後要約 1 回を登録する (冪等キーで同日重複なし)。
- 建玉 0 の正常停止マーカーがある日は、休場日・場外でも誤報しない。
  ただし持ち越し (carryover) または結果不明 (unknown) が残る場合は
  場外・休場日でも CRITICAL を登録する (マーカーで抑止しない)。
- 単一ホスト全損の場中検知は 0 円構成の物理限界である: bot とワーカが
  同一ホストで同時に死ねば、誰も CRITICAL を登録できない。本モジュール
  はその限界を隠さず、定数 SINGLE_HOST_DETECTION_LIMIT として明記する。

時刻は全て呼び出し側が aware datetime で渡す決定論方式。実送信なし。
新規戦略パラメータ 0 個・DSR 計上 0 試行。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time
from typing import FrozenSet, Optional, Tuple

from .alt2_alert_outbox import SEVERITY_CRITICAL, SEVERITY_INFO, PersistentAlertOutbox
from .x5_fault_injection import (
    JST,
    SIDE_LINUX,
    SIDE_WINDOWS,
    HeartbeatMonitor,
    in_session,
)

SINGLE_HOST_DETECTION_LIMIT = (
    "single-host total loss during session is undetectable in the zero-cost "
    "single-host layout: if bot and worker die together, no CRITICAL can be "
    "registered by this module"
)

CANARY_WINDOW_START = time(8, 30)
CANARY_WINDOW_END = time(9, 0)  # 寄前カナリアは 08:30-09:00 (排他上限)
EOD_SUMMARY_FROM = time(15, 35)  # 引け後要約は 15:35 以降

REASON_BOT_UNRESPONSIVE = "generic_critical"
REASON_WORKER_UNRESPONSIVE = "alert_channel_unavailable"
REASON_CARRYOVER = "overnight_carryover"
REASON_UNKNOWN = "liquidation_failed_or_unknown"


def _require_aware(now: datetime) -> None:
    if not isinstance(now, datetime) or now.tzinfo is None:
        raise ValueError("now must be an aware datetime")


@dataclass(frozen=True)
class Alt4Report:
    enqueued_keys: Tuple[str, ...]
    entry_halt: bool
    exit_like_allowed: bool
    canary_sent: bool
    eod_summary_sent: bool
    suppressed: Tuple[str, ...]


class Alt4HeartbeatWiring:
    """x5 HeartbeatMonitor を ALT-2 アウトボックスへ接続する配線層。

    trading_days は東証営業日の集合 (date) を呼び出し側が注入する。
    本モジュールはカレンダーを推測・生成しない。
    """

    def __init__(self, outbox: PersistentAlertOutbox, trading_days,
                 timeout_seconds: float = 180.0) -> None:
        if not isinstance(outbox, PersistentAlertOutbox):
            raise ValueError("outbox must be PersistentAlertOutbox")
        days = frozenset(trading_days)
        for d in days:
            if not isinstance(d, date) or isinstance(d, datetime):
                raise ValueError("trading_days must contain date objects")
        self._outbox = outbox
        self._trading_days: FrozenSet[date] = days
        self._monitor = HeartbeatMonitor(timeout_seconds=timeout_seconds)
        self._clean_shutdown_days = set()
        self._canary_days = set()
        self._eod_days = set()

    # --- 既存ハートビートへの委譲 (新規ハートビートは作らない) ----------
    def heartbeat(self, side: str, now: datetime) -> None:
        _require_aware(now)
        self._monitor.heartbeat(side, now)

    def record_clean_shutdown(self, day: date, *, open_positions: int,
                              unknown_outcomes: int) -> None:
        """建玉 0・結果不明 0 の正常停止だけをマーカーとして記録する。"""
        if open_positions != 0 or unknown_outcomes != 0:
            raise ValueError("clean shutdown marker requires zero positions and zero unknowns")
        self._clean_shutdown_days.add(day)

    def _enqueue(self, key: str, severity: str, reason: str, day: date, keys: list) -> bool:
        res = self._outbox.enqueue(idempotency_key=key, severity=severity,
                                   reason_code=reason, trading_day=day)
        if not res.duplicate:
            keys.append(key)
            return True
        return False

    # --- 評価 ------------------------------------------------------------
    def evaluate(self, now: datetime, *, open_positions: int = 0,
                 unknown_outcomes: int = 0) -> Alt4Report:
        _require_aware(now)
        if open_positions < 0 or unknown_outcomes < 0:
            raise ValueError("counts must be non-negative")
        day = now.astimezone(JST).date()
        t = now.astimezone(JST).time()
        keys: list = []
        suppressed: list = []
        entry_halt = False
        canary_sent = False
        eod_sent = False

        has_residual = open_positions > 0 or unknown_outcomes > 0
        clean = day in self._clean_shutdown_days and not has_residual

        # 持ち越し・結果不明は場外・休場日でも CRITICAL (マーカーで抑止しない)。
        if unknown_outcomes > 0:
            self._enqueue(f"alt4-unknown-{day.isoformat()}", SEVERITY_CRITICAL,
                          REASON_UNKNOWN, day, keys)
        if open_positions > 0:
            self._enqueue(f"alt4-carryover-{day.isoformat()}", SEVERITY_CRITICAL,
                          REASON_CARRYOVER, day, keys)

        if clean:
            suppressed.append("clean_shutdown_flat")
            return Alt4Report(tuple(keys), False, True, False, False, tuple(suppressed))
        if day not in self._trading_days:
            suppressed.append("non_trading_day")
            return Alt4Report(tuple(keys), entry_halt, True, False, False, tuple(suppressed))

        # 寄前カナリア (営業日・08:30-09:00・同日1回)。
        if CANARY_WINDOW_START <= t < CANARY_WINDOW_END and day not in self._canary_days:
            if self._enqueue(f"alt4-canary-{day.isoformat()}", SEVERITY_INFO,
                             REASON_BOT_UNRESPONSIVE, day, keys):
                canary_sent = True
            self._canary_days.add(day)
        # 引け後要約 (営業日・15:35以降・同日1回)。
        if t >= EOD_SUMMARY_FROM and day not in self._eod_days:
            if self._enqueue(f"alt4-eod-{day.isoformat()}", SEVERITY_INFO,
                             REASON_BOT_UNRESPONSIVE, day, keys):
                eod_sent = True
            self._eod_days.add(day)

        # 場中の相互死活監視は既存 HeartbeatMonitor の peer 検査を使う。
        if in_session(now):
            # ワーカ (windows 側をワーカ相当とする peer 検査): bot(linux) から見た peer 異常。
            for alert in self._monitor.check_peer(SIDE_LINUX, now):
                entry_halt = True
                self._enqueue(f"alt4-worker-stale-{day.isoformat()}",
                              SEVERITY_CRITICAL, REASON_WORKER_UNRESPONSIVE, day, keys)
            # bot 無応答: ワーカ (windows) から見た bot (linux) 異常は CRITICAL。
            for alert in self._monitor.check_peer(SIDE_WINDOWS, now):
                self._enqueue(f"alt4-bot-stale-{day.isoformat()}",
                              SEVERITY_CRITICAL, REASON_BOT_UNRESPONSIVE, day, keys)
        return Alt4Report(tuple(keys), entry_halt, True, canary_sent,
                          eod_sent, tuple(suppressed))
