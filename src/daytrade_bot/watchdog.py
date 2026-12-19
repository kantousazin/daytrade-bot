"""Watchdog 監視コア (別プロセス監視の判定層)。

PLAN の「Watchdog (別プロセス監視) ＋キルスイッチ L1/L2 ＋障害注入テスト
(切断・429・約定遅延)。完了条件: 障害注入下で孤児注文ゼロ、30秒以内の安全 HALT」
のうち、P-5 (二段キルスイッチ) と X-5 (ハートビート監視・5障害シナリオ) が
まだ持っていない「観測 -> 判定 -> キルスイッチ作動」の判定層だけを実装する。

入力は呼び出し側が明示的に渡す時刻付き観測 (WatchdogObservation) のみで、
壁時計は読まない。判定結果に応じて P-5 の KillSwitch をそのまま作動させる。

検知と作動レベル (理由コードは先頭だけでなく成立した全てを集める):
  - 孤児注文 (intent_id 無し、または WAL の既知 intent に無い建て注文) -> HARD_STOP (L2)
  - 切断                                        -> ENTRY_HALT (L1)
  - HTTP 429 / rate_limited                     -> ENTRY_HALT (L1)
  - ハートビート経過 > timeout (ちょうど境界は生存、X-5 と同じ規約)
    / 一度も受信していない                     -> ENTRY_HALT (L1)
  - 約定遅延 (建て注文の経過 > 閾値、ちょうど閾値は遅延ではない) -> ENTRY_HALT (L1)

不変条件:
  - Watchdog は注文の送信・取消・再送・訂正を一切しない。そのための callable を
    構造的に持たない (孤児注文をゼロに保つ方法そのもの)。決済・取消は
    既存の発注経路が P-5 KillSwitch.check を通して行う (L1 中も決済系は通る)。
  - キルスイッチは P-5 のものを無改造で使う。単調増加のみで、後から健全な観測が
    来ても解除・降格しない。L1 の後に孤児注文を検知すれば L2 へ昇格する。
  - 30秒 HALT 保証: poll_interval_seconds は正かつ <= 30 (超過は構築時に拒否)。
    観測時点で存在する障害はその評価で即作動させる (複数回確認・デバウンス無し)。
    よって最悪検知遅延 = poll_interval_seconds <= 30 で、結果に明示する。
  - 約定遅延閾値・ハートビート timeout は呼び出し側必須の明示値で、本モジュールは
    本番既定値を持たない。
  - 不正入力 (naive datetime、観測時刻より未来の時刻、ID 重複・空 ID、bool/NaN/inf、
    非正値、辞書の未知キー・欠落キー、観測時刻の逆行) はすべて ValueError で fail-closed。

境界 (本モジュールに置かないもの):
  - デーモンループ、ファイル監視、プロセス間通信などのトランスポート、ブローカー API、
    HTTP / ソケット / サブプロセス。観測と結果は JSON 化可能な dict と相互変換
    (to_dict / from_dict) できるので、別プロセス間のファイル受け渡しは後段で載せる。
    実際の別プロセス配線はフェーズ1運用の作業。
  - 同一 intent に複数の建て注文がある等の突合は X-3 (reconciliation) の担当。

標準ライブラリのみ。実口座・実発注・ネットワークには一切接続しない。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Dict, Iterable, List, Mapping, Optional, Tuple

from .p5_safety_priority import KillLevel, KillSwitch

# ---------------------------------------------------------------------------
# 定数・理由コード
# ---------------------------------------------------------------------------
HALT_DEADLINE_SECONDS = 30.0
HTTP_TOO_MANY_REQUESTS = 429

REASON_ORPHAN_ORDER = "watchdog_orphan_order"
REASON_DISCONNECTED = "watchdog_disconnected"
REASON_RATE_LIMITED = "watchdog_rate_limited"
REASON_HEARTBEAT_STALE = "watchdog_heartbeat_stale"
REASON_DELAYED_FILL = "watchdog_delayed_fill"

# 収集順 (= reason_codes の並び順) とレベル
REASON_LEVELS: Dict[str, KillLevel] = {
    REASON_ORPHAN_ORDER: KillLevel.HARD_STOP,
    REASON_DISCONNECTED: KillLevel.ENTRY_HALT,
    REASON_RATE_LIMITED: KillLevel.ENTRY_HALT,
    REASON_HEARTBEAT_STALE: KillLevel.ENTRY_HALT,
    REASON_DELAYED_FILL: KillLevel.ENTRY_HALT,
}


# ---------------------------------------------------------------------------
# 検証ヘルパ
# ---------------------------------------------------------------------------
def _positive_finite(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be positive and finite, got {value!r}")
    return float(value)


def _non_negative_finite(name: str, value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {value!r}")
    if not math.isfinite(value) or value < 0:
        raise ValueError(f"{name} must be non-negative and finite, got {value!r}")
    return float(value)


def _aware(name: str, value: object) -> datetime:
    if not isinstance(value, datetime):
        raise ValueError(f"{name} must be datetime, got {value!r}")
    if value.tzinfo is None or value.tzinfo.utcoffset(value) is None:
        raise ValueError(f"{name} must be timezone-aware (naive datetime rejected)")
    return value


def _id(name: str, value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty str, got {value!r}")
    if value != value.strip():
        raise ValueError(f"{name} must not have surrounding whitespace: {value!r}")
    return value


def _bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be bool, got {value!r}")
    return value


def _seq(name: str, value: object) -> tuple:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a list or tuple, got {type(value).__name__}")
    return tuple(value)


def _check_keys(name: str, data: object, required: Iterable[str], optional: Iterable[str] = ()) -> Mapping:
    if not isinstance(data, Mapping):
        raise ValueError(f"{name} must be a dict, got {type(data).__name__}")
    req, opt = set(required), set(optional)
    keys = set(data.keys())
    unknown = keys - req - opt
    missing = req - keys
    if unknown:
        raise ValueError(f"{name}: unknown keys {sorted(map(str, unknown))}")
    if missing:
        raise ValueError(f"{name}: missing keys {sorted(missing)}")
    return data


def _dt_to_str(value: Optional[datetime]) -> Optional[str]:
    return None if value is None else value.isoformat()


def _dt_from_str(name: str, value: object) -> datetime:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be an ISO-8601 string, got {value!r}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"{name} is not ISO-8601: {value!r}") from exc
    return _aware(name, parsed)


def _level_from_name(name: str, value: object) -> KillLevel:
    if not isinstance(value, str) or value not in KillLevel.__members__:
        raise ValueError(f"{name} must be one of {list(KillLevel.__members__)}, got {value!r}")
    return KillLevel[value]


def _max_level(codes: Iterable[str]) -> KillLevel:
    return max((REASON_LEVELS[c] for c in codes), default=KillLevel.NONE)


# ---------------------------------------------------------------------------
# 設定
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class WatchdogConfig:
    """全項目必須 (本番既定値は持たない)。

    poll_interval_seconds: 観測間隔 = 最悪検知遅延。0 < x <= 30。
    delayed_fill_threshold_seconds: 建て注文の経過がこれを超えたら約定遅延。
    heartbeat_timeout_seconds: 最終ハートビートからの経過がこれを超えたら停止扱い。
    """

    poll_interval_seconds: float
    delayed_fill_threshold_seconds: float
    heartbeat_timeout_seconds: float

    def __post_init__(self) -> None:
        poll = _positive_finite("poll_interval_seconds", self.poll_interval_seconds)
        if poll > HALT_DEADLINE_SECONDS:
            raise ValueError(
                f"poll_interval_seconds must be <= {HALT_DEADLINE_SECONDS} "
                f"(HALT within 30s is impossible otherwise), got {poll}"
            )
        object.__setattr__(self, "poll_interval_seconds", poll)
        object.__setattr__(
            self, "delayed_fill_threshold_seconds",
            _positive_finite("delayed_fill_threshold_seconds", self.delayed_fill_threshold_seconds),
        )
        object.__setattr__(
            self, "heartbeat_timeout_seconds",
            _positive_finite("heartbeat_timeout_seconds", self.heartbeat_timeout_seconds),
        )

    @property
    def detection_latency_bound_seconds(self) -> float:
        return self.poll_interval_seconds

    def to_dict(self) -> dict:
        return {
            "poll_interval_seconds": self.poll_interval_seconds,
            "delayed_fill_threshold_seconds": self.delayed_fill_threshold_seconds,
            "heartbeat_timeout_seconds": self.heartbeat_timeout_seconds,
        }

    @classmethod
    def from_dict(cls, data: object) -> "WatchdogConfig":
        d = _check_keys("WatchdogConfig", data, (
            "poll_interval_seconds", "delayed_fill_threshold_seconds", "heartbeat_timeout_seconds",
        ))
        return cls(d["poll_interval_seconds"], d["delayed_fill_threshold_seconds"], d["heartbeat_timeout_seconds"])


# ---------------------------------------------------------------------------
# 観測
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class OpenOrder:
    """ブローカー側に残っている建て注文 1 件。intent_id=None は WAL 由来でない注文。"""

    order_id: str
    submitted_at: datetime
    symbol: str
    intent_id: Optional[str] = None

    def __post_init__(self) -> None:
        _id("order_id", self.order_id)
        _aware("submitted_at", self.submitted_at)
        _id("symbol", self.symbol)
        if self.intent_id is not None:
            _id("intent_id", self.intent_id)

    def to_dict(self) -> dict:
        return {
            "order_id": self.order_id,
            "submitted_at": _dt_to_str(self.submitted_at),
            "symbol": self.symbol,
            "intent_id": self.intent_id,
        }

    @classmethod
    def from_dict(cls, data: object) -> "OpenOrder":
        d = _check_keys("OpenOrder", data, ("order_id", "submitted_at", "symbol", "intent_id"))
        return cls(d["order_id"], _dt_from_str("submitted_at", d["submitted_at"]), d["symbol"], d["intent_id"])


@dataclass(frozen=True)
class WatchdogObservation:
    """observed_at 時点のスナップショット。全時刻は aware かつ observed_at 以前。

    last_heartbeat_at=None は「一度も受信していない」で、停止扱い (fail-closed)。
    last_http_status=429 または rate_limited=True でレート制限。
    """

    observed_at: datetime
    connected: bool
    last_heartbeat_at: Optional[datetime]
    wal_intent_ids: Tuple[str, ...]
    open_orders: Tuple[OpenOrder, ...]
    last_http_status: Optional[int] = None
    rate_limited: bool = False

    def __post_init__(self) -> None:
        now = _aware("observed_at", self.observed_at)
        _bool("connected", self.connected)
        _bool("rate_limited", self.rate_limited)
        if self.last_heartbeat_at is not None:
            _aware("last_heartbeat_at", self.last_heartbeat_at)
            if self.last_heartbeat_at > now:
                raise ValueError("last_heartbeat_at is in the future relative to observed_at")
        status = self.last_http_status
        if status is not None and (
            isinstance(status, bool) or not isinstance(status, int) or not 100 <= status <= 599
        ):
            raise ValueError(f"last_http_status must be an int in 100..599, got {status!r}")
        intents = _seq("wal_intent_ids", self.wal_intent_ids)
        for i in intents:
            _id("wal_intent_id", i)
        if len(set(intents)) != len(intents):
            raise ValueError("duplicate WAL intent ids")
        orders = _seq("open_orders", self.open_orders)
        for o in orders:
            if not isinstance(o, OpenOrder):
                raise ValueError(f"open_orders must contain OpenOrder, got {o!r}")
            if o.submitted_at > now:
                raise ValueError(f"order {o.order_id}: submitted_at is in the future relative to observed_at")
        ids = [o.order_id for o in orders]
        if len(set(ids)) != len(ids):
            raise ValueError("duplicate open order ids")
        object.__setattr__(self, "wal_intent_ids", intents)
        object.__setattr__(self, "open_orders", orders)

    def to_dict(self) -> dict:
        return {
            "observed_at": _dt_to_str(self.observed_at),
            "connected": self.connected,
            "last_heartbeat_at": _dt_to_str(self.last_heartbeat_at),
            "wal_intent_ids": list(self.wal_intent_ids),
            "open_orders": [o.to_dict() for o in self.open_orders],
            "last_http_status": self.last_http_status,
            "rate_limited": self.rate_limited,
        }

    @classmethod
    def from_dict(cls, data: object) -> "WatchdogObservation":
        d = _check_keys("WatchdogObservation", data, (
            "observed_at", "connected", "last_heartbeat_at", "wal_intent_ids",
            "open_orders", "last_http_status", "rate_limited",
        ))
        hb = d["last_heartbeat_at"]
        return cls(
            observed_at=_dt_from_str("observed_at", d["observed_at"]),
            connected=d["connected"],
            last_heartbeat_at=None if hb is None else _dt_from_str("last_heartbeat_at", hb),
            wal_intent_ids=_seq("wal_intent_ids", d["wal_intent_ids"]),
            open_orders=tuple(OpenOrder.from_dict(o) for o in _seq("open_orders", d["open_orders"])),
            last_http_status=d["last_http_status"],
            rate_limited=d["rate_limited"],
        )


# ---------------------------------------------------------------------------
# 判定結果
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class WatchdogResult:
    """1 回の評価結果。

    tripped_level: この観測で検知した障害の最大レベル (健全なら NONE)。
    switch_level: 作動後のキルスイッチの水準 (過去の作動を含む単調値)。
    detection_latency_bound_seconds: 最悪検知遅延 (= poll_interval_seconds, <= 30)。
    """

    observed_at: datetime
    reason_codes: Tuple[str, ...]
    tripped_level: KillLevel
    switch_level: KillLevel
    orphan_order_ids: Tuple[str, ...]
    delayed_order_ids: Tuple[str, ...]
    heartbeat_age_seconds: Optional[float]
    detection_latency_bound_seconds: float

    def __post_init__(self) -> None:
        _aware("observed_at", self.observed_at)
        codes = _seq("reason_codes", self.reason_codes)
        if any(c not in REASON_LEVELS for c in codes) or len(set(codes)) != len(codes):
            raise ValueError(f"reason_codes must be unique known codes, got {codes!r}")
        orphans = _seq("orphan_order_ids", self.orphan_order_ids)
        delayed = _seq("delayed_order_ids", self.delayed_order_ids)
        for i in orphans + delayed:
            _id("order_id", i)
        if bool(orphans) != (REASON_ORPHAN_ORDER in codes):
            raise ValueError("orphan_order_ids must be non-empty iff orphan reason is present")
        if bool(delayed) != (REASON_DELAYED_FILL in codes):
            raise ValueError("delayed_order_ids must be non-empty iff delayed-fill reason is present")
        for name in ("tripped_level", "switch_level"):
            if not isinstance(getattr(self, name), KillLevel):
                raise ValueError(f"{name} must be KillLevel")
        if self.tripped_level is not _max_level(codes):
            raise ValueError("tripped_level must equal the max level of reason_codes")
        if self.switch_level < self.tripped_level:
            raise ValueError("switch_level must be >= tripped_level")
        if self.heartbeat_age_seconds is not None:
            _non_negative_finite("heartbeat_age_seconds", self.heartbeat_age_seconds)
        bound = _positive_finite("detection_latency_bound_seconds", self.detection_latency_bound_seconds)
        if bound > HALT_DEADLINE_SECONDS:
            raise ValueError("detection_latency_bound_seconds exceeds the 30s HALT deadline")
        object.__setattr__(self, "reason_codes", codes)
        object.__setattr__(self, "orphan_order_ids", orphans)
        object.__setattr__(self, "delayed_order_ids", delayed)

    @property
    def tripped(self) -> bool:
        return self.tripped_level is not KillLevel.NONE

    @property
    def within_halt_deadline(self) -> bool:
        return self.detection_latency_bound_seconds <= HALT_DEADLINE_SECONDS

    def to_dict(self) -> dict:
        return {
            "observed_at": _dt_to_str(self.observed_at),
            "reason_codes": list(self.reason_codes),
            "tripped_level": self.tripped_level.name,
            "switch_level": self.switch_level.name,
            "orphan_order_ids": list(self.orphan_order_ids),
            "delayed_order_ids": list(self.delayed_order_ids),
            "heartbeat_age_seconds": self.heartbeat_age_seconds,
            "detection_latency_bound_seconds": self.detection_latency_bound_seconds,
        }

    @classmethod
    def from_dict(cls, data: object) -> "WatchdogResult":
        d = _check_keys("WatchdogResult", data, (
            "observed_at", "reason_codes", "tripped_level", "switch_level", "orphan_order_ids",
            "delayed_order_ids", "heartbeat_age_seconds", "detection_latency_bound_seconds",
        ))
        return cls(
            observed_at=_dt_from_str("observed_at", d["observed_at"]),
            reason_codes=_seq("reason_codes", d["reason_codes"]),
            tripped_level=_level_from_name("tripped_level", d["tripped_level"]),
            switch_level=_level_from_name("switch_level", d["switch_level"]),
            orphan_order_ids=_seq("orphan_order_ids", d["orphan_order_ids"]),
            delayed_order_ids=_seq("delayed_order_ids", d["delayed_order_ids"]),
            heartbeat_age_seconds=d["heartbeat_age_seconds"],
            detection_latency_bound_seconds=d["detection_latency_bound_seconds"],
        )


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def detect(config: WatchdogConfig, obs: WatchdogObservation) -> Tuple[Tuple[str, ...], Tuple[str, ...], Tuple[str, ...], Optional[float]]:
    """純関数。(reason_codes, orphan_order_ids, delayed_order_ids, heartbeat_age) を返す。"""
    if not isinstance(config, WatchdogConfig) or not isinstance(obs, WatchdogObservation):
        raise ValueError("detect requires WatchdogConfig and WatchdogObservation")
    now = obs.observed_at
    known = set(obs.wal_intent_ids)
    orphans = tuple(o.order_id for o in obs.open_orders if o.intent_id is None or o.intent_id not in known)
    delayed = tuple(
        o.order_id for o in obs.open_orders
        if (now - o.submitted_at).total_seconds() > config.delayed_fill_threshold_seconds
    )
    hb_age = None if obs.last_heartbeat_at is None else (now - obs.last_heartbeat_at).total_seconds()
    flags = {
        REASON_ORPHAN_ORDER: bool(orphans),
        REASON_DISCONNECTED: not obs.connected,
        REASON_RATE_LIMITED: obs.rate_limited or obs.last_http_status == HTTP_TOO_MANY_REQUESTS,
        REASON_HEARTBEAT_STALE: hb_age is None or hb_age > config.heartbeat_timeout_seconds,
        REASON_DELAYED_FILL: bool(delayed),
    }
    codes = tuple(code for code in REASON_LEVELS if flags[code])
    return codes, orphans, delayed, hb_age


class Watchdog:
    """観測を評価して P-5 KillSwitch を作動させるだけの判定器。

    送信・取消・再送の手段を持たない。キルスイッチの解除手段も持たない。
    """

    def __init__(self, config: WatchdogConfig, kill_switch: KillSwitch) -> None:
        if not isinstance(config, WatchdogConfig):
            raise ValueError("config must be a WatchdogConfig")
        if not isinstance(kill_switch, KillSwitch):
            raise ValueError("kill_switch must be a p5 KillSwitch")
        self._config = config
        self._kill_switch = kill_switch
        self._last_observed_at: Optional[datetime] = None

    @property
    def config(self) -> WatchdogConfig:
        return self._config

    @property
    def kill_switch(self) -> KillSwitch:
        return self._kill_switch

    def evaluate(self, obs: WatchdogObservation) -> WatchdogResult:
        """観測時点の障害をこの評価で即作動させる (デバウンス無し)。"""
        if not isinstance(obs, WatchdogObservation):
            raise ValueError("obs must be a WatchdogObservation")
        if self._last_observed_at is not None and obs.observed_at < self._last_observed_at:
            raise ValueError(f"observed_at went backwards: {obs.observed_at} < {self._last_observed_at}")
        codes, orphans, delayed, hb_age = detect(self._config, obs)
        self._last_observed_at = obs.observed_at
        stamp = obs.observed_at.isoformat()
        for code in codes:
            self._kill_switch.engage(REASON_LEVELS[code], f"{code}@{stamp}")
        return WatchdogResult(
            observed_at=obs.observed_at,
            reason_codes=codes,
            tripped_level=_max_level(codes),
            switch_level=self._kill_switch.level,
            orphan_order_ids=orphans,
            delayed_order_ids=delayed,
            heartbeat_age_seconds=hb_age,
            detection_latency_bound_seconds=self._config.detection_latency_bound_seconds,
        )


# ---------------------------------------------------------------------------
# 決定論的な障害注入シナリオ
# ---------------------------------------------------------------------------
FAULT_DISCONNECT = "disconnect"
FAULT_HTTP_429 = "http_429"
FAULT_DELAYED_FILL = "delayed_fill"
FAULT_SCENARIOS = (FAULT_DISCONNECT, FAULT_HTTP_429, FAULT_DELAYED_FILL)
_SCENARIO_REASON = {
    FAULT_DISCONNECT: REASON_DISCONNECTED,
    FAULT_HTTP_429: REASON_RATE_LIMITED,
    FAULT_DELAYED_FILL: REASON_DELAYED_FILL,
}


@dataclass(frozen=True)
class FaultScenarioReport:
    """障害注入1シナリオの結果。

    orders_submitted_by_watchdog / cancels_by_watchdog / retries はブローカー側の
    建て注文集合の変化 (新規 ID の出現 / ID の消失 / 同一 ID の submitted_at 変化)
    から数える。Watchdog は書き込み手段を持たないので常に 0 になるはず。
    """

    scenario: str
    fault_onset: datetime
    tripped_at: Optional[datetime]
    halt_latency_seconds: Optional[float]
    final_level: KillLevel
    reason_codes: Tuple[str, ...]
    expected_reason_detected: bool
    orphan_count: int
    orders_submitted_by_watchdog: int
    cancels_by_watchdog: int
    retries: int
    polls: int

    @property
    def halted_within_deadline(self) -> bool:
        return (
            self.tripped_at is not None
            and self.halt_latency_seconds is not None
            and self.halt_latency_seconds <= HALT_DEADLINE_SECONDS
            and self.final_level >= KillLevel.ENTRY_HALT
        )

    def to_dict(self) -> dict:
        return {
            "scenario": self.scenario,
            "fault_onset": _dt_to_str(self.fault_onset),
            "tripped_at": _dt_to_str(self.tripped_at),
            "halt_latency_seconds": self.halt_latency_seconds,
            "final_level": self.final_level.name,
            "reason_codes": list(self.reason_codes),
            "expected_reason_detected": self.expected_reason_detected,
            "orphan_count": self.orphan_count,
            "orders_submitted_by_watchdog": self.orders_submitted_by_watchdog,
            "cancels_by_watchdog": self.cancels_by_watchdog,
            "retries": self.retries,
            "polls": self.polls,
            "halted_within_deadline": self.halted_within_deadline,
        }


def run_fault_scenario(
    scenario: str,
    config: WatchdogConfig,
    start: datetime,
    max_polls: int = 1000,
) -> FaultScenarioReport:
    """start から poll_interval ごとに観測を作り、初回作動まで評価する。

    建て注文 2 件 (O1/I1, O2/I2) は start に送信済みで、WAL intent と一致する
    (= 孤児ではない)。ハートビートは常に新鮮。
      disconnect / http_429: onset = start + 1.5 * poll 以降に障害。
      delayed_fill: 約定しないまま残り、onset = start + 閾値 (以降は遅延)。
    """
    if scenario not in FAULT_SCENARIOS:
        raise ValueError(f"unknown scenario {scenario!r}; expected one of {FAULT_SCENARIOS}")
    if not isinstance(config, WatchdogConfig):
        raise ValueError("config must be a WatchdogConfig")
    _aware("start", start)
    if isinstance(max_polls, bool) or not isinstance(max_polls, int) or max_polls <= 0:
        raise ValueError(f"max_polls must be a positive int, got {max_polls!r}")

    poll = timedelta(seconds=config.poll_interval_seconds)
    if scenario == FAULT_DELAYED_FILL:
        onset = start + timedelta(seconds=config.delayed_fill_threshold_seconds)
    else:
        onset = start + poll * 1.5
    book = (
        OpenOrder("O1", start, "7203", "I1"),
        OpenOrder("O2", start, "6758", "I2"),
    )
    intents = ("I1", "I2")
    initial = {o.order_id: o.submitted_at for o in book}

    watchdog = Watchdog(config, KillSwitch())
    seen_codes: List[str] = []
    orphan_ids: set = set()
    submitted: set = set()
    cancelled: set = set()
    retries = 0
    tripped_at: Optional[datetime] = None
    polls = 0
    for k in range(max_polls):
        now = start + poll * k
        faulted = now >= onset
        obs = WatchdogObservation(
            observed_at=now,
            connected=not (scenario == FAULT_DISCONNECT and faulted),
            last_heartbeat_at=now,
            wal_intent_ids=intents,
            open_orders=book,
            last_http_status=HTTP_TOO_MANY_REQUESTS if (scenario == FAULT_HTTP_429 and faulted) else 200,
        )
        current = {o.order_id: o.submitted_at for o in obs.open_orders}
        submitted |= set(current) - set(initial)
        cancelled |= set(initial) - set(current)
        retries += sum(1 for oid, ts in current.items() if oid in initial and ts != initial[oid])
        result = watchdog.evaluate(obs)
        polls += 1
        orphan_ids |= set(result.orphan_order_ids)
        for c in result.reason_codes:
            if c not in seen_codes:
                seen_codes.append(c)
        if result.tripped:
            tripped_at = now
            break

    latency = None if tripped_at is None else max(0.0, (tripped_at - onset).total_seconds())
    return FaultScenarioReport(
        scenario=scenario,
        fault_onset=onset,
        tripped_at=tripped_at,
        halt_latency_seconds=latency,
        final_level=watchdog.kill_switch.level,
        reason_codes=tuple(seen_codes),
        expected_reason_detected=_SCENARIO_REASON[scenario] in seen_codes,
        orphan_count=len(orphan_ids),
        orders_submitted_by_watchdog=len(submitted),
        cancels_by_watchdog=len(cancelled),
        retries=retries,
        polls=polls,
    )


def run_all_fault_scenarios(config: WatchdogConfig, start: datetime) -> Tuple[FaultScenarioReport, ...]:
    return tuple(run_fault_scenario(s, config, start) for s in FAULT_SCENARIOS)
