"""Paper 運用の日次監査サマリ生成コア。

PLAN「Paper運用20営業日：日次監査サマリ自動生成（理論約定と実板の乖離、
15:23残建玉チェック）」の実行前部分。明示注入された観測だけを集計し、
実口座・実発注・ネットワーク・壁時計には一切接続しない。

規約:
  - 乖離は不利方向を正とする bps。買い: (実板-理論)/理論、売り:
    (理論-実板)/理論。実板参照が欠けた約定がある日は clean にせず
    incomplete とし、欠落件数を明示する。約定0件の日は乖離を
    not_evaluated として値を捏造しない（建玉チェック自体は判定する）。
  - 15:23 チェックは 15:23 台 (JST) のスナップショットだけを証拠とする。
    残建玉は銘柄ごとに、特別気配拘束かつ 15:30 以降スナップショットで
    0株を確認できた場合だけ special_quote_resolved_1530 と区分し、
    それ以外（特別気配でない／引け後も残存／引け後証拠なし）は
    違反側に倒す。G2 の合否自体は本モジュールで宣言しない。
  - 現物ロングのみ: 負の建玉・buy/sell 以外は fail-closed。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from typing import Mapping, Optional, Sequence

JST = timezone(timedelta(hours=9))

VERDICT_CLEAN = "clean"
VERDICT_SPECIAL_QUOTE_RESOLVED = "special_quote_resolved"
VERDICT_INCOMPLETE = "incomplete"
VERDICT_VIOLATION = "violation"

RESIDUAL_SPECIAL_RESOLVED = "special_quote_resolved_1530"
RESIDUAL_SPECIAL_UNRESOLVED = "special_quote_unresolved"
RESIDUAL_SYSTEM_OR_UNKNOWN = "system_or_unknown_residual"
RESIDUAL_NO_CLOSE_EVIDENCE = "no_close_evidence"


def _aware_jst(name: str, v: object) -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return v.astimezone(JST)


def _clean_str(name: str, v: object) -> str:
    if not isinstance(v, str) or not v or v != v.strip():
        raise ValueError(f"{name} must be a non-blank string")
    return v


def _pos_decimal(name: str, v: object) -> Decimal:
    if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
        raise ValueError(f"{name} must be a positive finite Decimal")
    return v


@dataclass(frozen=True)
class PaperFillObservation:
    order_id: str
    symbol: str
    side: str  # "buy" | "sell"
    qty: int
    theoretical_price: Decimal
    board_reference_price: Optional[Decimal]
    at: datetime

    def __post_init__(self) -> None:
        _clean_str("order_id", self.order_id)
        _clean_str("symbol", self.symbol)
        if self.side not in ("buy", "sell"):
            raise ValueError(f"invalid side: {self.side!r}")
        if isinstance(self.qty, bool) or not isinstance(self.qty, int) or self.qty <= 0:
            raise ValueError("qty must be a positive int")
        _pos_decimal("theoretical_price", self.theoretical_price)
        if self.board_reference_price is not None:
            _pos_decimal("board_reference_price", self.board_reference_price)
        _aware_jst("at", self.at)

    @property
    def adverse_bps(self) -> Optional[Decimal]:
        if self.board_reference_price is None:
            return None
        diff = (self.board_reference_price - self.theoretical_price
                if self.side == "buy"
                else self.theoretical_price - self.board_reference_price)
        return diff / self.theoretical_price * Decimal("10000")


@dataclass(frozen=True)
class PositionSnapshot:
    at: datetime
    positions: Mapping[str, int]

    def __post_init__(self) -> None:
        _aware_jst("at", self.at)
        for symbol, qty in self.positions.items():
            _clean_str("symbol", symbol)
            if isinstance(qty, bool) or not isinstance(qty, int) or qty < 0:
                raise ValueError("position qty must be a non-negative int (cash long only)")

    @property
    def nonzero(self) -> dict[str, int]:
        return {s: q for s, q in sorted(self.positions.items()) if q > 0}


@dataclass(frozen=True)
class ResidualFinding:
    symbol: str
    qty_1523: int
    qty_at_close: Optional[int]
    classification: str


@dataclass(frozen=True)
class PaperDailyAudit:
    trading_day: date
    verdict: str
    fill_count: int
    board_missing_count: int
    divergence_status: str  # "evaluated" | "not_evaluated" | "partial"
    mean_adverse_bps: Optional[Decimal]
    max_adverse_bps: Optional[Decimal]
    mean_abs_bps: Optional[Decimal]
    residuals: tuple[ResidualFinding, ...]
    residual_shares_1523: int


def build_paper_daily_audit(
    trading_day: date,
    fills: Sequence[PaperFillObservation],
    snapshot_1523: PositionSnapshot,
    *,
    snapshot_at_close: Optional[PositionSnapshot] = None,
    special_quote_symbols: Sequence[str] = (),
) -> PaperDailyAudit:
    if isinstance(trading_day, datetime) or not isinstance(trading_day, date):
        raise ValueError("trading_day must be a date")
    special = set()
    for s in special_quote_symbols:
        special.add(_clean_str("special_quote_symbol", s))

    t = _aware_jst("snapshot_1523.at", snapshot_1523.at)
    if t.date() != trading_day or not (time(15, 23) <= t.time() < time(15, 24)):
        raise ValueError("snapshot_1523 must be taken in the 15:23 minute JST on trading_day")
    close_positions: Optional[Mapping[str, int]] = None
    if snapshot_at_close is not None:
        c = _aware_jst("snapshot_at_close.at", snapshot_at_close.at)
        if c.date() != trading_day or c.time() < time(15, 30):
            raise ValueError("snapshot_at_close must be at/after 15:30 JST on trading_day")
        close_positions = snapshot_at_close.positions

    seen: set[str] = set()
    bps: list[Decimal] = []
    missing = 0
    for f in fills:
        if f.order_id in seen:
            raise ValueError(f"duplicate order_id: {f.order_id}")
        seen.add(f.order_id)
        if _aware_jst("fill.at", f.at).date() != trading_day:
            raise ValueError(f"fill {f.order_id} is not on trading_day")
        v = f.adverse_bps
        if v is None:
            missing += 1
        else:
            bps.append(v)

    residuals = []
    for symbol, qty in snapshot_1523.nonzero.items():
        close_qty = None if close_positions is None else close_positions.get(symbol, 0)
        if close_qty is None:
            cls = RESIDUAL_NO_CLOSE_EVIDENCE
        elif symbol in special and close_qty == 0:
            cls = RESIDUAL_SPECIAL_RESOLVED
        elif symbol in special:
            cls = RESIDUAL_SPECIAL_UNRESOLVED
        else:
            cls = RESIDUAL_SYSTEM_OR_UNKNOWN
        residuals.append(ResidualFinding(symbol, qty, close_qty, cls))

    if any(r.classification != RESIDUAL_SPECIAL_RESOLVED for r in residuals):
        verdict = VERDICT_VIOLATION
    elif missing:
        verdict = VERDICT_INCOMPLETE
    elif residuals:
        verdict = VERDICT_SPECIAL_QUOTE_RESOLVED
    else:
        verdict = VERDICT_CLEAN

    status = ("not_evaluated" if not fills else
              "partial" if missing else "evaluated")
    return PaperDailyAudit(
        trading_day=trading_day,
        verdict=verdict,
        fill_count=len(fills),
        board_missing_count=missing,
        divergence_status=status,
        mean_adverse_bps=(sum(bps) / len(bps)) if bps else None,
        max_adverse_bps=max(bps) if bps else None,
        mean_abs_bps=(sum(abs(x) for x in bps) / len(bps)) if bps else None,
        residuals=tuple(residuals),
        residual_shares_1523=sum(r.qty_1523 for r in residuals),
    )
