"""ORB (Opening Range Breakout) — 最初の検証戦略。シグナル定義のみの純粋関数。

パラメータは3個以内 (過剰最適化の回避が設計原則):
  1. range_minutes      寄付き後レンジレンジ計測時間 (既定15分)
  2. volume_multiplier  レンジ平均出来高に対するブレイク時の出来高倍率 (既定1.5)
  3. stop_fraction      レンジ幅に対するストップ距離の割合 (既定0.5 = レンジ幅の半分)

I/Oなし。同一入力には同一出力を返す (Backtest / Paper / Live で共用する前提)。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal


@dataclass(frozen=True)
class MinuteBar:
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int


@dataclass(frozen=True)
class OrbParams:
    range_minutes: int = 15
    volume_multiplier: Decimal = Decimal("1.5")
    stop_fraction: Decimal = Decimal("0.5")

    def __post_init__(self) -> None:
        if self.range_minutes <= 0:
            raise ValueError("range_minutes must be positive")
        if self.volume_multiplier <= 0:
            raise ValueError("volume_multiplier must be positive")
        if not (Decimal("0") < self.stop_fraction <= Decimal("1")):
            raise ValueError("stop_fraction must be in (0, 1]")


@dataclass(frozen=True)
class Signal:
    symbol: str
    side: str  # "buy" (ロング) | "sell" (ショート)
    ref_price: Decimal
    stop_price: Decimal
    ts: datetime
    reason: str


def opening_range(bars: list[MinuteBar], params: OrbParams) -> tuple[Decimal, Decimal, Decimal] | None:
    """寄付き (9:00) から range_minutes 分の高値・安値・平均出来高を返す。データ不足なら None。"""
    if not bars:
        return None
    start = bars[0].ts.replace(hour=9, minute=0, second=0, microsecond=0)
    window_end = start + timedelta(minutes=params.range_minutes)
    window = [b for b in bars if start <= b.ts < window_end]
    if len(window) < params.range_minutes:
        return None
    high = max(b.high for b in window)
    low = min(b.low for b in window)
    avg_volume = Decimal(sum(b.volume for b in window)) / Decimal(len(window))
    return high, low, avg_volume


def generate_signal(symbol: str, bars: list[MinuteBar], params: OrbParams = OrbParams()) -> Signal | None:
    """レンジブレイク + 出来高急増で1回だけシグナルを出す。ブレイクがなければ None。"""
    rng = opening_range(bars, params)
    if rng is None:
        return None
    range_high, range_low, avg_volume = rng
    range_width = range_high - range_low
    if range_width <= 0:
        return None
    start = bars[0].ts.replace(hour=9, minute=0, second=0, microsecond=0)
    window_end = start + timedelta(minutes=params.range_minutes)
    for bar in bars:
        if bar.ts < window_end:
            continue
        if Decimal(bar.volume) < avg_volume * params.volume_multiplier:
            continue
        if bar.close > range_high:
            return Signal(
                symbol=symbol, side="buy", ref_price=bar.close,
                stop_price=bar.close - range_width * params.stop_fraction,
                ts=bar.ts, reason="ORB long breakout",
            )
        if bar.close < range_low:
            return Signal(
                symbol=symbol, side="sell", ref_price=bar.close,
                stop_price=bar.close + range_width * params.stop_fraction,
                ts=bar.ts, reason="ORB short breakout",
            )
    return None
