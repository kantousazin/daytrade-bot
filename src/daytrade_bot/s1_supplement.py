"""S-1／K-1／V-1追補 (PLAN.md)。

①Locked OOS 物理 Read-Guard ②Stage1 単元実効件数ふるい ③離散近傍感度
④日中全銘柄均等基準線 (V-1 補助) ⑤バー内指値タッチ約定禁止。

規約: 標準ライブラリのみ・Decimal・fail-closed。現物ロング前提で、実口座／実発注
には一切接続しない (純粋関数のみ)。
"""
from __future__ import annotations

import itertools
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

JST = ZoneInfo("Asia/Tokyo")

# ---------------------------------------------------------------------------
# ① OOS 物理 Read-Guard
# ---------------------------------------------------------------------------

MAX_OOS_TOTAL = 4
MAX_OOS_FAMILY = 2
_STAGES = ("stage1", "stage2", "stage3")


class OosReadBlocked(RuntimeError):
    """Locked OOS 期間の読込要求を遮断した。"""


@dataclass(frozen=True)
class OosUnlock:
    dataset_digest: str
    strategy_family: str
    stage3_explicit: bool
    recorded_in_ledger: bool


def _as_dates(values, name: str) -> list[date]:
    out = []
    for d in values:
        # datetime は date のサブクラスだが日付粒度の照合を曖昧にするので拒否
        if not isinstance(d, date) or isinstance(d, datetime):
            raise ValueError(f"{name} must contain datetime.date only: {d!r}")
        out.append(d)
    return out


def guard_oos_load(requested_dates, *, stage: str, oos_dates,
                   unlock: OosUnlock | None = None,
                   trial_ledger=None) -> tuple[date, ...]:
    """データローダ用の OOS 読込ガード。許可時は要求日をソート済み (重複排除) で返す。

    - stage1/stage2: OOS と1日でも重なれば OosReadBlocked。
    - stage3: unlock が必須。stage3_explicit・recorded_in_ledger が共に True、
      digest/family が非空文字列でなければ遮断。trial_ledger が与えられた場合は
      oos_open_counts で全体 >= MAX_OOS_TOTAL または系統 >= MAX_OOS_FAMILY なら遮断。
    """
    if stage not in _STAGES:
        raise ValueError(f"stage must be one of {_STAGES}: {stage!r}")
    req = _as_dates(requested_dates, "requested_dates")
    oos = set(_as_dates(oos_dates, "oos_dates"))
    result = tuple(sorted(set(req)))
    overlap = sorted(oos.intersection(req))
    if not overlap:
        return result
    if stage != "stage3":
        raise OosReadBlocked(
            f"{stage}: OOS dates requested ({len(overlap)} days, first={overlap[0]})")
    if unlock is None or not isinstance(unlock, OosUnlock):
        raise OosReadBlocked("stage3: OOS read requires an OosUnlock")
    if unlock.stage3_explicit is not True:
        raise OosReadBlocked("stage3: unlock is not explicit")
    if unlock.recorded_in_ledger is not True:
        raise OosReadBlocked("stage3: unseal is not recorded in trial ledger")
    for attr in ("dataset_digest", "strategy_family"):
        v = getattr(unlock, attr)
        if not isinstance(v, str) or not v.strip():
            raise OosReadBlocked(f"stage3: unlock.{attr} must be a non-empty string")
    if trial_ledger is not None:
        total = trial_ledger.oos_open_counts(unlock.dataset_digest)
        family = trial_ledger.oos_open_counts(unlock.dataset_digest,
                                              unlock.strategy_family)
        if total >= MAX_OOS_TOTAL:
            raise OosReadBlocked(
                f"stage3: OOS open limit reached (total {total} >= {MAX_OOS_TOTAL})")
        if family >= MAX_OOS_FAMILY:
            raise OosReadBlocked(
                f"stage3: OOS open limit reached (family {family} >= {MAX_OOS_FAMILY})")
    return result


# ---------------------------------------------------------------------------
# ② Stage1 単元実効件数ふるい
# ---------------------------------------------------------------------------

UNIT_SHARES = 100
REASON_INSUFFICIENT_UNIT_FILLS = "insufficient_effective_unit_fills"


