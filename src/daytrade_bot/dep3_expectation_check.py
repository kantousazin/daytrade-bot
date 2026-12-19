"""DEP-3: VM側の期待値照合（独立部品）。

DEP-2自己申告を、呼び出し側が明示必須で渡す期待値と突き合わせる。
既定値はコードに作らない。取得は注入された読み取り関数へ専用パスへの
``GET`` を1回だけ渡す形に限り、発注系の能動プローブはしない。
通信失敗・不正応答・不一致はすべて fail-closed（ok=False）で理由を返す。

モードは両側の組み合わせ全部を見る。フェーズ0〜1では両側一致でも
実運用（LIVE）を拒否する。本部品の ok は実運用の承認ではなく、
フェーズ2と実運用モードの承認は本人範囲のままである。

Pythonはマイナー版3.12系一致を必須とし、パッチ差は許容して記録する。
タイムアウトは2種とも期待値一致に加え、VM側タイムアウトが
ゲートウェイ上流タイムアウトより長いこと（上流無応答時にゲートウェイ
自身のエラーが先に返る向き）を要求する。

本部品は未接続で、ネットワーク・実口座へ直接接続しない。
"""
from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass

from .dep2_gateway_self_report import SELF_REPORT_PATH
from .p4_mode_guard import ExecutionMode

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_BOOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
_KEYS = {"boot_id", "deployment_set_hash", "max_body_bytes", "mode",
         "python_version", "request_timeout_seconds", "upstream_port",
         "upstream_timeout_seconds"}


@dataclass(frozen=True)
class ExpectedGateway:
    deployment_set_hash: str
    vm_mode: ExecutionMode
    phase: int
    upstream_port: int
    max_body_bytes: int
    request_timeout_seconds: float
    upstream_timeout_seconds: float
    vm_timeout_seconds: float
    vm_python_version: tuple

    def __post_init__(self):
        if not isinstance(self.deployment_set_hash, str) \
                or not _HASH_RE.fullmatch(self.deployment_set_hash):
            raise ValueError("deployment_set_hash must be sha256 hex")
        if not isinstance(self.vm_mode, ExecutionMode):
            raise ValueError("vm_mode must be an ExecutionMode")
        if not isinstance(self.phase, int) or isinstance(self.phase, bool) \
                or self.phase not in (0, 1, 2, 3):
            raise ValueError("phase must be 0..3")
        for name in ("upstream_port", "max_body_bytes"):
            v = getattr(self, name)
            if not isinstance(v, int) or isinstance(v, bool) or v <= 0:
                raise ValueError(f"{name} must be a positive int")
        for name in ("request_timeout_seconds", "upstream_timeout_seconds",
                     "vm_timeout_seconds"):
            v = getattr(self, name)
            if not isinstance(v, (int, float)) or isinstance(v, bool) \
                    or not math.isfinite(v) or v <= 0:
                raise ValueError(f"{name} must be positive and finite")
            object.__setattr__(self, name, float(v))
        v = self.vm_python_version
        if not isinstance(v, tuple) or len(v) != 3 or any(
                not isinstance(x, int) or isinstance(x, bool) or x < 0
                for x in v):
            raise ValueError("vm_python_version must be a 3-tuple of ints")


@dataclass(frozen=True)
class CheckResult:
    ok: bool
    reasons: tuple
    boot_id: str | None = None
    python_patch_difference: int | None = None


def _fail(reason):
    return CheckResult(False, (reason,))


def check_gateway(expected: ExpectedGateway, fetch) -> CheckResult:
    """fetch(method, path) -> (status, body_bytes) を1回だけ呼ぶ。"""
    if not isinstance(expected, ExpectedGateway):
        raise ValueError("expected must be an ExpectedGateway")
    try:
        status, body = fetch("GET", SELF_REPORT_PATH)
    except Exception:
        return _fail("transport_failure")
    if status != 200 or not isinstance(body, (bytes, bytearray)):
        return _fail("bad_response")
    try:
        data = json.loads(bytes(body).decode("ascii"))
    except Exception:
        return _fail("bad_response")
    if not isinstance(data, dict) or set(data) != _KEYS:
        return _fail("bad_response")
    # 型の厳密検証（bool・文字列数値等を通さない）
    try:
        if not isinstance(data["boot_id"], str) \
                or not _BOOT_ID_RE.fullmatch(data["boot_id"]):
            raise ValueError
        if not isinstance(data["deployment_set_hash"], str) \
                or not _HASH_RE.fullmatch(data["deployment_set_hash"]):
            raise ValueError
        for k in ("upstream_port", "max_body_bytes"):
            if not isinstance(data[k], int) or isinstance(data[k], bool):
                raise ValueError
        for k in ("request_timeout_seconds", "upstream_timeout_seconds"):
            if not isinstance(data[k], (int, float)) \
                    or isinstance(data[k], bool) \
                    or not math.isfinite(data[k]) or data[k] <= 0:
                raise ValueError
        pv = data["python_version"]
        if not isinstance(pv, list) or len(pv) != 3 or any(
                not isinstance(x, int) or isinstance(x, bool) or x < 0
                for x in pv):
            raise ValueError
        gw_mode = ExecutionMode(data["mode"])
    except Exception:
        return _fail("bad_response")

    reasons = []
    if data["deployment_set_hash"] != expected.deployment_set_hash:
        reasons.append("deployment_hash_mismatch")
    if gw_mode is not expected.vm_mode:
        reasons.append("mode_mismatch")
    if expected.phase <= 1 and (gw_mode is ExecutionMode.LIVE
                                or expected.vm_mode is ExecutionMode.LIVE):
        reasons.append("live_forbidden_in_phase_0_1")
    if data["upstream_port"] != expected.upstream_port:
        reasons.append("upstream_port_mismatch")
    if data["max_body_bytes"] != expected.max_body_bytes:
        reasons.append("max_body_bytes_mismatch")
    if float(data["request_timeout_seconds"]) != expected.request_timeout_seconds:
        reasons.append("request_timeout_mismatch")
    if float(data["upstream_timeout_seconds"]) != expected.upstream_timeout_seconds:
        reasons.append("upstream_timeout_mismatch")
    if not expected.vm_timeout_seconds > float(data["upstream_timeout_seconds"]):
        reasons.append("vm_timeout_not_longer_than_upstream")
    patch_diff = None
    if tuple(pv[:2]) != (3, 12) or expected.vm_python_version[:2] != (3, 12):
        reasons.append("python_minor_mismatch")
    else:
        patch_diff = pv[2] - expected.vm_python_version[2]
    return CheckResult(not reasons, tuple(reasons), data["boot_id"], patch_diff)
