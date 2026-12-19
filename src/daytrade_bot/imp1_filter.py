"""IMP-1 フィルター — 寄付きRVOL＋初期レンジ陽線条件 (PLAN.md IMP-1 本体).

確定仕様 (agy 採用判定・RW-1 正準定義):
  - 初期レンジ陽線は range_window.OpeningWindow.is_bullish
    (Range_Close > Range_Open の厳密不等号。同値は陽線でない)。
  - RVOL は range_window.compute_rvol が正: 当日 [09:00, t_end) 累積出来高 ÷
    過去日 (14〜20営業日を想定) の同窓累積出来高の平均。過去日なし・分母0は
    None で不発火 (fail-closed)。
  - RVOL 閾値は米国の 2.0 倍を移植せず、IS 内で G1 往復数要件と整合する値を
    検証する。本モジュールは閾値を固定しない (呼び出し側が渡す)。

PiT 規約: compute_rvol_map の past_days_bars には、当該営業日より前の日の
バーだけを渡すことが呼び出し側の責任である。本モジュールは日付を検証しない
 (渡された過去日列をそのまま平均する)。

標準ライブラリのみ・価格/比率は Decimal。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Mapping, Sequence

from .range_window import compute_rvol
from .strategy_orb import MinuteBar


def compute_rvol_map(
    today_bars_by_code: Mapping[str, Sequence[MinuteBar]],
    past_days_bars: Sequence[Mapping[str, Sequence[MinuteBar]]],
    range_minutes: int,
    past_day_scales: Sequence[Mapping[str, Decimal]] | None = None,
) -> dict[str, Decimal | None]:
    """銘柄ごとに RVOL を算出する。過去日に無い銘柄は空列扱いで None。

    past_days_bars は過去日ごとの {code: バー列} の列。呼び出し側は当該営業日
    より前の日だけを渡すこと (PiT)。過去日が空なら全銘柄 None。

    past_day_scales (R-1追補2): 過去日ごとの {code: scale} の列。scale は
    「その過去日の翌日〜当日までの AdjFactor 積」であり、呼び出し側が
    corporate_action の規約で供給する。指定された過去日の累積出来高は
    scale で割って当日株数スケールへ揃える。未指定・銘柄欠落はスケール1
    (従来挙動)。不正な scale は ValueError (fail-closed)。
    """
    if past_day_scales is not None and len(past_day_scales) != len(past_days_bars):
        raise ValueError("past_day_scales length must match past_days_bars")
    out: dict[str, Decimal | None] = {}
    for code, today_bars in today_bars_by_code.items():
        past = [day.get(code, ()) for day in past_days_bars]
        scales = None
        if past_day_scales is not None:
            scales = [day.get(code) for day in past_day_scales]
        out[code] = compute_rvol(today_bars, past, range_minutes,
                                 past_volume_scales=scales)
    return out


def imp1_allows(is_bullish: bool, rvol: Decimal | None,
                threshold: Decimal) -> bool:
    """IMP-1 の発火可否。陽線でない / RVOL 欠落 (None) / 閾値未満は全て不許可。

    rvol == threshold は許可する (>= で判定)。threshold <= 0 は ValueError。
    """
    if threshold <= 0:
        raise ValueError("rvol threshold must be positive")
    if not is_bullish:
        return False
    if rvol is None:
        return False
    return rvol >= threshold
