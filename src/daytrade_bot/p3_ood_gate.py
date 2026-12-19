"""P-3／P-5追補: 入力特徴量 OOD 事前遮断ゲート＋断面異常時の ENTRY_HALT 自動接続。

規約:
- 特徴量境界は IS 有効分布の 0.1%〜99.9% 分位（nearest-rank）に物理的ハード
  上限を組み合わせ、`feature_bounds.json` として凍結する。凍結後の再計算・
  緩和は本モジュールでは行わない。
- 単一銘柄の検査は fail-closed: 欠落・NaN/Inf・未知特徴量・境界外は全て
  機械的 No-Go（理由コード付き）。分割未調整が疑われる極端な始値ギャップは
  専用理由コードで区別する。
- 断面監視: 同時刻の有効銘柄のうち OOD／BBO異常が 30% 以上、または
  タイムスタンプ停滞が連続3バー続いた場合、配信破損／市場ショックとみなし
  p5 の KillSwitch へ ENTRY_HALT のみ自動接続する。ENTRY_HALT 中も決済系
  注文は p5 の決済優越により通過する（本モジュールは決済を遮断しない）。
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Dict, Mapping, Optional, Sequence, Tuple

from .p5_safety_priority import KillSwitch, OrderKind

FEATURE_RVOL = "rvol"
FEATURE_ORB_RANGE_BPS = "orb_range_bps"
FEATURE_OPEN_GAP_RATE = "open_gap_rate"
FEATURE_VWAP_DEVIATION_RATE = "vwap_deviation_rate"
FEATURE_VOLUME_CHANGE_RATE = "volume_change_rate"

KNOWN_FEATURES = (
    FEATURE_RVOL,
    FEATURE_ORB_RANGE_BPS,
    FEATURE_OPEN_GAP_RATE,
    FEATURE_VWAP_DEVIATION_RATE,
    FEATURE_VOLUME_CHANGE_RATE,
)

# 物理的ハード上限（絶対値）。分布分位より外側の最終防衛線であり、
# これを超える値はデータ破損として扱う。
DEFAULT_HARD_LIMITS: Mapping[str, float] = {
    FEATURE_RVOL: 100.0,
    FEATURE_ORB_RANGE_BPS: 10_000.0,
    FEATURE_OPEN_GAP_RATE: 0.30,
    FEATURE_VWAP_DEVIATION_RATE: 0.50,
    FEATURE_VOLUME_CHANGE_RATE: 100.0,
}

REASON_MISSING_FEATURE = "missing_feature"
REASON_NON_FINITE = "non_finite_feature"
REASON_UNKNOWN_FEATURE = "unknown_feature"
REASON_BELOW_LOWER = "ood_below_lower"
REASON_ABOVE_UPPER = "ood_above_upper"
REASON_HARD_LIMIT = "hard_limit_breach"
REASON_SUSPECTED_UNADJUSTED_GAP = "suspected_unadjusted_split_gap"
REASON_BOARD_ABNORMAL = "board_abnormal"

CROSS_SECTION_RATIO_THRESHOLD = 0.30
STAGNATION_BARS = 3


def _finite(value: object, name: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a real number: {value!r}")
    out = float(value)
    if not math.isfinite(out):
        raise ValueError(f"{name} must be finite: {value!r}")
    return out


def _nearest_rank(sorted_values: Sequence[float], pct: float) -> float:
    # pct は 0..100。nearest-rank（最小ランク1）。浮動小数の丸めでランクが
    # ずれないよう Fraction で厳密に計算する。
    from fractions import Fraction

    exact = Fraction(str(pct)) * len(sorted_values) / 100
    rank = max(1, -(-exact.numerator // exact.denominator))
    return sorted_values[min(rank, len(sorted_values)) - 1]


@dataclass(frozen=True)
class FeatureBound:
    name: str
    lower: float
    upper: float
    hard_limit: float

    def __post_init__(self) -> None:
        if self.name not in KNOWN_FEATURES:
            raise ValueError(f"unknown feature: {self.name!r}")
        lower = _finite(self.lower, "lower")
        upper = _finite(self.upper, "upper")
        hard = _finite(self.hard_limit, "hard_limit")
        if lower > upper:
            raise ValueError("lower must be <= upper")
        if hard <= 0:
            raise ValueError("hard_limit must be positive")
        if lower < -hard or upper > hard:
            raise ValueError("quantile bounds must lie within the hard limit")


@dataclass(frozen=True)
class FeatureBounds:
    bounds: Tuple[FeatureBound, ...]

    def __post_init__(self) -> None:
        names = [b.name for b in self.bounds]
        if len(set(names)) != len(names):
            raise ValueError("duplicate feature bounds")
        if set(names) != set(KNOWN_FEATURES):
            raise ValueError("bounds must cover exactly the known features")

    def bound_for(self, name: str) -> FeatureBound:
        for bound in self.bounds:
            if bound.name == name:
                return bound
        raise ValueError(f"no bound for feature: {name!r}")

    def to_dict(self) -> dict:
        return {
            "schema_version": 1,
            "quantiles": [0.1, 99.9],
            "bounds": {
                b.name: {
                    "lower": b.lower,
                    "upper": b.upper,
                    "hard_limit": b.hard_limit,
                }
                for b in self.bounds
            },
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, object]) -> "FeatureBounds":
        if payload.get("schema_version") != 1:
            raise ValueError("unsupported feature_bounds schema_version")
        raw = payload.get("bounds")
        if not isinstance(raw, Mapping):
            raise ValueError("bounds must be a mapping")
        bounds = []
        for name, entry in raw.items():
            if not isinstance(entry, Mapping):
                raise ValueError("bound entry must be a mapping")
            bounds.append(
                FeatureBound(
                    name=str(name),
                    lower=_finite(entry.get("lower"), "lower"),
                    upper=_finite(entry.get("upper"), "upper"),
                    hard_limit=_finite(entry.get("hard_limit"), "hard_limit"),
                )
            )
        return cls(bounds=tuple(sorted(bounds, key=lambda b: b.name)))


def freeze_feature_bounds(
    samples: Mapping[str, Sequence[float]],
    *,
    hard_limits: Mapping[str, float] = DEFAULT_HARD_LIMITS,
) -> FeatureBounds:
    """IS 有効分布から 0.1%／99.9% 分位境界を凍結する。

    欠落・空・非有限値を含む特徴量は ValueError で fail-closed。
    """
    if set(samples) != set(KNOWN_FEATURES):
        raise ValueError("samples must cover exactly the known features")
    if set(hard_limits) != set(KNOWN_FEATURES):
        raise ValueError("hard_limits must cover exactly the known features")
    bounds = []
    for name in KNOWN_FEATURES:
        values = samples[name]
        if not values:
            raise ValueError(f"no samples for feature: {name}")
        cleaned = sorted(_finite(v, name) for v in values)
        bounds.append(
            FeatureBound(
                name=name,
                lower=_nearest_rank(cleaned, 0.1),
                upper=_nearest_rank(cleaned, 99.9),
                hard_limit=_finite(hard_limits[name], "hard_limit"),
            )
        )
    return FeatureBounds(bounds=tuple(sorted(bounds, key=lambda b: b.name)))


def write_feature_bounds(path: str | Path, bounds: FeatureBounds) -> None:
    """凍結境界を一時ファイル経由で書き、途中終了で切り詰めを残さない。

    直列化を先に済ませ、一時ファイルの中身を fsync してから置換し、
    置換後は親ディレクトリも fsync する (机上テスト状態・分足と同じ規律)。
    失敗時は一時ファイルを片付け、既存の凍結境界はそのまま残す。
    JSON 形式と親ディレクトリを作成しない従来挙動は変えない。
    """
    target = Path(path)
    text = json.dumps(bounds.to_dict(), ensure_ascii=False, indent=2, sort_keys=True)
    tmp = target.with_name(target.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, target)
        dir_fd = os.open(target.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def load_feature_bounds(path: str | Path) -> FeatureBounds:
    payload = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(payload, Mapping):
        raise ValueError("feature_bounds file must contain an object")
    return FeatureBounds.from_dict(payload)


@dataclass(frozen=True)
class FeatureVerdict:
    symbol: str
    ok: bool
    reasons: Tuple[str, ...]
    ood_features: Tuple[str, ...]


def inspect_features(
    symbol: str,
    values: Mapping[str, Optional[float]],
    bounds: FeatureBounds,
    *,
    board_abnormal: bool = False,
) -> FeatureVerdict:
    """単一銘柄の特徴量検査。異常は全て理由コード付き No-Go。"""
    if not symbol:
        raise ValueError("symbol is required")
    reasons: list[str] = []
    ood: list[str] = []
    for name in values:
        if name not in KNOWN_FEATURES:
            reasons.append(REASON_UNKNOWN_FEATURE)
    for name in KNOWN_FEATURES:
        if name not in values or values[name] is None:
            reasons.append(REASON_MISSING_FEATURE)
            ood.append(name)
            continue
        raw = values[name]
        if isinstance(raw, bool) or not isinstance(raw, (int, float)) or not math.isfinite(float(raw)):
            reasons.append(REASON_NON_FINITE)
            ood.append(name)
            continue
        value = float(raw)
        bound = bounds.bound_for(name)
        if abs(value) > bound.hard_limit:
            if name == FEATURE_OPEN_GAP_RATE:
                reasons.append(REASON_SUSPECTED_UNADJUSTED_GAP)
            else:
                reasons.append(REASON_HARD_LIMIT)
            ood.append(name)
        elif value < bound.lower:
            reasons.append(REASON_BELOW_LOWER)
            ood.append(name)
        elif value > bound.upper:
            reasons.append(REASON_ABOVE_UPPER)
            ood.append(name)
    if board_abnormal:
        reasons.append(REASON_BOARD_ABNORMAL)
    # 理由コードは定義順ではなく発生順を保ちつつ重複を除く。
    deduped = tuple(dict.fromkeys(reasons))
    return FeatureVerdict(
        symbol=symbol,
        ok=not deduped,
        reasons=deduped,
        ood_features=tuple(dict.fromkeys(ood)),
    )


@dataclass(frozen=True)
class CrossSectionResult:
    evaluated: bool
    valid_count: int
    abnormal_count: int
    abnormal_ratio: Optional[float]
    stagnation_bars: int
    entry_halt_triggered: bool
    trigger_reasons: Tuple[str, ...]


class CrossSectionMonitor:
    """断面異常（OOD／BBO異常の同時多発・タイムスタンプ停滞）の監視。

    発火時は KillSwitch へ ENTRY_HALT のみ接続する。HARD_STOP は発火しない。
    """

    def __init__(
        self,
        kill_switch: KillSwitch,
        *,
        ratio_threshold: float = CROSS_SECTION_RATIO_THRESHOLD,
        stagnation_bars: int = STAGNATION_BARS,
    ) -> None:
        if not (0.0 < ratio_threshold <= 1.0):
            raise ValueError("ratio_threshold must be in (0, 1]")
        if stagnation_bars < 2:
            raise ValueError("stagnation_bars must be >= 2")
        self._kill_switch = kill_switch
        self._ratio_threshold = ratio_threshold
        self._stagnation_limit = stagnation_bars
        self._last_timestamp: Optional[datetime] = None
        self._stagnation = 0

    @property
    def kill_switch(self) -> KillSwitch:
        return self._kill_switch

    def observe(
        self,
        timestamp: datetime,
        verdicts: Sequence[FeatureVerdict],
    ) -> CrossSectionResult:
        if not isinstance(timestamp, datetime):
            raise ValueError("timestamp must be a datetime")
        if timestamp == self._last_timestamp:
            self._stagnation += 1
        else:
            self._last_timestamp = timestamp
            self._stagnation = 1
        valid = len(verdicts)
        abnormal = sum(1 for v in verdicts if not v.ok)
        ratio = (abnormal / valid) if valid else None
        triggers: list[str] = []
        if ratio is not None and ratio >= self._ratio_threshold:
            triggers.append("cross_section_ood_ratio")
        if self._stagnation >= self._stagnation_limit:
            triggers.append("timestamp_stagnation")
        triggered = bool(triggers)
        if triggered:
            self._kill_switch.entry_halt("+".join(triggers))
        return CrossSectionResult(
            evaluated=valid > 0,
            valid_count=valid,
            abnormal_count=abnormal,
            abnormal_ratio=ratio,
            stagnation_bars=self._stagnation,
            entry_halt_triggered=triggered,
            trigger_reasons=tuple(triggers),
        )


class OodGate:
    """P-3 前段ゲート: 単一銘柄 No-Go 判定＋断面監視の統合窓口。"""

    def __init__(self, bounds: FeatureBounds, kill_switch: Optional[KillSwitch] = None) -> None:
        self._bounds = bounds
        self._kill_switch = kill_switch if kill_switch is not None else KillSwitch()
        self._monitor = CrossSectionMonitor(self._kill_switch)

    @property
    def kill_switch(self) -> KillSwitch:
        return self._kill_switch

    def check_symbol(
        self,
        symbol: str,
        values: Mapping[str, Optional[float]],
        *,
        board_abnormal: bool = False,
    ) -> FeatureVerdict:
        return inspect_features(symbol, values, self._bounds, board_abnormal=board_abnormal)

    def observe_cross_section(
        self, timestamp: datetime, verdicts: Sequence[FeatureVerdict]
    ) -> CrossSectionResult:
        return self._monitor.observe(timestamp, verdicts)

    def entry_allowed(self) -> bool:
        return self._kill_switch.check(OrderKind.NEW_BUY).allowed

    def exit_allowed(self) -> bool:
        # 決済優越: ENTRY_HALT 中も決済系は常時通過する。
        return self._kill_switch.check(OrderKind.EXIT_SELL).allowed
