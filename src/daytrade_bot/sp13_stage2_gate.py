"""SP-13 L2: Stage 2 通過ゲート (単一候補3ゲート) の純粋計算。

裁定: SP-13 技術裁定 (論点1・3・4・6・7 の L2 行・8)。

本モジュールは台帳を読まず・書かず、計算結果を合否コードだけで返す。
SP-10 ラッパーへの配線と台帳記録 (sp11 の 4キー detail) は L3 で扱い、
ここでは扱わない。感度変種・V-1 対照反復の台帳記録 (K-1 記録単位) は
2026-12-17 に確定済み (PLAN.md SP-13 節 18:33 記録、裁定全文
daytrade-bot-sp13-k1-20261217/response.md): 本関数1回の評価につき
sp11.record_stage2_gate_runs が stress_sensitivity 1行・control_repeat 1行
(counted=False、中心試行の試行キー、数値・detail なし) を書き、M3 と
IS全域通常リプレイの専用行は作らない。本モジュール自体は記録しない。

evaluate_stage2_gates(days, *, orb_params, cost_cfg, math_cfg, locked,
                      engine_cfg):
  引数は sp10.run_stage2_with_futility_gate が run_futility_from_days /
  run_stage2 に渡すものと同形 (同じ引数オブジェクトを渡せる)。閾値・
  シード・反復数・層・倍率の上書き口は持たず、既定値も持たない。
  順序:
    1. days は空でない Sequence (str/bytes 不可)・要素は DayInput。
       trading_date は date 型 (datetime 不可)・重複なし・厳密昇順
       (sp6.run_futility_from_days が分割前に課す条件、sp11 と同じ自前検証)。
    2. cost_cfg は CostConfig で cost_multiplier == 1。違えばリプレイ前に
       ValueError (文言に値の repr を出さない)。
    3. split_layers の IS-Train ∪ IS-Validation の日付だけを filter_days で
       取り出し (入力の昇順のまま連続1本)、Locked OOS の DayInput は
       trading_date 以外に触れない。
    4. 通常リプレイ (g1_runner._run_layer_result) を1回、
       g1_runner.run_stage2_sensitivity を1回呼ぶ (SP-16 P3。通常候補は
       sensitivity_variants の最大27変種、NATR 有効時は ORB 27変種 ×
       θ_atr 3水準 = 81変種。いずれも中心の重複を含む)。
    5. 感度: g1_runner.evaluate_stage2_sensitivity(sensitivity,
       sensitivity_base=orb_params) (NATR 時は theta_base=engine_cfg.
       natr_theta を併せて渡す)。過不足・重複・未入力はこの既存判定が
       passed=False にする。IMP-1 有効 (apply_imp1_filter) は感度が
       未定義のため、リプレイ前に ValueError で拒否する。
    6. V-1: UCAP-2 母集合ラッパー
       ucap2_v1_control.run_control_test_within_mother(IS日列,
       通常リプレイのトレード, orb_params, selections_by_date=...) を
       iterations / seed を渡さず (ラッパー・本体の既定のまま) 呼ぶ。
       selections_by_date は通常リプレイ結果の subuniverse_diagnostics
       (そのリプレイが実際に使った日別 SubuniverseSelection) からだけ作り、
       呼び出し側で再計算しない。diagnostics が空・trading_date 重複・
       IS日の日付集合との不一致 (欠落・余分)・selection が
       SubuniverseSelection でない場合は ValueError で即時停止し、V-1 を
       呼ばない (fail-closed)。v1_control.run_control_test を直接は呼ばない
       (置換候補はラッパーが UCAP-1 母集合 new_codes 内に限定する)。
    7. M3: m3_metas_from_replay で M3TradeMeta を作り、
       cost_stress.evaluate_candidate_costs で M3 PF>=1.10 かつ期待値>0 を見る。
    8. 3ゲートを打ち切らず全部評価し、stage2_gate_codes でコードを導く。
  例外は包まずにそのまま上げる。不合格は例外にせず、コードで返す。

stage2_gate_codes(*, sensitivity, control, cost) (純粋関数):
  台帳の正規順 (trial_ledger.STAGE2_GATE_FAILURE_CODES) でコードを並べる。
  - 感度: passed True で合格、False で stage2_sensitivity_pm20_failed。
    感度に not_evaluated コードは無い。未入力・過不足・重複は既存判定が
    False にするため failed になる。evaluate_stage2_sensitivity 以外の
    G1Check (名前・kind 違い) や passed が bool でないものは ValueError。
  - V-1: status=="evaluated" かつ passed True で合格、passed False で
    stage2_v1_control_failed。status=="not_evaluated" (run_control_test が
    返し、ラッパーがそのまま返す3つの場合: 実トレード0件／実績 Gross_Mid が算出不能／有効な対照
    反復0) は stage2_v1_control_not_evaluated。status と passed の組合せが
    run_control_test の戻り値として不整合なもの、iterations_requested が
    既定反復数でないものは ValueError。
  - M3: M3 の round_trips==0 (トレード0件。evaluate_candidate_costs は
    このとき PF・期待値を None にし、ゲートは False) は
    stage2_m3_cost_gate_not_evaluated。round_trips>0 なら passes_m3_gate
    True で合格、False で stage2_m3_cost_gate_failed (PF 未定義・期待値<=0 を
    含む)。0件なのに passes_m3_gate=True 等の不整合は ValueError。
  すべて合格なら ("stage2_gate_ok",) 単独。

m3_metas_from_replay(days_by_date, trades, *, engine_cfg):
  トレード列と同順・同数の M3TradeMeta を返す (裁定 §6 で確定した定義)。
  - シグナルバー: そのトレードの銘柄の、当該営業日 (JST) の実在バーのうち
    ts < entry_time で最後のもの (欠落分は飛ばす。0埋めしない)。
  - 基準価格: シグナルバーの終値 (replay._PendingEntry.entry_ref と同じ
    「シグナルバーの終値」)。signal_bar_range_bps =
    (high - low) / close × 10000。
  - is_topix500: engine_cfg.apply_topix500_ticks が True かつ
    DayInput.topix500_codes に含まれる場合だけ True (engine_cfg=None は
    replay と同じく EngineConfig の既定値として扱う)。
  - シグナルバーが無い・営業日の DayInput が無い・終値が正でない場合は
    ValueError (不整合を棄却コードに偽装しない)。

情報遮断: 戻り値 Stage2GateResult の欄は gate_codes だけ。IS全域 (Validation
を含む) の集計値・トレード明細・ControlReport (distribution / picks)・
感度の G1Check.note (数値を含む) は戻り値・例外文言・ログに出さない。
本モジュールはログを出力しない。

限界:
  - 例外のトレースバックのフレーム局所変数には Validation を含むトレードが
    残りうる (SP-4 MINOR-B と同種)。ログへ流す側でフレーム局所変数を出さない
    こと。
  - V-1 の seed は ControlReport に残らないため、stage2_gate_codes 単体では
    seed の既定値を検証できない (evaluate_stage2_gates は既定値のまま呼ぶ)。
  - 結果は台帳の値からは再判定できない。再現は同じ引数での再実行に限る。
  - 感度は ORB 3パラメータと、NATR 有効時の θ_atr (SP-16 P3) を扱う。
    IMP-1 の RVOL 閾値感度は未定義のまま拒否する (SP-16 裁定)。
  - 素の関数を直接呼ぶことはコードでは防げない。

現物限定・ブラックリストには触れない。実口座接続・実発注のコードは含まない。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

from .config import CostConfig
from .cost_stress import (
    CandidateCostEvaluation, M3TradeMeta, ModelMetrics,
    evaluate_candidate_costs,
)
from .g1_runner import (
    LAYER_TRAIN, LAYER_VALIDATION, G1Check, _run_layer_result,
    evaluate_stage2_sensitivity, filter_days, run_stage2_sensitivity,
    split_layers,
)
from .replay import DayInput, EngineConfig, ReplayTrade
from .subuniverse_selector import SubuniverseSelection
from .trial_ledger import (
    STAGE2_GATE_FAILURE_CODES, STAGE2_GATE_OK, validate_stage2_gate_codes,
)
from .ucap2_v1_control import run_control_test_within_mother
from .v1_control import (
    DEFAULT_ITERATIONS as V1_DEFAULT_ITERATIONS,
    ControlReport,
)

JST = ZoneInfo("Asia/Tokyo")

(CODE_SENSITIVITY_FAILED, CODE_V1_FAILED, CODE_V1_NOT_EVALUATED,
 CODE_M3_FAILED, CODE_M3_NOT_EVALUATED) = STAGE2_GATE_FAILURE_CODES

# evaluate_stage2_sensitivity が返す G1Check の名前 (他の感度判定の流用を拒否する)
_SENSITIVITY_CHECK_NAME = "stage2_parameter_sensitivity_pm20"
# evaluate_candidate_costs の候補キー (戻り値には出ない)
_COST_KEY = "stage2_is_full"
_BPS = Decimal("10000")


@dataclass(frozen=True)
class Stage2GateResult:
    """Stage 2 通過ゲートの結果。欄は合否コード gate_codes だけ。

    数値・ControlReport・トレード・集計値は持たない。構築時に台帳と同じ
    検証 (trial_ledger.validate_stage2_gate_codes) を通す。
    """
    gate_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        if not isinstance(self.gate_codes, tuple):
            raise ValueError("gate_codes must be a tuple")
        validate_stage2_gate_codes(list(self.gate_codes))


# ---------------------------------------------------------------- コード導出

def _sensitivity_passed(sensitivity) -> bool:
    if not isinstance(sensitivity, G1Check):
        raise ValueError("sensitivity must be G1Check")
    if sensitivity.name != _SENSITIVITY_CHECK_NAME or sensitivity.kind != "gate":
        raise ValueError(
            "sensitivity must come from evaluate_stage2_sensitivity")
    if type(sensitivity.passed) is not bool:
        raise ValueError("sensitivity.passed must be bool")
    return sensitivity.passed


def _control_code(control) -> str | None:
    if not isinstance(control, ControlReport):
        raise ValueError("control must be ControlReport")
    if (type(control.iterations_requested) is not int
            or control.iterations_requested != V1_DEFAULT_ITERATIONS):
        raise ValueError(
            "control must be computed with the default V-1 iterations")
    if type(control.iterations_valid) is not int:
        raise ValueError("control.iterations_valid must be int")
    if control.status == "not_evaluated":
        if control.passed is not None or control.iterations_valid != 0:
            raise ValueError(
                "control not_evaluated must have passed=None and no valid "
                "iterations")
        return CODE_V1_NOT_EVALUATED
    if control.status == "evaluated":
        if type(control.passed) is not bool or control.iterations_valid <= 0:
            raise ValueError(
                "control evaluated must have bool passed and valid iterations")
        return None if control.passed else CODE_V1_FAILED
    raise ValueError("control.status must be evaluated or not_evaluated")


def _cost_code(cost) -> str | None:
    if not isinstance(cost, CandidateCostEvaluation):
        raise ValueError("cost must be CandidateCostEvaluation")
    if not isinstance(cost.models, Mapping):
        raise ValueError("cost.models must be a Mapping")
    m3 = cost.models.get("M3")
    if not isinstance(m3, ModelMetrics):
        raise ValueError("cost.models must contain M3 ModelMetrics")
    if type(m3.round_trips) is not int or m3.round_trips < 0:
        raise ValueError("M3 round_trips must be a non-negative int")
    if type(cost.passes_m3_gate) is not bool:
        raise ValueError("cost.passes_m3_gate must be bool")
    if m3.round_trips == 0:
        if cost.passes_m3_gate:
            raise ValueError("M3 gate cannot pass with zero round trips")
        return CODE_M3_NOT_EVALUATED
    return None if cost.passes_m3_gate else CODE_M3_FAILED


def stage2_gate_codes(*, sensitivity: G1Check, control: ControlReport,
                      cost: CandidateCostEvaluation) -> tuple[str, ...]:
    """3ゲートの判定結果から正規順の合否コードを導く (純粋関数)。"""
    # 3つとも先に検証・判定してから並べる (途中で打ち切らない)
    sens_ok = _sensitivity_passed(sensitivity)
    control_code = _control_code(control)
    cost_code = _cost_code(cost)
    codes: list[str] = []
    if not sens_ok:
        codes.append(CODE_SENSITIVITY_FAILED)
    if control_code is not None:
        codes.append(control_code)
    if cost_code is not None:
        codes.append(cost_code)
    if not codes:
        codes.append(STAGE2_GATE_OK)
    out = tuple(codes)
    validate_stage2_gate_codes(list(out))
    return out


# ---------------------------------------------------------------- M3 メタ

def _apply_topix500(engine_cfg) -> bool:
    if engine_cfg is None:
        return EngineConfig().apply_topix500_ticks
    if not isinstance(engine_cfg, EngineConfig):
        raise ValueError("engine_cfg must be EngineConfig or None")
    return engine_cfg.apply_topix500_ticks is True


def _signal_bar(day: DayInput, trade: ReplayTrade):
    entry = trade.entry_time
    if not isinstance(entry, datetime) or entry.tzinfo is None:
        raise ValueError("trade entry_time must be a timezone-aware datetime")
    last = None
    seen: set[datetime] = set()
    for b in day.bars_by_code.get(trade.code, ()):
        if b.ts.tzinfo is None or b.ts.tzinfo.utcoffset(b.ts) is None:
            raise ValueError("bar ts must be timezone-aware")
        # replay と同じく当該営業日 (JST) 以外のバーは実在バーとして扱わない
        if b.ts.astimezone(JST).date() != day.trading_date:
            continue
        # replay と同じく同一 ts の重複バーは拒否する (どちらを採るか決まらない)
        if b.ts in seen:
            raise ValueError("duplicate bar ts in signal bar search")
        seen.add(b.ts)
        if b.ts >= entry:
            continue
        if last is None or b.ts > last.ts:
            last = b
    return last


def m3_metas_from_replay(days_by_date: Mapping[date, DayInput],
                         trades: Sequence[ReplayTrade], *,
                         engine_cfg) -> tuple[M3TradeMeta, ...]:
    """トレード列と同順・同数の M3TradeMeta を作る (docstring 参照)。"""
    if not isinstance(days_by_date, Mapping):
        raise ValueError("days_by_date must be a Mapping")
    apply_topix = _apply_topix500(engine_cfg)
    metas: list[M3TradeMeta] = []
    for t in trades:
        if not isinstance(t, ReplayTrade):
            raise ValueError("trades must be ReplayTrade")
        day = days_by_date.get(t.trading_date)
        if not isinstance(day, DayInput) or day.trading_date != t.trading_date:
            raise ValueError("no DayInput for trade trading_date")
        bar = _signal_bar(day, t)
        if bar is None:
            raise ValueError("no signal bar before trade entry_time")
        base = bar.close
        if not isinstance(base, Decimal) or not base.is_finite() or base <= 0:
            raise ValueError("signal bar close must be a finite positive Decimal")
        range_bps = (bar.high - bar.low) / base * _BPS
        metas.append(M3TradeMeta(
            signal_bar_range_bps=range_bps,
            is_topix500=apply_topix and t.code in day.topix500_codes))
    return tuple(metas)


# ---------------------------------------------------------------- 本体

def _validate_days(days) -> list[date]:
    # sp6.run_futility_from_days が分割前に課す条件 (空でない・date 型で
    # datetime 不可・重複なし・厳密昇順) と同じ。sp3._validate_days は src 内
    # の import 先が制限されているため、sp11 と同じく自前で検証する。
    if (not isinstance(days, Sequence) or isinstance(days, (str, bytes))
            or not days):
        raise ValueError("days must be a non-empty sequence")
    if not all(isinstance(d, DayInput) for d in days):
        raise ValueError("days must contain only DayInput")
    dates = [d.trading_date for d in days]
    if any(not isinstance(d, date) or isinstance(d, datetime) for d in dates):
        raise ValueError("trading_date must be date (not datetime)")
    if any(not a < b for a, b in zip(dates, dates[1:])):
        raise ValueError("trading_date must be unique and strictly ascending")
    return dates


def _selections_from_diagnostics(result, is_dates) -> dict:
    """通常リプレイが実際に使った日別 selection を IS日と過不足なく取り出す。

    再計算はしない (selection の出所は result.subuniverse_diagnostics だけ)。
    空・重複・IS日との不一致・型違いは ValueError (V-1 の前に停止する)。
    文言には日付・数値を出さない。
    """
    diagnostics = getattr(result, "subuniverse_diagnostics", None)
    if diagnostics is None or len(diagnostics) == 0:
        raise ValueError(
            "replay result has no subuniverse_diagnostics for V-1 control")
    selections: dict[date, SubuniverseSelection] = {}
    for diag in diagnostics:
        trading_date = diag.trading_date
        if trading_date in selections:
            raise ValueError(
                "duplicate trading_date in subuniverse_diagnostics")
        if type(diag.selection) is not SubuniverseSelection:
            raise ValueError(
                "subuniverse_diagnostics selection must be "
                "SubuniverseSelection")
        selections[trading_date] = diag.selection
    if set(selections) != set(is_dates):
        raise ValueError(
            "subuniverse_diagnostics dates must match the IS days exactly")
    return selections


def evaluate_stage2_gates(days: Sequence[DayInput], *, orb_params, cost_cfg,
                          math_cfg, locked, engine_cfg) -> Stage2GateResult:
    """IS全域 (Train∪Validation) で3ゲートを評価し合否コードだけを返す。"""
    dates = _validate_days(days)
    if not isinstance(cost_cfg, CostConfig):
        raise ValueError("cost_cfg must be CostConfig")
    if cost_cfg.cost_multiplier != Decimal("1"):
        raise ValueError(
            "cost_cfg.cost_multiplier must be 1 for stage 2 gates")
    # SP-16 P3: IMP-1 有効は感度が未定義のためリプレイ前に拒否し、NATR 有効は
    # θ 付き81変種で判定する。engine_cfg の型が EngineConfig でない場合は
    # 従来どおり後段 (replay / run_stage2_sensitivity) の検証に委ねる。
    natr_theta = None
    if isinstance(engine_cfg, EngineConfig):
        if engine_cfg.apply_imp1_filter:
            raise ValueError(
                "stage2 gates are undefined for IMP-1 candidates "
                "(RVOL threshold sensitivity is not registered)")
        if engine_cfg.apply_natr_filter:
            natr_theta = engine_cfg.natr_theta
    layers = split_layers(dates)
    is_dates = layers[LAYER_TRAIN] + layers[LAYER_VALIDATION]
    is_days = filter_days(days, is_dates)
    replay_kw = dict(cost_cfg=cost_cfg, math_cfg=math_cfg, locked=locked,
                     engine_cfg=engine_cfg)
    result = _run_layer_result(is_days, orb_params=orb_params, **replay_kw)
    # V-1 の母集合はこのリプレイが実際に使った selection に限る (fail-closed)
    selections_by_date = _selections_from_diagnostics(
        result, [d.trading_date for d in is_days])
    sensitivity = run_stage2_sensitivity(is_days, orb_params, **replay_kw)
    if natr_theta is not None:
        sens_check = evaluate_stage2_sensitivity(
            sensitivity, sensitivity_base=orb_params, theta_base=natr_theta)
    else:
        sens_check = evaluate_stage2_sensitivity(
            sensitivity, sensitivity_base=orb_params)
    trades = result.trades
    control = run_control_test_within_mother(
        is_days, trades, orb_params, selections_by_date=selections_by_date)
    metas = m3_metas_from_replay(
        {d.trading_date: d for d in is_days}, trades, engine_cfg=engine_cfg)
    cost = evaluate_candidate_costs(_COST_KEY, trades, metas, cost_cfg)
    return Stage2GateResult(stage2_gate_codes(
        sensitivity=sens_check, control=control, cost=cost))
