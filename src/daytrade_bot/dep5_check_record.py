"""DEP-5: 照合記録とクリーンラン判定（独立部品）。

DEP-3 の照合結果を、営業日・時刻、VM側コミットと作業ツリーの汚れ、
期待値と実応答、起動識別子、kabuステーション版、判定理由とともに
追記専用 JSON Lines へ残すための部品。期待値・実応答は許可した項目
だけを厳密に検証して受け付けるため、秘密・パス・環境変数等は記録に
入らない。kabuステーション版は確認できるまで「未確認」と書く。

クリーンラン判定は営業日単位で、失敗記録のある日、寄前と引け後で
起動識別子や版（配置集合ハッシュ）が違う日、作業ツリーが汚れている
日、実ゲートウェイ照合を経ていない日を数えない。寄前・引け後の
どちらかが欠けた日も、同一性を確かめられないため数えない。

本部品は未接続で、ネットワーク・実口座へ触れない。記録先は呼び出し
側が明示し、既存内容の書き換え・自動補正はしない。
"""
from __future__ import annotations

import copy
import json
import math
import os
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from .dep3_expectation_check import CheckResult, ExpectedGateway
from .dep4_skew_response import CheckTiming
from .p4_mode_guard import ExecutionMode

UNCONFIRMED_KABU_VERSION = "未確認"
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_BOOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")
_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_REASON_RE = re.compile(r"^[a-z0-9_]+$")
_EXPECTED_KEYS = {"deployment_set_hash", "max_body_bytes", "phase",
                  "request_timeout_seconds", "upstream_port",
                  "upstream_timeout_seconds", "vm_mode",
                  "vm_python_version", "vm_timeout_seconds"}
_ACTUAL_KEYS = {"boot_id", "deployment_set_hash", "max_body_bytes", "mode",
                "python_version", "request_timeout_seconds", "upstream_port",
                "upstream_timeout_seconds"}
_RECORD_KEYS = {"actual", "boot_id", "business_date", "expected",
                "kabu_station_version", "ok", "real_gateway_checked",
                "reasons", "recorded_at", "timing", "vm_commit",
                "working_tree_dirty"}


def _validate_expected(data):
    if not isinstance(data, dict) or set(data) != _EXPECTED_KEYS:
        raise ValueError("expected must contain exactly the allowed keys")
    pv = data["vm_python_version"]
    if not isinstance(pv, (list, tuple)):
        raise ValueError("vm_python_version must be a list")
    # 型・範囲の正は DEP-3 の ExpectedGateway に委ねる。
    ExpectedGateway(
        deployment_set_hash=data["deployment_set_hash"],
        vm_mode=ExecutionMode(data["vm_mode"]), phase=data["phase"],
        upstream_port=data["upstream_port"],
        max_body_bytes=data["max_body_bytes"],
        request_timeout_seconds=data["request_timeout_seconds"],
        upstream_timeout_seconds=data["upstream_timeout_seconds"],
        vm_timeout_seconds=data["vm_timeout_seconds"],
        vm_python_version=tuple(pv))
    out = copy.deepcopy(data)
    out["vm_python_version"] = list(pv)
    return out


def _validate_actual(data):
    if data is None:
        return None
    if not isinstance(data, dict) or set(data) != _ACTUAL_KEYS:
        raise ValueError("actual must contain exactly the allowed keys")
    if not isinstance(data["boot_id"], str) \
            or not _BOOT_ID_RE.fullmatch(data["boot_id"]):
        raise ValueError("actual boot_id is invalid")
    if not isinstance(data["deployment_set_hash"], str) \
            or not _HASH_RE.fullmatch(data["deployment_set_hash"]):
        raise ValueError("actual deployment_set_hash is invalid")
    ExecutionMode(data["mode"])
    for k in ("upstream_port", "max_body_bytes"):
        if not isinstance(data[k], int) or isinstance(data[k], bool) \
                or data[k] <= 0:
            raise ValueError(f"actual {k} must be a positive int")
    for k in ("request_timeout_seconds", "upstream_timeout_seconds"):
        v = data[k]
        if not isinstance(v, (int, float)) or isinstance(v, bool) \
                or not math.isfinite(v) or v <= 0:
            raise ValueError(f"actual {k} must be positive and finite")
    pv = data["python_version"]
    if not isinstance(pv, (list, tuple)) or len(pv) != 3 or any(
            not isinstance(x, int) or isinstance(x, bool) or x < 0
            for x in pv):
        raise ValueError("actual python_version must be 3 ints")
    out = copy.deepcopy(data)
    out["python_version"] = list(pv)
    return out


