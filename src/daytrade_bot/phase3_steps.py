"""Phase 3 段階的増資（Step 3-1／3-2／3-3）の純粋判定コア。

PLAN.md Phase 3 のうち、実運用・実観測配線を除く運用枠／リスク上限の
算出と、ステップ前進・ロールバック・HALT の判定だけを実装する。
G3 合格後に段階的に増やし、一括移行は禁止（3-1→3-2→3-3 の1段ずつ）。

不変条件:
- Phase 3 資金 C3 は G3 後にユーザーが決める。本モジュールは C3 を
  呼び出し側の明示入力（正の有限 Decimal）としてだけ受け取り、既定値や
  推奨値を決めない。200株相当額・月次損失上限も呼び出し側が明示する
  （銘柄・株価の選択はしない）。
- G3 未合格の扱い: ``evaluate_phase3_step`` は action="blocked"・理由
  "g3_not_passed" を返し、前進もロールバックも返さない。
  ``phase3_step_limits`` は g3_passed=False なら ValueError（枠を出さない）。
- 運用枠: 3-1 = max(200株相当, C3/4)、3-2 = C3/2、3-3 = C3（厳密な
  Decimal 演算、丸めなし）。
- リスク上限: 3-3 は本則 C3 の 0.5%（1トレード）／1.5%／5%。PLAN は
  1.5%／5% の対象期間を明記していないため、名前は割合で付ける。
  3-2 は1トレードのみ本則の50%（C3 の0.25%）で、1.5%／5% 相当は PLAN
  未規定のため None。Step 3-1 のリスク上限は PLAN 未規定のため全て None
  （捏造しない）。
- 判定の優先順: (a) 致命障害、または月次損失が上限を厳密に超過
  （-monthly_pnl > limit、ちょうどは超過ではない）→ 即 HALT。
  (b) 実測平均往復コストがあり、G3 実測平均 × 許容倍率（3-1:1.3、
  3-2:1.5、ちょうどは以内）を超過 → 前ステップへロールバック（3-2→
  step_3_1、3-1→pre_step_3_1。pre_step_3_1 の枠額は PLAN 未規定のため
  出さない）。サンプル（20営業日・30往復）未達でも適用する。
  (c) それ以外は 20営業日以上・30往復以上・コスト証拠あり倍率以内・
  平均純期待値の証拠あり >0・健全性エラー0 を全て満たす場合だけ前進。
  満たさなければ現ステップに留まり、未達理由を全て記録する（証拠の
  欠落も理由として残し、値は捏造しない）。
- 健全性エラー（非致命）は単独では HALT もロールバックもしない（留まる）。
- G3 平均コスト 0 なら、正の実測コストは全て超過、0 は以内。
- フェイルクローズ: bool・負の件数、Decimal 以外・非有限の金額、
  未知のステップ、往復0なのにコスト／期待値の証拠がある矛盾は ValueError。

境界: 注入データのみの純粋コアで、実口座・ネットワーク・壁時計・
実発注には触れない。C3 の金額決定と Phase 2／3 の運用開始はユーザーの
判断であり、実観測の配線と実発注は対象外。現物限定・ブラックリストの
ロジックは変更しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Tuple

STEP_3_1 = "step_3_1"
STEP_3_2 = "step_3_2"
STEP_3_3 = "step_3_3"
PRE_STEP_3_1 = "pre_step_3_1"  # 3-1 からのロールバック先（枠額は PLAN 未規定）
STEPS = (STEP_3_1, STEP_3_2, STEP_3_3)
EVALUABLE_STEPS = (STEP_3_1, STEP_3_2)

NEXT_STEP = {STEP_3_1: STEP_3_2, STEP_3_2: STEP_3_3}
PREVIOUS_STEP = {STEP_3_1: PRE_STEP_3_1, STEP_3_2: STEP_3_1}
ALLOWED_COST_MULTIPLE = {STEP_3_1: Decimal("1.3"), STEP_3_2: Decimal("1.5")}

MIN_BUSINESS_DAYS = 20
MIN_ROUND_TRIPS = 30

PRINCIPAL_PER_TRADE_RATE = Decimal("0.005")
PRINCIPAL_1_5PCT_RATE = Decimal("0.015")
PRINCIPAL_5PCT_RATE = Decimal("0.05")
STEP_3_2_RISK_FRACTION = Decimal("0.5")


def _count(name, value):
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _decimal(name, value, *, positive=False, non_negative=False):
    if isinstance(value, bool) or not isinstance(value, Decimal) \
            or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


def _flag(name, value):
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


@dataclass(frozen=True)
class Phase3StepLimits:
    step: str
    operating_frame_yen: Decimal
    per_trade_risk_cap_yen: Optional[Decimal]  # 3-1 は PLAN 未規定で None
    principal_cap_1_5pct_yen: Optional[Decimal]  # 3-3 のみ
    principal_cap_5pct_yen: Optional[Decimal]  # 3-3 のみ


def phase3_step_limits(step: str, *, c3_yen: Decimal,
                       two_hundred_share_equiv_yen: Decimal,
                       g3_passed: bool) -> Phase3StepLimits:
    """ステップの運用枠とリスク上限。G3 未合格なら ValueError。"""
    if step not in STEPS:
        raise ValueError(f"unknown step: {step!r}")
    _decimal("c3_yen", c3_yen, positive=True)
    _decimal("two_hundred_share_equiv_yen", two_hundred_share_equiv_yen,
             positive=True)
    if not _flag("g3_passed", g3_passed):
        raise ValueError("g3_not_passed: no Phase 3 step is allowed")
    if step == STEP_3_1:
        return Phase3StepLimits(
            step, max(two_hundred_share_equiv_yen, c3_yen / 4), None, None, None)
    if step == STEP_3_2:
        return Phase3StepLimits(
            step, c3_yen / 2,
            c3_yen * PRINCIPAL_PER_TRADE_RATE * STEP_3_2_RISK_FRACTION,
            None, None)
    return Phase3StepLimits(
        step, c3_yen, c3_yen * PRINCIPAL_PER_TRADE_RATE,
        c3_yen * PRINCIPAL_1_5PCT_RATE, c3_yen * PRINCIPAL_5PCT_RATE)


@dataclass(frozen=True)
class Phase3StepState:
    c3_yen: Decimal
    two_hundred_share_equiv_yen: Decimal
    g3_avg_round_trip_cost_yen: Decimal
    g3_passed: bool
    current_step: str  # step_3_1 / step_3_2 のみ
    business_days: int
    round_trips: int
    measured_avg_round_trip_cost_yen: Optional[Decimal]
    mean_net_expectancy_yen: Optional[Decimal]
    health_errors: int
    fatal_fault: bool
    monthly_pnl_yen: Decimal
    monthly_loss_limit_yen: Decimal

    def __post_init__(self):
        _decimal("c3_yen", self.c3_yen, positive=True)
        _decimal("two_hundred_share_equiv_yen",
                 self.two_hundred_share_equiv_yen, positive=True)
        _decimal("g3_avg_round_trip_cost_yen",
                 self.g3_avg_round_trip_cost_yen, non_negative=True)
        _flag("g3_passed", self.g3_passed)
        if self.current_step not in EVALUABLE_STEPS:
            raise ValueError(f"current_step must be one of {EVALUABLE_STEPS}")
        _count("business_days", self.business_days)
        _count("round_trips", self.round_trips)
        _count("health_errors", self.health_errors)
        _flag("fatal_fault", self.fatal_fault)
        if self.measured_avg_round_trip_cost_yen is not None:
            _decimal("measured_avg_round_trip_cost_yen",
                     self.measured_avg_round_trip_cost_yen, non_negative=True)
        if self.mean_net_expectancy_yen is not None:
            _decimal("mean_net_expectancy_yen", self.mean_net_expectancy_yen)
        _decimal("monthly_pnl_yen", self.monthly_pnl_yen)
        _decimal("monthly_loss_limit_yen", self.monthly_loss_limit_yen,
                 positive=True)
        if self.round_trips == 0 and (
                self.measured_avg_round_trip_cost_yen is not None
                or self.mean_net_expectancy_yen is not None):
            raise ValueError("round_trips=0 with cost/expectancy evidence")


@dataclass(frozen=True)
class Phase3StepVerdict:
    action: str  # blocked / halt / rollback / advance / stay
    current_step: str
    target_step: Optional[str]  # rollback/advance 先、stay は現ステップ
    reasons: Tuple[str, ...]

    @property
    def halted(self) -> bool:
        return self.action == "halt"


def evaluate_phase3_step(state: Phase3StepState) -> Phase3StepVerdict:
    if not isinstance(state, Phase3StepState):
        raise ValueError("state must be a Phase3StepState")
    step = state.current_step
    if not state.g3_passed:
        return Phase3StepVerdict("blocked", step, None, ("g3_not_passed",))

    halt = []
    if state.fatal_fault:
        halt.append("fatal_fault")
    if -state.monthly_pnl_yen > state.monthly_loss_limit_yen:
        halt.append("monthly_loss_limit_exceeded")
    if halt:
        return Phase3StepVerdict("halt", step, None, tuple(halt))

    cost = state.measured_avg_round_trip_cost_yen
    allowed = state.g3_avg_round_trip_cost_yen * ALLOWED_COST_MULTIPLE[step]
    if cost is not None and cost > allowed:
        return Phase3StepVerdict(
            "rollback", step, PREVIOUS_STEP[step],
            ("round_trip_cost_above_allowed_multiple",))

    unmet = []
    if state.business_days < MIN_BUSINESS_DAYS:
        unmet.append("business_days_below_20")
    if state.round_trips < MIN_ROUND_TRIPS:
        unmet.append("round_trips_below_30")
    if cost is None:
        unmet.append("measured_cost_missing")
    if state.mean_net_expectancy_yen is None:
        unmet.append("mean_net_expectancy_missing")
    elif state.mean_net_expectancy_yen <= 0:
        unmet.append("mean_net_expectancy_not_positive")
    if state.health_errors:
        unmet.append("health_errors_present")
    if unmet:
        return Phase3StepVerdict("stay", step, step, tuple(unmet))
    return Phase3StepVerdict("advance", step, NEXT_STEP[step], ())
