"""OT-2: エントリー執行前提 (次実在バーopen SOR成行) の仕様凍結と
欠落バー跨ぎギャップ診断。

仕様凍結 (出典 ~/workspace/daytrade-bot-improve/2026-12-08-order-type.md
論点(a)、agy Carbon High 判定で確定):
  - エントリー執行は「シグナル確定バーの次に実在するバーの open での
    成行約定 (SOR想定)」に固定する。これが OT-1 の既定執行方式
    market_next_real_bar_open_sor のエントリー側の定義である。
  - 検証不能な約定モデルは不採用とする: 指値 (タッチ約定の再現不能)、
    不成 (引け約定の板再現不能)、IOC成行 (部分約定・失効の再現不能)。
    バックテスト前提としてこれらを採用することは構造的に禁止する
    (validate_entry_model が既定モデル以外を全て ValueError で遮断)。
  - 本凍結はパラメータではない: 診断結果を見て執行前提を変える場合は
    OT-1 の執行方式変更規約 (最終候補のみ・事前登録・DSR計上) を経る。

診断 (診断専用・パラメータ変更なし・執行ロジックへ接続しない):
  - 対象は IS データ (OOS未開封) の観測のみ。本モジュールは層を判定
    しないが、呼び出し側は Locked OOS の観測を渡してはならない。
  - 各観測は「シグナルバー (close でシグナル確定) + 同日・同銘柄の実在
    バー列全体」。次実在バーはシグナルバーより後で最初に実在するバー。
  - ギャップ = next_open - signal_close (円)、gap_bps = ギャップ /
    signal_close x 10000。分布は件数・最小/最大・平均・四分位
    (nearest-rank) と符号別件数 (プラス/ゼロ/マイナス) を出す。
  - 「直後1分間の出来高ゼロ欠落発生率」: J-Quants 分足では出来高ゼロ分
    はバー自体が欠落する。期待される次のバー時刻 (expected_next) に
    実在バーが無い観測の割合を missing_next_bar_rate とする。跨ぎ観測
    では欠落した期待バー数 (skipped_expected_bars) の分布も出す。
    セッション境界の期待次バーは東証の立会時間で固定する:
      前場 09:00-11:30 の次は +1分 (11:30 の次は 12:30)、
      後場 12:30-15:24 の次は +1分 (15:24 の次は 15:30)、
      15:30 の次は当日中には無い。
  - 次実在バーが当日中に無い観測は no_next_bar としてギャップ統計の
    分母から分離し、件数を可視化する (黙って捨てない)。
  - 空入力は status="not_evaluated" で比率・統計は None (捏造しない)。

標準ライブラリのみ・Decimal のみで計算する。replay / risk_gate / paper /
strategy_orb / broker_kabu は import しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal
from typing import Iterable, Mapping, Sequence

ENTRY_MODEL_ID = "next_real_bar_open_market_sor"
REJECTED_ENTRY_MODELS: tuple[str, ...] = (
    "limit_touch_fill",
    "limit_unfilled_close_fill",  # 不成
    "ioc_market_partial_fill",
)
STATUS_EVALUATED = "evaluated"
STATUS_NOT_EVALUATED = "not_evaluated"


def registry_as_dict() -> dict:
    return {
        "entry_model": {
            "model_id": ENTRY_MODEL_ID,
            "signal_confirmation": "signal_bar_close",
            "fill_price": "next_real_bar_open",
            "order_type": "market",
            "routing": "sor",
        },
        "rejected_models": list(REJECTED_ENTRY_MODELS),
        "rejection_reason": "unverifiable_fill_model_in_minute_bars",
        "diagnostics": {
            "gap_definition": "next_real_bar_open_minus_signal_bar_close",
            "missing_definition": "no_real_bar_at_expected_next_bar_time",
            "parameter_feedback": False,
            "oos_input_allowed": False,
            "baseline_purpose": "pre_g2_comparison",
        },
    }


def validate_registry(data: Mapping) -> dict:
    """台帳データが凍結仕様と完全一致することを fail-closed で検証する。"""
    if not isinstance(data, Mapping):
        raise ValueError("OT-2 registry must be a mapping")
    expected = registry_as_dict()
    if set(data.keys()) != set(expected.keys()):
        raise ValueError(
            f"OT-2 registry top-level keys mismatch: {sorted(data.keys())} "
            f"!= {sorted(expected.keys())}")
    for key, exp in expected.items():
        if data[key] != exp:
            raise ValueError(f"OT-2 registry mismatch for {key}: {data[key]!r} != {exp!r}")
    return expected


def validate_entry_model(model_id: str) -> str:
    """採用可能なエントリー約定モデルは凍結済みの1種だけであることを検証する。"""
    if not isinstance(model_id, str):
        raise TypeError("model_id must be str")
    if model_id != ENTRY_MODEL_ID:
        raise ValueError(
            f"entry model must be frozen {ENTRY_MODEL_ID!r}, got {model_id!r}; "
            "limit / unfilled-close / IOC fill models are rejected as unverifiable")
    return model_id


def expected_next_bar_time(ts: datetime) -> datetime | None:
    """立会時間内で ts の次に期待されるバー開始時刻を返す (無ければ None)。"""
    if not isinstance(ts, datetime):
        raise TypeError("ts must be datetime")
    t = ts.time()
    day = ts.date()
    def at(h: int, m: int) -> datetime:
        # 実データのバーは tz-aware (JST) のため、入力の tzinfo を保持する
        return datetime.combine(day, dtime(h, m), tzinfo=ts.tzinfo)
    if dtime(9, 0) <= t < dtime(11, 30):
        return ts + timedelta(minutes=1)
    if t == dtime(11, 30):
        return at(12, 30)
    if dtime(12, 30) <= t < dtime(15, 24):
        return ts + timedelta(minutes=1)
    if t == dtime(15, 24):
        return at(15, 30)
    return None  # 15:30 以後は当日中に期待バーなし


def _expected_bar_times_between(start_exclusive: datetime, end_inclusive: datetime) -> int:
    """(start, end] の範囲に期待バー時刻が何本あるかを数える。"""
    count = 0
    cur = expected_next_bar_time(start_exclusive)
    while cur is not None and cur <= end_inclusive:
        count += 1
        if cur == end_inclusive:
            break
        cur = expected_next_bar_time(cur)
    return count


def _require_finite_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


@dataclass(frozen=True)
class BarInput:
    """診断入力の1分バー (呼び出し側が実在バーだけを渡す)。"""
    ts: datetime
    open: Decimal
    close: Decimal
    volume: int

    def __post_init__(self) -> None:
        if not isinstance(self.ts, datetime):
            raise TypeError("ts must be datetime")
        _require_finite_decimal(self.open, "open")
        _require_finite_decimal(self.close, "close")
        if self.open <= 0 or self.close <= 0:
            raise ValueError("open/close must be positive")
        if isinstance(self.volume, bool) or not isinstance(self.volume, int):
            raise TypeError("volume must be int")
        if self.volume < 0:
            raise ValueError("volume must be >= 0")


@dataclass(frozen=True)
class SignalObservation:
    """1シグナル分の観測: シグナルバーの時刻と同日・同銘柄の実在バー列。"""
    code: str
    signal_ts: datetime
    bars: tuple[BarInput, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not self.code:
            raise ValueError("code must be a non-empty str")
        if not isinstance(self.signal_ts, datetime):
            raise TypeError("signal_ts must be datetime")
        bars = tuple(self.bars)
        object.__setattr__(self, "bars", bars)
        if not bars:
            raise ValueError("bars must be non-empty")
        seen: set[datetime] = set()
        prev: datetime | None = None
        day = self.signal_ts.date()
        for b in bars:
            if not isinstance(b, BarInput):
                raise TypeError("bars must be BarInput")
            if b.ts.date() != day:
                raise ValueError("all bars must be on the signal date (no cross-day leak)")
            if b.ts in seen:
                raise ValueError(f"duplicate bar ts: {b.ts!r}")
            if prev is not None and b.ts < prev:
                raise ValueError("bars must be sorted by ts")
            seen.add(b.ts)
            prev = b.ts
        if self.signal_ts not in seen:
            raise ValueError("signal bar must be present in bars")


@dataclass(frozen=True)
class GapStats:
    count: int
    positive_count: int
    zero_count: int
    negative_count: int
    min_gap: Decimal | None
    max_gap: Decimal | None
    mean_gap: Decimal | None
    p25_gap: Decimal | None
    p50_gap: Decimal | None
    p75_gap: Decimal | None
    p90_gap: Decimal | None
    mean_gap_bps: Decimal | None
    p50_gap_bps: Decimal | None
    p90_gap_bps: Decimal | None


@dataclass(frozen=True)
class GapDiagnosticReport:
    status: str
    total_observations: int
    evaluated_count: int
    no_next_bar_count: int
    missing_next_bar_count: int
    missing_next_bar_rate: Decimal | None
    mean_skipped_expected_bars: Decimal | None
    max_skipped_expected_bars: int | None
    gap: GapStats


def _nearest_rank(sorted_values: list[Decimal], pct: int) -> Decimal:
    # nearest-rank: rank = ceil(pct/100 * n), 1-indexed
    n = len(sorted_values)
    rank = -(-pct * n // 100)
    if rank < 1:
        rank = 1
    return sorted_values[rank - 1]


def _stats(values: list[Decimal]) -> tuple[Decimal | None, ...]:
    if not values:
        return (None,) * 7
    s = sorted(values)
    n = len(s)
    return (
        s[0], s[-1], sum(s, Decimal("0")) / Decimal(n),
        _nearest_rank(s, 25), _nearest_rank(s, 50),
        _nearest_rank(s, 75), _nearest_rank(s, 90),
    )


def diagnose_entry_gaps(observations: Iterable[SignalObservation]) -> GapDiagnosticReport:
    """シグナルバーclose→次実在バーopen のギャップ分布と欠落発生率を集計する。

    診断専用: 執行前提・パラメータは一切変更しない (Pre-G2比較用の基準値)。
    """
    obs = list(observations)
    for o in obs:
        if not isinstance(o, SignalObservation):
            raise TypeError("observations must be SignalObservation")
    gaps: list[Decimal] = []
    gaps_bps: list[Decimal] = []
    missing = 0
    skipped_counts: list[int] = []
    no_next = 0
    for o in obs:
        by_ts = {b.ts: b for b in o.bars}
        signal_bar = by_ts[o.signal_ts]
        later = [b for b in o.bars if b.ts > o.signal_ts]
        if not later:
            no_next += 1
            continue
        nxt = later[0]
        gap = nxt.open - signal_bar.close
        gaps.append(gap)
        gaps_bps.append(gap / signal_bar.close * Decimal("10000"))
        expected = expected_next_bar_time(o.signal_ts)
        if expected is None or nxt.ts != expected:
            missing += 1
            if expected is not None:
                skipped = _expected_bar_times_between(o.signal_ts, nxt.ts) - 1
                skipped_counts.append(max(skipped, 0))
            else:
                skipped_counts.append(0)
    evaluated = len(gaps)
    gmin, gmax, gmean, p25, p50, p75, p90 = _stats(gaps)
    _, _, bps_mean, _, bps_p50, _, bps_p90 = _stats(gaps_bps)
    total = len(obs)
    return GapDiagnosticReport(
        status=STATUS_EVALUATED if total else STATUS_NOT_EVALUATED,
        total_observations=total,
        evaluated_count=evaluated,
        no_next_bar_count=no_next,
        missing_next_bar_count=missing,
        missing_next_bar_rate=(
            Decimal(missing) / Decimal(evaluated) if evaluated else None),
        mean_skipped_expected_bars=(
            Decimal(sum(skipped_counts)) / Decimal(len(skipped_counts))
            if skipped_counts else None),
        max_skipped_expected_bars=(max(skipped_counts) if skipped_counts else None),
        gap=GapStats(
            count=evaluated,
            positive_count=sum(1 for g in gaps if g > 0),
            zero_count=sum(1 for g in gaps if g == 0),
            negative_count=sum(1 for g in gaps if g < 0),
            min_gap=gmin, max_gap=gmax, mean_gap=gmean,
            p25_gap=p25, p50_gap=p50, p75_gap=p75, p90_gap=p90,
            mean_gap_bps=bps_mean, p50_gap_bps=bps_p50, p90_gap_bps=bps_p90,
        ),
    )


def report_as_dict(report: GapDiagnosticReport) -> dict:
    """レポートを JSON 記録可能な dict へ変換する (Decimal は文字列化)。"""
    def s(v):
        return None if v is None else str(v)
    return {
        "status": report.status,
        "total_observations": report.total_observations,
        "evaluated_count": report.evaluated_count,
        "no_next_bar_count": report.no_next_bar_count,
        "missing_next_bar_count": report.missing_next_bar_count,
        "missing_next_bar_rate": s(report.missing_next_bar_rate),
        "mean_skipped_expected_bars": s(report.mean_skipped_expected_bars),
        "max_skipped_expected_bars": report.max_skipped_expected_bars,
        "gap": {
            "count": report.gap.count,
            "positive_count": report.gap.positive_count,
            "zero_count": report.gap.zero_count,
            "negative_count": report.gap.negative_count,
            "min_gap": s(report.gap.min_gap),
            "max_gap": s(report.gap.max_gap),
            "mean_gap": s(report.gap.mean_gap),
            "p25_gap": s(report.gap.p25_gap),
            "p50_gap": s(report.gap.p50_gap),
            "p75_gap": s(report.gap.p75_gap),
            "p90_gap": s(report.gap.p90_gap),
            "mean_gap_bps": s(report.gap.mean_gap_bps),
            "p50_gap_bps": s(report.gap.p50_gap_bps),
            "p90_gap_bps": s(report.gap.p90_gap_bps),
        },
    }
