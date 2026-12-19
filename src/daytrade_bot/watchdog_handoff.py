"""Watchdog 別プロセス間ファイル受け渡し層。

PLAN「Watchdog」残件のうちファイル受け渡しだけを実装する。常駐ループ、
ネットワーク、実口座・実板観測、発注・取消・再送、壁時計読み取りは持たない。
観測・判定結果自体の検証は watchdog.py の from_dict に委ね、本層は
スキーマ・単調 sequence・アトミック置換・明示鮮度だけを担う。

欠落・破損・未知スキーマ・古い観測を「健全」や None として返すことはなく、
WatchdogHandoffError で fail-closed に止める。キルスイッチ作動や理由コードの
発明は本層の責務ではない。標準ライブラリのみ。
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .watchdog import WatchdogObservation, WatchdogResult

OBSERVATION_SCHEMA = "watchdog_observation_handoff/1"
RESULT_SCHEMA = "watchdog_result_handoff/1"


class WatchdogHandoffError(ValueError):
    """受け渡しファイルが欠落・破損・不整合・古い場合の fail-closed 例外。"""


@dataclass(frozen=True)
class ObservationEnvelope:
    sequence: int
    observation: WatchdogObservation


@dataclass(frozen=True)
class ResultEnvelope:
    sequence: int
    result: WatchdogResult


def _sequence(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise WatchdogHandoffError(f"sequence must be a non-negative int, got {value!r}")
    return value


def _path(value: object) -> Path:
    if not isinstance(value, (str, Path)) or not str(value):
        raise WatchdogHandoffError("path must be a non-empty str or Path")
    return Path(value)


def _read_envelope(path: Path, schema: str, payload_key: str) -> tuple[int, object]:
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise WatchdogHandoffError(f"handoff file unreadable/missing: {path}") from exc
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise WatchdogHandoffError(f"handoff file is corrupt JSON: {path}") from exc
    if not isinstance(data, dict) or set(data) != {"schema", "sequence", payload_key}:
        raise WatchdogHandoffError("handoff envelope keys do not match schema")
    if data["schema"] != schema:
        raise WatchdogHandoffError(f"unexpected handoff schema: {data['schema']!r}")
    return _sequence(data["sequence"]), data[payload_key]


def _publish(path: Path, schema: str, payload_key: str, sequence: int, payload: dict, parse) -> None:
    if path.exists():
        # 破損した既存ファイルは _read_envelope / parse が例外にし、黙って上書きしない。
        old_sequence, old_payload = _read_envelope(path, schema, payload_key)
        try:
            parse(old_payload)
        except ValueError as exc:
            raise WatchdogHandoffError("existing handoff payload is invalid") from exc
        if sequence <= old_sequence:
            raise WatchdogHandoffError(
                f"sequence must increase: {sequence} <= {old_sequence}")
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(
        {"schema": schema, "sequence": sequence, payload_key: payload},
        ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    finally:
        if tmp.exists():
            tmp.unlink()


def publish_observation(path, sequence: int, observation: WatchdogObservation) -> None:
    if not isinstance(observation, WatchdogObservation):
        raise WatchdogHandoffError("observation must be WatchdogObservation")
    _publish(_path(path), OBSERVATION_SCHEMA, "observation",
             _sequence(sequence), observation.to_dict(), WatchdogObservation.from_dict)


def read_observation(path) -> ObservationEnvelope:
    sequence, payload = _read_envelope(_path(path), OBSERVATION_SCHEMA, "observation")
    try:
        return ObservationEnvelope(sequence, WatchdogObservation.from_dict(payload))
    except ValueError as exc:
        raise WatchdogHandoffError("observation payload is invalid") from exc


def publish_result(path, sequence: int, result: WatchdogResult) -> None:
    if not isinstance(result, WatchdogResult):
        raise WatchdogHandoffError("result must be WatchdogResult")
    _publish(_path(path), RESULT_SCHEMA, "result",
             _sequence(sequence), result.to_dict(), WatchdogResult.from_dict)


def read_result(path) -> ResultEnvelope:
    sequence, payload = _read_envelope(_path(path), RESULT_SCHEMA, "result")
    try:
        return ResultEnvelope(sequence, WatchdogResult.from_dict(payload))
    except ValueError as exc:
        raise WatchdogHandoffError("result payload is invalid") from exc


def require_fresh(envelope: ObservationEnvelope, *, now: datetime,
                  max_age_seconds: float) -> ObservationEnvelope:
    """明示 now / max_age での鮮度判定。本番既定値は持たない。境界ちょうどは通す。"""
    if not isinstance(envelope, ObservationEnvelope):
        raise WatchdogHandoffError("envelope must be ObservationEnvelope")
    if not isinstance(now, datetime) or now.tzinfo is None or now.tzinfo.utcoffset(now) is None:
        raise WatchdogHandoffError("now must be timezone-aware datetime")
    if (isinstance(max_age_seconds, bool)
            or not isinstance(max_age_seconds, (int, float))
            or not math.isfinite(max_age_seconds) or max_age_seconds <= 0):
        raise WatchdogHandoffError("max_age_seconds must be positive and finite")
    age = (now - envelope.observation.observed_at).total_seconds()
    if age < 0:
        raise WatchdogHandoffError("observation is from the future")
    if age > max_age_seconds:
        raise WatchdogHandoffError(f"observation is stale: age {age}s > {max_age_seconds}s")
    return envelope
