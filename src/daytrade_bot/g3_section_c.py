"""G3 C（本番健全性・G2からの必須継承）と障害規定の純粋判定コア。

PLAN.md G3 C と障害規定のうち、実運用・実観測配線を除く判定だけを
先行実装する。明示された営業日カレンダー全日について日次レコードを
要求し、プロセスクラッシュ／Reconciler不整合／孤児注文／15:23残建玉
（全営業日で0株）／APIレート制限エラー／現物限定違反試行／差金決済
違反試行の各カウンタを見る。

不変条件:
- 致命的障害（Reconciler不整合・孤児注文・15:23残建玉・取引制約違反
  試行＝現物限定／差金決済）は1回でも即時HALT要求として日付と理由を
  返す。非致命的障害（クラッシュ・レート制限エラー）もHALTフラグは
  立てないが運用停止・原因修正要求として日付と理由を返す。
- 障害なし経路: 全営業日が稼働日かつ全カウンタ0の場合だけ合格。
  非稼働日は「残建玉0株（全営業日100%）」の証拠にならないため不合格。
  この経路では G3 A のサンプル数・期間（40営業日・100往復）を再判定
  しない（G3 A 側の責務。境界をここで二重化しない）。
- 障害あり経路: 元の記録だけでは合格しない。①復旧証拠（原因特定・
  コード修正・再発防止テスト追加・ユーザー承認が全て True）が明示
  されていること（欠落は捏造せず不合格理由に残す）②最後の障害日より
  厳密に後で、カレンダー末尾まで連続する稼働・全カウンタ0日だけを
  再開後クリーンランとし、その区間単独で20営業日以上・50往復以上
  ③累積稼働40営業日以上・累積100往復以上、の全てを満たす場合だけ
  合格。障害や非稼働日の前にあったクリーン区間は再利用しない。
- 非稼働日に往復や障害カウンタが計上されたレコードは矛盾として
  ValueError で止める（黙って無視しない）。重複・欠落・カレンダー外の
  日付、bool や負の件数、datetime、空カレンダーも ValueError。
- 特別気配残建玉などの例外は発明しない。残建玉>0 は文言どおり致命的。
- 復旧証拠は最後の障害までの全障害を対象とする1件として扱う
  （障害ごとの証拠突合は呼び出し側の責務）。

境界: 本モジュールは注入データのみの純粋コアで、実口座・ネットワーク・
壁時計・実発注には触れない。実観測の配線とフェーズ2運用はユーザー
承認が必要。MON-1 の DEGRADED 三分岐は別物でここでは実装しない。
現物限定・ブラックリストのロジックは変更しない。G3 A/B・早期撤退の
判定は重複実装しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Iterable, Optional, Tuple

REQUIRED_CLEAN_RUN_DAYS = 20
REQUIRED_CLEAN_RUN_ROUND_TRIPS = 50
REQUIRED_CUMULATIVE_DAYS = 40
REQUIRED_CUMULATIVE_ROUND_TRIPS = 100

# (フィールド名, 理由コード)
FATAL_COUNTERS = (
    ("reconciler_mismatches", "reconciler_mismatch"),
    ("orphan_orders", "orphan_order"),
    ("residual_shares_1523", "residual_position_1523"),
    ("cash_only_violation_attempts", "cash_only_violation_attempt"),
    ("settlement_violation_attempts", "settlement_violation_attempt"),
)
NON_FATAL_COUNTERS = (
    ("process_crashes", "process_crash"),
    ("api_rate_limit_errors", "api_rate_limit_error"),
)
_COUNT_FIELDS = ("round_trips",) + tuple(
    f for f, _ in FATAL_COUNTERS + NON_FATAL_COUNTERS)


def _date(name, value):
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError(f"{name} must be a date")
    return value


def _bool(name, value):
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def _count(name, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


@dataclass(frozen=True)
class G3CDayRecord:
    trade_date: date
    operated: bool
    round_trips: int
    process_crashes: int
    reconciler_mismatches: int
    orphan_orders: int
    residual_shares_1523: int
    api_rate_limit_errors: int
    cash_only_violation_attempts: int
    settlement_violation_attempts: int

    def __post_init__(self):
        _date("trade_date", self.trade_date)
        _bool("operated", self.operated)
        for n in _COUNT_FIELDS:
            _count(n, getattr(self, n))
        if not self.operated and any(getattr(self, n) for n in _COUNT_FIELDS):
            raise ValueError(
                "non-operated day must not record round trips or faults")

    def fatal_reasons(self) -> Tuple[str, ...]:
        return tuple(c for f, c in FATAL_COUNTERS if getattr(self, f))

    def non_fatal_reasons(self) -> Tuple[str, ...]:
        return tuple(c for f, c in NON_FATAL_COUNTERS if getattr(self, f))

    def is_clean(self) -> bool:
        return (self.operated and not self.fatal_reasons()
                and not self.non_fatal_reasons())


@dataclass(frozen=True)
class G3CRecoveryEvidence:
    cause_identified: bool
    code_fixed: bool
    regression_test_added: bool
    user_approved: bool

    def __post_init__(self):
        for n in ("cause_identified", "code_fixed",
                  "regression_test_added", "user_approved"):
            _bool(n, getattr(self, n))

    def missing_reasons(self) -> Tuple[str, ...]:
        out = []
        if not self.cause_identified:
            out.append("recovery_cause_not_identified")
        if not self.code_fixed:
            out.append("recovery_code_not_fixed")
        if not self.regression_test_added:
            out.append("recovery_regression_test_not_added")
        if not self.user_approved:
            out.append("recovery_user_not_approved")
        return tuple(out)


@dataclass(frozen=True)
class G3CFaultDay:
    trade_date: date
    fatal_reasons: Tuple[str, ...]
    non_fatal_reasons: Tuple[str, ...]

    @property
    def halt_required(self) -> bool:
        return bool(self.fatal_reasons)


@dataclass(frozen=True)
class G3SectionCVerdict:
    passed: bool
    reasons: Tuple[str, ...]
    fault_days: Tuple[G3CFaultDay, ...]
    halt_required: bool          # 致命的障害が1回でもあれば True
    halt_dates: Tuple[date, ...]
    stop_required: bool          # 障害（致命・非致命）が1回でもあれば True
    stop_dates: Tuple[date, ...]
    all_reason_codes: Tuple[str, ...]
    last_fault_date: Optional[date]
    non_operated_dates: Tuple[date, ...]
    clean_run_dates: Tuple[date, ...]   # 末尾連続の稼働・全0日
    clean_run_round_trips: int
    cumulative_operating_days: int
    cumulative_round_trips: int


def evaluate_g3_section_c(business_days: Iterable[date],
                          records: Iterable[G3CDayRecord],
                          recovery: Optional[G3CRecoveryEvidence] = None
                          ) -> G3SectionCVerdict:
    days = tuple(business_days)
    if not days:
        raise ValueError("business_days must not be empty")
    for d in days:
        _date("business_days", d)
    if tuple(sorted(set(days))) != days:
        raise ValueError("business_days must be strictly increasing")
    day_set = set(days)
    by = {}
    for r in records:
        if not isinstance(r, G3CDayRecord):
            raise ValueError("records must contain G3CDayRecord")
        if r.trade_date not in day_set:
            raise ValueError("record outside business_days")
        if r.trade_date in by:
            raise ValueError("duplicate record date")
        by[r.trade_date] = r
    if set(by) != day_set:
        raise ValueError("records must cover every business day")
    if recovery is not None and not isinstance(recovery, G3CRecoveryEvidence):
        raise ValueError("recovery must be G3CRecoveryEvidence or None")

    faults = tuple(
        G3CFaultDay(d, by[d].fatal_reasons(), by[d].non_fatal_reasons())
        for d in days if by[d].fatal_reasons() or by[d].non_fatal_reasons())
    halt_dates = tuple(f.trade_date for f in faults if f.halt_required)
    stop_dates = tuple(f.trade_date for f in faults)
    codes = []
    for f in faults:
        for c in f.fatal_reasons + f.non_fatal_reasons:
            if c not in codes:
                codes.append(c)
    non_operated = tuple(d for d in days if not by[d].operated)

    run = []
    for d in reversed(days):
        if not by[d].is_clean():
            break
        run.append(d)
    run = tuple(reversed(run))
    run_trips = sum(by[d].round_trips for d in run)
    cum_days = sum(1 for d in days if by[d].operated)
    cum_trips = sum(by[d].round_trips for d in days)

    reasons = []
    if not faults:
        # 障害なし経路: G3 A のサンプル・期間はここで再判定しない。
        if non_operated:
            reasons.append("non_operated_day_present")
    else:
        if recovery is None:
            reasons.append("recovery_evidence_missing")
        else:
            reasons.extend(recovery.missing_reasons())
        if len(run) < REQUIRED_CLEAN_RUN_DAYS:
            reasons.append("post_recovery_clean_run_below_20_business_days")
        if run_trips < REQUIRED_CLEAN_RUN_ROUND_TRIPS:
            reasons.append("post_recovery_round_trips_below_50")
        if cum_days < REQUIRED_CUMULATIVE_DAYS:
            reasons.append("cumulative_operating_days_below_40")
        if cum_trips < REQUIRED_CUMULATIVE_ROUND_TRIPS:
            reasons.append("cumulative_round_trips_below_100")

    return G3SectionCVerdict(
        passed=not reasons,
        reasons=tuple(reasons),
        fault_days=faults,
        halt_required=bool(halt_dates),
        halt_dates=halt_dates,
        stop_required=bool(stop_dates),
        stop_dates=stop_dates,
        all_reason_codes=tuple(codes),
        last_fault_date=stop_dates[-1] if stop_dates else None,
        non_operated_dates=non_operated,
        clean_run_dates=run,
        clean_run_round_trips=run_trips,
        cumulative_operating_days=cum_days,
        cumulative_round_trips=cum_trips,
    )
