"""G2 チェックリストと障害時リセット規定の純粋判定コア（フェーズ1）。

PLAN.md G2 のうち実運用・実観測配線を除く判定だけを先行実装する。
合格は、明示された営業日カレンダーの末尾まで連続するクリーンランが
20営業日以上・100往復以上で、全日について検証前提一致、クラッシュ／
Reconciler不整合／孤児注文0、15:18新規停止・15:20強制決済正常、
15:23残建玉0株、APIレート制限エラー0、現物限定・差金決済違反試行0、
シグナル一致率99.0%以上、二重発注・発注欠落0を満たす場合だけとする。
過去に合格区間があっても、その後の障害・欠落で末尾の連続稼働が
切れていれば合格にしない（リセット規定）。非稼働日は理由を問わず
連続稼働に数えない実装選択とし、計画休止を異常とは数えないが
20営業日の連続性も水増ししない。一致率の証拠が
無い日（None）は値を捏造せずクリーン日に数えない。特別気配残建玉の
区分明文化は未了のため、本コアはチェックリスト文言どおり残建玉0株を
要求し、例外を発明しない。注入データのみで、実口座・ネットワーク・
壁時計には触れない。現物限定・ブラックリストは変更しない。
"""
from __future__ import annotations
from dataclasses import dataclass
from datetime import date, datetime
from fractions import Fraction
from typing import Iterable, Optional, Tuple

REQUIRED_DAYS = 20
REQUIRED_ROUND_TRIPS = 100
SIGNAL_MATCH_THRESHOLD = Fraction(99, 100)

def _bool(n,v):
    if not isinstance(v,bool): raise ValueError(f"{n} must be a bool")
    return v
def _count(n,v):
    if isinstance(v,bool) or not isinstance(v,int) or v<0: raise ValueError(f"{n} must be a non-negative int")
    return v

@dataclass(frozen=True)
class G2DayRecord:
    trade_date: date
    operated: bool
    prerequisites_match: bool
    round_trips: int
    process_crashes: int
    reconciler_mismatches: int
    orphan_orders: int
    entry_stop_1518_ok: bool
    forced_exit_1520_ok: bool
    residual_shares_1523: int
    api_rate_limit_errors: int
    cash_only_violation_attempts: int
    settlement_violation_attempts: int
    signal_match_rate: Optional[Fraction]
    duplicate_orders: int
    missing_orders: int
    def __post_init__(self):
        if not isinstance(self.trade_date,date) or isinstance(self.trade_date,datetime):
            raise ValueError("trade_date must be a date")
        for n in ("operated","prerequisites_match","entry_stop_1518_ok","forced_exit_1520_ok"):
            _bool(n,getattr(self,n))
        for n in ("round_trips","process_crashes","reconciler_mismatches","orphan_orders",
                  "residual_shares_1523","api_rate_limit_errors","cash_only_violation_attempts",
                  "settlement_violation_attempts","duplicate_orders","missing_orders"):
            _count(n,getattr(self,n))
        r=self.signal_match_rate
        if r is not None and (not isinstance(r,Fraction) or not 0<=r<=1):
            raise ValueError("signal_match_rate must be a Fraction in [0,1] or None")
    def failure_reasons(self) -> Tuple[str,...]:
        out=[]
        if not self.operated: out.append("not_operated")
        if not self.prerequisites_match: out.append("prerequisites_mismatch")
        checks=(("process_crashes","process_crash"),("reconciler_mismatches","reconciler_mismatch"),
          ("orphan_orders","orphan_order"),("residual_shares_1523","residual_position_1523"),
          ("api_rate_limit_errors","api_rate_limit_error"),
          ("cash_only_violation_attempts","cash_only_violation_attempt"),
          ("settlement_violation_attempts","settlement_violation_attempt"),
          ("duplicate_orders","duplicate_order"),("missing_orders","missing_order"))
        for f,code in checks:
            if getattr(self,f): out.append(code)
        if not self.entry_stop_1518_ok: out.append("entry_stop_1518_failed")
        if not self.forced_exit_1520_ok: out.append("forced_exit_1520_failed")
        if self.signal_match_rate is None: out.append("signal_match_not_evaluated")
        elif self.signal_match_rate < SIGNAL_MATCH_THRESHOLD: out.append("signal_match_below_99_percent")
        return tuple(out)

@dataclass(frozen=True)
class G2Verdict:
    passed: bool
    clean_run_dates: Tuple[date,...]
    round_trips: int
    reasons: Tuple[str,...]
    last_break_date: Optional[date]
    last_break_reasons: Tuple[str,...]

def evaluate_g2(business_days: Iterable[date], records: Iterable[G2DayRecord]) -> G2Verdict:
    days=tuple(business_days)
    if not days: raise ValueError("business_days must not be empty")
    if any(not isinstance(d,date) or isinstance(d,datetime) for d in days):
        raise ValueError("business_days must contain dates")
    if tuple(sorted(set(days))) != days:
        raise ValueError("business_days must be strictly increasing")
    by={}
    for r in records:
        if not isinstance(r,G2DayRecord): raise ValueError("records must contain G2DayRecord")
        if r.trade_date not in set(days): raise ValueError("record outside business_days")
        if r.trade_date in by: raise ValueError("duplicate record date")
        by[r.trade_date]=r
    run=[]; break_date=None; break_reasons=()
    for d in reversed(days):
        r=by.get(d)
        reasons=("missing_record",) if r is None else r.failure_reasons()
        if reasons:
            break_date=d; break_reasons=reasons; break
        run.append(d)
    run=tuple(reversed(run)); trips=sum(by[d].round_trips for d in run)
    reasons=[]
    if len(run)<REQUIRED_DAYS: reasons.append("clean_run_below_20_business_days")
    if trips<REQUIRED_ROUND_TRIPS: reasons.append("round_trips_below_100")
    return G2Verdict(not reasons,run,trips,tuple(reasons),break_date,break_reasons)
