"""P-3: Pre-G2 追補 — 実板 BBO 異常値・特別気配フィルタ＋機械的 No-Go 定量基準。

フェーズ1 Pre-G2 の入力段ガード。kabu API /board の BBO を妥当性検査し、
異常板ではシグナル発火と Paper 仮想約定の双方を無効化して理由コードを
集計する。異常値は「都合よく補完」せず fail-closed で無効化する。

本モジュールは実口座・実発注には一切接続しない。No-Go 判定に Paper の
損益額は使わない (入力型として受け取らない)。Paper 損益そのものではなく、
シグナル時点の実測 BBO スプレッド分布と異常板除外率だけで判定する。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Mapping, Sequence

# --- 理由コード (定義順が verdict への出現順) ---
BID_MISSING = "bid_missing"
BID_ZERO = "bid_zero"
ASK_MISSING = "ask_missing"
ASK_ZERO = "ask_zero"
CROSSED_BOOK = "crossed_book"
SPECIAL_QUOTE = "special_quote"
CONTINUOUS_QUOTE = "continuous_quote"
TRADING_HALTED = "trading_halted"
OUTSIDE_PRICE_LIMITS = "outside_price_limits"
STALE_TIMESTAMP = "stale_timestamp"
FUTURE_TIMESTAMP = "future_timestamp"
SPREAD_TOO_WIDE = "spread_too_wide"

REASON_ORDER = (
    BID_MISSING, BID_ZERO, ASK_MISSING, ASK_ZERO, CROSSED_BOOK,
    SPECIAL_QUOTE, CONTINUOUS_QUOTE, TRADING_HALTED,
    OUTSIDE_PRICE_LIMITS, STALE_TIMESTAMP, FUTURE_TIMESTAMP,
    SPREAD_TOO_WIDE,
)

NO_GO_SPREAD = "spread_exceeds_stage2_assumption"
NO_GO_ANOMALY = "anomaly_rate_exceeds_threshold"

# CLK-4: 暫定値。VM許容ずれ＋取引所時刻量子化余裕を見込んだ未来時刻許容幅。
# 実板接続時にタイムスタンプ分解能を確認し、CLK-5でロックするまで確定値ではない。
MAX_FUTURE_SKEW_MS = 3_000


def _require_aware(value: datetime, name: str) -> None:
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise ValueError(f"{name} must be a tz-aware datetime")


def _check_price(value: Decimal | None, name: str) -> None:
    if value is None:
        return
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal or None")
    if value < 0:
        raise ValueError(f"{name} must not be negative")


@dataclass(frozen=True)
class BoardSnapshot:
    """kabu /board の BBO スナップショット (必要部分のみ)。"""

    code: str
    ts: datetime
    bid: Decimal | None
    ask: Decimal | None
    bid_qty: int = 0
    ask_qty: int = 0
    special_quote: bool = False
    continuous_quote: bool = False
    trading_halted: bool = False
    upper_limit: Decimal | None = None
    lower_limit: Decimal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not self.code:
            raise ValueError("code must be a non-empty string")
        _require_aware(self.ts, "ts")
        _check_price(self.bid, "bid")
        _check_price(self.ask, "ask")
        _check_price(self.upper_limit, "upper_limit")
        _check_price(self.lower_limit, "lower_limit")
        if self.bid_qty < 0 or self.ask_qty < 0:
            raise ValueError("bid_qty/ask_qty must not be negative")
        if (
            self.upper_limit is not None
            and self.lower_limit is not None
            and not self.lower_limit < self.upper_limit
        ):
            raise ValueError("lower_limit must be < upper_limit")


@dataclass(frozen=True)
class BoardGuardConfig:
    max_age_seconds: int = 60
    max_spread_bps: Decimal = Decimal("100")
    max_anomaly_rate: Decimal = Decimal("0.05")

    def __post_init__(self) -> None:
        if not isinstance(self.max_age_seconds, int) or self.max_age_seconds <= 0:
            raise ValueError("max_age_seconds must be a positive int")
        if (
            not isinstance(self.max_spread_bps, Decimal)
            or not self.max_spread_bps.is_finite()
            or self.max_spread_bps <= 0
        ):
            raise ValueError("max_spread_bps must be a positive finite Decimal")
        if (
            not isinstance(self.max_anomaly_rate, Decimal)
            or not self.max_anomaly_rate.is_finite()
            or not (Decimal("0") <= self.max_anomaly_rate <= Decimal("1"))
        ):
            raise ValueError("max_anomaly_rate must be a Decimal in [0, 1]")


@dataclass(frozen=True)
class BoardVerdict:
    code: str
    ok: bool
    reasons: tuple[str, ...]
    spread_bps: Decimal | None


def _spread_bps(bid: Decimal, ask: Decimal) -> Decimal:
    mid = (ask + bid) / 2
    return (ask - bid) / mid * Decimal("10000")


def validate_board(
    snapshot: BoardSnapshot,
    *,
    now: datetime,
    config: BoardGuardConfig = BoardGuardConfig(),
) -> BoardVerdict:
    """BBO 妥当性検査。異常は理由コードで全て列挙し、ok は理由ゼロのときだけ。"""
    _require_aware(now, "now")
    found: set[str] = set()
    bid, ask = snapshot.bid, snapshot.ask

    if bid is None:
        found.add(BID_MISSING)
    elif bid == 0:
        found.add(BID_ZERO)
    if ask is None:
        found.add(ASK_MISSING)
    elif ask == 0:
        found.add(ASK_ZERO)

    both_positive = (
        bid is not None and ask is not None and bid > 0 and ask > 0
    )
    crossed = both_positive and bid >= ask
    if crossed:
        found.add(CROSSED_BOOK)
    if snapshot.special_quote:
        found.add(SPECIAL_QUOTE)
    if snapshot.continuous_quote:
        found.add(CONTINUOUS_QUOTE)
    if snapshot.trading_halted:
        found.add(TRADING_HALTED)

    for price in (bid, ask):
        if price is None or price <= 0:
            continue
        if snapshot.upper_limit is not None and price > snapshot.upper_limit:
            found.add(OUTSIDE_PRICE_LIMITS)
        if snapshot.lower_limit is not None and price < snapshot.lower_limit:
            found.add(OUTSIDE_PRICE_LIMITS)

    # 浮動小数点へ落とさず timedelta のまま比較し、ms境界を厳密に保つ。
    # 許容幅ちょうど・鮮度上限ちょうどは内側 (通過) とする。
    age = now - snapshot.ts
    if age < -timedelta(milliseconds=MAX_FUTURE_SKEW_MS):
        found.add(FUTURE_TIMESTAMP)
    elif age > timedelta(seconds=config.max_age_seconds):
        found.add(STALE_TIMESTAMP)

    spread_bps: Decimal | None = None
    if both_positive and not crossed:
        spread_bps = _spread_bps(bid, ask)  # type: ignore[arg-type]
        if spread_bps > config.max_spread_bps:
            found.add(SPREAD_TOO_WIDE)

    reasons = tuple(r for r in REASON_ORDER if r in found)
    return BoardVerdict(
        code=snapshot.code, ok=not reasons, reasons=reasons,
        spread_bps=spread_bps,
    )


@dataclass(frozen=True)
class GuardedSubmitResult:
    submitted: bool
    order_id: str | None
    verdict: BoardVerdict


def guarded_submit(adapter, intent, snapshot: BoardSnapshot, *, now: datetime,
                   config: BoardGuardConfig = BoardGuardConfig()
                   ) -> GuardedSubmitResult:
    """異常板では adapter.submit を一切呼ばない (幻の Paper 約定ゼロの構造的保証)。"""
    if intent.symbol != snapshot.code:
        raise ValueError(
            f"intent symbol {intent.symbol!r} != board code {snapshot.code!r}"
        )
    verdict = validate_board(snapshot, now=now, config=config)
    if not verdict.ok:
        return GuardedSubmitResult(
            submitted=False, order_id=None, verdict=verdict)
    order_id = adapter.submit(intent)
    return GuardedSubmitResult(
        submitted=True, order_id=order_id, verdict=verdict)


@dataclass(frozen=True)
class BoardDaySummary:
    total: int
    ok_count: int
    anomaly_count: int
    anomaly_rate: Decimal | None
    reason_counts: Mapping[str, int]

    def to_dict(self) -> dict:
        return {
            "total": self.total,
            "ok_count": self.ok_count,
            "anomaly_count": self.anomaly_count,
            "anomaly_rate": (
                str(self.anomaly_rate) if self.anomaly_rate is not None else None
            ),
            "reason_counts": dict(self.reason_counts),
        }


def summarize_verdicts(verdicts: Sequence[BoardVerdict]) -> BoardDaySummary:
    """日次ログ用集計。理由コード別件数を出す (日次照合の入力)。"""
    total = len(verdicts)
    ok_count = sum(1 for v in verdicts if v.ok)
    counts: dict[str, int] = {}
    for v in verdicts:
        for reason in v.reasons:
            counts[reason] = counts.get(reason, 0) + 1
    ordered = dict(sorted(counts.items(), key=lambda kv: (-kv[1], kv[0])))
    anomaly_count = total - ok_count
    return BoardDaySummary(
        total=total,
        ok_count=ok_count,
        anomaly_count=anomaly_count,
        anomaly_rate=(
            Decimal(anomaly_count) / Decimal(total) if total else None
        ),
        reason_counts=ordered,
    )


@dataclass(frozen=True)
class SpreadObservation:
    """正常板の実測スプレッド観測 (異常板は verdict 側で数える)。"""

    spread_bps: Decimal
    signal_matched: bool

    def __post_init__(self) -> None:
        if (
            not isinstance(self.spread_bps, Decimal)
            or not self.spread_bps.is_finite()
            or self.spread_bps <= 0
        ):
            raise ValueError("spread_bps must be a positive finite Decimal")


def _nearest_rank(values: Sequence[Decimal], pct: int) -> Decimal:
    ordered = sorted(values)
    rank = max(1, math.ceil(pct * len(ordered) / 100))
    return ordered[rank - 1]


@dataclass(frozen=True)
class PreG2Report:
    status: str
    signal_match_rate: Decimal | None
    spread_median_bps: Decimal | None
    spread_p90_bps: Decimal | None
    spread_ratio_p90: Decimal | None
    anomaly_rate: Decimal | None
    no_go_reasons: tuple[str, ...]

    def to_dict(self) -> dict:
        def s(v: Decimal | None) -> str | None:
            return str(v) if v is not None else None

        return {
            "status": self.status,
            "signal_match_rate": s(self.signal_match_rate),
            "spread_median_bps": s(self.spread_median_bps),
            "spread_p90_bps": s(self.spread_p90_bps),
            "spread_ratio_p90": s(self.spread_ratio_p90),
            "anomaly_rate": s(self.anomaly_rate),
            "no_go_reasons": list(self.no_go_reasons),
        }


def evaluate_pre_g2(
    observations: Sequence[SpreadObservation],
    verdicts: Sequence[BoardVerdict],
    *,
    stage2_assumed_spread_bps: Decimal,
    config: BoardGuardConfig = BoardGuardConfig(),
) -> PreG2Report:
    """Pre-G2 照合: 実測スプレッド対 Stage2 前提比＋異常率で Go/No-Go を機械判定。

    Paper 損益額は判定に使わない (引数として存在しない)。
    """
    if (
        not isinstance(stage2_assumed_spread_bps, Decimal)
        or not stage2_assumed_spread_bps.is_finite()
        or stage2_assumed_spread_bps <= 0
    ):
        raise ValueError(
            "stage2_assumed_spread_bps must be a positive finite Decimal")

    summary = summarize_verdicts(verdicts)
    anomaly_rate = summary.anomaly_rate

    if observations:
        spreads = [o.spread_bps for o in observations]
        median = _nearest_rank(spreads, 50)
        p90 = _nearest_rank(spreads, 90)
        ratio = p90 / stage2_assumed_spread_bps
        matched = sum(1 for o in observations if o.signal_matched)
        match_rate: Decimal | None = (
            Decimal(matched) / Decimal(len(observations)))
    else:
        median = p90 = ratio = match_rate = None

    if not observations or not verdicts:
        return PreG2Report(
            status="not_evaluated", signal_match_rate=match_rate,
            spread_median_bps=median, spread_p90_bps=p90,
            spread_ratio_p90=ratio, anomaly_rate=anomaly_rate,
            no_go_reasons=(),
        )

    reasons: list[str] = []
    if ratio is not None and ratio > 1:
        reasons.append(NO_GO_SPREAD)
    if anomaly_rate is not None and anomaly_rate > config.max_anomaly_rate:
        reasons.append(NO_GO_ANOMALY)
    status = "no_go" if reasons else "go"
    return PreG2Report(
        status=status, signal_match_rate=match_rate,
        spread_median_bps=median, spread_p90_bps=p90,
        spread_ratio_p90=ratio, anomaly_rate=anomaly_rate,
        no_go_reasons=tuple(reasons),
    )