@dataclass(frozen=True)
class UnitFillAssessment:
    candidate_id: str
    effective_fills: int
    minimum_required: int
    passed: bool
    reason: str | None


def assess_stage1_unit_fills(candidate_id: str, fill_quantities, *,
                             minimum_effective_fills: int = 30) -> UnitFillAssessment:
    """Stage1 の単元実効約定件数ふるい。

    前提: fill_quantities は「出来高参加率10%キャップ＋Pmax＋100株単元を全て
    有効化した Stage1 replay 実行結果」の約定株数列であること (キャップ無効の
    結果を渡すとふるいが無意味になる。呼び出し側の責務)。100株以上成立した
    約定を実効約定として数え、最低基準未満なら即棄却する (Stage0 は新設しない)。
    """
    if not isinstance(candidate_id, str) or not candidate_id:
        raise ValueError("candidate_id must be a non-empty string")
    if (not isinstance(minimum_effective_fills, int)
            or isinstance(minimum_effective_fills, bool)
            or minimum_effective_fills <= 0):
        raise ValueError("minimum_effective_fills must be a positive int")
    effective = 0
    for q in fill_quantities:
        if not isinstance(q, int) or isinstance(q, bool):
            raise ValueError(f"fill quantity must be int: {q!r}")
        if q < 0:
            raise ValueError(f"fill quantity must be >= 0: {q}")
        if q % UNIT_SHARES != 0:
            raise ValueError(f"fill quantity must be a multiple of {UNIT_SHARES}: {q}")
        if q >= UNIT_SHARES:
            effective += 1
    passed = effective >= minimum_effective_fills
    return UnitFillAssessment(
        candidate_id=candidate_id,
        effective_fills=effective,
        minimum_required=minimum_effective_fills,
        passed=passed,
        reason=None if passed else REASON_INSUFFICIENT_UNIT_FILLS,
    )


# ---------------------------------------------------------------------------
# ③ 離散近傍感度
# ---------------------------------------------------------------------------

def _pos_int(v, name: str) -> int:
    if not isinstance(v, int) or isinstance(v, bool) or v < 1:
        raise ValueError(f"{name} must be a positive int: {v!r}")
    return v


def discrete_neighborhood(center: int, *, step: int = 1) -> tuple[int, ...]:
    """(center-step, center, center+step) のうち >=1 のものを重複排除・昇順で返す。"""
    _pos_int(center, "center")
    _pos_int(step, "step")
    return tuple(sorted({v for v in (center - step, center, center + step) if v >= 1}))


def expand_discrete_sensitivity(values: Mapping[str, int]) -> tuple[dict, ...]:
    """各離散パラメータの近傍 (step=1) の直積。キー昇順の直積順で決定論的、重複排除。"""
    if not isinstance(values, Mapping) or not values:
        raise ValueError("values must be a non-empty mapping")
    keys = sorted(values)
    for k in keys:
        if not isinstance(k, str) or not k:
            raise ValueError(f"parameter name must be a non-empty string: {k!r}")
    grids = [discrete_neighborhood(values[k]) for k in keys]
    out: list[dict] = []
    seen: set[tuple] = set()
    for combo in itertools.product(*grids):
        if combo in seen:
            continue
        seen.add(combo)
        out.append(dict(zip(keys, combo)))
    return tuple(out)


@dataclass(frozen=True)
class NeighborhoodGate:
    passed: bool
    total: int
    passing: int
    median_net: Decimal | None


def _to_finite_decimal(v, name: str) -> Decimal:
    if isinstance(v, bool):
        raise ValueError(f"{name} must not be bool")
    if isinstance(v, Decimal):
        d = v
    elif isinstance(v, int):
        d = Decimal(v)
    elif isinstance(v, float):
        d = Decimal(repr(v))
    else:
        raise ValueError(f"{name} must be Decimal/int/float: {v!r}")
    if not d.is_finite():
        raise ValueError(f"{name} must be finite: {v!r}")
    return d