@dataclass(frozen=True)
class GatewayCheckRecord:
    business_date: date
    recorded_at: datetime
    timing: CheckTiming
    vm_commit: str
    working_tree_dirty: bool
    expected: dict
    actual: dict | None
    boot_id: str | None
    ok: bool
    reasons: tuple
    real_gateway_checked: bool
    kabu_station_version: str = UNCONFIRMED_KABU_VERSION

    def __post_init__(self):
        if not isinstance(self.business_date, date) \
                or isinstance(self.business_date, datetime):
            raise ValueError("business_date must be a date")
        if not isinstance(self.recorded_at, datetime) \
                or self.recorded_at.tzinfo is None:
            raise ValueError("recorded_at must be timezone-aware")
        if self.recorded_at.date() != self.business_date:
            raise ValueError("recorded_at date must equal business_date")
        if not isinstance(self.timing, CheckTiming):
            raise ValueError("timing must be a CheckTiming")
        if not isinstance(self.vm_commit, str) \
                or not _COMMIT_RE.fullmatch(self.vm_commit):
            raise ValueError("vm_commit must be a full commit hash")
        for name in ("working_tree_dirty", "ok", "real_gateway_checked"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a bool")
        if not isinstance(self.reasons, tuple) or any(
                not isinstance(r, str) or not _REASON_RE.fullmatch(r)
                for r in self.reasons) \
                or self.ok == bool(self.reasons):
            raise ValueError("ok and reasons are inconsistent")
        object.__setattr__(self, "expected", _validate_expected(self.expected))
        object.__setattr__(self, "actual", _validate_actual(self.actual))
        if self.boot_id is not None and (
                not isinstance(self.boot_id, str)
                or not _BOOT_ID_RE.fullmatch(self.boot_id)):
            raise ValueError("boot_id is invalid")
        if self.actual is not None and self.boot_id != self.actual["boot_id"]:
            raise ValueError("boot_id must match the actual response")
        if self.ok and not (self.real_gateway_checked
                            and self.actual is not None):
            raise ValueError("ok requires a real gateway response")
        v = self.kabu_station_version
        if v != UNCONFIRMED_KABU_VERSION and (
                not isinstance(v, str) or not _VERSION_RE.fullmatch(v)):
            raise ValueError("kabu_station_version is invalid")

    def to_dict(self):
        return {
            "actual": copy.deepcopy(self.actual), "boot_id": self.boot_id,
            "business_date": self.business_date.isoformat(),
            "expected": copy.deepcopy(self.expected),
            "kabu_station_version": self.kabu_station_version,
            "ok": self.ok, "real_gateway_checked": self.real_gateway_checked,
            "reasons": list(self.reasons),
            "recorded_at": self.recorded_at.isoformat(),
            "timing": self.timing.value, "vm_commit": self.vm_commit,
            "working_tree_dirty": self.working_tree_dirty,
        }

    @classmethod
    def from_dict(cls, data):
        if not isinstance(data, dict) or set(data) != _RECORD_KEYS:
            raise ValueError("record must contain exactly the allowed keys")
        if not isinstance(data["reasons"], list):
            raise ValueError("reasons must be a list")
        return cls(
            business_date=date.fromisoformat(data["business_date"]),
            recorded_at=datetime.fromisoformat(data["recorded_at"]),
            timing=CheckTiming(data["timing"]), vm_commit=data["vm_commit"],
            working_tree_dirty=data["working_tree_dirty"],
            expected=data["expected"], actual=data["actual"],
            boot_id=data["boot_id"], ok=data["ok"],
            reasons=tuple(data["reasons"]),
            real_gateway_checked=data["real_gateway_checked"],
            kabu_station_version=data["kabu_station_version"])


def expected_to_dict(expected: ExpectedGateway) -> dict:
    if not isinstance(expected, ExpectedGateway):
        raise ValueError("expected must be an ExpectedGateway")
    return {
        "deployment_set_hash": expected.deployment_set_hash,
        "max_body_bytes": expected.max_body_bytes, "phase": expected.phase,
        "request_timeout_seconds": expected.request_timeout_seconds,
        "upstream_port": expected.upstream_port,
        "upstream_timeout_seconds": expected.upstream_timeout_seconds,
        "vm_mode": expected.vm_mode.value,
        "vm_python_version": list(expected.vm_python_version),
        "vm_timeout_seconds": expected.vm_timeout_seconds,
    }


def build_record(check, *, business_date, recorded_at, timing, vm_commit,
                 working_tree_dirty, expected, actual,
                 real_gateway_checked,
                 kabu_station_version=UNCONFIRMED_KABU_VERSION):
    if not isinstance(check, CheckResult):
        raise ValueError("check must be a CheckResult")
    return GatewayCheckRecord(
        business_date=business_date, recorded_at=recorded_at, timing=timing,
        vm_commit=vm_commit, working_tree_dirty=working_tree_dirty,
        expected=expected_to_dict(expected), actual=actual,
        boot_id=check.boot_id, ok=check.ok, reasons=check.reasons,
        real_gateway_checked=real_gateway_checked,
        kabu_station_version=kabu_station_version)


def append_record(path, record: GatewayCheckRecord) -> None:
    """1行だけ追記する。改行で終わっていない既存ファイルは補正せず拒否。"""
    if not isinstance(record, GatewayCheckRecord):
        raise ValueError("record must be a GatewayCheckRecord")
    p = Path(path)
    if p.exists() and p.stat().st_size:
        with p.open("rb") as f:
            f.seek(-1, os.SEEK_END)
            if f.read(1) != b"\n":
                raise ValueError("existing record file does not end with newline")
    line = json.dumps(record.to_dict(), ensure_ascii=False, sort_keys=True,
                      separators=(",", ":")) + "\n"
    with p.open("a", encoding="utf-8") as f:
        f.write(line)
        f.flush()
        os.fsync(f.fileno())


def load_records(path) -> tuple:
    p = Path(path)
    if not p.exists():
        return ()
    records = []
    for line in p.read_text(encoding="utf-8").splitlines():
        if not line:
            raise ValueError("blank line in record file")
        records.append(GatewayCheckRecord.from_dict(json.loads(line)))
    return tuple(records)


@dataclass(frozen=True)
class CleanRunAssessment:
    clean: bool
    reasons: tuple


def assess_clean_run(records, business_date) -> CleanRunAssessment:
    if not isinstance(business_date, date) \
            or isinstance(business_date, datetime):
        raise ValueError("business_date must be a date")
    day = []
    for r in records:
        if not isinstance(r, GatewayCheckRecord):
            raise ValueError("records must be GatewayCheckRecords")
        if r.business_date == business_date:
            day.append(r)
    reasons = []
    if not day:
        return CleanRunAssessment(False, ("no_records",))
    if any(not r.ok for r in day):
        reasons.append("check_failure")
    if any(r.working_tree_dirty for r in day):
        reasons.append("dirty_working_tree")
    pre = [r for r in day if r.timing is CheckTiming.PRE_OPEN]
    post = [r for r in day if r.timing is CheckTiming.POST_CLOSE]
    if not pre:
        reasons.append("missing_pre_open_check")
    if not post:
        reasons.append("missing_post_close_check")
    anchors = pre + post
    if anchors and not all(r.real_gateway_checked and r.actual is not None
                           for r in anchors):
        reasons.append("no_real_gateway_check")
    elif not anchors:
        reasons.append("no_real_gateway_check")
    readable = [r for r in anchors if r.actual is not None]
    if len({r.boot_id for r in readable}) > 1:
        reasons.append("boot_id_changed")
    if len({r.actual["deployment_set_hash"] for r in readable}) > 1:
        reasons.append("deployment_hash_changed")
    return CleanRunAssessment(not reasons, tuple(reasons))
