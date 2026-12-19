"""ORB レンジ計測窓とブレイク確定定義 (PLAN.md RW-1 の確定仕様).

  - レンジ窓は行数スライス禁止。初値成立足時刻 t_open (>= 09:00、その銘柄の
    当日最初の実在バー) からの実時間半開区間 [t_open, t_open+W分) の実在バーで算出する。
  - t_end = t_open + W が 11:30 を超える場合は当日エントリー対象外 (None)。
  - ブレイク確定は Close[t] > Range_High の厳密不等号のみ (タッチ・バッファなし)。
    初期レンジ陽線も Range_Close > Range_Open の厳密不等号 (同値は不発火)。
  - RVOL の計測終端はレンジ窓終端 t_end と一致させ、分子 (当日)・分母 (過去日平均)
    とも [09:00, t_end) 累積出来高で算出する。過去日なし・分母0は不発火 (None)。
    通常日 (t_open=09:00) は従来の [09:00, 09:00+W) 累積同士の比と一致する。
  - G1 感度の range_minutes 摂動は max(1, round(W*0.8)) / round(W*1.2)。

標準ライブラリのみ・価格は Decimal。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time, timedelta
from decimal import Decimal
from typing import Iterable, Sequence

from .strategy_orb import MinuteBar

SESSION_OPEN = time(9, 0)
MORNING_CLOSE = time(11, 30)


@dataclass(frozen=True)
class OpeningWindow:
    t_open: datetime
    t_end: datetime
    bars: tuple[MinuteBar, ...]
    high: Decimal
    low: Decimal
    range_open: Decimal        # 窓内最初のバーの open
    range_close: Decimal       # 窓内最後のバーの close
    cumulative_volume: int     # 窓内出来高合計

    @property
    def is_bullish(self) -> bool:
        """初期レンジ陽線 (厳密不等号。同値は陽線としない)。"""
        return self.range_close > self.range_open

    @property
    def width(self) -> Decimal:
        return self.high - self.low


def extract_opening_window(bars: Sequence[MinuteBar],
                           range_minutes: int) -> OpeningWindow | None:
    """[t_open, t_open+range_minutes) の実在バーからレンジ窓を抽出する。

    t_open は 09:00 以降・11:30 以前の最初の実在バー時刻 (当日=その t_open の日付)。
    該当バーが無い・t_end > 11:30・窓が空の場合は None。
    """
    if range_minutes <= 0:
        raise ValueError("range_minutes must be positive")
    ordered = sorted(bars, key=lambda b: b.ts)
    first = next((b for b in ordered
                  if SESSION_OPEN <= b.ts.time() <= MORNING_CLOSE), None)
    if first is None:
        return None
    t_open = first.ts
    t_end = t_open + timedelta(minutes=range_minutes)
    limit = datetime.combine(t_open.date(), MORNING_CLOSE, tzinfo=t_open.tzinfo)
    if t_end > limit:
        return None
    window = tuple(b for b in ordered if t_open <= b.ts < t_end)
    if not window:
        return None
    return OpeningWindow(
        t_open=t_open,
        t_end=t_end,
        bars=window,
        high=max(b.high for b in window),
        low=min(b.low for b in window),
        range_open=window[0].open,
        range_close=window[-1].close,
        cumulative_volume=sum(b.volume for b in window),
    )


def cumulative_volume_until(bars: Iterable[MinuteBar], t_end: datetime, *,
                            day_start: time = SESSION_OPEN) -> int:
    """[day_start, t_end) の出来高合計。

    比較は時刻部 (time-of-day) で行うため、過去日のバー列にも当日の t_end を
    そのまま渡せる (各バーの日付に読み替える)。tz-aware 同士なら t_end の tz へ
    正規化してから比較する。
    """
    end_tod = t_end.time()
    total = 0
    for b in bars:
        ts = b.ts
        if ts.tzinfo is not None and t_end.tzinfo is not None:
            ts = ts.astimezone(t_end.tzinfo)
        if day_start <= ts.time() < end_tod:
            total += b.volume
    return total


def compute_rvol(today_bars: Sequence[MinuteBar],
                 past_days_bars: Sequence[Sequence[MinuteBar]],
                 range_minutes: int,
                 past_volume_scales: Sequence[Decimal | None] | None = None,
                 ) -> Decimal | None:
    """RVOL = 当日 [09:00, t_end) 累積 / 過去日 [09:00, t_end) 累積の平均。

    t_end は当日のレンジ窓終端。窓不成立・過去日なし・分母0は None (不発火)。

    past_volume_scales (R-1追補2): 過去日ごとの分割調整スケール (その過去日の
    翌日〜当日までの AdjFactor 積)。指定された日の累積出来高は scale で割って
    当日株数スケールへ揃える (corporate_action.bridge_daily_rows と同一規約)。
    None の要素・引数自体の未指定はスケール1 (従来挙動)。不正な scale
    (非 Decimal 変換可能・<=0・非有限) や長さ不一致は ValueError (fail-closed)。
    """
    window = extract_opening_window(today_bars, range_minutes)
    if window is None:
        return None
    if not past_days_bars:
        return None
    scales: list[Decimal] = []
    if past_volume_scales is None:
        scales = [Decimal("1")] * len(past_days_bars)
    else:
        if len(past_volume_scales) != len(past_days_bars):
            raise ValueError("past_volume_scales length must match past_days_bars")
        for s in past_volume_scales:
            if s is None:
                scales.append(Decimal("1"))
                continue
            if isinstance(s, bool):
                raise ValueError(f"past volume scale must not be bool: {s!r}")
            try:
                v = s if isinstance(s, Decimal) else Decimal(str(s))
            except Exception as exc:
                raise ValueError(f"past volume scale invalid: {s!r}") from exc
            if not v.is_finite() or v <= 0:
                raise ValueError(f"past volume scale must be positive finite: {s!r}")
            scales.append(v)
    numerator = Decimal(cumulative_volume_until(today_bars, window.t_end))
    past = [Decimal(cumulative_volume_until(day, window.t_end)) / scale
            for day, scale in zip(past_days_bars, scales)]
    denominator = sum(past, Decimal("0")) / Decimal(len(past))
    if denominator == 0:
        return None
    return numerator / denominator


def breakout_fires(window: OpeningWindow, bar: MinuteBar) -> bool:
    """陽線窓かつ Close > Range_High (いずれも厳密不等号。同値は False)。"""
    return window.is_bullish and bar.close > window.high


def perturbed_range_minutes(w: int) -> tuple[int, int, int]:
    """G1 感度の range_minutes 摂動 (下, 中心, 上) = (max(1, round(w*0.8)), w, round(w*1.2))。"""
    if w <= 0:
        raise ValueError("w must be positive")
    return max(1, round(w * 0.8)), w, round(w * 1.2)
