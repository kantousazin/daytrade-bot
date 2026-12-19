"""LAT-1: 遅延・滞留の受動計測（OT-6テレメトリの受信側拡張）。

確定仕様（2026-12-14 Duet判定を2026-12-15に司令塔が照合して統合、PLAN LAT節）:
  - OT-6（工程別遅延・キュー待ち）は既存のため重複実装せず、本モジュールは
    受信側の滞留・資源・棄却数へ拡張する: 受信遅延（取れなければ REST 1巡の
    所要時間で代替）、処理遅延、キュー滞留（最大件数・最古待ち）、切断回数と
    時間（PUSH採用後）、寄付き前後の CPU とディスク書込待ち（VM と Windows
    ゲートウェイの両方）、stale 棄却数。
  - 負荷を人為的に掛けない（本モジュールは観測値の記録と集計のみで、
    プローブ送信・負荷生成・ネットワーク接続を一切行わない）。
  - 鮮度 TTL の本番値は未確定のため、計測は生値をそのまま残す。TTL 超過日数
    の集計は TTL が明示された時だけ行い、未指定では not_evaluated とする
    （TTL を捏造しない）。
  - 完了条件（フェーズ1で10営業日分の記録＋TTL確定後の超過日数集計）のうち
    本モジュールは記録・集計の基盤のみを担う。10営業日分の実記録はフェーズ1
    の実データ運用で蓄積するものであり、ここでは完了を主張しない。

時刻は全て明示引数（tz-aware 必須）。数値は有限 Decimal のみ（bool／float／
NaN／±inf は fail-closed で拒否）。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Sequence

HOSTS = ("vm", "gateway")
VERDICT_NOT_EVALUATED = "not_evaluated"
VERDICT_EVALUATED = "evaluated"


def _aware(name: str, v: object) -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return v


def _nonneg(name: str, v: object) -> Decimal:
    if isinstance(v, bool) or not isinstance(v, Decimal) or not v.is_finite() or v < 0:
        raise ValueError(f"{name} must be a non-negative finite Decimal")
    return v


def _pct(name: str, v: object) -> Decimal:
    _nonneg(name, v)
    if v > 100:  # type: ignore[operator]
        raise ValueError(f"{name} must be <= 100")
    return v  # type: ignore[return-value]


def _host(v: object) -> str:
    if v not in HOSTS:
        raise ValueError(f"host must be one of {HOSTS}")
    return v  # type: ignore[return-value]


def _day(v: object) -> date:
    if not isinstance(v, date) or isinstance(v, datetime):
        raise ValueError("day must be a date")
    return v


@dataclass(frozen=True)
class ReceiveObservation:
    """受信1件の遅延観測。source_ts があれば受信遅延を差分で確定し、
    無ければ REST 1巡所要時間（rest_round_trip_seconds）を代替値として
    明示区分（via_rest_fallback）付きで保持する。両方無い観測は作れない。"""

    day: date
    host: str
    received_at: datetime
    source_ts: datetime | None = None
    rest_round_trip_seconds: Decimal | None = None
    processing_seconds: Decimal | None = None

    def __post_init__(self) -> None:
        _day(self.day)
        _host(self.host)
        _aware("received_at", self.received_at)
        if self.source_ts is not None:
            _aware("source_ts", self.source_ts)
            if self.source_ts > self.received_at:
                raise ValueError("source_ts must be <= received_at")
        if self.rest_round_trip_seconds is not None:
            _nonneg("rest_round_trip_seconds", self.rest_round_trip_seconds)
        if self.source_ts is None and self.rest_round_trip_seconds is None:
            raise ValueError("either source_ts or rest_round_trip_seconds is required")
        if self.processing_seconds is not None:
            _nonneg("processing_seconds", self.processing_seconds)

    @property
    def receive_latency_seconds(self) -> Decimal:
        if self.source_ts is not None:
            delta = self.received_at - self.source_ts
            return Decimal(str(delta.total_seconds()))
        return self.rest_round_trip_seconds  # type: ignore[return-value]

    @property
    def via_rest_fallback(self) -> bool:
        return self.source_ts is None


@dataclass(frozen=True)
class QueueSnapshot:
    day: date
    observed_at: datetime
    depth: int
    oldest_enqueued_at: datetime | None = None

    def __post_init__(self) -> None:
        _day(self.day)
        _aware("observed_at", self.observed_at)
        if isinstance(self.depth, bool) or not isinstance(self.depth, int) or self.depth < 0:
            raise ValueError("depth must be a non-negative int")
        if self.depth == 0 and self.oldest_enqueued_at is not None:
            raise ValueError("oldest_enqueued_at must be None when depth is 0")
        if self.depth > 0:
            if self.oldest_enqueued_at is None:
                raise ValueError("oldest_enqueued_at is required when depth > 0")
            _aware("oldest_enqueued_at", self.oldest_enqueued_at)
            if self.oldest_enqueued_at > self.observed_at:
                raise ValueError("oldest_enqueued_at must be <= observed_at")

    @property
    def oldest_wait_seconds(self) -> Decimal:
        if self.depth == 0:
            return Decimal("0")
        delta = self.observed_at - self.oldest_enqueued_at  # type: ignore[operator]
        return Decimal(str(delta.total_seconds()))


@dataclass(frozen=True)
class DisconnectInterval:
    day: date
    started_at: datetime
    ended_at: datetime | None = None  # None = 継続中（時間は集計に含めない）

    def __post_init__(self) -> None:
        _day(self.day)
        _aware("started_at", self.started_at)
        if self.ended_at is not None:
            _aware("ended_at", self.ended_at)
            if self.ended_at < self.started_at:
                raise ValueError("ended_at must be >= started_at")

    @property
    def duration_seconds(self) -> Decimal | None:
        if self.ended_at is None:
            return None
        return Decimal(str((self.ended_at - self.started_at).total_seconds()))


@dataclass(frozen=True)
class ResourceSample:
    day: date
    host: str
    observed_at: datetime
    cpu_percent: Decimal
    disk_write_wait_percent: Decimal

    def __post_init__(self) -> None:
        _day(self.day)
        _host(self.host)
        _aware("observed_at", self.observed_at)
        _pct("cpu_percent", self.cpu_percent)
        _pct("disk_write_wait_percent", self.disk_write_wait_percent)


@dataclass
class PassiveLatencyRecorder:
    """受動観測の蓄積と日次集計。送信・負荷生成の経路は持たない。"""

    receives: list[ReceiveObservation] = field(default_factory=list)
    queues: list[QueueSnapshot] = field(default_factory=list)
    disconnects: list[DisconnectInterval] = field(default_factory=list)
    resources: list[ResourceSample] = field(default_factory=list)
    stale_rejections: dict[date, int] = field(default_factory=dict)

    def record_receive(self, obs: ReceiveObservation) -> None:
        if not isinstance(obs, ReceiveObservation):
            raise ValueError("obs must be a ReceiveObservation")
        self.receives.append(obs)

    def record_queue(self, snap: QueueSnapshot) -> None:
        if not isinstance(snap, QueueSnapshot):
            raise ValueError("snap must be a QueueSnapshot")
        self.queues.append(snap)

    def record_disconnect(self, interval: DisconnectInterval) -> None:
        if not isinstance(interval, DisconnectInterval):
            raise ValueError("interval must be a DisconnectInterval")
        self.disconnects.append(interval)

    def record_resource(self, sample: ResourceSample) -> None:
        if not isinstance(sample, ResourceSample):
            raise ValueError("sample must be a ResourceSample")
        self.resources.append(sample)

    def record_stale_rejections(self, day: date, count: int) -> None:
        _day(day)
        if isinstance(count, bool) or not isinstance(count, int) or count < 0:
            raise ValueError("count must be a non-negative int")
        self.stale_rejections[day] = self.stale_rejections.get(day, 0) + count

    def daily_summary(self, day: date) -> dict:
        _day(day)
        rec = [r for r in self.receives if r.day == day]
        que = [q for q in self.queues if q.day == day]
        dis = [d for d in self.disconnects if d.day == day]
        res = [r for r in self.resources if r.day == day]

        def _max(values: Sequence[Decimal]) -> Decimal | None:
            return max(values) if values else None

        closed_durations = [d.duration_seconds for d in dis if d.duration_seconds is not None]
        resource_max: dict[str, dict[str, Decimal | None]] = {}
        for host in HOSTS:
            host_res = [r for r in res if r.host == host]
            resource_max[host] = {
                "cpu_percent": _max([r.cpu_percent for r in host_res]),
                "disk_write_wait_percent": _max([r.disk_write_wait_percent for r in host_res]),
            }
        return {
            "day": day.isoformat(),
            "receive_count": len(rec),
            "rest_fallback_count": sum(1 for r in rec if r.via_rest_fallback),
            "max_receive_latency_seconds": _max([r.receive_latency_seconds for r in rec]),
            "max_processing_seconds": _max(
                [r.processing_seconds for r in rec if r.processing_seconds is not None]
            ),
            "queue_snapshot_count": len(que),
            "max_queue_depth": max((q.depth for q in que), default=None),
            "max_oldest_wait_seconds": _max([q.oldest_wait_seconds for q in que]),
            "disconnect_count": len(dis),
            "disconnect_open_count": sum(1 for d in dis if d.ended_at is None),
            "disconnect_total_seconds": (
                sum(closed_durations, Decimal("0")) if closed_durations else None
            ),
            "stale_rejection_count": self.stale_rejections.get(day, 0),
            "resource_max": resource_max,
        }

    def summaries(self) -> list[dict]:
        days = sorted(
            {r.day for r in self.receives}
            | {q.day for q in self.queues}
            | {d.day for d in self.disconnects}
            | {r.day for r in self.resources}
            | set(self.stale_rejections)
        )
        return [self.daily_summary(d) for d in days]


def ttl_exceedance_report(
    summaries: Sequence[Mapping[str, object]],
    *,
    ttl_seconds: Decimal | None,
) -> dict:
    """TTL確定後にだけ超過日数を集計する。TTL未指定は not_evaluated で
    日数を捏造しない。超過判定は処理遅延とキュー最古待ちの日内最大の
    どちらか一方が TTL を超えた日（PLAN LAT-1 完了条件の文言どおり）。"""
    if ttl_seconds is None:
        return {"verdict": VERDICT_NOT_EVALUATED, "ttl_seconds": None,
                "exceedance_days": None, "evaluated_days": 0}
    _nonneg("ttl_seconds", ttl_seconds)
    exceedance = 0
    evaluated = 0
    for s in summaries:
        proc = s.get("max_processing_seconds")
        wait = s.get("max_oldest_wait_seconds")
        if proc is None and wait is None:
            continue
        evaluated += 1
        if (proc is not None and proc > ttl_seconds) or (  # type: ignore[operator]
            wait is not None and wait > ttl_seconds  # type: ignore[operator]
        ):
            exceedance += 1
    return {"verdict": VERDICT_EVALUATED, "ttl_seconds": ttl_seconds,
            "exceedance_days": exceedance, "evaluated_days": evaluated}


def _summary_to_jsonable(summary: Mapping[str, object]) -> dict:
    out: dict[str, object] = {}
    for key, value in summary.items():
        if isinstance(value, Decimal):
            out[key] = str(value)
        elif isinstance(value, Mapping):
            out[key] = {k: (str(v) if isinstance(v, Decimal) else v) for k, v in value.items()}
        else:
            out[key] = value
    return out


def append_summaries_jsonl(path: Path, summaries: Sequence[Mapping[str, object]]) -> int:
    """日次集計を追記専用 JSONL へ残す（生の最大値を文字列化して保持）。
    既存ファイルが改行で終わっていない場合は自動補正せず拒否する
    （DEP-5／BKP系の追記規律と同一）。"""
    lines = [json.dumps(_summary_to_jsonable(s), ensure_ascii=False, sort_keys=True) for s in summaries]
    if path.exists() and path.stat().st_size > 0:
        with path.open("rb") as fh:
            fh.seek(-1, 2)
            if fh.read(1) != b"\n":
                raise ValueError("existing file does not end with a newline; refusing to append")
    with path.open("a", encoding="utf-8") as fh:
        for line in lines:
            fh.write(line + "\n")
            fh.flush()
    return len(lines)
