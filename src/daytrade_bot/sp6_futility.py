"""SP-6: Stage 1.5 futility 判定と台帳記録 (Loop A: 純粋関数と記録、
Loop B: train 限定ラッパー run_futility_from_days)。

裁定: ~/workspace/daytrade-bot-sp6-adjudication-20261217/response.md (b)。

判定 judge_futility (副作用なし):
  入力   IS-Train の営業日列・通常コストのトレード・コスト2倍設定で別に
         リプレイしたトレード・capital_c2。
  順序   入力検証 -> 往復数 -> ブートストラップ2条件。
  往復数  N (通常コストのトレード数) < 200 なら棄却 (n12m_below_200)。
         このときブートストラップは計算せず、統計値は None。
  2条件  論理和。両方を評価し、該当した理由をすべて列挙する。
         - 通常コスト PF の片側95%上限 < 1.25 なら棄却 (ちょうど 1.25 は
           継続。+∞ は PF 条件では棄却しない)。母数 m=0 (全再標本 0/0) は
           pf_upper95_undefined で棄却。
         - コスト2倍の再標本日列全体の日次純損益総和 (円) の片側95%上限
           <= 0 なら棄却。
         比較は sp3 が返す6桁丸めの Decimal 同士で行う。
  出力   frozen の FutilityJudgement。decision は棄却/Stage 2 へ継続の2値
         だけで、継続時は stage2_full_is_evaluation_required=True (Stage 2 の
         IS 全域評価が必須) を固定で出す。合格を表す欄は持たない。
  不正入力だけ ValueError。

関数内で fail-closed に検証する項目:
  営業日列: 空でない・date 型 (datetime 不可)・重複なし・厳密昇順・ちょうど
  TRAIN_MONTHS (=12) 個の連続した暦月にまたがること。通常/コスト2倍の両方の
  トレードが営業日列内にあること、各系列内で完全に同一の ReplayTrade が
  重複しないこと、SP-3 と同じトレード単位の検証、capital_c2 が有限正の
  Decimal であること。

呼び出し側の責務 (この関数では証明できない):
  - その12暦月がデータ全体の「最初の」12暦月 (IS-Train) であること。
  - 月の中に営業日の欠落がないこと (取引所カレンダーとの照合)。
  - cost2x_trades がコスト2倍設定 (g1_runner.cost2x_config) で同じ営業日列
    をリプレイした結果であること (トレードの中身からは出所を識別できない)。
  (このうち1つ目と3つ目は、下の run_futility_from_days 経由なら構造で担保される)

train 限定ラッパー run_futility_from_days (Loop B):
  全期間の DayInput 列を受け取り、分割前に trading_date だけを見て
  空でない・date 型 (datetime 不可)・重複なし・厳密昇順を検証する。
  cost2x_config(cost_cfg) をリプレイ前に呼び、倍率1以外はリプレイせず
  拒否する。split_layers -> filter_days(LAYER_TRAIN) で IS-Train だけを
  取り出し、通常コストとコスト2倍で run_historical_replay を各1回実行
  して judge_futility の結果だけを返す (ReplayResult・明細は返さない。
  台帳へは書かない)。引数は run_stage2 / run_layer と同形で、閾値・
  シード・反復数・層・倍率の上書き口は持たない。
  構造で担保すること:
    - 判定の営業日列は全期間の最初の12暦月 (split_layers の IS-Train)。
    - コスト2倍トレードは cost2x_config の設定で同じ train 入力を
      リプレイした別系列 (通常トレードの再計算ではない)。
    - IS-Validation / Locked OOS の DayInput はリプレイにも判定にも渡さず、
      trading_date 以外を参照しない。
  依然として呼び出し側の責務:
    - 月の中に営業日の欠落がないこと (取引所カレンダーとの照合)。
    - データ自体の正しさ (digest・EIN 照合)。
    - 判定結果の台帳記録 (record_futility_judgement) と、Stage 2 開始前の
      require_futility_cleared の必須呼び出し (実ランナーの配線)。
  external_intents (SP-19 N5): 既定 None は従来どおり (リプレイへ渡さない)。
    与えた場合 (replay.run_historical_replay が受ける date -> PluginOrderIntent
    列の Mapping) は、まず IS-Train の日付だけに絞り
    ({d: external_intents[d] for d in train_dates if d in external_intents})、
    同じ絞り込み済み Mapping を通常コストとコスト2倍の両リプレイへ渡す。
    replay はリプレイ日に無い日付のインテントを ValueError で拒否し、futility
    は Train 層だけを判定するため、Train 外の日付はリプレイへ届かせない。
    通常とコスト2倍は同一のインテントを見る。

記録 record_futility_judgement:
  candidate_eval / stage=STAGE_FUTILITY / outcome は棄却=rejected、
  継続=completed (1.5 段階を終えたという意味で合格ではない)。
  return_series は通常コストの全営業日 (ノートレード日を含む) の日次純損益
  / capital_c2 を6桁に丸めた列。is_sharpe は記録しない。
  記録前に判定結果を統計値と定数から再判定し、食い違うもの (手作りの
  「継続」等) は ValueError で拒否する。
  futility_detail (SP-10 Loop 2) を常に台帳へ渡す (台帳では任意、sp6 で必須)。
  futility_detail_from_judgement が検証済み判定から作り、decision_from_detail
  が detail を検証して _decide で再判定する (定数・キー・型・並びの不一致や
  保存された decision/reasons との食い違いは ValueError)。

通過確認 require_futility_cleared:
  台帳 (読み取りのみ) で同じ試行キーの stage_outcomes["1.5"] が completed
  でなければ ValueError。Stage 2 開始前に呼ぶのは実ランナーの責務。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from typing import Iterable, Sequence

from .config import CostConfig
from .g1_runner import (
    LAYER_TRAIN, TRAIN_MONTHS, cost2x_config, filter_days, split_layers,
)
from .replay import (
    DayInput, G1MathConfig, LockedSizingParams, run_historical_replay,
)
from .strategy_orb import OrbParams
from .sp3_stationary_bootstrap import (
    DEFAULT_ITERATIONS, DEFAULT_SEED, FUTILITY_UPPER_Q, MEAN_BLOCK_LENGTH,
    _validate_days, _validated_trade, compute_futility_upper_bounds,
)
from .trial_ledger import (
    KIND_CANDIDATE_EVAL, OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_FUTILITY,
    TrialLedger,
)

N_ROUND_TRIPS_MIN = 200
PF_UPPER95_MIN = Decimal("1.25")
COST2X_NET_UPPER95_REJECT_AT_OR_BELOW = Decimal("0")

DECISION_REJECT = "reject"
DECISION_CONTINUE_TO_STAGE2 = "continue_to_stage2"

REASON_N_BELOW_MIN = "n12m_below_200"
REASON_PF_UPPER95_UNDEFINED = "pf_upper95_undefined"
REASON_PF_UPPER95_BELOW_MIN = "pf_upper95_below_1_25"
REASON_COST2X_NET_UPPER95_NONPOSITIVE = "cost2x_net_upper95_nonpositive"

_QUANT = Decimal("0.000001")


@dataclass(frozen=True)
class FutilityJudgement:
    decision: str
    reasons: tuple[str, ...]
    stage2_full_is_evaluation_required: bool
    days: int
    round_trips: int
    cost2x_round_trips: int
    profit_factor_upper95: Decimal | None
    profit_factor_undefined_resamples: int | None
    profit_factor_infinite_resamples: int | None
    cost2x_net_pnl_upper95: Decimal | None
    return_series: tuple[Decimal, ...]
    # 判定に使った定数 (記録時に現行定数との一致を検査する)
    n_round_trips_min: int
    pf_upper95_min: Decimal
    cost2x_net_upper95_reject_at_or_below: Decimal
    upper_quantile: Fraction
    iterations: int
    seed: int
    mean_block_length: int


def _decide(round_trips: int, pf_upper: Decimal | None,
            cost2x_upper: Decimal | None) -> tuple[str, tuple[str, ...]]:
    """判定規則の唯一の実装 (judge と記録時の再判定で共用)。"""
    if round_trips < N_ROUND_TRIPS_MIN:
        return DECISION_REJECT, (REASON_N_BELOW_MIN,)
    reasons = []
    if pf_upper is None:
        reasons.append(REASON_PF_UPPER95_UNDEFINED)
    elif pf_upper < PF_UPPER95_MIN:
        reasons.append(REASON_PF_UPPER95_BELOW_MIN)
    if cost2x_upper <= COST2X_NET_UPPER95_REJECT_AT_OR_BELOW:
        reasons.append(REASON_COST2X_NET_UPPER95_NONPOSITIVE)
    if reasons:
        return DECISION_REJECT, tuple(reasons)
    return DECISION_CONTINUE_TO_STAGE2, ()


def _validate_twelve_consecutive_months(days: tuple[date, ...]) -> None:
    months: list[tuple[int, int]] = []
    for d in days:
        k = (d.year, d.month)
        if not months or months[-1] != k:
            months.append(k)
    if len(months) != TRAIN_MONTHS:
        raise ValueError(
            f"trading_days must span exactly {TRAIN_MONTHS} calendar months, "
            f"got {len(months)}")
    for (y1, m1), (y2, m2) in zip(months, months[1:]):
        if y2 * 12 + m2 != y1 * 12 + m1 + 1:
            raise ValueError("trading_days months must be consecutive")


def _validate_trades(name: str, trades: tuple, index: dict) -> None:
    for t in trades:
        _validated_trade(t, index)
    if len(set(trades)) != len(trades):
        raise ValueError(f"{name} must not contain duplicate ReplayTrade")


def judge_futility(trading_days: Sequence[date], trades: Iterable,
                   cost2x_trades: Iterable,
                   capital_c2: Decimal) -> FutilityJudgement:
    """SP-6 futility を判定する (副作用なし。モジュール docstring 参照)。"""
    days = _validate_days(trading_days)
    _validate_twelve_consecutive_months(days)
    if (not isinstance(capital_c2, Decimal) or not capital_c2.is_finite()
            or capital_c2 <= 0):
        raise ValueError("capital_c2 must be a finite positive Decimal")
    trades = tuple(trades)
    cost2x_trades = tuple(cost2x_trades)
    index = {d: i for i, d in enumerate(days)}
    _validate_trades("trades", trades, index)
    _validate_trades("cost2x_trades", cost2x_trades, index)

    day_pnl = [Decimal("0")] * len(days)
    with localcontext() as ctx:
        ctx.prec = 60
        for t in trades:
            day_pnl[index[t.trading_date]] += t.net_pnl
        return_series = tuple(
            (p / capital_c2).quantize(_QUANT, rounding=ROUND_HALF_EVEN)
            for p in day_pnl)

    round_trips = len(trades)
    if round_trips < N_ROUND_TRIPS_MIN:
        pf_upper = cost2x_upper = pf_undef = pf_inf = None
    else:
        b = compute_futility_upper_bounds(days, trades, cost2x_trades)
        pf_upper = b.profit_factor_upper95
        cost2x_upper = b.cost2x_net_pnl_sum_upper95
        pf_undef = b.profit_factor_undefined_resamples
        pf_inf = b.profit_factor_infinite_resamples
    decision, reasons = _decide(round_trips, pf_upper, cost2x_upper)
    return FutilityJudgement(
        decision=decision, reasons=reasons,
        stage2_full_is_evaluation_required=(
            decision == DECISION_CONTINUE_TO_STAGE2),
        days=len(days), round_trips=round_trips,
        cost2x_round_trips=len(cost2x_trades),
        profit_factor_upper95=pf_upper,
        profit_factor_undefined_resamples=pf_undef,
        profit_factor_infinite_resamples=pf_inf,
        cost2x_net_pnl_upper95=cost2x_upper,
        return_series=return_series,
        n_round_trips_min=N_ROUND_TRIPS_MIN,
        pf_upper95_min=PF_UPPER95_MIN,
        cost2x_net_upper95_reject_at_or_below=(
            COST2X_NET_UPPER95_REJECT_AT_OR_BELOW),
        upper_quantile=FUTILITY_UPPER_Q,
        iterations=DEFAULT_ITERATIONS, seed=DEFAULT_SEED,
        mean_block_length=MEAN_BLOCK_LENGTH,
    )


def run_futility_from_days(days: Sequence[DayInput], *,
                           orb_params: OrbParams = OrbParams(),
                           cost_cfg: CostConfig = CostConfig(),
                           math_cfg: G1MathConfig,
                           locked: LockedSizingParams,
                           engine_cfg=None,
                           external_intents=None) -> FutilityJudgement:
    """全期間の days から IS-Train だけを通常/コスト2倍でリプレイし判定する。

    Loop B (モジュール docstring 参照)。分割前は trading_date だけを見る。
    external_intents は IS-Train の日付に絞ってから、同じ Mapping を
    両リプレイへ渡す (Train 外の日付はリプレイに届かせない。SP-19 N5)。
    """
    days = list(days)
    dates = _validate_days([d.trading_date for d in days])
    cost2x_cfg = cost2x_config(cost_cfg)
    train_dates = split_layers(dates)[LAYER_TRAIN]
    train_days = filter_days(days, train_dates)
    kw = {}
    if engine_cfg is not None:
        kw["engine_cfg"] = engine_cfg
    if external_intents is not None:
        # Train 外の日付を落とす (replay は日付外インテントを ValueError で拒否)
        kw["external_intents"] = {d: external_intents[d] for d in train_dates
                                  if d in external_intents}
    normal = run_historical_replay(
        train_days, orb_params=orb_params, cost_cfg=cost_cfg,
        math_cfg=math_cfg, locked=locked, **kw)
    cost2x = run_historical_replay(
        train_days, orb_params=orb_params, cost_cfg=cost2x_cfg,
        math_cfg=math_cfg, locked=locked, **kw)
    return judge_futility(train_dates, normal.trades, cost2x.trades,
                          math_cfg.capital_c2)


def _is_count(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def _is_q6(v) -> bool:
    return (isinstance(v, Decimal) and v.is_finite()
            and v.as_tuple().exponent == -6)


def _expected_constants() -> dict:
    return {
        "n_round_trips_min": N_ROUND_TRIPS_MIN,
        "pf_upper95_min": PF_UPPER95_MIN,
        "cost2x_net_upper95_reject_at_or_below":
            COST2X_NET_UPPER95_REJECT_AT_OR_BELOW,
        "upper_quantile": FUTILITY_UPPER_Q,
        "iterations": DEFAULT_ITERATIONS,
        "seed": DEFAULT_SEED,
        "mean_block_length": MEAN_BLOCK_LENGTH,
    }


def _verify_stats(days, round_trips, cost2x_round_trips, pf, pf_undef,
                  pf_inf, cost2x_upper) -> None:
    """件数と統計値の型・並びを検査する (判定結果と detail で共用)。"""
    for name, v in (("days", days), ("round_trips", round_trips),
                    ("cost2x_round_trips", cost2x_round_trips)):
        if not _is_count(v):
            raise ValueError(f"{name} must be a non-negative int")
    stats = (pf, pf_undef, pf_inf, cost2x_upper)
    if round_trips < N_ROUND_TRIPS_MIN:
        if any(v is not None for v in stats):
            raise ValueError(
                "judgement below round-trip minimum must not carry statistics")
    else:
        if not (pf is None or _is_q6(pf)
                or (isinstance(pf, Decimal) and pf == Decimal("Infinity"))):
            raise ValueError("profit_factor_upper95 must be 6dp Decimal, "
                             "Infinity or None")
        if not (_is_count(pf_undef) and _is_count(pf_inf)):
            raise ValueError("resample counts must be non-negative int")
        if not _is_q6(cost2x_upper):
            raise ValueError("cost2x_net_pnl_upper95 must be 6dp Decimal")


def _verify_judgement(j: FutilityJudgement) -> None:
    """統計値と現行定数から再判定し、食い違う判定結果を拒否する。"""
    if not isinstance(j, FutilityJudgement):
        raise ValueError("judgement must be FutilityJudgement")
    for name, value in _expected_constants().items():
        got = getattr(j, name)
        if type(got) is not type(value) or got != value:
            raise ValueError(f"judgement constant {name} mismatch: {got!r}")
    _verify_stats(j.days, j.round_trips, j.cost2x_round_trips,
                  j.profit_factor_upper95, j.profit_factor_undefined_resamples,
                  j.profit_factor_infinite_resamples, j.cost2x_net_pnl_upper95)
    decision, reasons = _decide(j.round_trips, j.profit_factor_upper95,
                                j.cost2x_net_pnl_upper95)
    if (j.decision, j.reasons) != (decision, reasons):
        raise ValueError(
            f"judgement inconsistent with statistics: recorded="
            f"{(j.decision, j.reasons)!r} recomputed={(decision, reasons)!r}")
    if j.stage2_full_is_evaluation_required is not (
            decision == DECISION_CONTINUE_TO_STAGE2):
        raise ValueError("stage2_full_is_evaluation_required mismatch")
    rs = j.return_series
    if (not isinstance(rs, tuple) or len(rs) != j.days or not rs
            or not all(_is_q6(v) for v in rs)):
        raise ValueError(
            "return_series must be a tuple of 6dp Decimal, one per day")


_STAT_KEYS = (
    "decision", "reasons", "days", "round_trips", "cost2x_round_trips",
    "profit_factor_upper95", "profit_factor_undefined_resamples",
    "profit_factor_infinite_resamples", "cost2x_net_pnl_upper95",
)


def _q_text(q: Fraction) -> str:
    # Fraction は約分されるため (95/100 -> 19/20)、百分率の分子で表記する
    scaled = q * 100
    if scaled.denominator != 1:
        raise ValueError("upper_quantile must be a whole percent")
    return f"{scaled.numerator}/100"


def _detail_constants(constants: dict) -> dict:
    out = {}
    for name, v in constants.items():
        if isinstance(v, Fraction):
            out[name] = _q_text(v)
        elif isinstance(v, Decimal):
            out[name] = str(v)
        else:
            out[name] = v
    return out


def _decimal_text(v: Decimal | None) -> str | None:
    return None if v is None else str(v)


def _parse_decimal_text(v, name: str, allow_infinity: bool) -> Decimal | None:
    # 正規表記 (str(Decimal(v)) == v) の有限値か、許す場合の "Infinity" だけを受ける
    if v is None:
        return None
    if type(v) is not str:
        raise ValueError(f"futility_detail {name} must be a string or null")
    if allow_infinity and v == "Infinity":
        return Decimal("Infinity")
    try:
        d = Decimal(v)
    except (ArithmeticError, ValueError):
        raise ValueError(f"futility_detail {name} is not a decimal") from None
    if not d.is_finite() or str(d) != v:
        raise ValueError(f"futility_detail {name} must be a canonical "
                         f"finite decimal string")
    return d


def futility_detail_from_judgement(j: FutilityJudgement) -> dict:
    """検証済みの判定結果から台帳用の futility_detail (JSON往復不変) を作る。

    Decimal は文字列 (6桁表記を保つ)、upper_quantile は "95/100"。
    return_series は台帳の既存欄にあるため含めない。明細も含めない。
    """
    _verify_judgement(j)
    detail = {
        "decision": j.decision,
        "reasons": list(j.reasons),
        "days": j.days,
        "round_trips": j.round_trips,
        "cost2x_round_trips": j.cost2x_round_trips,
        "profit_factor_upper95": _decimal_text(j.profit_factor_upper95),
        "profit_factor_undefined_resamples":
            j.profit_factor_undefined_resamples,
        "profit_factor_infinite_resamples": j.profit_factor_infinite_resamples,
        "cost2x_net_pnl_upper95": _decimal_text(j.cost2x_net_pnl_upper95),
        **_detail_constants(
            {name: getattr(j, name) for name in _expected_constants()}),
    }
    decision_from_detail(detail)
    return detail


def decision_from_detail(detail) -> tuple[str, tuple[str, ...]]:
    """futility_detail を検証し、_decide で再判定した (decision, reasons) を返す。

    欠落/余分キー・型不正・定数の不一致・統計値の並び不整合・保存された
    decision/reasons との食い違いは ValueError (文言に値の repr を出さない)。
    """
    if not isinstance(detail, dict):
        raise ValueError("futility_detail must be a dict")
    expected_constants = _detail_constants(_expected_constants())
    expected_keys = set(_STAT_KEYS) | set(expected_constants)
    keys = set(detail)
    if keys != expected_keys:
        raise ValueError(
            f"futility_detail keys mismatch: missing="
            f"{sorted(expected_keys - keys)} extra_count={len(keys - expected_keys)}")
    for name, want in expected_constants.items():
        got = detail[name]
        if type(got) is not type(want) or got != want:
            raise ValueError(f"futility_detail constant {name} mismatch")
    pf = _parse_decimal_text(detail["profit_factor_upper95"],
                             "profit_factor_upper95", allow_infinity=True)
    cost2x_upper = _parse_decimal_text(detail["cost2x_net_pnl_upper95"],
                                       "cost2x_net_pnl_upper95",
                                       allow_infinity=False)
    _verify_stats(detail["days"], detail["round_trips"],
                  detail["cost2x_round_trips"], pf,
                  detail["profit_factor_undefined_resamples"],
                  detail["profit_factor_infinite_resamples"], cost2x_upper)
    if detail["days"] < 1:
        raise ValueError("futility_detail days must be positive")
    decision, reasons = _decide(detail["round_trips"], pf, cost2x_upper)
    stored_decision, stored_reasons = detail["decision"], detail["reasons"]
    if (type(stored_decision) is not str or type(stored_reasons) is not list
            or not all(type(r) is str for r in stored_reasons)
            or (stored_decision, tuple(stored_reasons)) != (decision, reasons)):
        raise ValueError(
            "futility_detail decision/reasons inconsistent with statistics")
    return decision, reasons


def record_futility_judgement(
        ledger: TrialLedger, judgement: FutilityJudgement, *,
        dataset_digest: str, aux_dataset_digest: str, rolls_digest: str,
        evaluator_hash: str, rule_spec_hash: str, strategy_family: str,
        candidate_id: str | None = None,
        exit_variant: str | None = None) -> dict:
    """判定結果を Stage 1.5 として台帳へ追記し、追記したレコードを返す。"""
    if not isinstance(ledger, TrialLedger):
        raise ValueError("ledger must be TrialLedger")
    # _verify_judgement を含む。detail は常に渡す (台帳では任意、sp6 で必須)
    futility_detail = futility_detail_from_judgement(judgement)
    outcome = (OUTCOME_REJECTED if judgement.decision == DECISION_REJECT
               else OUTCOME_COMPLETED)
    return ledger.record(
        KIND_CANDIDATE_EVAL, dataset_digest=dataset_digest,
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest,
        evaluator_hash=evaluator_hash, rule_spec_hash=rule_spec_hash,
        strategy_family=strategy_family, stage=STAGE_FUTILITY,
        candidate_id=candidate_id, exit_variant=exit_variant,
        outcome=outcome, return_series=list(judgement.return_series),
        futility_detail=futility_detail)


def require_futility_cleared(ledger: TrialLedger, *, dataset_digest: str,
                             evaluator_hash: str, rule_spec_hash: str) -> None:
    """Stage 1.5 completed の記録が無ければ ValueError (読み取り専用)。"""
    if not isinstance(ledger, TrialLedger):
        raise ValueError("ledger must be TrialLedger")
    triple = (dataset_digest, evaluator_hash, rule_spec_hash)
    for st in ledger.trial_states(dataset_digest):
        if (st["dataset_digest"], st["evaluator_hash"],
                st["rule_spec_hash"]) == triple:
            got = st["stage_outcomes"].get(str(STAGE_FUTILITY))
            if got != OUTCOME_COMPLETED:
                raise ValueError(
                    f"stage 1.5 futility not completed for trial "
                    f"(outcome={got!r}); refusing stage 2")
            return
    raise ValueError("no stage 1.5 futility record for trial; refusing stage 2")