def neighborhood_gate(net_by_variant: Sequence[Decimal | int | float]) -> NeighborhoodGate:
    """中心＋近傍のネット成績に対するゲート。

    passed = (net>0 の件数 > 総数/2) かつ 中央値 > 0。
    近傍最良点への事後差し替えは禁止: この関数は評価のみで中心点を差し替えない
    (採用パラメータは事前登録した中心のまま)。空列は捏造せず passed=False・median=None。
    """
    nets = [_to_finite_decimal(v, "net") for v in net_by_variant]
    total = len(nets)
    if total == 0:
        return NeighborhoodGate(passed=False, total=0, passing=0, median_net=None)
    passing = sum(1 for n in nets if n > 0)
    s = sorted(nets)
    mid = total // 2
    median = s[mid] if total % 2 == 1 else (s[mid - 1] + s[mid]) / Decimal(2)
    passed = passing * 2 > total and median > 0
    return NeighborhoodGate(passed=passed, total=total, passing=passing, median_net=median)


# ---------------------------------------------------------------------------
# ④ 日中全銘柄均等基準線 (V-1 補助)
# ---------------------------------------------------------------------------

_EXIT_TIMES = {"E0": time(15, 20), "E4": time(11, 20)}


def _local_time(ts) -> time:
    if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() is None:
        raise ValueError(f"bar ts must be an aware datetime: {ts!r}")
    return ts.astimezone(JST).time()


def intraday_equal_weight_benchmark(days: Iterable, *, exit_variant: str = "E0") -> Decimal | None:
    """同サブユニバース日中全銘柄均等平均 (Open→E0:15:20／E4:11:20) の Gross_Mid_bps。

    各営業日・各銘柄で entry_ref=最初の実在バー open、exit_ref=出口時刻以降の最初の
    実在バー open (無ければ最終バー close)。銘柄ごとのリターンを全銘柄・全日で均等平均し
    bps で返す。使うのは当該銘柄当日のバーのみ (未来参照なし)。対象0件は None。
    決定論的補助基準線であり合否ゲートではない。
    """
    if exit_variant not in _EXIT_TIMES:
        raise ValueError(f"exit_variant must be one of {tuple(_EXIT_TIMES)}: {exit_variant!r}")
    exit_t = _EXIT_TIMES[exit_variant]
    returns: list[Decimal] = []
    for day in days:
        for code in sorted(day.bars_by_code):
            bars = sorted(day.bars_by_code[code], key=lambda b: b.ts)
            if len(bars) < 1:
                continue
            entry = bars[0].open
            if not isinstance(entry, Decimal) or not entry.is_finite() or entry <= 0:
                continue
            exit_ref = None
            for b in bars:
                if _local_time(b.ts) >= exit_t:
                    exit_ref = b.open
                    break
            if exit_ref is None:
                exit_ref = bars[-1].close
            returns.append((exit_ref - entry) / entry)
    if not returns:
        return None
    return sum(returns, Decimal(0)) / Decimal(len(returns)) * Decimal(10000)


# ---------------------------------------------------------------------------
# ⑤ バー内指値タッチ約定禁止
# ---------------------------------------------------------------------------

def limit_fill_price(*, signal_bar_close_confirmed: bool, limit_price, next_bar) -> Decimal | None:
    """指値 (買い) の約定判定。「バー終値確定→次実在バー」でのみ判定する。

    - signal_bar_close_confirmed が False (同一バー内タッチ) → 約定しない (None)。
    - next_bar が None → None。
    - 次バーの low < limit_price (厳密な下抜け貫通) の時のみ limit_price で約定。
      low == limit_price (タッチのみ) / low > limit_price は None。
    limit_price が有限 Decimal > 0 でなければ ValueError (fail-closed)。
    """
    if (not isinstance(limit_price, Decimal) or not limit_price.is_finite()
            or limit_price <= 0):
        raise ValueError(f"limit_price must be a finite Decimal > 0: {limit_price!r}")
    if signal_bar_close_confirmed is not True:
        return None
    if next_bar is None:
        return None
    low = next_bar.low
    if not isinstance(low, Decimal) or not low.is_finite():
        raise ValueError(f"next_bar.low must be a finite Decimal: {low!r}")
    if low < limit_price:
        return limit_price
    return None
