"""SC-1: alpha_stop (ストップ幅比率) の安定性レポートと Pmax 維持監査。

定義 (コードで固定, ALPHA_STOP_DEFINITION):
  - 実効ストップ幅 width = entry_price - stop_price
  - alpha 比率         = width / entry_price
  entry_price はサイジング時点で使うシグナル/エントリー参照価格 (entry_ref)。

ロック規則:
  - IS は is_train / is_validation の2層だけを参照する。Locked OOS
    (locked_oos) やそれ以外の層・層未定義の日付が1件でも混ざれば ValueError
    (Locked OOS は絶対に参照しない, fail-closed)。
  - alpha_lock = max(p75_train, p75_validation)。両層とも n>=1 のときのみ
    status="locked"。どちらかが空なら not_evaluated で alpha_lock/p_max は None
    (値を捏造しない)。
  - Pmax は replay.lock_sizing_from_is と同じ式
      p_max = min(r_trade / (100 * alpha), C2 / (100 * Npos))
    で直接計算する。lock_sizing_from_is に train+validation を結合した系列を
    渡すと「結合系列の p75」になり本規則 (層別 p75 の max) と異なるため呼ばない。
  - ストレス: IS (train+validation) のうち regime=="down" の観測の p75 を
    stress_alpha とし、同じ式で stress_p_max を出す。0件なら両方 None。

パーセンタイルは nearest-rank 法 (rank = ceil(q*n), 1-indexed) で、
q=0.75 のとき lock_sizing_from_is の p75 と一致する。

標準ライブラリのみ・Decimal のみで計算する。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_CEILING, Decimal
from typing import Iterable, Mapping, Sequence

from .replay import LOT_SIZE, G1MathConfig

ALPHA_STOP_DEFINITION: str = (
    "width = entry_price - stop_price; alpha = width / entry_price; "
    "entry_price = signal/entry reference price used at sizing time"
)

LAYER_TRAIN = "is_train"
LAYER_VALIDATION = "is_validation"
ALLOWED_LAYERS = (LAYER_TRAIN, LAYER_VALIDATION)
_LAYER_SHORT = {LAYER_TRAIN: "train", LAYER_VALIDATION: "validation"}

REGIMES = ("up", "down", "flat", "unknown")

STATUS_LOCKED = "locked"
STATUS_NOT_EVALUATED = "not_evaluated"
STATUS_EVALUATED = "evaluated"

_MONTH_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])$")

_Q50 = Decimal("0.5")
_Q75 = Decimal("0.75")
_Q90 = Decimal("0.9")


# ---------------------------------------------------------------- 検証ヘルパ

def _require_finite_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


def _validate_entry_stop(entry_price: object, stop_price: object) -> tuple[Decimal, Decimal]:
    entry = _require_finite_decimal(entry_price, "entry_price")
    stop = _require_finite_decimal(stop_price, "stop_price")
    if entry <= 0:
        raise ValueError("entry_price must be positive")
    if stop <= 0:
        raise ValueError("stop_price must be positive")
    if stop >= entry:
        raise ValueError("stop_price must be below entry_price (width > 0)")
    return entry, stop


# ---------------------------------------------------------------- 比率

def effective_stop_ratio(entry_price: Decimal, stop_price: Decimal) -> Decimal:
    """alpha 比率 = (entry_price - stop_price) / entry_price。"""
    entry, stop = _validate_entry_stop(entry_price, stop_price)
    return (entry - stop) / entry


@dataclass(frozen=True)
class StopRatioObservation:
    """1シグナル分のストップ幅観測。

    monthly_return は当該月のレジーム代理 (呼び出し側が PiT で用意する月次
    リターン, 例: ユニバース等加重月次リターン)。None はレジーム不明。
    """
    trading_date: date
    entry_price: Decimal
    stop_price: Decimal
    monthly_return: Decimal | None = None

    def __post_init__(self) -> None:
        # datetime は date のサブクラスなので明示的に弾く
        if isinstance(self.trading_date, datetime) or not isinstance(self.trading_date, date):
            raise TypeError("trading_date must be datetime.date (not datetime)")
        _validate_entry_stop(self.entry_price, self.stop_price)
        if self.monthly_return is not None:
            _require_finite_decimal(self.monthly_return, "monthly_return")

    @property
    def ratio(self) -> Decimal:
        return (self.entry_price - self.stop_price) / self.entry_price

    @property
    def regime(self) -> str:
        if self.monthly_return is None:
            return "unknown"
        if self.monthly_return > 0:
            return "up"
        if self.monthly_return < 0:
            return "down"
        return "flat"


# ---------------------------------------------------------------- 分位点

def percentile_nearest_rank(values: Sequence[Decimal], q: Decimal) -> Decimal:
    """nearest-rank 法: 昇順に並べ rank=ceil(q*n) 番目 (1-indexed) を返す。"""
    if not isinstance(q, Decimal) or not q.is_finite():
        raise TypeError("q must be a finite Decimal")
    if not (Decimal(0) < q <= Decimal(1)):
        raise ValueError("q must be in (0, 1]")
    if not values:
        raise ValueError("values must not be empty")
    for v in values:
        _require_finite_decimal(v, "value")
    ordered = sorted(values)
    n = len(ordered)
    rank = int((q * n).to_integral_value(rounding=ROUND_CEILING))
    rank = max(1, min(rank, n))
    return ordered[rank - 1]


@dataclass(frozen=True)
class QuantileSummary:
    n: int
    p50: Decimal | None
    p75: Decimal | None
    p90: Decimal | None


def summarize_ratios(values: Sequence[Decimal]) -> QuantileSummary:
    vals = list(values)
    if not vals:
        return QuantileSummary(n=0, p50=None, p75=None, p90=None)
    return QuantileSummary(
        n=len(vals),
        p50=percentile_nearest_rank(vals, _Q50),
        p75=percentile_nearest_rank(vals, _Q75),
        p90=percentile_nearest_rank(vals, _Q90),
    )


# ---------------------------------------------------------------- Pmax

def pmax_from_alpha(alpha: Decimal, math_cfg: G1MathConfig) -> Decimal:
    """replay.lock_sizing_from_is と同一式: min(R/(100*alpha), C2/(100*Npos))。"""
    _require_finite_decimal(alpha, "alpha")
    if alpha <= 0:
        raise ValueError("alpha must be positive")
    return min(math_cfg.r_trade / (Decimal(LOT_SIZE) * alpha),
               math_cfg.capital_c2 / (Decimal(LOT_SIZE) * math_cfg.max_positions_npos))


# ---------------------------------------------------------------- 安定性レポート

@dataclass(frozen=True)
class AlphaStopReport:
    status: str
    reason: str | None
    overall: QuantileSummary
    train: QuantileSummary
    validation: QuantileSummary
    by_regime: dict[str, QuantileSummary]
    by_layer_regime: dict[str, QuantileSummary]
    alpha_lock: Decimal | None
    p_max: Decimal | None
    stress_alpha: Decimal | None
    stress_p_max: Decimal | None
    definition: str = ALPHA_STOP_DEFINITION


def alpha_stop_stability_report(observations: Iterable[StopRatioObservation],
                                layer_by_date: Mapping[date, str],
                                math_cfg: G1MathConfig) -> AlphaStopReport:
    obs = list(observations)
    for o in obs:
        if not isinstance(o, StopRatioObservation):
            raise TypeError("observations must be StopRatioObservation")
    if not isinstance(math_cfg, G1MathConfig):
        raise TypeError("math_cfg must be G1MathConfig")

    # 層の検証 (Locked OOS 参照は fail-closed で拒否)
    layered: list[tuple[str, StopRatioObservation]] = []
    for o in obs:
        if o.trading_date not in layer_by_date:
            raise ValueError(f"trading_date {o.trading_date} missing from layer_by_date")
        layer = layer_by_date[o.trading_date]
        if layer not in ALLOWED_LAYERS:
            raise ValueError(
                f"trading_date {o.trading_date} maps to layer {layer!r}; "
                "only is_train/is_validation may be referenced (Locked OOS forbidden)")
        layered.append((layer, o))

    train_r = [o.ratio for layer, o in layered if layer == LAYER_TRAIN]
    val_r = [o.ratio for layer, o in layered if layer == LAYER_VALIDATION]
    overall = summarize_ratios([o.ratio for _, o in layered])
    train = summarize_ratios(train_r)
    validation = summarize_ratios(val_r)

    by_regime = {
        rg: summarize_ratios([o.ratio for _, o in layered if o.regime == rg])
        for rg in REGIMES
    }
    by_layer_regime = {
        f"{_LAYER_SHORT[layer]}:{rg}": summarize_ratios(
            [o.ratio for ly, o in layered if ly == layer and o.regime == rg])
        for layer in ALLOWED_LAYERS for rg in REGIMES
    }

    down_r = [o.ratio for _, o in layered if o.regime == "down"]
    stress_alpha = percentile_nearest_rank(down_r, _Q75) if down_r else None
    stress_p_max = pmax_from_alpha(stress_alpha, math_cfg) if stress_alpha is not None else None

    if train.n >= 1 and validation.n >= 1:
        assert train.p75 is not None and validation.p75 is not None
        alpha_lock = max(train.p75, validation.p75)
        p_max = pmax_from_alpha(alpha_lock, math_cfg)
        status, reason = STATUS_LOCKED, None
    else:
        missing = [name for name, s in (("is_train", train), ("is_validation", validation))
                   if s.n == 0]
        alpha_lock = p_max = None
        status = STATUS_NOT_EVALUATED
        reason = "no observations in: " + ", ".join(missing)

    return AlphaStopReport(
        status=status, reason=reason, overall=overall, train=train,
        validation=validation, by_regime=by_regime, by_layer_regime=by_layer_regime,
        alpha_lock=alpha_lock, p_max=p_max, stress_alpha=stress_alpha,
        stress_p_max=stress_p_max,
    )


# ---------------------------------------------------------------- Pmax 維持監査

@dataclass(frozen=True)
class MonthCount:
    month: str
    total: int
    count_pmax: int
    count_stress: int | None


@dataclass(frozen=True)
class PmaxAudit:
    status: str
    per_month: tuple[MonthCount, ...]
    min_count_pmax: int | None
    passes: bool | None
    stress_passes: bool | None


def _coerce_price(v: object) -> Decimal:
    # bool は int のサブクラスなので先に弾く。float は丸め誤差源なので拒否
    if isinstance(v, bool) or isinstance(v, float):
        raise TypeError(f"price must be Decimal or int, got {type(v).__name__}")
    if isinstance(v, int):
        d = Decimal(v)
    elif isinstance(v, Decimal):
        d = v
    else:
        raise TypeError(f"price must be Decimal or int, got {type(v).__name__}")
    if not d.is_finite():
        raise ValueError("price must be finite")
    if d <= 0:
        raise ValueError("price must be positive")
    return d


def _validate_threshold(v: object, name: str) -> Decimal:
    d = _require_finite_decimal(v, name)
    if d <= 0:
        raise ValueError(f"{name} must be positive")
    return d


def audit_pmax_maintenance(prices_by_month: Mapping[str, Sequence[Decimal]],
                           p_max: Decimal,
                           stress_p_max: Decimal | None = None,
                           min_count: int = 20) -> PmaxAudit:
    """月ごとに終値 <= Pmax の銘柄数を数え、全月 min_count 以上なら合格。

    空マッピングは not_evaluated (合格を捏造しない)。
    """
    pm = _validate_threshold(p_max, "p_max")
    spm = _validate_threshold(stress_p_max, "stress_p_max") if stress_p_max is not None else None
    if isinstance(min_count, bool) or not isinstance(min_count, int) or min_count < 0:
        raise ValueError("min_count must be a non-negative int")

    for key in prices_by_month:
        if not isinstance(key, str) or not _MONTH_RE.match(key):
            raise ValueError(f"month key must be 'YYYY-MM', got {key!r}")

    if not prices_by_month:
        return PmaxAudit(status=STATUS_NOT_EVALUATED, per_month=(), min_count_pmax=None,
                         passes=None, stress_passes=None)

    rows: list[MonthCount] = []
    for month in sorted(prices_by_month):
        prices = [_coerce_price(p) for p in prices_by_month[month]]
        rows.append(MonthCount(
            month=month,
            total=len(prices),
            count_pmax=sum(1 for p in prices if p <= pm),
            count_stress=(sum(1 for p in prices if p <= spm) if spm is not None else None),
        ))

    passes = all(r.count_pmax >= min_count for r in rows)
    stress_passes = (all(r.count_stress >= min_count for r in rows)  # type: ignore[operator]
                     if spm is not None else None)
    return PmaxAudit(
        status=STATUS_EVALUATED,
        per_month=tuple(rows),
        min_count_pmax=min(r.count_pmax for r in rows),
        passes=passes,
        stress_passes=stress_passes,
    )
