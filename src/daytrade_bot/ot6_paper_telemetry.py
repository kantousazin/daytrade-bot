"""OT-6: Pre-G2／フェーズ1 Paper執行テレメトリ拡張と片方向Stage2差し戻しゲート。

確定仕様 (2026-12-08 執行方式レビュー・agy Carbon High 判定、論点(f)):
  - 発注到達時の実板スナップショット (Best Ask/Bid・気配株数)、工程別遅延
    (バー確定検知／シグナル計算／キュー待ちを含む送出／API応答)、
    エントリー／エグジット双方のスリッページ (Live_Open_Slippage_bps／
    Live_Exit_Slippage_bps)、板厚超過率、ガード未約定時の Shadow Market PnL
    を自動記録する (JSONL)。欠落バー時の時刻・価格ズレと Paper 段階の
    部分約定推計は診断のみで合否に使わない。
  - 部分約定: エントリー残数量は再発注せず約定済み数量のみを確定
    ポジションとする。決済側は未約定残数量 (保有−累計約定売り) のみを
    エスカレーションへ引き継ぐ。
  - 片方向ゲート: 実測がバックテスト想定より良好でもコスト前提を楽観方向へ
    緩和しない (cost_relaxation_allowed は常に False)。悪化・前提破綻の
    4条件 (コスト超過／板厚不足／未約定・逆選択／構造遅延) のみで Stage2 へ
    差し戻す。少数サンプルのノイズ反応を防ぐため最低観測件数・営業日数を
    事前登録し、未満は not_evaluated とする。数値は本モジュール定数と
    ot6_paper_telemetry_registry.json に固定し、食い違いは fail-closed。

本モジュールは観測の記録と判定のみで、実口座・実発注・ネットワークに一切
接続しない。時刻は全て明示引数 (tz-aware必須)。現物ロング (買いエントリーと
保有現物の売却) のみで、空売り・信用の概念を持たない。不正入力は ValueError。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Sequence

MIN_SIGNALS = 30
MIN_TRADING_DAYS = 3
SLIPPAGE_PERCENTILE = 90
BOARD_EXCEEDANCE_RATE_LIMIT = Decimal("0.10")
GUARD_MISS_RATE_LIMIT = Decimal("0.01")  # OT-5 の微小異常枠 1% と同一
LATENCY_P90_LIMIT_SECONDS = Decimal("3")

VERDICT_NOT_EVALUATED = "not_evaluated"
VERDICT_PASS = "pass"
VERDICT_RETURN_STAGE2 = "return_to_stage2"

COND_COST = "cost_exceedance"
COND_BOARD = "board_depth_insufficient"
COND_MISS = "miss_or_adverse_selection"
COND_LATENCY = "structural_latency"

FILLED = "filled"
PARTIAL_EXPIRED = "partial_expired"
GUARD_MISS = "guard_miss"
EXIT_KINDS = ("stop", "forced_close")


def _aware(name: str, v: object) -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return v


def _pos(name: str, v: object) -> Decimal:
    if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
        raise ValueError(f"{name} must be a positive finite Decimal")
    return v


def _finite(name: str, v: object) -> Decimal:
    if not isinstance(v, Decimal) or not v.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    return v


def _qty(name: str, v: object, *, allow_zero: bool = False) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v < (0 if allow_zero else 1):
        raise ValueError(f"{name} must be a {'non-negative' if allow_zero else 'positive'} int")
    return v


def _symbol_day(symbol: object, day: object) -> None:
    if not isinstance(symbol, str) or not symbol:
        raise ValueError("symbol must be a non-empty string")
    if not isinstance(day, date) or isinstance(day, datetime):
        raise ValueError("day must be a date")


@dataclass(frozen=True)
class BoardSnapshot:
    best_ask: Decimal
    best_ask_qty: int
    best_bid: Decimal
    best_bid_qty: int
    ask_levels: tuple[tuple[Decimal, int], ...] = ()
    bid_levels: tuple[tuple[Decimal, int], ...] = ()

    def __post_init__(self) -> None:
        _pos("best_ask", self.best_ask)
        _pos("best_bid", self.best_bid)
        _qty("best_ask_qty", self.best_ask_qty)
        _qty("best_bid_qty", self.best_bid_qty)
        if self.best_ask <= self.best_bid:
            raise ValueError("best_ask must be > best_bid")
        for name, levels, ascending in (("ask_levels", self.ask_levels, True),
                                        ("bid_levels", self.bid_levels, False)):
            prices = []
            for price, qty in levels:
                _pos(f"{name} price", price)
                _qty(f"{name} qty", qty)
                prices.append(price)
            if prices != sorted(prices, reverse=not ascending) or len(set(prices)) != len(prices):
                raise ValueError(f"{name} prices must be strictly ordered")

    @property
    def effective_spread_bps(self) -> Decimal:
        mid = (self.best_ask + self.best_bid) / 2
        return (self.best_ask - self.best_bid) / mid * Decimal("10000")


@dataclass(frozen=True)
class LatencyBreakdown:
    bar_confirmed_at: datetime
    detected_at: datetime
    signal_computed_at: datetime
    sent_at: datetime
    response_at: datetime
    queue_wait_seconds: Decimal = Decimal("0")

    def __post_init__(self) -> None:
        stamps = [_aware(n, getattr(self, n)) for n in
                  ("bar_confirmed_at", "detected_at", "signal_computed_at",
                   "sent_at", "response_at")]
        if stamps != sorted(stamps):
            raise ValueError("latency timestamps must be non-decreasing")
        _finite("queue_wait_seconds", self.queue_wait_seconds)
        if self.queue_wait_seconds < 0:
            raise ValueError("queue_wait_seconds must be >= 0")

    @staticmethod
    def _sec(a: datetime, b: datetime) -> Decimal:
        return Decimal(str((b - a).total_seconds()))

    @property
    def detection_seconds(self) -> Decimal:
        return self._sec(self.bar_confirmed_at, self.detected_at)

    @property
    def signal_seconds(self) -> Decimal:
        return self._sec(self.detected_at, self.signal_computed_at)

    @property
    def send_seconds(self) -> Decimal:  # キュー待ちを含む
        return self._sec(self.signal_computed_at, self.sent_at)

    @property
    def api_response_seconds(self) -> Decimal:
        return self._sec(self.sent_at, self.response_at)

    @property
    def total_seconds(self) -> Decimal:
        return self._sec(self.bar_confirmed_at, self.response_at)


@dataclass(frozen=True)
class EntryObservation:
    symbol: str
    day: date
    order_qty: int
    reference_price: Decimal  # バックテスト想定 (次実在バー open)
    board: BoardSnapshot
    latency: LatencyBreakdown
    outcome: str = FILLED
    filled_qty: int | None = None
    shadow_market_pnl: Decimal | None = None
    filled_pnl: Decimal | None = None
    missing_bar: bool = False  # 診断のみ
    next_real_bar_open: Decimal | None = None  # 診断のみ

    def __post_init__(self) -> None:
        _symbol_day(self.symbol, self.day)
        _qty("order_qty", self.order_qty)
        _pos("reference_price", self.reference_price)
        if not isinstance(self.board, BoardSnapshot) or not isinstance(self.latency, LatencyBreakdown):
            raise ValueError("board/latency must be telemetry types")
        filled = self.order_qty if self.filled_qty is None and self.outcome == FILLED else self.filled_qty
        if self.outcome == FILLED:
            ok = filled == self.order_qty
        elif self.outcome == PARTIAL_EXPIRED:
            ok = isinstance(filled, int) and not isinstance(filled, bool) and 0 < filled < self.order_qty
        elif self.outcome == GUARD_MISS:
            ok = filled in (0, None)
            filled = 0
        else:
            raise ValueError(f"unknown outcome: {self.outcome}")
        if not ok:
            raise ValueError("filled_qty inconsistent with outcome")
        object.__setattr__(self, "filled_qty", filled)
        if self.shadow_market_pnl is not None:
            _finite("shadow_market_pnl", self.shadow_market_pnl)
            if self.outcome != GUARD_MISS:
                raise ValueError("shadow_market_pnl is only for guard_miss")
        if self.filled_pnl is not None:
            _finite("filled_pnl", self.filled_pnl)
        if self.next_real_bar_open is not None:
            _pos("next_real_bar_open", self.next_real_bar_open)

    @property
    def live_open_slippage_bps(self) -> Decimal:  # 不利が正
        return (self.board.best_ask / self.reference_price - 1) * Decimal("10000")

    @property
    def board_exceeded(self) -> bool:
        return self.order_qty > self.board.best_ask_qty

    @property
    def board_ratio(self) -> Decimal:
        return Decimal(self.order_qty) / Decimal(self.board.best_ask_qty)


@dataclass(frozen=True)
class ExitObservation:
    symbol: str
    day: date
    qty: int
    reference_price: Decimal  # ストップ価格 or バックテスト決済想定価格
    board: BoardSnapshot
    latency: LatencyBreakdown
    exit_kind: str = "stop"

    def __post_init__(self) -> None:
        _symbol_day(self.symbol, self.day)
        _qty("qty", self.qty)
        _pos("reference_price", self.reference_price)
        if not isinstance(self.board, BoardSnapshot) or not isinstance(self.latency, LatencyBreakdown):
            raise ValueError("board/latency must be telemetry types")
        if self.exit_kind not in EXIT_KINDS:
            raise ValueError(f"unknown exit_kind: {self.exit_kind}")

    @property
    def live_exit_slippage_bps(self) -> Decimal:  # 不利が正
        return (self.reference_price - self.board.best_bid) / self.reference_price * Decimal("10000")

    @property
    def board_exceeded(self) -> bool:
        return self.qty > self.board.best_bid_qty


def _record_dict(obs: EntryObservation | ExitObservation) -> dict:
    b, lat = obs.board, obs.latency
    d = {
        "kind": "entry" if isinstance(obs, EntryObservation) else "exit",
        "symbol": obs.symbol, "day": obs.day.isoformat(),
        "reference_price": str(obs.reference_price),
        "best_ask": str(b.best_ask), "best_ask_qty": b.best_ask_qty,
        "best_bid": str(b.best_bid), "best_bid_qty": b.best_bid_qty,
        "effective_spread_bps": str(b.effective_spread_bps),
        "latency": {
            "bar_confirmed_at": lat.bar_confirmed_at.isoformat(),
            "detected_at": lat.detected_at.isoformat(),
            "signal_computed_at": lat.signal_computed_at.isoformat(),
            "sent_at": lat.sent_at.isoformat(),
            "response_at": lat.response_at.isoformat(),
            "queue_wait_seconds": str(lat.queue_wait_seconds),
            "total_seconds": str(lat.total_seconds),
        },
        "board_exceeded": obs.board_exceeded,
    }
    if isinstance(obs, EntryObservation):
        d.update(order_qty=obs.order_qty, outcome=obs.outcome, filled_qty=obs.filled_qty,
                 live_open_slippage_bps=str(obs.live_open_slippage_bps),
                 shadow_market_pnl=None if obs.shadow_market_pnl is None else str(obs.shadow_market_pnl),
                 filled_pnl=None if obs.filled_pnl is None else str(obs.filled_pnl),
                 missing_bar=obs.missing_bar,
                 next_real_bar_open=None if obs.next_real_bar_open is None else str(obs.next_real_bar_open))
    else:
        d.update(qty=obs.qty, exit_kind=obs.exit_kind,
                 live_exit_slippage_bps=str(obs.live_exit_slippage_bps))
    return d


class ExecutionTelemetryLogger:
    """観測を順序どおり保持し JSONL へ自動記録する (ネットワークなし)。"""

    def __init__(self) -> None:
        self.entries: list[EntryObservation] = []
        self.exits: list[ExitObservation] = []
        self._order: list[EntryObservation | ExitObservation] = []

    def record_entry(self, obs: EntryObservation) -> None:
        if not isinstance(obs, EntryObservation):
            raise ValueError("obs must be EntryObservation")
        self.entries.append(obs)
        self._order.append(obs)

    def record_exit(self, obs: ExitObservation) -> None:
        if not isinstance(obs, ExitObservation):
            raise ValueError("obs must be ExitObservation")
        self.exits.append(obs)
        self._order.append(obs)

    def to_jsonl(self) -> str:
        return "".join(json.dumps(_record_dict(o), ensure_ascii=False) + "\n" for o in self._order)

    def write_jsonl(self, path: str | Path) -> Path:
        p = Path(path)
        p.write_text(self.to_jsonl(), encoding="utf-8")
        return p


@dataclass(frozen=True)
class EntryFillState:
    """エントリー部分約定: 確定は約定済みのみ、残数量の追撃経路を持たない。"""

    symbol: str
    day: date
    order_qty: int
    filled_qty: int
    chase_allowed: bool = field(default=False, init=False)

    def __post_init__(self) -> None:
        _symbol_day(self.symbol, self.day)
        _qty("order_qty", self.order_qty)
        _qty("filled_qty", self.filled_qty, allow_zero=True)
        if self.filled_qty > self.order_qty:
            raise ValueError("filled_qty must be <= order_qty")

    @property
    def confirmed_position_qty(self) -> int:
        return self.filled_qty

    @property
    def expired_residual_qty(self) -> int:
        return self.order_qty - self.filled_qty

    def request_residual_reorder(self) -> None:
        raise ValueError("residual re-order is prohibited (same-day re-entry / chase prevention)")


def weighted_average_price(fills: Sequence[tuple[Decimal, int]]) -> Decimal:
    if not fills:
        raise ValueError("fills must be non-empty")
    total_qty = 0
    total = Decimal("0")
    for price, qty in fills:
        _pos("fill price", price)
        _qty("fill qty", qty)
        total += price * qty
        total_qty += qty
    return total / total_qty


class ExitFillState:
    """決済側: エスカレーションへ渡すのは未約定残数量のみ。"""

    def __init__(self, held_qty: int) -> None:
        self.held_qty = _qty("held_qty", held_qty)
        self.filled_qty = 0

    def record_fill(self, qty: int) -> None:
        _qty("qty", qty)
        if self.filled_qty + qty > self.held_qty:
            raise ValueError("exit overfill beyond held shares")
        self.filled_qty += qty

    @property
    def escalation_qty(self) -> int:
        return self.held_qty - self.filled_qty


@dataclass(frozen=True)
class Stage2ReturnReport:
    verdict: str
    triggered: tuple[str, ...]
    n_entries: int
    n_exits: int
    n_days: int
    entry_slippage_mean_bps: Decimal | None
    entry_slippage_p90_bps: Decimal | None
    exit_slippage_mean_bps: Decimal | None
    exit_slippage_p90_bps: Decimal | None
    cost_exceeded_sides: tuple[str, ...]
    board_exceedance_rate: Decimal | None
    guard_miss_rate: Decimal | None
    shadow_pnl_mean: Decimal | None
    filled_pnl_mean: Decimal | None
    latency_p90_seconds: Decimal | None
    effective_spread_mean_bps: Decimal | None
    pipeline_repair_first: bool = False
    cost_relaxation_allowed: bool = False


def _mean(vals: Sequence[Decimal]) -> Decimal | None:
    return sum(vals, Decimal("0")) / len(vals) if vals else None


def _p90(vals: Sequence[Decimal]) -> Decimal | None:
    if not vals:
        return None
    ordered = sorted(vals)
    rank = -(-SLIPPAGE_PERCENTILE * len(ordered) // 100)
    return ordered[max(1, rank) - 1]


def evaluate_stage2_return(
    entries: Sequence[EntryObservation],
    exits: Sequence[ExitObservation],
    *,
    stage2_assumed_one_way_bps: Decimal,
) -> Stage2ReturnReport:
    _pos("stage2_assumed_one_way_bps", stage2_assumed_one_way_bps)
    entries, exits = list(entries), list(exits)
    if any(not isinstance(o, EntryObservation) for o in entries) or \
            any(not isinstance(o, ExitObservation) for o in exits):
        raise ValueError("observations must be telemetry types")
    days = {o.day for o in entries} | {o.day for o in exits}
    e_slip = [o.live_open_slippage_bps for o in entries]
    x_slip = [o.live_exit_slippage_bps for o in exits]
    sides = tuple(s for s, vals in (("entry", e_slip), ("exit", x_slip))
                  if vals and (_mean(vals) > stage2_assumed_one_way_bps
                               or _p90(vals) > stage2_assumed_one_way_bps))
    board_rate = (Decimal(sum(o.board_exceeded for o in entries)) / len(entries)
                  if entries else None)
    miss_rate = (Decimal(sum(o.outcome == GUARD_MISS for o in entries)) / len(entries)
                 if entries else None)
    shadow = _mean([o.shadow_market_pnl for o in entries if o.shadow_market_pnl is not None])
    filled = _mean([o.filled_pnl for o in entries if o.filled_pnl is not None])
    latency_p90 = _p90([o.latency.total_seconds for o in entries + exits])
    spread = _mean([o.board.effective_spread_bps for o in entries + exits])

    triggered: list[str] = []
    repair_first = False
    if len(entries) < MIN_SIGNALS or len(days) < MIN_TRADING_DAYS:
        verdict = VERDICT_NOT_EVALUATED
    else:
        if sides:
            triggered.append(COND_COST)
        if board_rate is not None and board_rate > BOARD_EXCEEDANCE_RATE_LIMIT:
            triggered.append(COND_BOARD)
        if (miss_rate is not None and miss_rate > GUARD_MISS_RATE_LIMIT) or \
                (shadow is not None and filled is not None and shadow > filled):
            triggered.append(COND_MISS)
        if latency_p90 is not None and latency_p90 > LATENCY_P90_LIMIT_SECONDS and sides:
            triggered.append(COND_LATENCY)
            repair_first = True  # バックテスト変更の前にパイプライン改修
        verdict = VERDICT_RETURN_STAGE2 if triggered else VERDICT_PASS
    return Stage2ReturnReport(
        verdict, tuple(triggered), len(entries), len(exits), len(days),
        _mean(e_slip), _p90(e_slip), _mean(x_slip), _p90(x_slip), sides,
        board_rate, miss_rate, shadow, filled, latency_p90, spread,
        repair_first, False)


def _expected_registry() -> dict:
    return {
        "task": "OT-6",
        "min_signals": MIN_SIGNALS,
        "min_trading_days": MIN_TRADING_DAYS,
        "slippage_percentile": SLIPPAGE_PERCENTILE,
        "board_exceedance_rate_limit": str(BOARD_EXCEEDANCE_RATE_LIMIT),
        "guard_miss_rate_limit": str(GUARD_MISS_RATE_LIMIT),
        "latency_p90_limit_seconds": str(LATENCY_P90_LIMIT_SECONDS),
        "cost_relaxation_allowed": False,
        "conditions": [COND_COST, COND_BOARD, COND_MISS, COND_LATENCY],
    }


def validate_registry(data: Mapping) -> dict:
    expected = _expected_registry()
    for key, value in expected.items():
        if data.get(key) != value:
            raise ValueError(f"registry {key} differs from preregistered constants")
    return dict(data)


def load_registry(path: str | Path | None = None) -> dict:
    p = Path(path) if path is not None else \
        Path(__file__).resolve().parents[2] / "ot6_paper_telemetry_registry.json"
    return validate_registry(json.loads(p.read_text(encoding="utf-8")))
