"""Pre-G2追補2 — 朝プリフライトの ensure 冪等化・規約安全分離＋シャドー到達遅延実測 (フェーズ1)。

規約 (PLAN.md Pre-G2追補2):
- プリフライトは冪等な ensure 構造とし、ログイン・疎通の成否判定は GUI
  ウィンドウ有無ではなく kabu API 実応答 (トークン有効性＋銘柄登録＋
  18080板配信疎通＋時刻ズレ±200ms) に統一する。GUI 状態は入力として
  受け取らない (引数に存在しないことで構造的に保証する)。
- Windows 側の状態確認・起動補助の結果は run_id・タイムスタンプ・
  API診断結果を含む JSON (アトミック書き込みで受け渡される前提) として
  検証する。欠落・型不正・時刻の不整合は ValueError で fail-closed。
- ログイン画面/パスキーの UI 自動入力アダプタは、kabuステーション
  利用規約の確認完了まで無効化して分離する。未ログイン検知時は即時
  アラートを出し、08:55 までに解消しない場合は計画休止へ自動遷移する。
- シャドー日次照合では バー終値確定→ゲートウェイ発注到達 の実測遅延
  分布と、到達時点の実板 Best Ask 対 次バーopen の乖離
  Live_Open_Slippage_bps を計測する。平均乖離が Stage2 想定片道コストを
  上回る場合は Exec_Drag_bps への実測逆照射＋Stage2 再検定
  (Pre-G2差し戻し) を要求する。実測が想定以下でもコスト前提の緩和は
  行わない (片方向規約、CM-4 と同一)。
- ensure の再実行は副作用ゼロ: 本モジュールは外部状態を変更せず、
  SessionEnsurer.actions_taken は健全時も異常時も常に空である
  (ログイン試行・銘柄再登録・UI操作を一切行わない)。

標準ライブラリのみ。実口座接続・実発注・UI自動操作のコードは含まない。
現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Mapping, Sequence

JST = timezone(timedelta(hours=9))

MAX_CLOCK_SKEW_MS = 200
PLANNED_HALT_TIME = time(8, 55)

STATE_READY = "ready"
STATE_ALERT_NOT_LOGGED_IN = "alert_not_logged_in"
STATE_PLANNED_HALT = "planned_halt"
STATE_NOT_READY = "not_ready"

REASON_TOKEN_INVALID = "token_invalid"
REASON_SYMBOLS_NOT_REGISTERED = "symbols_not_registered"
REASON_BOARD_STREAM_DOWN = "board_stream_down"
REASON_CLOCK_SKEW = "clock_skew_exceeded"

VERDICT_PASS = "pass"
VERDICT_STAGE2_RETEST = "stage2_retest_required"
VERDICT_NOT_EVALUATED = "not_evaluated"


def _aware(name: str, v: object) -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return v


def _bool(name: str, v: object) -> bool:
    if not isinstance(v, bool):
        raise ValueError(f"{name} must be bool")
    return v


def _pos_decimal(name: str, v: object) -> Decimal:
    if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
        raise ValueError(f"{name} must be a finite positive Decimal")
    return v


def _nonneg_decimal(name: str, v: object) -> Decimal:
    if not isinstance(v, Decimal) or not v.is_finite() or v < 0:
        raise ValueError(f"{name} must be a finite Decimal >= 0")
    return v


@dataclass(frozen=True)
class ApiProbe:
    """kabu API 実応答による診断結果 (GUI 状態は含まない)。"""
    token_valid: bool
    symbols_registered: bool
    board_stream_ok: bool
    clock_skew_ms: int
    checked_at: datetime

    def __post_init__(self) -> None:
        _bool("token_valid", self.token_valid)
        _bool("symbols_registered", self.symbols_registered)
        _bool("board_stream_ok", self.board_stream_ok)
        if isinstance(self.clock_skew_ms, bool) or not isinstance(self.clock_skew_ms, int):
            raise ValueError("clock_skew_ms must be int")
        _aware("checked_at", self.checked_at)

    @property
    def logged_in(self) -> bool:
        return self.token_valid

    @property
    def reason_codes(self) -> tuple[str, ...]:
        reasons = []
        if not self.token_valid:
            reasons.append(REASON_TOKEN_INVALID)
        if not self.symbols_registered:
            reasons.append(REASON_SYMBOLS_NOT_REGISTERED)
        if not self.board_stream_ok:
            reasons.append(REASON_BOARD_STREAM_DOWN)
        if abs(self.clock_skew_ms) > MAX_CLOCK_SKEW_MS:
            reasons.append(REASON_CLOCK_SKEW)
        return tuple(reasons)

    @property
    def healthy(self) -> bool:
        return not self.reason_codes


@dataclass(frozen=True)
class GatewayHandoff:
    """Windows 側からアトミック書き込み JSON で受け渡される状態。"""
    run_id: str
    timestamp: datetime
    probe: ApiProbe

    def __post_init__(self) -> None:
        if not isinstance(self.run_id, str) or not self.run_id.strip():
            raise ValueError("run_id must be a non-empty str")
        _aware("timestamp", self.timestamp)
        if not isinstance(self.probe, ApiProbe):
            raise ValueError("probe must be ApiProbe")
        if self.probe.checked_at != self.timestamp:
            raise ValueError("handoff timestamp must equal probe.checked_at")

    @classmethod
    def from_dict(cls, data: Mapping) -> "GatewayHandoff":
        if not isinstance(data, Mapping):
            raise ValueError("handoff must be a mapping")
        keys = set(data)
        if keys != {"run_id", "timestamp", "api"}:
            raise ValueError(f"handoff keys must be run_id/timestamp/api, got {sorted(keys)}")
        api = data["api"]
        if not isinstance(api, Mapping) or set(api) != {
            "token_valid", "symbols_registered", "board_stream_ok", "clock_skew_ms",
        }:
            raise ValueError("api diagnostics keys are incomplete or unknown")
        try:
            ts = datetime.fromisoformat(data["timestamp"])
        except (TypeError, ValueError) as exc:
            raise ValueError("timestamp must be ISO-8601") from exc
        _aware("timestamp", ts)
        probe = ApiProbe(
            token_valid=api["token_valid"],
            symbols_registered=api["symbols_registered"],
            board_stream_ok=api["board_stream_ok"],
            clock_skew_ms=api["clock_skew_ms"],
            checked_at=ts,
        )
        return cls(run_id=data["run_id"], timestamp=ts, probe=probe)

    @classmethod
    def from_json(cls, text: str) -> "GatewayHandoff":
        try:
            data = json.loads(text)
        except (TypeError, ValueError) as exc:
            raise ValueError("handoff JSON is invalid") from exc
        return cls.from_dict(data)


def login_ui_adapter_available(terms_confirmed: bool) -> bool:
    """UI自動入力アダプタの利用可否。規約確認完了までは恒常 False。"""
    _bool("terms_confirmed", terms_confirmed)
    return False if not terms_confirmed else True


class DisabledLoginUiAdapter:
    """規約確認完了まで分離・無効化された UI 自動入力アダプタ。"""

    def __init__(self, terms_confirmed: bool = False) -> None:
        self._enabled = login_ui_adapter_available(terms_confirmed)

    @property
    def enabled(self) -> bool:
        return self._enabled

    def attempt_login(self, *_args, **_kwargs):
        if not self._enabled:
            raise RuntimeError("login UI adapter is disabled until kabu terms are confirmed")
        raise RuntimeError("login UI adapter is separated from the preflight path")


@dataclass(frozen=True)
class EnsureResult:
    state: str
    ready: bool
    alert: bool
    planned_halt: bool
    reason_codes: tuple[str, ...]
    side_effects: tuple[str, ...]
    checked_at: datetime


def evaluate_ensure(probe: ApiProbe, *, now: datetime) -> EnsureResult:
    """ensure 判定 (純関数)。副作用は常にゼロ。"""
    if not isinstance(probe, ApiProbe):
        raise ValueError("probe must be ApiProbe")
    _aware("now", now)
    if probe.healthy:
        return EnsureResult(STATE_READY, True, False, False, (), (), now)
    if not probe.token_valid:
        # 未ログイン: 即時アラート。08:55 (JST) 以降も未解消なら計画休止。
        # 判定は JST 壁時計で行う (now 自体は書き換えず checked_at にそのまま返す)。
        if now.astimezone(JST).time() >= PLANNED_HALT_TIME:
            return EnsureResult(
                STATE_PLANNED_HALT, False, True, True, probe.reason_codes, (), now)
        return EnsureResult(
            STATE_ALERT_NOT_LOGGED_IN, False, True, False, probe.reason_codes, (), now)
    return EnsureResult(STATE_NOT_READY, False, True, False, probe.reason_codes, (), now)


class SessionEnsurer:
    """冪等 ensure の実行器。再実行しても外部への作用は一切行わない。"""

    def __init__(self) -> None:
        self.actions_taken: list[str] = []

    def ensure(self, probe: ApiProbe, *, now: datetime) -> EnsureResult:
        result = evaluate_ensure(probe, now=now)
        # 健全時も異常時も、ログイン試行・再登録・UI操作は行わない。
        assert result.side_effects == ()
        return result


# ---------------------------------------------------------------------------
# シャドー到達遅延・乖離の実測
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class ShadowArrivalObservation:
    bar_confirmed_at: datetime
    gateway_arrived_at: datetime
    best_ask_at_arrival: Decimal
    next_bar_open: Decimal

    def __post_init__(self) -> None:
        _aware("bar_confirmed_at", self.bar_confirmed_at)
        _aware("gateway_arrived_at", self.gateway_arrived_at)
        if self.gateway_arrived_at < self.bar_confirmed_at:
            raise ValueError("gateway_arrived_at must be >= bar_confirmed_at")
        _pos_decimal("best_ask_at_arrival", self.best_ask_at_arrival)
        _pos_decimal("next_bar_open", self.next_bar_open)

    @property
    def delay_seconds(self) -> Decimal:
        delta = self.gateway_arrived_at - self.bar_confirmed_at
        return Decimal(str(delta.total_seconds()))

    @property
    def live_open_slippage_bps(self) -> Decimal:
        return (self.best_ask_at_arrival / self.next_bar_open - 1) * Decimal("10000")


@dataclass(frozen=True)
class ShadowDailyReport:
    verdict: str
    n: int
    delay_mean_seconds: Decimal | None
    delay_p50_seconds: Decimal | None
    delay_p90_seconds: Decimal | None
    delay_max_seconds: Decimal | None
    mean_live_open_slippage_bps: Decimal | None
    max_live_open_slippage_bps: Decimal | None
    stage2_assumed_one_way_bps: Decimal
    exec_drag_reverse_irradiation_bps: Decimal | None
    cost_relaxation_allowed: bool = False


def _nearest_rank(sorted_vals: Sequence[Decimal], pct: int) -> Decimal:
    # nearest-rank: rank = ceil(pct/100 * n), 1-indexed
    n = len(sorted_vals)
    rank = -(-pct * n // 100)
    return sorted_vals[max(1, rank) - 1]


def compute_shadow_daily_report(
    observations: Sequence[ShadowArrivalObservation],
    *,
    stage2_assumed_one_way_bps: Decimal,
) -> ShadowDailyReport:
    """遅延分布・乖離bps・Stage2合否判定を返す。0件は not_evaluated。"""
    _nonneg_decimal("stage2_assumed_one_way_bps", stage2_assumed_one_way_bps)
    obs = list(observations)
    for o in obs:
        if not isinstance(o, ShadowArrivalObservation):
            raise ValueError("observations must be ShadowArrivalObservation")
    if not obs:
        return ShadowDailyReport(
            VERDICT_NOT_EVALUATED, 0, None, None, None, None, None, None,
            stage2_assumed_one_way_bps, None, False)
    delays = sorted(o.delay_seconds for o in obs)
    slips = [o.live_open_slippage_bps for o in obs]
    mean_delay = sum(delays, Decimal("0")) / len(delays)
    mean_slip = sum(slips, Decimal("0")) / len(slips)
    retest = mean_slip > stage2_assumed_one_way_bps
    return ShadowDailyReport(
        verdict=VERDICT_STAGE2_RETEST if retest else VERDICT_PASS,
        n=len(obs),
        delay_mean_seconds=mean_delay,
        delay_p50_seconds=_nearest_rank(delays, 50),
        delay_p90_seconds=_nearest_rank(delays, 90),
        delay_max_seconds=delays[-1],
        mean_live_open_slippage_bps=mean_slip,
        max_live_open_slippage_bps=max(slips),
        stage2_assumed_one_way_bps=stage2_assumed_one_way_bps,
        exec_drag_reverse_irradiation_bps=mean_slip if retest else None,
        cost_relaxation_allowed=False,
    )
