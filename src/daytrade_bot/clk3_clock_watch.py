"""CLK-3: 日中ステップ／ドリフト監視とデュアルクロック強制決済の独立部品。

PLAN.md CLK-3 と改善記録（2026-12-13-clock-sync.md 論点D）の確定範囲だけを、
注入clock（壁時計・monotonic・probe結果・取引所タイムスタンプを呼び出し側が
渡す）で実装する。実機・外部NTP・ネットワーク・既存watchdog経路へは接続しない。

- 壁時計対monotonicの瞬間ステップ（順・逆とも絶対値 > 1,000ms）、
  VM対NTP不確かさ込み > 2,000ms、VM-PC > 5,000ms は Critical。
  Criticalでは例外で落とさず ENTRY_HALT（新規遮断・決済通過）へ遷移し、
  時計信頼性喪失は当日ラッチする（この部品では自動復旧させない）。
  建玉保有中なら安全側クローズ対象として返す。
- 累積ドリフト（アンカー比の壁時計とmonotonicの差）絶対値 > 1,000ms は
  診断・テレメトリ注意フラグのみで、それ単独では売買を止めない。
  確定記録に累積ドリフト単独のCritical閾値がないため創作しない
  （緩慢ドリフトは5分周期probeのNTP判定と下記ORトリガーが受け持つ）。
- 15:18／15:20／15:23 は、朝アンカー基準monotonic換算時刻と壁時計の
  いずれか早い方で発火するORトリガー（壁時計遅行でも15:20を逃さない）。
- 取引所タイムスタンプ下界ラチェットは板ガードの売買可否と分離し、
  当日日付に一致する構造的に妥当な時刻の連続観測でのみ単方向に発火する。
  「連続」の必要回数は確定記録に数値がないため明示入力とする。
- 5分周期probeの期限はmonotonicで判定する（外部NTPへ直接送る実装ではない）。

閾値は実機未実測下の暫定値であり、CLK-5の実機ベースライン後にロックする。
既存 ``watchdog_loop`` 等の逆行例外の構造化・実配線・独立レビューは残件。
実口座・実発注・PC設定変更は行わない。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from decimal import Decimal

PROVISIONAL_STEP_LIMIT_MS = Decimal("1000")
PROVISIONAL_DRIFT_WARNING_MS = Decimal("1000")
PROVISIONAL_VM_NTP_LIMIT_MS = Decimal("2000")
PROVISIONAL_VM_PC_LIMIT_MS = Decimal("5000")
PROBE_INTERVAL_SECONDS = 300
ENTRY_STOP = time(15, 18)
FORCED_CLOSE = time(15, 20)
NO_POSITION_CHECK = time(15, 23)


def _aware(name, value):
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{name} must be a timezone-aware datetime")
    return value


def _mono_ns(name, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int (ns)")
    return value


def _bound(name, value):
    if value is None:
        return None
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a non-negative finite Decimal or None")
    return value


def _ms(delta: timedelta) -> Decimal:
    return Decimal(delta.days * 86_400_000 + delta.seconds * 1000) \
        + Decimal(delta.microseconds) / Decimal(1000)


@dataclass(frozen=True)
class ClockWatchResult:
    entry_halt: bool
    exit_allowed: bool
    forced_close: bool
    no_position_check_due: bool
    safety_close_required: bool
    clock_integrity_lost: bool
    drift_warning: bool
    probe_due: bool
    events: tuple
    cumulative_drift_ms: Decimal
    monotonic_time: datetime
    provisional_thresholds: bool = True


@dataclass
class ClockWatch:
    """08:55健全確認時のアンカーから当日だけを監視する状態機械。"""

    anchor_wall: datetime
    anchor_mono_ns: int
    required_consecutive_exchange: int
    _prev_wall: datetime = field(init=False)
    _prev_mono_ns: int = field(init=False)
    _last_probe_mono_ns: int = field(init=False)
    _integrity_lost: bool = field(default=False, init=False)
    _critical_reasons: tuple = field(default=(), init=False)
    _ratchet_1518: bool = field(default=False, init=False)
    _ratchet_1520: bool = field(default=False, init=False)
    _streak_1518: int = field(default=0, init=False)
    _streak_1520: int = field(default=0, init=False)

    def __post_init__(self):
        _aware("anchor_wall", self.anchor_wall)
        _mono_ns("anchor_mono_ns", self.anchor_mono_ns)
        n = self.required_consecutive_exchange
        if isinstance(n, bool) or not isinstance(n, int) or n < 1:
            raise ValueError("required_consecutive_exchange must be an int >= 1")
        if self.anchor_wall.timetz().replace(tzinfo=None) >= ENTRY_STOP:
            raise ValueError("anchor must be before 15:18 on the trading day")
        self._prev_wall = self.anchor_wall
        self._prev_mono_ns = self.anchor_mono_ns
        self._last_probe_mono_ns = self.anchor_mono_ns

    def _deadline(self, t: time) -> datetime:
        return datetime.combine(self.anchor_wall.date(), t,
                                tzinfo=self.anchor_wall.tzinfo)

    def observe(self, *, wall: datetime, mono_ns: int, has_position: bool,
                vm_ntp_bound_ms: Decimal | None = None,
                vm_pc_bound_ms: Decimal | None = None,
                exchange_ts: datetime | None = None) -> ClockWatchResult:
        _aware("wall", wall)
        _mono_ns("mono_ns", mono_ns)
        if not isinstance(has_position, bool):
            raise ValueError("has_position must be bool")
        vm_ntp_bound_ms = _bound("vm_ntp_bound_ms", vm_ntp_bound_ms)
        vm_pc_bound_ms = _bound("vm_pc_bound_ms", vm_pc_bound_ms)
        if exchange_ts is not None:
            _aware("exchange_ts", exchange_ts)

        events = []
        mono_elapsed = timedelta(
            microseconds=max(mono_ns - self.anchor_mono_ns, 0) // 1000)
        monotonic_time = self.anchor_wall + mono_elapsed

        # ステップ検知（例外で落とさず構造化イベント化）
        if mono_ns < self._prev_mono_ns:
            events.append("monotonic_regression")
        else:
            step_ms = _ms(wall - self._prev_wall) - Decimal(
                mono_ns - self._prev_mono_ns) / Decimal(1_000_000)
            if abs(step_ms) > PROVISIONAL_STEP_LIMIT_MS:
                events.append("clock_step_forward" if step_ms > 0
                              else "clock_step_backward")
        if vm_ntp_bound_ms is not None or vm_pc_bound_ms is not None:
            self._last_probe_mono_ns = max(self._last_probe_mono_ns, mono_ns)
        if vm_ntp_bound_ms is not None and \
                vm_ntp_bound_ms > PROVISIONAL_VM_NTP_LIMIT_MS:
            events.append("vm_ntp_bound_exceeded")
        if vm_pc_bound_ms is not None and \
                vm_pc_bound_ms > PROVISIONAL_VM_PC_LIMIT_MS:
            events.append("vm_pc_bound_exceeded")
        if events:
            self._integrity_lost = True
            self._critical_reasons = tuple(
                dict.fromkeys(self._critical_reasons + tuple(events)))
        self._prev_wall = wall
        self._prev_mono_ns = max(self._prev_mono_ns, mono_ns)

        drift_ms = _ms(wall - monotonic_time)
        drift_warning = abs(drift_ms) > PROVISIONAL_DRIFT_WARNING_MS

        # 取引所タイムスタンプ下界ラチェット（板ガード可否とは分離）
        if exchange_ts is not None:
            if exchange_ts.date() == self.anchor_wall.date():
                t = exchange_ts.timetz().replace(tzinfo=None)
                self._streak_1518 = self._streak_1518 + 1 if t >= ENTRY_STOP else 0
                self._streak_1520 = self._streak_1520 + 1 if t >= FORCED_CLOSE else 0
                if self._streak_1518 >= self.required_consecutive_exchange:
                    self._ratchet_1518 = True
                if self._streak_1520 >= self.required_consecutive_exchange:
                    self._ratchet_1520 = True
            else:
                self._streak_1518 = self._streak_1520 = 0

        def reached(t):
            d = self._deadline(t)
            return wall >= d or monotonic_time >= d

        entry_halt = (self._integrity_lost or reached(ENTRY_STOP)
                      or self._ratchet_1518)
        forced_close = reached(FORCED_CLOSE) or self._ratchet_1520
        return ClockWatchResult(
            entry_halt=entry_halt,
            exit_allowed=True,  # 決済優越：ENTRY_HALT中も決済系は通過
            forced_close=forced_close,
            no_position_check_due=reached(NO_POSITION_CHECK),
            safety_close_required=self._integrity_lost and has_position,
            clock_integrity_lost=self._integrity_lost,
            drift_warning=drift_warning,
            probe_due=(mono_ns - self._last_probe_mono_ns
                       >= PROBE_INTERVAL_SECONDS * 1_000_000_000),
            events=self._critical_reasons,
            cumulative_drift_ms=drift_ms,
            monotonic_time=monotonic_time)
