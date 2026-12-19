"""CM-4 — シャドー実測の層別集計と M1・M3 逆照射トリガー精緻化 (フェーズ1)。

規約 (PLAN.md CM-4):
- シャドー計測の集計軸は3軸: 時刻帯別／直前バー値幅別 (50bps 以上=急伸層)／
  決済種別別。各軸で実測片道コストと M3 想定片道コストの平均を集計する。
- 逆照射トリガー: 全体平均が M3 想定を上回った場合に加え、主要エントリー層
  (寄付き15分層・急伸バー層) の実測がその層の M3 想定を上回った場合にも発動し、
  Stage2 再検定 (Pre-G2 差し戻し) を要求する。
- 片方向規約: 実測が想定を下回ってもコスト前提の引き下げ緩和は行わない。
  本モジュールは想定値を書き換える API を持たず、緩和フラグは常に False。
- 観測0件は not_evaluated とし、平均・判定を捏造しない。
- 不正入力 (naive datetime・非有限/負の Decimal・空の決済種別) は ValueError
  で fail-closed。

現物限定・ブラックリストには触れない。実口座接続・実発注のコードは含まない。
診断・判定専用で、売買ゲートへは直接接続しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, time
from decimal import Decimal
from typing import Sequence

SURGE_RANGE_BPS = Decimal("50")

TIME_OPENING = "opening_15m"
TIME_MORNING_CLOSE = "morning_close"
TIME_CLOSE = "close"
TIME_OTHER = "other"

RANGE_SURGE = "surge_ge50bps"
RANGE_NORMAL = "normal_lt50bps"

# 主要エントリー層 (逆照射トリガーの対象)
MAJOR_TIME_LAYER = TIME_OPENING
MAJOR_RANGE_LAYER = RANGE_SURGE

VERDICT_PASS = "pass"
VERDICT_REVERSE = "reverse_irradiation_required"
VERDICT_NOT_EVALUATED = "not_evaluated"


def classify_time_band(at: time) -> str:
    """エントリー時刻の時刻帯ラベル (開始含む・終了含まない)。"""
    if not isinstance(at, time):
        raise ValueError("at must be a time")
    if time(9, 0) <= at < time(9, 15):
        return TIME_OPENING
    if time(11, 15) <= at < time(11, 30):
        return TIME_MORNING_CLOSE
    if time(15, 15) <= at < time(15, 30):
        return TIME_CLOSE
    return TIME_OTHER


def classify_range_band(signal_bar_range_bps: Decimal) -> str:
    if not isinstance(signal_bar_range_bps, Decimal) or not signal_bar_range_bps.is_finite():
        raise ValueError("signal_bar_range_bps must be a finite Decimal")
    if signal_bar_range_bps < 0:
        raise ValueError("signal_bar_range_bps must be >= 0")
    return RANGE_SURGE if signal_bar_range_bps >= SURGE_RANGE_BPS else RANGE_NORMAL


def _check_cost(name: str, v: Decimal) -> None:
    if not isinstance(v, Decimal) or not v.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if v < 0:
        raise ValueError(f"{name} must be >= 0")


@dataclass(frozen=True)
class ShadowObservation:
    """シャドー実測1件 (バー確定→発注到達の実測片道コストと M3 想定)。"""
    observed_at: datetime          # tz-aware 必須
    entry_time: time
    signal_bar_range_bps: Decimal  # 直前 (シグナル) バー値幅
    exit_kind: str                 # 決済種別 (例: STOP_LOSS / FORCED_CLOSE)
    measured_one_way_bps: Decimal
    m3_assumed_one_way_bps: Decimal
    m1_assumed_one_way_bps: Decimal | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.observed_at, datetime) or self.observed_at.tzinfo is None:
            raise ValueError("observed_at must be tz-aware datetime")
        if not isinstance(self.entry_time, time):
            raise ValueError("entry_time must be a time")
        classify_range_band(self.signal_bar_range_bps)
        if not isinstance(self.exit_kind, str) or not self.exit_kind.strip():
            raise ValueError("exit_kind must be a non-empty str")
        _check_cost("measured_one_way_bps", self.measured_one_way_bps)
        _check_cost("m3_assumed_one_way_bps", self.m3_assumed_one_way_bps)
        if self.m1_assumed_one_way_bps is not None:
            _check_cost("m1_assumed_one_way_bps", self.m1_assumed_one_way_bps)

    @property
    def time_band(self) -> str:
        return classify_time_band(self.entry_time)

    @property
    def range_band(self) -> str:
        return classify_range_band(self.signal_bar_range_bps)


@dataclass(frozen=True)
class StratifiedCostRow:
    axis: str            # time_band / range_band / exit_kind / overall
    key: str
    n: int
    mean_measured_bps: Decimal | None
    mean_m3_assumed_bps: Decimal | None
    excess_bps: Decimal | None   # mean_measured - mean_m3 (None は未評価)
    trigger: bool                # この層で逆照射トリガーが発動するか


@dataclass(frozen=True)
class Cm4Report:
    verdict: str
    n: int
    overall: StratifiedCostRow
    time_band_rows: tuple[StratifiedCostRow, ...]
    range_band_rows: tuple[StratifiedCostRow, ...]
    exit_kind_rows: tuple[StratifiedCostRow, ...]
    triggered_layers: tuple[str, ...]  # "axis:key" 形式
    cost_relaxation_allowed: bool = False  # 片方向規約: 常に False


def _row(axis: str, key: str, obs: Sequence[ShadowObservation], *, major: bool) -> StratifiedCostRow:
    if not obs:
        return StratifiedCostRow(axis, key, 0, None, None, None, False)
    n = len(obs)
    mean_meas = sum((o.measured_one_way_bps for o in obs), Decimal("0")) / n
    mean_m3 = sum((o.m3_assumed_one_way_bps for o in obs), Decimal("0")) / n
    excess = mean_meas - mean_m3
    # 全体軸は常に対象。主要層は major 指定時のみ。非主要層は集計のみで発動しない。
    trigger = excess > 0 and (axis == "overall" or major)
    return StratifiedCostRow(axis, key, n, mean_meas, mean_m3, excess, trigger)


def compute_cm4_report(observations: Sequence[ShadowObservation]) -> Cm4Report:
    """3軸層別集計と逆照射発動判定を返す。0件は not_evaluated。"""
    obs = list(observations)
    for o in obs:
        if not isinstance(o, ShadowObservation):
            raise ValueError("observations must be ShadowObservation")
    overall = _row("overall", "all", obs, major=True)

    def grouped(axis: str, keyfn, keys: Sequence[str], major_keys: set[str]):
        rows = []
        for k in keys:
            sub = [o for o in obs if keyfn(o) == k]
            rows.append(_row(axis, k, sub, major=(k in major_keys)))
        return tuple(rows)

    time_rows = grouped("time_band", lambda o: o.time_band,
                        (TIME_OPENING, TIME_MORNING_CLOSE, TIME_CLOSE, TIME_OTHER),
                        {MAJOR_TIME_LAYER})
    range_rows = grouped("range_band", lambda o: o.range_band,
                         (RANGE_SURGE, RANGE_NORMAL), {MAJOR_RANGE_LAYER})
    exit_keys = sorted({o.exit_kind for o in obs})
    exit_rows = grouped("exit_kind", lambda o: o.exit_kind, exit_keys, set())

    triggered = tuple(
        f"{r.axis}:{r.key}"
        for r in (overall, *time_rows, *range_rows, *exit_rows) if r.trigger
    )
    if not obs:
        verdict = VERDICT_NOT_EVALUATED
    elif triggered:
        verdict = VERDICT_REVERSE
    else:
        verdict = VERDICT_PASS
    return Cm4Report(
        verdict=verdict, n=len(obs), overall=overall,
        time_band_rows=time_rows, range_band_rows=range_rows,
        exit_kind_rows=exit_rows, triggered_layers=triggered,
        cost_relaxation_allowed=False,
    )
