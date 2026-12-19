"""RG-3: Stage2 通過ゲートへのフィルター派生候補用チェック追補。

フィルター派生候補 (RG-2 の NATR14 派生など、フィルター無しベースラインに
対する派生候補) が Stage3 (Locked OOS 開封) へ進むための必須条件を、
Stage2 の時点で機械判定する:

  1. 往復数条件: IS 全域の実績往復数を OOS 期間長へ按分した予想往復数が
     180 往復以上であること (G1 下限 150 への 20% 安全マージン)。
     按分は候補 ID 単位で行い、複数 ID の合算で母数を稼ぐことは禁止する
     (本モジュールは単一の候補 ID 文字列しか受け付けない)。
  2. DSR 条件: 当該候補の試行回数を加算した後の IS 全域 DSR が、
     フィルター無しベースライン候補の DSR を上回ること。

禁止操作 (規律として本モジュールでも構造的に塞ぐ):
  - Locked OOS を削って IS を延ばす操作: 本モジュールは OOS の実データや
    実績を一切受け付けず、期間長 (日数) の按分だけを行う。
  - 往復数不足を見てからの閾値の事後緩和: 閾値 180 はモジュール定数で、
    判定関数の引数では変更できない。
  - 候補 ID 合算: candidate_id は単一文字列のみ (列を渡すと TypeError)。

DSR が未評価 (None) の場合は合格値を捏造せず fail-closed で棄却する。
入力の形式不正 (負数・非有限・空 ID 等) は ValueError / TypeError で拒否する。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from decimal import Decimal
from statistics import NormalDist

from .trial_ledger import EULER_MASCHERONI, TrialLedger

# G1 下限 150 往復への 20% 安全マージン。事後緩和を防ぐため定数固定。
MIN_PREDICTED_OOS_ROUND_TRIPS = 180

REASON_PREDICTED_TRIPS = "predicted_round_trips_below_180"
REASON_DSR_NOT_ABOVE = "dsr_not_above_baseline"
REASON_DSR_NOT_EVALUATED = "dsr_not_evaluated"


def _require_positive_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int: {value!r}")
    if value <= 0:
        raise ValueError(f"{name} must be positive: {value!r}")
    return value


def _require_nonnegative_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"{name} must be an int: {value!r}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0: {value!r}")
    return value


def _to_dsr(value, name: str) -> Decimal | None:
    """DSR 値 (確率) を Decimal へ。None は未評価としてそのまま返す。"""
    if value is None:
        return None
    if isinstance(value, bool):
        raise TypeError(f"{name} must be a finite number in [0, 1]: {value!r}")
    try:
        d = Decimal(str(value)) if isinstance(value, float) else Decimal(value)
    except Exception as exc:
        raise TypeError(f"{name} must be a finite number in [0, 1]: {value!r}") from exc
    if not d.is_finite() or d < 0 or d > 1:
        raise ValueError(f"{name} must be a finite number in [0, 1]: {value!r}")
    return d


def predicted_oos_round_trips(is_round_trips: int, is_period_days: int,
                              oos_period_days: int) -> int:
    """IS 実績往復数を OOS 期間長へ按分した予想往復数 (保守側に切り捨て)。

    按分は is_round_trips * oos_period_days / is_period_days の整数切り捨て。
    端数を切り上げる楽観評価はしない。
    """
    trips = _require_nonnegative_int(is_round_trips, "is_round_trips")
    is_days = _require_positive_int(is_period_days, "is_period_days")
    oos_days = _require_positive_int(oos_period_days, "oos_period_days")
    return (trips * oos_days) // is_days


def dsr_after_trial_addition(ledger: TrialLedger, dataset_digest: str, *,
                             additional_trials: int,
                             observed_sharpe=None,
                             n_observations: int | None = None,
                             skewness=0, kurtosis=3) -> dict:
    """試行回数を additional_trials 件加算した後の DSR を返す。

    計算式は TrialLedger.dsr_summary と同一 (Bailey & López de Prado 近似)
    で、N のみを n_is + additional_trials へ置き換える。Var[SR_IS] は加算前の
    計上済み標本のものを据え置く (新規試行の Sharpe は未観測のため、分散を
    勝手に作らない)。additional_trials=0 では dsr_summary と完全一致する。
    標本不足・分散 0 のときは dsr_summary と同様 not_evaluated を返す。
    台帳へは一切書き込まない (読み取り専用)。
    """
    extra = _require_nonnegative_int(additional_trials, "additional_trials")
    s = ledger.summary(dataset_digest)
    base = {"n_is": s["n_is"], "n_is_after_addition": s["n_is"] + extra,
            "var_sr_is": s["var_sr_is"], "sr_count": s["sr_count"]}

    def not_eval(reason: str) -> dict:
        return {"status": "not_evaluated", "reason": reason, "dsr": None, **base}

    if s["sr_count"] < 2:
        return not_eval(f"need >=2 IS Sharpe samples, got {s['sr_count']}")
    var = Decimal(s["var_sr_is"])
    if var <= 0:
        return not_eval("Var[SR_IS] is 0")
    sharpes = ledger._sharpes(dataset_digest)
    if observed_sharpe is None:
        sr_star = max(sharpes)
    else:
        from .trial_ledger import _to_finite_decimal
        sr_star = _to_finite_decimal(observed_sharpe, "observed_sharpe")
    n = s["n_is"] + extra
    if n < 2:
        return not_eval(f"need N >= 2 after addition, got {n}")
    nd = NormalDist()
    g = EULER_MASCHERONI
    sd = math.sqrt(float(var))
    sr0 = sd * ((1 - g) * nd.inv_cdf(1 - 1 / n) + g * nd.inv_cdf(1 - 1 / (n * math.e)))
    sr = float(sr_star)
    if n_observations is None:
        method = "cross_sectional"
        sigma = sd
    else:
        if (isinstance(n_observations, bool) or not isinstance(n_observations, int)
                or n_observations < 2):
            raise ValueError("n_observations must be an int >= 2")
        g3 = float(Decimal(str(skewness)))
        g4 = float(Decimal(str(kurtosis)))
        inner = 1 - g3 * sr + (g4 - 1) / 4 * sr * sr
        if inner <= 0:
            return not_eval("non-positive variance term in DSR denominator")
        method = "bailey_lopez_de_prado"
        sigma = math.sqrt(inner / (n_observations - 1))
    dsr = nd.cdf((sr - sr0) / sigma)
    return {"status": "evaluated", "method": method, "dsr": repr(dsr),
            "sr_star": str(sr_star), "expected_max_sr": repr(sr0), **base}


@dataclass(frozen=True)
class FilterCandidateGateResult:
    """RG-3 ゲートの判定結果 (候補 ID 単位)。"""
    candidate_id: str
    predicted_round_trips: int
    min_predicted_round_trips: int
    candidate_dsr: Decimal | None
    baseline_dsr: Decimal | None
    reasons: tuple[str, ...]

    @property
    def passed(self) -> bool:
        return not self.reasons

    @property
    def eligible_for_stage3(self) -> bool:
        return self.passed

    def to_dict(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "predicted_round_trips": self.predicted_round_trips,
            "min_predicted_round_trips": self.min_predicted_round_trips,
            "candidate_dsr": None if self.candidate_dsr is None else str(self.candidate_dsr),
            "baseline_dsr": None if self.baseline_dsr is None else str(self.baseline_dsr),
            "passed": self.passed,
            "eligible_for_stage3": self.eligible_for_stage3,
            "reasons": list(self.reasons),
        }


def evaluate_filter_candidate(*, candidate_id: str, is_round_trips: int,
                              is_period_days: int, oos_period_days: int,
                              candidate_dsr_after_addition,
                              baseline_dsr) -> FilterCandidateGateResult:
    """フィルター派生候補の Stage2 通過ゲートを判定する。

    candidate_dsr_after_addition は試行回数加算後の DSR (dsr_after_trial_addition
    等で算出済みの値)、baseline_dsr はフィルター無しベースラインの DSR。
    どちらかが None (未評価) なら fail-closed で棄却する。
    """
    if not isinstance(candidate_id, str):
        raise TypeError(f"candidate_id must be a single str (ID合算は禁止): {candidate_id!r}")
    if not candidate_id.strip() or candidate_id != candidate_id.strip():
        raise ValueError(f"candidate_id must be a non-empty stripped str: {candidate_id!r}")
    predicted = predicted_oos_round_trips(is_round_trips, is_period_days, oos_period_days)
    cand = _to_dsr(candidate_dsr_after_addition, "candidate_dsr_after_addition")
    base = _to_dsr(baseline_dsr, "baseline_dsr")
    reasons: list[str] = []
    if predicted < MIN_PREDICTED_OOS_ROUND_TRIPS:
        reasons.append(REASON_PREDICTED_TRIPS)
    if cand is None or base is None:
        reasons.append(REASON_DSR_NOT_EVALUATED)
    elif cand <= base:
        reasons.append(REASON_DSR_NOT_ABOVE)
    return FilterCandidateGateResult(
        candidate_id=candidate_id,
        predicted_round_trips=predicted,
        min_predicted_round_trips=MIN_PREDICTED_OOS_ROUND_TRIPS,
        candidate_dsr=cand, baseline_dsr=base,
        reasons=tuple(reasons),
    )
