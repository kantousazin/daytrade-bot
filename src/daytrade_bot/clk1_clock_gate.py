"""CLK-1: 不確かさ込み時刻同期2層ゲートの独立部品。

PLAN.md CLK-1 と改善記録（2026-12-13-clock-sync.md）の確定範囲だけを、
実機・外部NTP・ネットワークへ接続せずに実装する。

- プライマリ基準は売買判断を実行するVMの対NTP状態であり、VM-PC相対差
  だけでは通過させない（両ホスト共通モード誤差の封鎖）。
- 判定は点推定でなく ``abs(offset) + uncertainty``。OS NTPの不確かさは
  root dispersion + root delay/2、VM-PCは rtt/2。
- VM-PCは4タイムスタンプ計測5回のバーストから、負のRTT/滞在時間・
  異常高RTT・鮮度切れを棄却し、有効過半数がある場合に最小RTTを採用する。
  符号はPC-VM（PCが進んでいれば正）。
- 売買可否とテレメトリ品質は分離する。テレメトリ閾値超過だけでは
  売買を止めない。

2,000/5,000/1,000ms等は実機未実測下の暫定定数であり、CLK-5の実機
ベースライン確認後にロックする。暫定値のまま実資金へ進める部品ではない。
計測鮮度の上限は確定記録に数値がないため推測せず、呼び出し側の明示入力
とする。PC側NTP状態はクロスチェック用に必須受理して不確かさ込み値を返すが、
確定記録にPC単独の売買閾値がないため、ここで閾値を創作しない。
既存経路への配線・実口座・実発注・PC設定変更は行わない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Sequence

# 実機ベースライン（CLK-5）でロックするまでの暫定定数。
PROVISIONAL_VM_NTP_LIMIT_MS = Decimal("2000")
PROVISIONAL_VM_PC_LIMIT_MS = Decimal("5000")
PROVISIONAL_VM_SYNC_AGE_LIMIT_SECONDS = Decimal("3600")
PROVISIONAL_MAX_RTT_MS = Decimal("1000")
# 確定記録の「200〜500ms」の範囲内にある暫定値。CLK-5でロックする。
PROVISIONAL_TELEMETRY_LIMIT_MS = Decimal("500")
BURST_SIZE = 5
MIN_VALID_SAMPLES = 3


def _decimal(name, value, *, non_negative=False, positive=False):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    return value


@dataclass(frozen=True)
class NtpStatus:
    offset_ms: Decimal
    root_dispersion_ms: Decimal
    root_delay_ms: Decimal
    last_sync_age_seconds: Decimal
    source: str

    def __post_init__(self):
        _decimal("offset_ms", self.offset_ms)
        _decimal("root_dispersion_ms", self.root_dispersion_ms, non_negative=True)
        _decimal("root_delay_ms", self.root_delay_ms, non_negative=True)
        _decimal("last_sync_age_seconds", self.last_sync_age_seconds,
                 non_negative=True)
        if not isinstance(self.source, str) or not self.source:
            raise ValueError("source must be a non-empty string")

    @property
    def uncertainty_ms(self) -> Decimal:
        return self.root_dispersion_ms + self.root_delay_ms / 2

    @property
    def bound_ms(self) -> Decimal:
        return abs(self.offset_ms) + self.uncertainty_ms


@dataclass(frozen=True)
class FourTimestampSample:
    """VM送信t1、PC受信t2、PC送信t3、VM受信t4（各ホスト壁時計、ms）。"""

    t1_ms: Decimal
    t2_ms: Decimal
    t3_ms: Decimal
    t4_ms: Decimal
    sample_age_ms: Decimal

    def __post_init__(self):
        for name in ("t1_ms", "t2_ms", "t3_ms", "t4_ms"):
            _decimal(name, getattr(self, name))
        _decimal("sample_age_ms", self.sample_age_ms, non_negative=True)

    @property
    def offset_ms(self) -> Decimal:
        """PC-VM。PCが進んでいれば正。"""
        return ((self.t2_ms - self.t1_ms) + (self.t3_ms - self.t4_ms)) / 2

    @property
    def dwell_ms(self) -> Decimal:
        return self.t3_ms - self.t2_ms

    @property
    def rtt_ms(self) -> Decimal:
        return (self.t4_ms - self.t1_ms) - self.dwell_ms

    @property
    def uncertainty_ms(self) -> Decimal:
        return self.rtt_ms / 2

    @property
    def bound_ms(self) -> Decimal:
        return abs(self.offset_ms) + self.uncertainty_ms


@dataclass(frozen=True)
class ClockGateResult:
    trading_allowed: bool
    telemetry_ok: bool
    reasons: tuple
    vm_bound_ms: Decimal
    pc_bound_ms: Decimal
    selected: FourTimestampSample | None
    valid_sample_count: int
    provisional_thresholds: bool = True


def evaluate_clock_gate(*, vm_ntp: NtpStatus, pc_ntp: NtpStatus,
                        samples: Sequence[FourTimestampSample],
                        max_sample_age_ms: Decimal) -> ClockGateResult:
    if not isinstance(vm_ntp, NtpStatus) or not isinstance(pc_ntp, NtpStatus):
        raise ValueError("vm_ntp and pc_ntp must be NtpStatus")
    _decimal("max_sample_age_ms", max_sample_age_ms, non_negative=True)
    if isinstance(samples, (str, bytes)) or not isinstance(samples, Sequence):
        raise ValueError("samples must be a sequence")
    items = tuple(samples)
    if len(items) != BURST_SIZE or any(
            not isinstance(x, FourTimestampSample) for x in items):
        raise ValueError(f"samples must contain exactly {BURST_SIZE} samples")

    valid = tuple(x for x in items
                  if x.rtt_ms >= 0 and x.dwell_ms >= 0
                  and x.rtt_ms <= PROVISIONAL_MAX_RTT_MS
                  and x.sample_age_ms <= max_sample_age_ms)
    selected = (min(valid, key=lambda x: x.rtt_ms)
                if len(valid) >= MIN_VALID_SAMPLES else None)

    reasons = []
    if vm_ntp.bound_ms > PROVISIONAL_VM_NTP_LIMIT_MS:
        reasons.append("vm_ntp_bound_exceeded")
    if vm_ntp.last_sync_age_seconds > PROVISIONAL_VM_SYNC_AGE_LIMIT_SECONDS:
        reasons.append("vm_ntp_sync_stale")
    if selected is None:
        reasons.append("vm_pc_burst_no_valid_majority")
    elif selected.bound_ms > PROVISIONAL_VM_PC_LIMIT_MS:
        reasons.append("vm_pc_bound_exceeded")

    telemetry_ok = (selected is not None
                    and selected.bound_ms <= PROVISIONAL_TELEMETRY_LIMIT_MS)
    return ClockGateResult(
        trading_allowed=not reasons,
        telemetry_ok=telemetry_ok,
        reasons=tuple(reasons),
        vm_bound_ms=vm_ntp.bound_ms,
        pc_bound_ms=pc_ntp.bound_ms,
        selected=selected,
        valid_sample_count=len(valid))
