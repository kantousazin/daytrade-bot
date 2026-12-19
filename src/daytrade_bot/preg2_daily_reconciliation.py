"""Pre-G2 日次照合の純粋コア（フェーズ1）。

PLAN.md Pre-G2「毎営業日17:00に当日16:30公開のJ-Quants公式分足と
自動突合し、5営業日連続でシグナル一致率>=99.5%を確認してからG2の
20営業日カウントを開始する」のうち、取得・スケジューリング・実板配線を
除く判定だけを先行実装する。入力は注入データのみで、実口座・
ネットワーク・壁時計には触れない。

実装選択（PLANに分母の定義が無いため明記）: シグナル一致率は
|リアルタイム ∩ 公式| / |リアルタイム ∪ 公式| とし、欠落と余分な
シグナルの双方を不利に数える。双方0件の日は一致率を捏造せず
not_evaluated として5営業日の合格日には数えない。99.5%判定は
Fraction の厳密比較で行い、浮動小数の丸めで境界を跨がない。
分足の差分（欠落・余分・OHLCV不一致）は診断として常時出すが、
PLANの合否数値はシグナル一致率だけなのでバー差分自体では落とさない。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from fractions import Fraction
from typing import Iterable, Optional, Sequence, Tuple

JST = timezone(timedelta(hours=9))
MATCH_RATE_THRESHOLD = Fraction(199, 200)  # 99.5%
REQUIRED_CONSECUTIVE_DAYS = 5


def _aware_jst(name: str, v: object) -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return v.astimezone(JST)


def _text(name: str, v: object) -> str:
    if not isinstance(v, str) or not v or v != v.strip():
        raise ValueError(f"{name} must be a non-blank string")
    return v


def _bool(name: str, v: object) -> bool:
    if not isinstance(v, bool):
        raise ValueError(f"{name} must be a bool")
    return v


@dataclass(frozen=True)
class SignalKey:
    code: str
    at: datetime
    kind: str

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _text("code", self.code))
        object.__setattr__(self, "kind", _text("kind", self.kind))
        object.__setattr__(self, "at", _aware_jst("at", self.at))


@dataclass(frozen=True)
class BarSnapshot:
    code: str
    start: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int

    def __post_init__(self) -> None:
        object.__setattr__(self, "code", _text("code", self.code))
        object.__setattr__(self, "start", _aware_jst("start", self.start))
        for name in ("open", "high", "low", "close"):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, (Decimal, int)):
                raise ValueError(f"{name} must be a Decimal or int")
            d = Decimal(v)
            if not d.is_finite() or d <= 0:
                raise ValueError(f"{name} must be finite and positive")
            object.__setattr__(self, name, d)
        if isinstance(self.volume, bool) or not isinstance(self.volume, int) or self.volume < 0:
            raise ValueError("volume must be a non-negative int")
        if not (self.low <= min(self.open, self.close) <= max(self.open, self.close) <= self.high):
            raise ValueError("OHLC are inconsistent")


@dataclass(frozen=True)
class DailyReconciliation:
    trade_date: date
    status: str  # pass / fail / not_evaluated
    preflight_ok: bool
    batch_ok: bool
    signal_match_rate: Optional[Fraction]
    matched_signals: int
    missing_signals: Tuple[SignalKey, ...]   # 公式にありリアルタイムに無い
    extra_signals: Tuple[SignalKey, ...]     # リアルタイムにだけある
    missing_bars: Tuple[Tuple[str, datetime], ...]
    extra_bars: Tuple[Tuple[str, datetime], ...]
    differing_bars: Tuple[Tuple[str, datetime], ...]
    reasons: Tuple[str, ...]


@dataclass(frozen=True)
class FiveDayVerdict:
    ready_for_g2_count: bool
    evaluated_dates: Tuple[date, ...]
    reasons: Tuple[str, ...]


def _signal_set(name: str, items: Iterable[SignalKey], day: date) -> set:
    out = set()
    for s in items:
        if not isinstance(s, SignalKey):
            raise ValueError(f"{name} must contain SignalKey")
        if s.at.date() != day:
            raise ValueError(f"{name} contains a signal outside trade_date")
        if s in out:
            raise ValueError(f"{name} contains a duplicate signal")
        out.add(s)
    return out


def _bar_map(name: str, items: Iterable[BarSnapshot], day: date) -> dict:
    out = {}
    for b in items:
        if not isinstance(b, BarSnapshot):
            raise ValueError(f"{name} must contain BarSnapshot")
        if b.start.date() != day:
            raise ValueError(f"{name} contains a bar outside trade_date")
        key = (b.code, b.start)
        if key in out:
            raise ValueError(f"{name} contains a duplicate bar")
        out[key] = b
    return out


def reconcile_day(
    trade_date: date,
    *,
    realtime_signals: Iterable[SignalKey],
    official_signals: Iterable[SignalKey],
    realtime_bars: Iterable[BarSnapshot] = (),
    official_bars: Iterable[BarSnapshot] = (),
    preflight_ok: bool,
    batch_ok: bool,
) -> DailyReconciliation:
    if not isinstance(trade_date, date) or isinstance(trade_date, datetime):
        raise ValueError("trade_date must be a date")
    preflight_ok = _bool("preflight_ok", preflight_ok)
    batch_ok = _bool("batch_ok", batch_ok)
    rt = _signal_set("realtime_signals", realtime_signals, trade_date)
    of = _signal_set("official_signals", official_signals, trade_date)
    rb = _bar_map("realtime_bars", realtime_bars, trade_date)
    ob = _bar_map("official_bars", official_bars, trade_date)
    union = rt | of
    rate = Fraction(len(rt & of), len(union)) if union else None
    reasons = []
    if not preflight_ok:
        reasons.append("preflight_not_ok")
    if not batch_ok:
        reasons.append("reconciliation_batch_not_ok")
    if rate is None:
        reasons.append("no_signals_not_evaluated")
        status = "not_evaluated" if not (set(reasons) - {"no_signals_not_evaluated"}) else "fail"
    elif rate < MATCH_RATE_THRESHOLD:
        reasons.append("signal_match_rate_below_99_5")
        status = "fail"
    else:
        status = "fail" if reasons else "pass"
    sort_sig = lambda xs: tuple(sorted(xs, key=lambda s: (s.at, s.code, s.kind)))
    return DailyReconciliation(
        trade_date=trade_date, status=status, preflight_ok=preflight_ok,
        batch_ok=batch_ok, signal_match_rate=rate, matched_signals=len(rt & of),
        missing_signals=sort_sig(of - rt), extra_signals=sort_sig(rt - of),
        missing_bars=tuple(sorted(set(ob) - set(rb))),
        extra_bars=tuple(sorted(set(rb) - set(ob))),
        differing_bars=tuple(sorted(k for k in set(rb) & set(ob) if rb[k] != ob[k])),
        reasons=tuple(reasons),
    )


def evaluate_five_consecutive_days(
    business_days: Sequence[date],
    results: Sequence[DailyReconciliation],
) -> FiveDayVerdict:
    """明示カレンダーの直近5営業日が全て pass の時だけG2開始可。"""
    days = list(business_days)
    if any(not isinstance(d, date) or isinstance(d, datetime) for d in days):
        raise ValueError("business_days must contain dates")
    if days != sorted(days) or len(set(days)) != len(days):
        raise ValueError("business_days must be strictly increasing")
    by_date = {}
    for r in results:
        if not isinstance(r, DailyReconciliation):
            raise ValueError("results must contain DailyReconciliation")
        if r.trade_date in by_date:
            raise ValueError("duplicate daily result")
        if r.trade_date not in set(days):
            raise ValueError("daily result outside business-day calendar")
        by_date[r.trade_date] = r
    if len(days) < REQUIRED_CONSECUTIVE_DAYS:
        return FiveDayVerdict(False, tuple(days), ("fewer_than_5_business_days",))
    target = days[-REQUIRED_CONSECUTIVE_DAYS:]
    reasons = []
    for d in target:
        r = by_date.get(d)
        if r is None:
            reasons.append(f"{d.isoformat()}:missing_result")
        elif r.status != "pass":
            reasons.append(f"{d.isoformat()}:{r.status}")
    return FiveDayVerdict(not reasons, tuple(target), tuple(reasons))
