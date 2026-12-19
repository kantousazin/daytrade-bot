"""G3 A（運用期間・サンプル数・偏り防止）の純粋判定コア。

PLAN.md G3 A のうち実運用・実観測配線を除く判定だけを先行実装する。
合格は、実運用40営業日以上、100往復以上、単一銘柄の純利益寄与が
全体純利益の30.0%以下で利益最上位1銘柄を除外しても累積純益>0、
日次純利益の上位3営業日を除外しても累積純益>0、TOPIX前日比
マイナスの営業日が全（実運用）営業日の30.0%以上、の全てを満たす
場合だけとする。部分約定の合算は呼び出し側の責務で、本コアは
1レコードを完結した1往復として数える。無取引の実運用日も日次
純利益0円として上位3営業日の選定母集団に入れる。全体純利益が
正でない場合、寄与率は定義せず合格にもしない。TOPIXの証拠が
欠ける実運用日があれば値を捏造せず不合格理由に残す。明示
カレンダーに記録の無い日は分母を黙って縮めず ValueError で止める。
注入データのみで実口座・ネットワーク・壁時計・実発注には触れない。
現物限定・ブラックリストは変更しない。
"""
from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from fractions import Fraction
from typing import Iterable, Optional, Tuple

REQUIRED_OPERATING_DAYS = 40
REQUIRED_ROUND_TRIPS = 100
MAX_SINGLE_SYMBOL_FRACTION = Decimal("0.30")
EXCLUDED_TOP_DAYS = 3
MIN_TOPIX_DOWN_FRACTION = Fraction(30, 100)


def _date(name, value):
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError(f"{name} must be a date")
    return value


@dataclass(frozen=True)
class G3DayRecord:
    trade_date: date
    operated: bool
    topix_down: Optional[bool]  # TOPIX前日比マイナスか。証拠なしは None

    def __post_init__(self):
        _date("trade_date", self.trade_date)
        if not isinstance(self.operated, bool):
            raise ValueError("operated must be a bool")
        if self.topix_down is not None and not isinstance(self.topix_down, bool):
            raise ValueError("topix_down must be a bool or None")


@dataclass(frozen=True)
class G3RoundTrip:
    trade_date: date
    code: str
    net_pnl_yen: Decimal

    def __post_init__(self):
        _date("trade_date", self.trade_date)
        if not isinstance(self.code, str) or not self.code.strip():
            raise ValueError("code must be a non-empty str")
        if (not isinstance(self.net_pnl_yen, Decimal)
                or not self.net_pnl_yen.is_finite()):
            raise ValueError("net_pnl_yen must be a finite Decimal")


@dataclass(frozen=True)
class G3SectionAVerdict:
    passed: bool
    reasons: Tuple[str, ...]
    operating_days: int
    round_trips: int
    total_net_pnl_yen: Decimal
    top_symbol: Optional[str]
    net_pnl_without_top_symbol_yen: Optional[Decimal]
    excluded_top_days: Tuple[date, ...]
    net_pnl_without_top_3_days_yen: Decimal
    topix_down_days: int


def evaluate_g3_section_a(business_days: Iterable[date],
                          records: Iterable[G3DayRecord],
                          round_trips: Iterable[G3RoundTrip]
                          ) -> G3SectionAVerdict:
    days = tuple(business_days)
    if not days:
        raise ValueError("business_days must not be empty")
    for d in days:
        _date("business_days", d)
    if tuple(sorted(set(days))) != days:
        raise ValueError("business_days must be strictly increasing")
    by = {}
    for r in records:
        if not isinstance(r, G3DayRecord):
            raise ValueError("records must contain G3DayRecord")
        if r.trade_date not in set(days):
            raise ValueError("record outside business_days")
        if r.trade_date in by:
            raise ValueError("duplicate record date")
        by[r.trade_date] = r
    if set(by) != set(days):
        raise ValueError("records must cover every business day")
    operated = tuple(d for d in days if by[d].operated)

    trips = tuple(round_trips)
    for t in trips:
        if not isinstance(t, G3RoundTrip):
            raise ValueError("round_trips must contain G3RoundTrip")
        if t.trade_date not in set(operated):
            raise ValueError("round trip outside operated days")

    total = sum((t.net_pnl_yen for t in trips), Decimal("0"))
    by_code = defaultdict(lambda: Decimal("0"))
    by_day = {d: Decimal("0") for d in operated}
    for t in trips:
        by_code[t.code] += t.net_pnl_yen
        by_day[t.trade_date] += t.net_pnl_yen

    reasons = []
    if len(operated) < REQUIRED_OPERATING_DAYS:
        reasons.append("operating_days_below_40")
    if len(trips) < REQUIRED_ROUND_TRIPS:
        reasons.append("round_trips_below_100")

    top_symbol = None
    without_top = None
    if by_code:
        top_symbol = sorted(by_code, key=lambda c: (-by_code[c], c))[0]
        without_top = total - by_code[top_symbol]
    if total <= 0:
        reasons.append("total_net_profit_not_positive")
    elif by_code[top_symbol] > total * MAX_SINGLE_SYMBOL_FRACTION:
        reasons.append("single_symbol_contribution_above_30_percent")
    if without_top is None or without_top <= 0:
        reasons.append("net_profit_without_top_symbol_not_positive")

    top_days = tuple(sorted(operated, key=lambda d: (-by_day[d], d))
                     [:EXCLUDED_TOP_DAYS])
    without_top_days = total - sum((by_day[d] for d in top_days), Decimal("0"))
    if without_top_days <= 0:
        reasons.append("net_profit_without_top_3_days_not_positive")

    down = sum(1 for d in operated if by[d].topix_down is True)
    if any(by[d].topix_down is None for d in operated):
        reasons.append("topix_down_evidence_missing")
    if not operated or Fraction(down, len(operated)) < MIN_TOPIX_DOWN_FRACTION:
        reasons.append("topix_down_coverage_below_30_percent")

    return G3SectionAVerdict(
        not reasons, tuple(reasons), len(operated), len(trips), total,
        top_symbol, without_top, top_days, without_top_days, down)
