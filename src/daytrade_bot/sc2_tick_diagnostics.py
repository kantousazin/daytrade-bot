"""SC-2: 実効ストップ幅のティック数・呼値量子化ノイズ診断。

診断専用モジュール。執行ロジック・ストップ幅・戦略パラメータへは一切
フィードバックしない (config.tick_size の読み取りのみ。replay / risk_gate /
paper / strategy_orb は import しない)。

定義 (コードで固定):
  - 呼値 tick = tick_size(entry_price, is_topix500=観測の区分,
    on_date=trading_date) で PiT 適用する。2027-03-01 以後の日付は
    tick_size が新制度表未登録として ValueError を出す (fail-closed)。
  - 実効ストップ幅 stop_width = entry_price - stop_price。
    stop_price >= entry_price のトレードは拒否せず「<=0 ティック
    (逆転異常)」バケットで数える (異常を隠さないため)。
  - ティック数 exact = 幅 / tick。整数ティック数 = floor(exact) (幅>0)。
    バケットは整数ティック数で <=0 / 1-2 / 3-5 / 6+ に分ける。
  - 呼値丸め誤差率 = exact の小数部 (exact - floor(exact))、幅>0 のみ。
    ストップ価格が呼値グリッドに乗らない度合いを 0<=r<1 で表す。
  - 曖昧トレード比率 = is_ambiguous 件数 / 全件数。同一レポートに併記する。
  - 空入力は status="not_evaluated" とし、比率・平均は None (捏造しない)。

標準ライブラリのみ・Decimal のみで計算する。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_FLOOR, Decimal
from typing import Iterable

from .config import tick_size

BUCKET_LE_ZERO = "<=0"
BUCKET_1_2 = "1-2"
BUCKET_3_5 = "3-5"
BUCKET_6_PLUS = "6+"
BUCKETS = (BUCKET_LE_ZERO, BUCKET_1_2, BUCKET_3_5, BUCKET_6_PLUS)

STATUS_EVALUATED = "evaluated"
STATUS_NOT_EVALUATED = "not_evaluated"


def _require_finite_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


def _bucket_of(integer_ticks: int) -> str:
    if integer_ticks <= 0:
        return BUCKET_LE_ZERO
    if integer_ticks <= 2:
        return BUCKET_1_2
    if integer_ticks <= 5:
        return BUCKET_3_5
    return BUCKET_6_PLUS


@dataclass(frozen=True)
class TickObservation:
    """1トレード分のティック診断観測 (呼び出し側が PiT で用意する)。

    net_pnl は当該トレードの純損益 (円)。is_topix500 は当該営業日時点の
    TOPIX500 構成区分。is_ambiguous は replay の AmbiguityFlag != NONE。
    """
    trading_date: date
    code: str
    entry_price: Decimal
    stop_price: Decimal
    or_width: Decimal
    net_pnl: Decimal
    is_ambiguous: bool = False
    is_topix500: bool = False

    def __post_init__(self) -> None:
        if isinstance(self.trading_date, datetime) or not isinstance(self.trading_date, date):
            raise TypeError("trading_date must be datetime.date (not datetime)")
        if not isinstance(self.code, str) or not self.code:
            raise ValueError("code must be a non-empty str")
        entry = _require_finite_decimal(self.entry_price, "entry_price")
        stop = _require_finite_decimal(self.stop_price, "stop_price")
        _require_finite_decimal(self.or_width, "or_width")
        _require_finite_decimal(self.net_pnl, "net_pnl")
        if entry <= 0:
            raise ValueError("entry_price must be positive")
        if stop <= 0:
            raise ValueError("stop_price must be positive")
        # stop >= entry / or_width <= 0 は逆転異常として集計するため拒否しない
        if not isinstance(self.is_ambiguous, bool) or not isinstance(self.is_topix500, bool):
            raise TypeError("is_ambiguous / is_topix500 must be bool")

    @property
    def stop_width(self) -> Decimal:
        return self.entry_price - self.stop_price

    @property
    def tick(self) -> Decimal:
        return tick_size(self.entry_price, is_topix500=self.is_topix500,
                         on_date=self.trading_date)


@dataclass(frozen=True)
class TradeTickDetail:
    code: str
    trading_date: date
    tick: Decimal
    stop_width: Decimal
    stop_ticks_exact: Decimal
    stop_bucket: str
    stop_rounding_error_rate: Decimal | None
    or_ticks_exact: Decimal
    or_bucket: str
    or_rounding_error_rate: Decimal | None


def _ticks_exact(width: Decimal, tick: Decimal) -> Decimal:
    return width / tick


def _integer_ticks(exact: Decimal) -> int:
    return int(exact.to_integral_value(rounding=ROUND_FLOOR))


def _rounding_error_rate(width: Decimal, exact: Decimal) -> Decimal | None:
    if width <= 0:
        return None
    return exact - Decimal(_integer_ticks(exact))


def detail_of(obs: TickObservation) -> TradeTickDetail:
    tick = obs.tick
    stop_exact = _ticks_exact(obs.stop_width, tick)
    or_exact = _ticks_exact(obs.or_width, tick)
    return TradeTickDetail(
        code=obs.code, trading_date=obs.trading_date, tick=tick,
        stop_width=obs.stop_width,
        stop_ticks_exact=stop_exact,
        stop_bucket=_bucket_of(_integer_ticks(stop_exact)) if obs.stop_width > 0
        else BUCKET_LE_ZERO,
        stop_rounding_error_rate=_rounding_error_rate(obs.stop_width, stop_exact),
        or_ticks_exact=or_exact,
        or_bucket=_bucket_of(_integer_ticks(or_exact)) if obs.or_width > 0
        else BUCKET_LE_ZERO,
        or_rounding_error_rate=_rounding_error_rate(obs.or_width, or_exact),
    )


@dataclass(frozen=True)
class BucketStats:
    bucket: str
    count: int
    share: Decimal | None
    net_pnl: Decimal
    net_pnl_share: Decimal | None


@dataclass(frozen=True)
class TickDiagnosticsReport:
    status: str
    total_count: int
    total_net_pnl: Decimal
    ambiguous_count: int
    ambiguous_ratio: Decimal | None
    stop_distribution: tuple[BucketStats, ...]
    or_distribution: tuple[BucketStats, ...]
    mean_stop_rounding_error_rate: Decimal | None
    mean_or_rounding_error_rate: Decimal | None
    details: tuple[TradeTickDetail, ...]


def _distribution(details: list[TradeTickDetail], observations: list[TickObservation],
                  *, kind: str, total: int, total_net: Decimal) -> tuple[BucketStats, ...]:
    out: list[BucketStats] = []
    for bucket in BUCKETS:
        idx = [i for i, d in enumerate(details)
               if (d.stop_bucket if kind == "stop" else d.or_bucket) == bucket]
        pnl = sum((observations[i].net_pnl for i in idx), Decimal("0"))
        out.append(BucketStats(
            bucket=bucket, count=len(idx),
            share=(Decimal(len(idx)) / Decimal(total)) if total else None,
            net_pnl=pnl,
            net_pnl_share=(pnl / total_net) if total_net != 0 else None,
        ))
    return tuple(out)


def _mean(values: list[Decimal]) -> Decimal | None:
    if not values:
        return None
    return sum(values, Decimal("0")) / Decimal(len(values))


def tick_diagnostics_report(observations: Iterable[TickObservation]) -> TickDiagnosticsReport:
    """ティック数分布・丸め誤差率・曖昧比率を同一レポートに出力する。"""
    obs = list(observations)
    for o in obs:
        if not isinstance(o, TickObservation):
            raise TypeError("observations must be TickObservation")
    details = [detail_of(o) for o in obs]
    total = len(obs)
    total_net = sum((o.net_pnl for o in obs), Decimal("0"))
    ambiguous = sum(1 for o in obs if o.is_ambiguous)
    if total == 0:
        empty = tuple(BucketStats(bucket=b, count=0, share=None,
                                  net_pnl=Decimal("0"), net_pnl_share=None)
                      for b in BUCKETS)
        return TickDiagnosticsReport(
            status=STATUS_NOT_EVALUATED, total_count=0, total_net_pnl=Decimal("0"),
            ambiguous_count=0, ambiguous_ratio=None,
            stop_distribution=empty, or_distribution=empty,
            mean_stop_rounding_error_rate=None, mean_or_rounding_error_rate=None,
            details=(),
        )
    return TickDiagnosticsReport(
        status=STATUS_EVALUATED, total_count=total, total_net_pnl=total_net,
        ambiguous_count=ambiguous,
        ambiguous_ratio=Decimal(ambiguous) / Decimal(total),
        stop_distribution=_distribution(details, obs, kind="stop",
                                        total=total, total_net=total_net),
        or_distribution=_distribution(details, obs, kind="or",
                                      total=total, total_net=total_net),
        mean_stop_rounding_error_rate=_mean(
            [d.stop_rounding_error_rate for d in details
             if d.stop_rounding_error_rate is not None]),
        mean_or_rounding_error_rate=_mean(
            [d.or_rounding_error_rate for d in details
             if d.or_rounding_error_rate is not None]),
        details=tuple(details),
    )
