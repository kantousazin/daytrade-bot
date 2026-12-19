"""DEP-4: ずれ検知時の状態遷移と決済優越の両立（独立部品）。

DEP-3 の照合結果と、呼び出し側が明示する建玉・未約定の有無から、
自動中継で通してよい操作だけを決める純粋な判定部品。照合の機会は
寄前・場中の低頻度監視・切断復帰直後・引け後の4つに限り、注文の
たびに挟む機会は型として持たない。

不一致で平らなら全面停止。建玉や未約定があり、向き先とモードが
同じで応答も読めている場合だけ、新規買いを止めたまま取消・保有分の
決済・注文照会を通し、平らになったら全面停止へ移す。向き先違い、
モード違い（ゲートウェイ影運用で決済が通らない場合と、影運用の
仮想建玉を実運用側へ送りかねない逆向きの両方）、フェーズ0〜1での
実運用、通信失敗・不正応答で向き先を確認できない場合は、台帳を
保って自動中継を止め、本人の手動対処へ回す。手動対処と全面停止は
本部品では解除できず、再送と数量変更はいかなる状態でも許可しない。

``NORMAL`` はずれが無いという判定だけで、実運用や発注の承認では
ない（現物限定・リスク等の他ゲートは別に通る必要がある）。
本部品は未接続で、ネットワーク・実口座・台帳ファイルへ触れない。
"""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum

from .dep3_expectation_check import CheckResult
from .p4_mode_guard import ExecutionMode


class CheckTiming(str, Enum):
    PRE_OPEN = "PRE_OPEN"
    INTRADAY_LOW_FREQUENCY = "INTRADAY_LOW_FREQUENCY"
    AFTER_RECONNECT = "AFTER_RECONNECT"
    POST_CLOSE = "POST_CLOSE"


class SkewState(str, Enum):
    NORMAL = "NORMAL"
    CLOSE_ONLY = "CLOSE_ONLY"
    FULL_STOP = "FULL_STOP"
    MANUAL_INTERVENTION = "MANUAL_INTERVENTION"


# これらを含む不一致では、建玉があっても自動の取消・決済を通さない。
_MANUAL_REASONS = frozenset({
    "transport_failure", "bad_response", "upstream_port_mismatch",
    "mode_mismatch", "live_forbidden_in_phase_0_1",
})


@dataclass(frozen=True)
class SkewDecision:
    state: SkewState
    reasons: tuple
    allow_new_buy: bool
    allow_cancel: bool
    allow_close_held: bool
    allow_order_query: bool
    preserve_ledger: bool
    notify: bool
    manual_intervention: bool
    may_resend: bool = False
    may_change_quantity: bool = False


def _decision(state, reasons):
    if state is SkewState.NORMAL:
        return SkewDecision(state, reasons, True, True, True, True,
                            True, False, False)
    if state is SkewState.CLOSE_ONLY:
        return SkewDecision(state, reasons, False, True, True, True,
                            True, True, False)
    return SkewDecision(state, reasons, False, False, False, False,
                        True, True, state is SkewState.MANUAL_INTERVENTION)


def _exposure(has_positions, has_open_orders):
    for name, v in (("has_positions", has_positions),
                    ("has_open_orders", has_open_orders)):
        if not isinstance(v, bool):
            raise ValueError(f"{name} must be a bool")
    return has_positions or has_open_orders


def decide_skew_response(check, timing, *, vm_mode,
                         has_positions, has_open_orders) -> SkewDecision:
    if not isinstance(check, CheckResult):
        raise ValueError("check must be a CheckResult")
    if not isinstance(timing, CheckTiming):
        raise ValueError("timing must be a CheckTiming")
    if not isinstance(vm_mode, ExecutionMode):
        raise ValueError("vm_mode must be an ExecutionMode")
    if not isinstance(check.ok, bool) \
            or not isinstance(check.reasons, tuple) \
            or any(not isinstance(r, str) or not r for r in check.reasons) \
            or check.ok == bool(check.reasons):
        raise ValueError("check result is inconsistent")
    exposure = _exposure(has_positions, has_open_orders)
    if check.ok:
        return _decision(SkewState.NORMAL, ())
    if not exposure:
        return _decision(SkewState.FULL_STOP, check.reasons)
    # 応答を読めていない（boot_id 無し）場合は向き先同一を主張できない。
    if check.boot_id is None or _MANUAL_REASONS.intersection(check.reasons):
        return _decision(SkewState.MANUAL_INTERVENTION, check.reasons)
    return _decision(SkewState.CLOSE_ONLY, check.reasons)


def advance_skew_state(decision, *, has_positions, has_open_orders) -> SkewDecision:
    """決済の進行だけを反映する。停止・手動対処の解除経路は持たない。"""
    if not isinstance(decision, SkewDecision) \
            or not isinstance(decision.state, SkewState):
        raise ValueError("decision must be a SkewDecision")
    exposure = _exposure(has_positions, has_open_orders)
    if decision.state is SkewState.CLOSE_ONLY and not exposure:
        return _decision(SkewState.FULL_STOP, decision.reasons)
    return decision
