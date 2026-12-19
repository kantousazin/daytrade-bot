"""SP-11 Loop 2: Stage 2 結果の台帳記録関数 (Stage 2 自体は実行しない)。

裁定: SP-11 技術裁定 Loop 2 (Stage 2 記録関数)、SP-13 L3 (通過ゲートの配線と
K-1 記録単位、2026-12-17 確定。全文 daytrade-bot-sp13-k1-20261217/response.md §5)。

stage2_detail_from_report (副作用なし):
  入力   Stage2Report・全期間の days・capital_c2・台帳の Stage 1.5
         return_series (文字列列)。
  outcome  report.validation_codes を _validation_codes(validation_metrics) の
         再計算と照合し (手作り report のコード改竄を拒否)、("validation_ok",)
         のときだけ completed、それ以外は rejected。
  is_sharpe  IS-Train 日次 Sharpe。sp6 と同じ分割 (trading_date の検証 ->
         split_layers の IS-Train) で営業日を導き、report.train_result.trades
         から sp6 と同じ式 (全営業日・ノートレード日は0・日次純損益 /
         capital_c2・Decimal 精度60・6桁偶数丸め) で日次系列を作り直す。
         作り直した系列が Stage 1.5 の return_series と文字列で完全一致
         (長さ・要素とも) しなければ ValueError。一致確認済みの6桁系列値から
         平均 / 標本標準偏差 (ddof=1)、非年率、精度60、6桁偶数丸めの文字列。
         日数2未満・標準偏差0は ValueError。
  detail  キーはちょうど3つ: validation_codes (リスト)、sharpe_basis
         (STAGE2_SHARPE_BASIS)、sharpe_observations (IS-Train 日数)。
         Validation 数値・train_metrics・明細・return_series は入れない。
  エラー文言には明細値の repr を出さない。

outcome_from_stage2_detail:
  台帳と同じ _validate_stage2_detail (キー過不足・型・codes 妥当性) に加え、
  sharpe_basis が STAGE2_SHARPE_BASIS であることを fail-closed に検証して
  completed / rejected を返す。codes の値の集合 (既知の死因コードか) は
  台帳側と同等の範囲までしか検査しない。
  4キー形式 (gate_codes あり、SP-13) は台帳の _check_stage2_outcome と同じく
  validation_codes == ["validation_ok"] かつ gate_codes == ["stage2_gate_ok"]
  のときだけ completed。3キー形式は validation_codes だけで決める (これは
  stage2_detail_from_report の中間結果の扱いで、record_stage2_result は
  3キー形式を書かない)。

record_stage2_result:
  gate_result (sp13.Stage2GateResult) は既定値なしの必須キーワード引数で、
  省略は TypeError、型違いは台帳を読む前に ValueError。台帳 (読み取り) から
  同じ試行キーの状態を読み、属性 → 最終段階が 1.5 completed であること
  (SP-14 ②。それ以外は "trial is not at stage 1.5 completed; refusing
  stage 2 record") → EIN-4 digest 三つ組 → Stage 1.5 return_series の有無・
  系列長 == futility_detail["days"] の順に記録前に確認する。記録後の同一
  引数での再呼び出しは、台帳の完全一致重複受理 (counted=False) に届く前に
  この段階確認で ValueError になる (台帳側の受理規則は変えない)。detail は stage2_detail_from_report の3キーに gate_codes を
  足した4キー形式だけを書き (3キー形式は書けない)、outcome は4キーの
  outcome_from_stage2_detail で決める。その上で
  ledger.record("candidate_eval", stage=2, ...) を1回だけ
  呼んで戻り値を返す。台帳の衝突・OSError は包まずにそのまま上げる。

require_stage2_sharpe_defined (SP-14 ①):
  台帳の Stage 1.5 return_series (文字列の list/tuple) について、Stage 2 の
  IS-Train Sharpe が定義できる (件数2以上・標本分散が0でない) ことを確認する。
  件数・分散の判定は _sharpe_text と同じ内部関数 _mean_and_sample_variance
  を通すため、記録時の Sharpe 計算と結果が一致する。列以外・非文字列要素・
  Decimal 化できない／非有限の要素も ValueError。文言に系列の値は出さない。
  sp10 が Stage 2 の重い計算 (通過ゲート・Stage 2 リプレイ) の前に呼ぶ。

record_stage2_gate_runs (SP-13 L3、K-1 記録単位):
  Stage 2 通過ゲート1回の評価 (計算成功後) につき、±20%感度バッチ1回を
  kind "stress_sensitivity" 1行、V-1 対照反復 (M=1000) を kind
  "control_repeat" 1行として、この順に ledger.record を1回ずつ呼ぶ。
  どちらも counted=False (+0) で、試行キー (中心試行の rule_spec_hash)・
  digest 三つ組・属性 (strategy_family を含む) は中心試行のものをそのまま
  使い、stage は int 2、adopted_as_center=False。is_sharpe・return_series・
  outcome・futility_detail・stage2_detail・config_snapshot はすべて None
  (Train∪Validation 連続1本で回した値を台帳に残さない。ゲート結果は
  Stage 2 行の gate_codes だけに残る)。変種別・反復別の行は作らない
  (区別できる欄が台帳に無いため)。M3 と IS全域通常リプレイの専用行も作らない。
  gate_result は Stage2GateResult だけを受ける (計算後にしか呼べない形)。
  台帳の strategy_family 束縛は candidate_eval 同士にしか効かないため、
  記録前に同じ試行キーの candidate_eval が存在し、属性 (strategy_family・
  candidate_id・exit_variant) が一致し、最終段階が 1.5 completed であることを
  ここで確認する (digest 三つ組は台帳の追記時検査と事前照合の両方で照合)。
  例外は包まずにそのまま上げる。2本目の記録で落ちた場合、1本目は残る。

限界:
  - Stage 2 の実行・transaction 区間は扱わない (配線は sp10)。照合から
    追記までの間の台帳状態不変は保証しない。
  - 4キー形式の outcome の completed は「IS-Validation の判定コードが
    validation_ok かつ単一候補3ゲート (±20%感度・V-1 対照・M3) の合格」を
    意味する。候補集合が要るゲート (SP-15) や ORB 3パラメータ以外の感度
    (SP-16) の合格は意味しない。gate_codes は渡された Stage2GateResult の
    写しであり、それが実際に計算した結果であることは本関数では保証しない。
  - +0 行は手書きの行と区別できず、出所 (実際にバッチを回したこと) は
    保証しない。中断した計算の痕跡は残らない。
  - report.train_result が実際にその days でリプレイした結果であることは
    証明できない (Stage 1.5 系列との一致で間接的に照合するのみ)。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from typing import Sequence

from .g1_runner import (
    LAYER_TRAIN, LayerMetrics, Stage2Report, _validation_codes, split_layers,
)
from .replay import DayInput, ReplayResult, ReplayTrade
from .sp13_stage2_gate import Stage2GateResult
from .sp6_futility import _QUANT, _validate_trades
from .trial_ledger import (
    KIND_CANDIDATE_EVAL, KIND_CONTROL_REPEAT, KIND_STRESS_SENSITIVITY,
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE2_GATE_CODES_KEY, STAGE2_GATE_OK,
    STAGE_2, STAGE_FUTILITY, VALIDATION_OK, TrialLedger,
    _validate_stage2_detail, stage2_detail_has_gate_codes,
    validate_stage2_gate_codes,
)

STAGE2_SHARPE_BASIS = "is_train_daily_return_mean_over_sample_sd_v1"

_FUTILITY_KEY = str(STAGE_FUTILITY)


def _mean_and_sample_variance(
        values: Sequence[Decimal]) -> tuple[Decimal, Decimal]:
    """平均と標本分散 (ddof=1、精度60)。件数2未満・分散0は ValueError。

    _sharpe_text と require_stage2_sharpe_defined が共用する唯一の実装
    (SP-14 ①: 入口の事前遮断と記録時の Sharpe 計算の判定を一致させる)。
    """
    n = len(values)
    if n < 2:
        raise ValueError("sharpe requires at least 2 observations")
    with localcontext() as ctx:
        ctx.prec = 60
        mean = sum(values, Decimal("0")) / n
        var = sum(((v - mean) ** 2 for v in values), Decimal("0")) / (n - 1)
        if var == 0:
            raise ValueError("sharpe undefined: sample standard deviation is 0")
    return mean, var


def _sharpe_text(values: Sequence[Decimal]) -> str:
    """平均 / 標本標準偏差 (ddof=1)、非年率、精度60、6桁偶数丸め。"""
    mean, var = _mean_and_sample_variance(values)
    with localcontext() as ctx:
        ctx.prec = 60
        sharpe = (mean / var.sqrt()).quantize(_QUANT, rounding=ROUND_HALF_EVEN)
    return str(sharpe)


def require_stage2_sharpe_defined(return_series) -> None:
    """台帳の Stage 1.5 return_series (文字列の列) で Stage 2 Sharpe が定義できるか。

    SP-14 ①。list/tuple 以外・非文字列要素・Decimal 化できない／非有限の
    要素・件数2未満・標本分散0は ValueError。件数と分散の判定は _sharpe_text
    と同じ _mean_and_sample_variance を通す。読み取りも書き込みもしない。
    エラー文言に系列の値 (repr) は出さない。
    """
    if not isinstance(return_series, (list, tuple)):
        raise ValueError("stage 1.5 return_series must be a list of strings")
    values = []
    for v in return_series:
        if type(v) is not str:
            raise ValueError("stage 1.5 return_series must be a list of strings")
        try:
            d = Decimal(v)
        except (ArithmeticError, ValueError):
            raise ValueError(
                "stage 1.5 return_series element is not a decimal") from None
        if not d.is_finite():
            raise ValueError(
                "stage 1.5 return_series element must be finite")
        values.append(d)
    _mean_and_sample_variance(values)


def _train_return_series(days: Sequence[DayInput], trades: tuple,
                         capital_c2: Decimal) -> tuple[Decimal, ...]:
    """sp6 と同じ分割・式で IS-Train 全営業日の日次リターン列を作る。"""
    # sp6.run_futility_from_days が分割前に課す検証 (空でない・date 型で
    # datetime 不可・重複なし・厳密昇順) と同じ条件。sp3 の _validate_days は
    # src 内の import 先が g1_runner／sp6 に制限されているため使わない。
    dates = [d.trading_date for d in days]
    if not dates:
        raise ValueError("days must not be empty")
    if any(not isinstance(d, date) or isinstance(d, datetime) for d in dates):
        raise ValueError("trading_date must be date (not datetime)")
    if any(not a < b for a, b in zip(dates, dates[1:])):
        raise ValueError("trading_date must be unique and strictly ascending")
    train_dates = split_layers(dates)[LAYER_TRAIN]
    index = {d: i for i, d in enumerate(train_dates)}
    for t in trades:
        if not isinstance(t, ReplayTrade):
            raise ValueError("trades must be ReplayTrade")
        if isinstance(t.trading_date, datetime) or t.trading_date not in index:
            raise ValueError("train trade outside IS-Train trading days")
    _validate_trades("train trades", trades, index)
    day_pnl = [Decimal("0")] * len(train_dates)
    with localcontext() as ctx:
        ctx.prec = 60
        for t in trades:
            day_pnl[index[t.trading_date]] += t.net_pnl
        return tuple(
            (p / capital_c2).quantize(_QUANT, rounding=ROUND_HALF_EVEN)
            for p in day_pnl)


def outcome_from_stage2_detail(detail) -> str:
    """stage2_detail を検証し completed / rejected を返す (fail-closed)。"""
    stored = _validate_stage2_detail(detail)
    if stored["sharpe_basis"] != STAGE2_SHARPE_BASIS:
        raise ValueError("stage2_detail.sharpe_basis mismatch")
    passed = stored["validation_codes"] == [VALIDATION_OK]
    # SP-13: 4キー形式は台帳の _check_stage2_outcome と同じ規則
    # (validation_ok かつ stage2_gate_ok のときだけ completed)。
    if stage2_detail_has_gate_codes(stored):
        passed = passed and stored[STAGE2_GATE_CODES_KEY] == [STAGE2_GATE_OK]
    return OUTCOME_COMPLETED if passed else OUTCOME_REJECTED


def _gate_codes_from_result(gate_result) -> list[str]:
    """Stage2GateResult だけを受け、台帳と同じ検証を通した gate_codes を返す。"""
    if not isinstance(gate_result, Stage2GateResult):
        raise ValueError("gate_result must be Stage2GateResult")
    codes = gate_result.gate_codes
    if not isinstance(codes, tuple):
        raise ValueError("gate_result.gate_codes must be a tuple")
    return validate_stage2_gate_codes(list(codes))


def stage2_detail_from_report(
        report: Stage2Report, days: Sequence[DayInput], *,
        capital_c2: Decimal,
        futility_return_series: Sequence[str]) -> tuple[str, str, dict]:
    """(outcome, is_sharpe, detail) を返す (副作用なし。docstring 参照)。"""
    if not isinstance(report, Stage2Report):
        raise ValueError("report must be Stage2Report")
    if not isinstance(report.validation_metrics, LayerMetrics):
        raise ValueError("report.validation_metrics must be LayerMetrics")
    if report.validation_codes != _validation_codes(report.validation_metrics):
        raise ValueError(
            "report.validation_codes inconsistent with validation_metrics")
    if not isinstance(report.train_result, ReplayResult):
        raise ValueError("report.train_result must be ReplayResult")
    if (not isinstance(capital_c2, Decimal) or not capital_c2.is_finite()
            or capital_c2 <= 0):
        raise ValueError("capital_c2 must be a finite positive Decimal")
    if (not isinstance(futility_return_series, (list, tuple))
            or not all(type(v) is str for v in futility_return_series)):
        raise ValueError("futility_return_series must be a list of strings")
    series = _train_return_series(days, tuple(report.train_result.trades),
                                  capital_c2)
    if len(series) != len(futility_return_series):
        raise ValueError(
            "IS-Train return series length does not match stage 1.5 series")
    if [str(v) for v in series] != list(futility_return_series):
        raise ValueError("IS-Train return series does not match stage 1.5 series")
    is_sharpe = _sharpe_text(series)
    detail = {
        "validation_codes": list(report.validation_codes),
        "sharpe_basis": STAGE2_SHARPE_BASIS,
        "sharpe_observations": len(series),
    }
    outcome = outcome_from_stage2_detail(detail)
    return outcome, is_sharpe, detail


def record_stage2_result(
        ledger: TrialLedger, report: Stage2Report, days: Sequence[DayInput], *,
        capital_c2: Decimal, gate_result: Stage2GateResult,
        dataset_digest: str, aux_dataset_digest: str,
        rolls_digest: str, evaluator_hash: str, rule_spec_hash: str,
        strategy_family: str, candidate_id: str | None,
        exit_variant: str | None) -> dict:
    """Stage 2 結果を4キー detail で台帳へ1回追記し、追記したレコードを返す。"""
    if not isinstance(ledger, TrialLedger):
        raise ValueError("ledger must be TrialLedger")
    gate_codes = _gate_codes_from_result(gate_result)
    triple = (dataset_digest, evaluator_hash, rule_spec_hash)
    st = None
    for s in ledger.trial_states(dataset_digest):
        if (s["dataset_digest"], s["evaluator_hash"],
                s["rule_spec_hash"]) == triple:
            st = s
            break
    if st is None:
        raise ValueError("no candidate_eval record for trial; refusing stage 2 record")
    if (st["strategy_family"], st["candidate_id"], st["exit_variant"]) != (
            strategy_family, candidate_id, exit_variant):
        raise ValueError(
            "trial attributes (strategy_family/candidate_id/exit_variant) "
            "mismatch; refusing stage 2 record")
    # SP-14 ②: 1.5 completed で止まっている試行にだけ書く (記録後の同一引数
    # 再呼び出しは台帳の完全一致重複受理 (counted=False) に届く前にここで止める)。
    if (st["final_stage"] != STAGE_FUTILITY
            or st["final_outcome"] != OUTCOME_COMPLETED):
        raise ValueError("trial is not at stage 1.5 completed; "
                         "refusing stage 2 record")
    ledger.check_trial_evaluation_digests(
        dataset_digest=dataset_digest, evaluator_hash=evaluator_hash,
        rule_spec_hash=rule_spec_hash, aux_dataset_digest=aux_dataset_digest,
        rolls_digest=rolls_digest)
    series = st["stage_return_series"].get(_FUTILITY_KEY)
    if series is None:
        raise ValueError("no stage 1.5 return_series for trial; "
                         "refusing stage 2 record")
    fd = st["futility_detail"]
    fd_days = fd.get("days") if isinstance(fd, dict) else None
    if type(fd_days) is not int or len(series) != fd_days:
        raise ValueError("stage 1.5 return_series length does not match "
                         "futility_detail days; refusing stage 2 record")
    # 3キー detail の outcome (validation だけの判定) は使わず、gate_codes を
    # 足した4キー detail で outcome を決め直す (3キー形式は書けない)。
    _, is_sharpe, detail3 = stage2_detail_from_report(
        report, days, capital_c2=capital_c2, futility_return_series=series)
    detail = dict(detail3)
    detail[STAGE2_GATE_CODES_KEY] = gate_codes
    outcome = outcome_from_stage2_detail(detail)
    return ledger.record(
        KIND_CANDIDATE_EVAL, dataset_digest=dataset_digest,
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest,
        evaluator_hash=evaluator_hash, rule_spec_hash=rule_spec_hash,
        strategy_family=strategy_family, stage=STAGE_2,
        candidate_id=candidate_id, exit_variant=exit_variant,
        is_sharpe=is_sharpe, outcome=outcome, return_series=None,
        stage2_detail=detail)


def record_stage2_gate_runs(
        ledger: TrialLedger, gate_result: Stage2GateResult, *,
        dataset_digest: str, aux_dataset_digest: str, rolls_digest: str,
        evaluator_hash: str, rule_spec_hash: str, strategy_family: str,
        candidate_id: str | None,
        exit_variant: str | None) -> tuple[dict, dict]:
    """ゲート1回分の感度・V-1 実行を +0 行2本で記録する (docstring 参照)。

    戻り値は (stress_sensitivity 行, control_repeat 行)。
    """
    if not isinstance(ledger, TrialLedger):
        raise ValueError("ledger must be TrialLedger")
    _gate_codes_from_result(gate_result)
    triple = (dataset_digest, evaluator_hash, rule_spec_hash)
    st = None
    for s in ledger.trial_states(dataset_digest):
        if (s["dataset_digest"], s["evaluator_hash"],
                s["rule_spec_hash"]) == triple:
            st = s
            break
    if st is None:
        raise ValueError("no candidate_eval record for trial; "
                         "refusing stage 2 gate run records")
    # 台帳は +0 行の strategy_family を追記時に束縛しないため、ここで中心試行と
    # 照合する (食い違う行は後の集計を壊す)。
    if (st["strategy_family"], st["candidate_id"], st["exit_variant"]) != (
            strategy_family, candidate_id, exit_variant):
        raise ValueError(
            "trial attributes (strategy_family/candidate_id/exit_variant) "
            "mismatch; refusing stage 2 gate run records")
    if (st["final_stage"] != STAGE_FUTILITY
            or st["final_outcome"] != OUTCOME_COMPLETED):
        raise ValueError("trial is not at stage 1.5 completed; "
                         "refusing stage 2 gate run records")
    ledger.check_trial_evaluation_digests(
        dataset_digest=dataset_digest, evaluator_hash=evaluator_hash,
        rule_spec_hash=rule_spec_hash, aux_dataset_digest=aux_dataset_digest,
        rolls_digest=rolls_digest)
    row = dict(
        dataset_digest=dataset_digest, aux_dataset_digest=aux_dataset_digest,
        rolls_digest=rolls_digest, evaluator_hash=evaluator_hash,
        rule_spec_hash=rule_spec_hash, strategy_family=strategy_family,
        stage=STAGE_2, candidate_id=candidate_id, exit_variant=exit_variant,
        is_sharpe=None, adopted_as_center=False, config_snapshot=None,
        outcome=None, return_series=None, futility_detail=None,
        stage2_detail=None)
    stress = ledger.record(KIND_STRESS_SENSITIVITY, **row)
    control = ledger.record(KIND_CONTROL_REPEAT, **row)
    return stress, control
