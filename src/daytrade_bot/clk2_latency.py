"""CLK-2 VM側: 単一ホストmonotonicによるシャドー遅延分解の独立部品。

PLAN.md CLK-2 と改善記録（2026-12-13-clock-sync.md 論点E）の確定範囲の
うち、VM側の純粋計算だけを実装する。壁時計の値は入力に一切取らないため、
両ホストの時計ずれやずれ補正が遅延値へ混入する経路が構造上ない。

- VM内部遅延（バー確定→送信直前）とRPC往復（送信直前→応答受信）は
  同一プロセスの monotonic_ns の差。
- ゲートウェイ滞在時間はPC側同一プロセス monotonic で測った経過時間
  （ns）だけを受け取る。純ネットワーク往復 = RPC往復 − 滞在時間。
- 片道到達遅延は厳密上界（VM内部＋純往復）と対称推定
  （VM内部＋純往復/2）の両方を返す。
- 無効条件は時計ゲート異常、計測前後のステップ検知、負の区間／滞在、
  タイムアウト・切断のみ。高RTT自体は無効理由にしない（実遅延悪化の
  隠蔽防止）。無効サンプル率の上限は確定記録が「例：5%」のため推測で
  固定せず、集計時に明示入力とする。

PC中継層のprobe／滞在時間付与、実ネットワーク配線、実口座・実発注は
行わない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Sequence

_NS_PER_MS = Decimal(1_000_000)


def _ns(name, value):
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an int (monotonic ns)")
    return value


def _flag(name, value):
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be bool")
    return value


@dataclass(frozen=True)
class LatencyMeasurement:
    measurement_valid: bool
    reasons: tuple
    vm_internal_latency_ms: Decimal | None
    rpc_roundtrip_ms: Decimal | None
    gw_dwell_ms: Decimal | None
    net_rtt_ms: Decimal | None
    one_way_upper_bound_ms: Decimal | None
    one_way_symmetric_ms: Decimal | None


@dataclass(frozen=True)
class LatencySummary:
    total: int
    invalid: int
    invalid_telemetry_ratio: Decimal | None
    basis_ok: bool


def measure_latency(*, bar_confirmed_mono_ns: int, send_mono_ns: int,
                    response_mono_ns: int | None,
                    gw_dwell_ns: int | None,
                    clock_gate_ok: bool, step_detected: bool,
                    transport_error: bool) -> LatencyMeasurement:
    _ns("bar_confirmed_mono_ns", bar_confirmed_mono_ns)
    _ns("send_mono_ns", send_mono_ns)
    if response_mono_ns is not None:
        _ns("response_mono_ns", response_mono_ns)
    if gw_dwell_ns is not None:
        _ns("gw_dwell_ns", gw_dwell_ns)
    _flag("clock_gate_ok", clock_gate_ok)
    _flag("step_detected", step_detected)
    _flag("transport_error", transport_error)

    reasons = []
    if not clock_gate_ok:
        reasons.append("clock_gate_not_ok")
    if step_detected:
        reasons.append("clock_step_detected")
    if transport_error or response_mono_ns is None:
        reasons.append("transport_error_or_timeout")
    if gw_dwell_ns is None:
        reasons.append("gw_dwell_missing")

    internal_ns = send_mono_ns - bar_confirmed_mono_ns
    if internal_ns < 0:
        reasons.append("negative_vm_internal")
    roundtrip_ns = (None if response_mono_ns is None
                    else response_mono_ns - send_mono_ns)
    if roundtrip_ns is not None and roundtrip_ns < 0:
        reasons.append("negative_rpc_roundtrip")
    if gw_dwell_ns is not None and gw_dwell_ns < 0:
        reasons.append("negative_gw_dwell")
    net_ns = None
    if roundtrip_ns is not None and gw_dwell_ns is not None:
        net_ns = roundtrip_ns - gw_dwell_ns
        if net_ns < 0:
            reasons.append("negative_net_rtt")

    if reasons:
        return LatencyMeasurement(False, tuple(reasons),
                                  None, None, None, None, None, None)
    internal = Decimal(internal_ns) / _NS_PER_MS
    net = Decimal(net_ns) / _NS_PER_MS
    return LatencyMeasurement(
        measurement_valid=True,
        reasons=(),
        vm_internal_latency_ms=internal,
        rpc_roundtrip_ms=Decimal(roundtrip_ns) / _NS_PER_MS,
        gw_dwell_ms=Decimal(gw_dwell_ns) / _NS_PER_MS,
        net_rtt_ms=net,
        one_way_upper_bound_ms=internal + net,
        one_way_symmetric_ms=internal + net / 2)


def summarize_latency(samples: Sequence[LatencyMeasurement], *,
                      max_invalid_ratio: Decimal) -> LatencySummary:
    if (not isinstance(max_invalid_ratio, Decimal)
            or not max_invalid_ratio.is_finite()
            or not 0 <= max_invalid_ratio <= 1):
        raise ValueError("max_invalid_ratio must be a Decimal in [0, 1]")
    if isinstance(samples, (str, bytes)) or not isinstance(samples, Sequence):
        raise ValueError("samples must be a sequence")
    items = tuple(samples)
    if any(not isinstance(x, LatencyMeasurement) for x in items):
        raise ValueError("samples must be LatencyMeasurement")
    if not items:
        return LatencySummary(0, 0, None, False)
    invalid = sum(1 for x in items if not x.measurement_valid)
    ratio = Decimal(invalid) / Decimal(len(items))
    return LatencySummary(len(items), invalid, ratio,
                          ratio <= max_invalid_ratio)
