"""DEP-2: ゲートウェイの起動時固定の自己申告口（独立部品）。

起動時に渡された配置集合ハッシュ・起動識別子・確定設定だけを一度
コピーし、応答本文まで構築時に固定する。構築後にディスクや環境を
読み直す経路は無いため、稼働中プロセスの申告はディスク側の書き換えで
変わらない。秘密・ファイルパス・環境変数の生値は入力にも応答にも無い。

専用名前空間は正確な読み取り専用パスへの ``GET`` だけを通す。同名前
空間の他パス・他メソッド・クエリ・百分率符号化（多重を含む）・大小違い・
ドット区間・連続スラッシュ等の変種は、上流中継へ回さずその場で拒否する。
名前空間外は ``None`` を返し、既存中継の要求・応答には触れない。

本部品はまだ実ゲートウェイへ未接続である。起動配線への接続、実機確認、
独立レビューは範囲外で、ネットワーク・実口座にも接続しない。
"""
from __future__ import annotations

import json
import math
import posixpath
import re
import sys
from dataclasses import dataclass
from urllib.parse import unquote

from .dep1_deployment_manifest import DeploymentManifest
from .p4_mode_guard import ExecutionMode
from .thin_gateway import ALLOWED_PORTS

SELF_REPORT_PATH = "/__daytrade_gateway__/self-report"
_NAMESPACE = "/__daytrade_gateway__"
_HASH_RE = re.compile(r"^[0-9a-f]{64}$")
_BOOT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9-]{0,127}$")


@dataclass(frozen=True)
class SelfReportResponse:
    status: int
    headers: tuple[tuple[str, str], ...]
    body: bytes


def _response(status: int, body: bytes) -> SelfReportResponse:
    return SelfReportResponse(
        status,
        (("Content-Type", "application/json"),
         ("Content-Length", str(len(body))),
         ("Connection", "close")),
        body)


def _positive_int(value, name: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or value <= 0:
        raise ValueError(f"{name} must be a positive int")
    return value


def _positive_seconds(value, name: str) -> float:
    if (not isinstance(value, (int, float)) or isinstance(value, bool)
            or not math.isfinite(value) or value <= 0):
        raise ValueError(f"{name} must be positive and finite")
    return float(value)


def _namespace_form(path: str) -> str:
    """検知専用の正規形。成功判定には使わず、変種を中継へ漏らさない。"""
    value = path.split("?", 1)[0].split("#", 1)[0]
    for _ in range(4):
        decoded = unquote(value)
        if decoded == value:
            break
        value = decoded
    value = value.replace("\\", "/").lower()
    value = re.sub(r"/+", "/", value)
    if not value.startswith("/"):
        value = "/" + value
    return posixpath.normpath(value)


class GatewaySelfReport:
    """構築時に全項目と応答本文を固定する自己申告。更新APIは無い。"""

    __slots__ = ("_body",)

    def __init__(self, manifest: DeploymentManifest, *, boot_id: str,
                 mode: ExecutionMode, upstream_port: int,
                 max_body_bytes: int, request_timeout_seconds,
                 upstream_timeout_seconds, python_version=None) -> None:
        if not isinstance(manifest, DeploymentManifest):
            raise ValueError("manifest must be a DeploymentManifest")
        if not isinstance(manifest.set_hash, str) \
                or not _HASH_RE.fullmatch(manifest.set_hash):
            raise ValueError("manifest set_hash must be lowercase sha256 hex")
        if not isinstance(boot_id, str) or not _BOOT_ID_RE.fullmatch(boot_id):
            raise ValueError("boot_id must be a bounded opaque identifier")
        if not isinstance(mode, ExecutionMode):
            raise ValueError("mode must be an ExecutionMode")
        if not isinstance(upstream_port, int) \
                or isinstance(upstream_port, bool) \
                or upstream_port not in ALLOWED_PORTS:
            raise ValueError(f"upstream_port must be one of {ALLOWED_PORTS}")
        version = tuple(sys.version_info[:3]) if python_version is None \
            else python_version
        if (not isinstance(version, tuple) or len(version) != 3
                or any(not isinstance(v, int) or isinstance(v, bool) or v < 0
                       for v in version)):
            raise ValueError("python_version must be a 3-tuple of non-negative ints")
        payload = {
            "boot_id": boot_id,
            "deployment_set_hash": manifest.set_hash,
            "max_body_bytes": _positive_int(max_body_bytes, "max_body_bytes"),
            "mode": mode.value,
            "python_version": list(version),
            "request_timeout_seconds": _positive_seconds(
                request_timeout_seconds, "request_timeout_seconds"),
            "upstream_port": upstream_port,
            "upstream_timeout_seconds": _positive_seconds(
                upstream_timeout_seconds, "upstream_timeout_seconds"),
        }
        self._body = json.dumps(
            payload, sort_keys=True, separators=(",", ":")).encode("ascii")

    def handle(self, method: str, path: str) -> SelfReportResponse | None:
        """名前空間内だけ応答し、外は ``None`` で既存中継へ一切触れない。"""
        if not isinstance(path, str):
            raise ValueError("path must be a string")
        form = _namespace_form(path)
        if form != _NAMESPACE and not form.startswith(_NAMESPACE + "/"):
            return None
        if path != SELF_REPORT_PATH:
            return _response(404, b'{"error":"not_found"}')
        if method != "GET":
            return _response(405, b'{"error":"method_not_allowed"}')
        return _response(200, self._body)
