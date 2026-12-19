"""EIN-3 ステップC: 正式評価ランナー (CA-1 S6 ゲート配線)。ライブラリ専用。

EIN-2 公式入力列 → (EIN-3 ステップA) 正式 DayInput 化 → (CA-1 S4) 因果照合
→ replay → (EIN-3 ステップB) 事後サブユニバース照合、を1本の fail-closed
経路に固定する。

置き場所の裁定 (司令塔確定):
  src 外の ci/ に置く。src/daytrade_bot 配下のどのモジュールも
  ca1_causal_audit を import できない (tests/test_ca1_causal_audit.py の
  test_no_src_module_imports_ca1 が禁止)。ci/ は src 外なので CA-1 の S4 監査
  audit_dayinput_against_ein2 を import してよい。ci/merge_delta.py と同様に
  sys.path へ <repo>/src を入れて daytrade_bot を読む。

正式モード必須フラグ (EngineConfig 連動):
  apply_ev1_guards=True・apply_topix500_ticks=True・apply_imp1_filter=True・
  require_complete_day_inputs=True (EIN-3 ステップD で追加。replay 側の
  素通り既定を正式モードで fail-closed 化する) を
  全て必須とし、1つでも False ならファイルアクセス・replay 実行より前に
  ValueError で拒否する。根拠: EIN-3 本文がガード有効化 (EV-1／PH-3／IMP-1／
  UCAP-1・制限値幅／apply_topix500_ticks=True) と入力完全性の連動を要求し、
  CA-1 S5 合成 E2E も IMP-1／EV-1／TOPIX500 有効で通している。
  PH-3・制限値幅・UCAP-1 は replay が常時／入力側で担保するためフラグ対象外
  (ステップA アダプタが ranked_codes・sector_map・prev_closes を常時検証済み)。
  take_profit_rr は apply_imp1_filter=True のとき replay の
  EngineConfig.__post_init__ が None を強制済みなので、ここでは二重実装しない。

範囲 (含まないもの):
  - 実データ実行・OOS 開封・実口座接続・実発注は含まない。
  - CLI (__main__) は持たない。CLI と実データ実行許可は未確定のため、
    本モジュールはライブラリ関数としてのみ使う。
  - close_only (持ち越し) はステップE でステップA アダプタが受理する
    (EIN-2 入力に宣言された持ち越しのみ)。replay 内で EV-1 持ち越しが
    発生した翌日の入力に同じ持ち越しが宣言されていなければ、ステップB
    の事後照合が close_only 食い違いとして ValueError で止める。宣言と
    実績が一致する場合は通過する。
  - ステップE2 (動的持ち越しの順次ビルド手順) は
    run_official_replay_sequential が担う: 宣言は全日 () から始め、
    replay 実績と食い違う最古の日だけを実績の close_only で再宣言して
    再構築・再実行し、全日一致したらステップB を通して返す。手順の
    正本は REAL_DATA_EXECUTION_RUNBOOK.md §11。
  - CA-1 S6 (2026-12-19): S3 の fitted 窓監査
    (audit_alpha_stop_fitted_window / audit_locked_sizing) を実行前
    ゲートとして配線した。両ランナーとも任意引数3点
    (alpha_stop_report / alpha_stop_observations /
    alpha_stop_layer_by_date) を全有か全無かでのみ受け付け、供給時は
    EngineConfig 検証の直後・入力列検証とファイルアクセスより前に
    監査を通し、あわせて引数 pmax == locked.p_max を要求する。
    未供給時は従来挙動と完全一致する。実データ実行では3点の供給を
    必須とする運用は手順書側の規律であり (S7)、本モジュールは
    未供給をコードで拒否しない。
"""
from __future__ import annotations

import sys
from collections.abc import Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from daytrade_bot.ca1_causal_audit import (  # noqa: E402
    audit_alpha_stop_fitted_window,
    audit_dayinput_against_ein2,
    audit_locked_sizing,
)
from daytrade_bot.ein2_evaluation_inputs import (  # noqa: E402
    Ein2EvaluationDayInputs,
    require_official_evaluation_inputs,
)
from daytrade_bot.ein3_official_day_input import (  # noqa: E402
    build_official_day_input,
    verify_replay_subuniverse_against_ein2,
)
from daytrade_bot.ein4_digest_gate import EvaluationDigests  # noqa: E402  (型のみ)
from daytrade_bot.evaluation_window import EvaluationWindow  # noqa: E402  (型のみ)
from daytrade_bot.replay import (  # noqa: E402
    CostConfig,  # 実体は daytrade_bot.config (replay が import して再輸出)
    EngineConfig,
    G1MathConfig,
    LockedSizingParams,
    ReplayResult,
    run_historical_replay,
    validate_limit_flags_coverage,
)
from daytrade_bot.sc1_alpha_stop import (  # noqa: E402
    AlphaStopReport,
    StopRatioObservation,
)
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402

# 正式モードで True を必須とする EngineConfig フラグ (順序はエラーメッセージ用)。
FORMAL_REQUIRED_FLAGS: tuple[str, ...] = (
    "apply_ev1_guards",
    "apply_topix500_ticks",
    "apply_imp1_filter",
    "require_complete_day_inputs",
)


def validate_formal_engine_config(engine_cfg: object) -> None:
    """正式モードの EngineConfig を検証する (fail-closed)。

    EngineConfig でなければ ValueError。必須4フラグのうち True でないものが
    あれば、そのフラグ名を列挙して ValueError。
    """
    if not isinstance(engine_cfg, EngineConfig):
        raise ValueError("engine_cfg must be a replay.EngineConfig")
    disabled = [
        name for name in FORMAL_REQUIRED_FLAGS if getattr(engine_cfg, name) is not True
    ]
    if disabled:
        raise ValueError(
            f"formal EIN-3 run requires EngineConfig flags True: disabled={disabled}"
        )


def _validate_sizing_audit(
    *,
    window: EvaluationWindow,
    pmax: Decimal,
    locked: LockedSizingParams,
    math_cfg: G1MathConfig,
    alpha_stop_report: AlphaStopReport | None,
    alpha_stop_observations: Sequence[StopRatioObservation] | None,
    alpha_stop_layer_by_date: Mapping[date, str] | None,
) -> None:
    """CA-1 S6: S3 fitted 窓監査の実行前ゲート (fail-closed)。

    3点 (report / observations / layer_by_date) は全有か全無かのみ受理し、
    一部だけの供給は ValueError。供給時は
    audit_alpha_stop_fitted_window (凍結窓全体への split_layers 再計算で
    名札付け替え・OOS 観測を拒否) → audit_locked_sizing (locked が報告の
    層別 p75 max と同一 math_cfg の式から作られていることを照合) の順に
    通し、最後に引数 pmax == locked.p_max を要求する。
    CausalAuditViolation はそのまま伝播する。未供給時は検証しない
    (従来挙動と完全一致)。
    """
    supplied = (
        alpha_stop_report is not None,
        alpha_stop_observations is not None,
        alpha_stop_layer_by_date is not None,
    )
    if not any(supplied):
        return
    if not all(supplied):
        raise ValueError(
            "CA-1 S6 sizing audit requires all of alpha_stop_report, "
            "alpha_stop_observations and alpha_stop_layer_by_date "
            f"(got report={supplied[0]}, observations={supplied[1]}, "
            f"layer_by_date={supplied[2]})"
        )
    audit_alpha_stop_fitted_window(
        alpha_stop_observations, alpha_stop_layer_by_date, window
    )
    audit_locked_sizing(locked, alpha_stop_report, math_cfg)
    if pmax != locked.p_max:
        raise ValueError("pmax must equal locked.p_max when the CA-1 S6 "
                         "sizing audit is supplied")


def _validate_inputs_seq(
    inputs_seq: object,
) -> tuple[Ein2EvaluationDayInputs, ...]:
    if (
        isinstance(inputs_seq, (str, bytes, bytearray, Mapping))
        or not isinstance(inputs_seq, Sequence)
    ):
        raise ValueError("inputs_seq must be a sequence of EIN-2 official inputs")
    seq = tuple(inputs_seq)
    if not seq:
        raise ValueError("inputs_seq is empty: nothing to run")
    verified = tuple(require_official_evaluation_inputs(x) for x in seq)
    prev: date | None = None
    for inputs in verified:
        d = inputs.evaluation_day
        if isinstance(d, datetime) or not isinstance(d, date):
            raise ValueError("inputs.evaluation_day must be a date")
        if prev is not None and d <= prev:
            raise ValueError(
                "inputs_seq evaluation_day must be strictly increasing "
                f"without duplicates: {d.isoformat()} after {prev.isoformat()}"
            )
        prev = d
    return verified


def _validate_natr_tables_by_date(
    natr_tables_by_date: object,
    verified: Sequence[Ein2EvaluationDayInputs],
) -> None:
    """SP-18 S5: 日付キー集合 == inputs_seq の evaluation_day 集合 (ファイルアクセス前)。

    各日の表の中身 (キー集合 == new_codes・値型) はステップA アダプタが検証する。
    """
    if isinstance(natr_tables_by_date, (str, bytes, bytearray)) or not isinstance(
        natr_tables_by_date, Mapping
    ):
        raise ValueError(
            "natr_tables_by_date must be a mapping of date -> NATR table, "
            f"got {type(natr_tables_by_date).__name__}"
        )
    for key in natr_tables_by_date:
        if isinstance(key, datetime) or not isinstance(key, date):
            raise ValueError(
                f"natr_tables_by_date key must be a date, got {type(key).__name__}"
            )
    keys = set(natr_tables_by_date)
    days = {inputs.evaluation_day for inputs in verified}
    if keys != days:
        raise ValueError(
            "natr_tables_by_date keys must equal inputs_seq evaluation days: "
            f"missing={[d.isoformat() for d in sorted(days - keys)]}, "
            f"extra={[d.isoformat() for d in sorted(keys - days)]}"
        )


def _validate_limit_flags_tables_by_date(
    limit_flags_tables_by_date: object,
    verified: Sequence[Ein2EvaluationDayInputs],
) -> None:
    """PLM-2 S3: 日付キー集合 == inputs_seq の evaluation_day 集合 (ファイルアクセス前)。

    各日の表の中身 (キー集合 == registered − untradable・値域) はステップA
    アダプタが検証し、DayInput 化後の被覆は _replay_verified_inputs が
    replay 実行前に全日分を validate_limit_flags_coverage で検証する。
    """
    if isinstance(limit_flags_tables_by_date, (str, bytes, bytearray)) or not isinstance(
        limit_flags_tables_by_date, Mapping
    ):
        raise ValueError(
            "limit_flags_tables_by_date must be a mapping of date -> "
            f"limit flags table, got {type(limit_flags_tables_by_date).__name__}"
        )
    for key in limit_flags_tables_by_date:
        if isinstance(key, datetime) or not isinstance(key, date):
            raise ValueError(
                f"limit_flags_tables_by_date key must be a date, "
                f"got {type(key).__name__}"
            )
    keys = set(limit_flags_tables_by_date)
    days = {inputs.evaluation_day for inputs in verified}
    if keys != days:
        raise ValueError(
            "limit_flags_tables_by_date keys must equal inputs_seq "
            f"evaluation days: missing={[d.isoformat() for d in sorted(days - keys)]}, "
            f"extra={[d.isoformat() for d in sorted(keys - days)]}"
        )


def run_official_replay(
    inputs_seq: Sequence[Ein2EvaluationDayInputs],
    *,
    window: EvaluationWindow,
    cache_dir: Path | str,
    pmax: Decimal,
    expected_digests: EvaluationDigests,
    engine_cfg: EngineConfig,
    orb_params: OrbParams = OrbParams(),
    cost_cfg: CostConfig = CostConfig(),
    risk_cfg=None,
    math_cfg: G1MathConfig,
    locked: LockedSizingParams,
    natr_tables_by_date: Mapping[date, Mapping[str, Decimal | None]] | None = None,
    limit_flags_tables_by_date: Mapping[
        date, Mapping[str, tuple[int, int]]
    ]
    | None = None,
    alpha_stop_report: AlphaStopReport | None = None,
    alpha_stop_observations: Sequence[StopRatioObservation] | None = None,
    alpha_stop_layer_by_date: Mapping[date, str] | None = None,
) -> ReplayResult:
    """EIN-2 公式入力列から正式 replay を実行する (fail-closed)。

    順序 (厳密):
      1. validate_formal_engine_config (ファイルアクセス・replay より前)。
      1b. CA-1 S6 サイジング監査3点が供給された場合のみ
          _validate_sizing_audit (fitted 窓監査 + locked 照合 +
          pmax == locked.p_max)。入力列検証・ファイルアクセスより前。
      2. inputs_seq 検証: str/bytes/Mapping でない非空 Sequence、各要素が
         require_official_evaluation_inputs を通過、evaluation_day は date
         (datetime 拒否) で重複なし昇順。違反は ValueError。
      2b. natr_tables_by_date 指定時のみ、日付キー集合 == inputs_seq の
         evaluation_day 集合を検証 (欠落・余分は ValueError、ファイルアクセス前)。
      3. 各日を build_official_day_input で DayInput 化 (ステップA)。
         natr_tables_by_date 指定時は当日の表を natr_table として渡し、
         アダプタがキー集合 == new_codes・値型を分足アクセス前に検証する。
      4. 各 DayInput を audit_dayinput_against_ein2 で照合 (CA-1 S4。
         CausalAuditViolation はそのまま伝播)。
      5. run_historical_replay。
      6. verify_replay_subuniverse_against_ein2 で事後照合 (ステップB)。
      7. ReplayResult を返す。

    expected_digests は単一の EvaluationDigests を全日に使う。呼び出し側は
    評価窓全体で共通の三つ組 (dataset_digest・aux_dataset_digest・
    rolls_digest) を渡す前提で、日ごとに三つ組が異なる入力列はステップA の
    digest 照合で ValueError になる。

    natr_tables_by_date (SP-18 S5、任意): 日付 → build_natr_table の
    {code: Decimal|None}。None なら従来挙動と完全一致 (DayInput.natr_by_code
    は空)。NATR は候補別の任意入力なので FORMAL_REQUIRED_FLAGS には含めない。
    表を渡すだけでは replay の apply_natr_filter は有効化されず、フィルターの
    有無は engine_cfg の設定だけで決まる。

    limit_flags_tables_by_date (PLM-2 S3、任意): 日付 →
    build_limit_flags_table の {code: (UL, LL)}。None なら従来挙動と完全一致
    (DayInput.limit_flags_by_code は空で、replay はフラグ無し銘柄の従来判定)。
    指定時は全日分を DayInput 化した後・replay 実行前に
    validate_limit_flags_coverage (untradable は日足行不在のため exempt)
    で被覆を事前検証する。CA-1 S4 照合には含めない (封印欄は EIN-2 公式
    入力の欄でなく、アダプタ検証＋本被覆検証で担保する。PLM-2 S3 裁定)。
    """
    # 1. 正式モード EngineConfig。
    validate_formal_engine_config(engine_cfg)

    # 1b. CA-1 S6 サイジング監査 (供給時のみ、ファイルアクセス前)。
    _validate_sizing_audit(
        window=window,
        pmax=pmax,
        locked=locked,
        math_cfg=math_cfg,
        alpha_stop_report=alpha_stop_report,
        alpha_stop_observations=alpha_stop_observations,
        alpha_stop_layer_by_date=alpha_stop_layer_by_date,
    )

    # 2. 入力列。
    verified = _validate_inputs_seq(inputs_seq)

    # 3〜5. DayInput 化 → S4 監査 → replay (ステップB は含まない)。
    result = _replay_verified_inputs(
        verified,
        window=window,
        cache_dir=cache_dir,
        pmax=pmax,
        expected_digests=expected_digests,
        engine_cfg=engine_cfg,
        orb_params=orb_params,
        cost_cfg=cost_cfg,
        risk_cfg=risk_cfg,
        math_cfg=math_cfg,
        locked=locked,
        natr_tables_by_date=natr_tables_by_date,
        limit_flags_tables_by_date=limit_flags_tables_by_date,
    )

    # 6. ステップB 事後照合。
    verify_replay_subuniverse_against_ein2(result, verified)

    # 7.
    return result


def _replay_verified_inputs(
    verified: tuple[Ein2EvaluationDayInputs, ...],
    *,
    window: EvaluationWindow,
    cache_dir: Path | str,
    pmax: Decimal,
    expected_digests: EvaluationDigests,
    engine_cfg: EngineConfig,
    orb_params: OrbParams,
    cost_cfg: CostConfig,
    risk_cfg,
    math_cfg: G1MathConfig,
    locked: LockedSizingParams,
    natr_tables_by_date: Mapping[date, Mapping[str, Decimal | None]] | None,
    limit_flags_tables_by_date: Mapping[
        date, Mapping[str, tuple[int, int]]
    ]
    | None = None,
) -> ReplayResult:
    """検証済み公式入力列を DayInput 化 → S4 監査 → replay まで実行する。

    ステップB 事後照合は含まない (呼び出し側の責務)。NATR 表の日付キー
    集合検証はファイルアクセス前にここで行う。
    """
    if natr_tables_by_date is not None:
        _validate_natr_tables_by_date(natr_tables_by_date, verified)
    if limit_flags_tables_by_date is not None:
        _validate_limit_flags_tables_by_date(limit_flags_tables_by_date, verified)

    day_inputs = [
        build_official_day_input(
            inputs,
            window=window,
            cache_dir=cache_dir,
            pmax=pmax,
            expected_digests=expected_digests,
            natr_table=(
                None
                if natr_tables_by_date is None
                else natr_tables_by_date[inputs.evaluation_day]
            ),
            limit_flags_table=(
                None
                if limit_flags_tables_by_date is None
                else limit_flags_tables_by_date[inputs.evaluation_day]
            ),
        )
        for inputs in verified
    ]

    if limit_flags_tables_by_date is not None:
        # PLM-2 S3: 全日分の被覆を replay 実行前に事前検証する (裁定 S3)。
        # untradable は当日日足行が無く列射影の対象外のため exempt とする。
        for day_input in day_inputs:
            validate_limit_flags_coverage(
                day_input, exempt_codes=day_input.untradable_codes
            )

    for day_input, inputs in zip(day_inputs, verified, strict=True):
        audit_dayinput_against_ein2(day_input, inputs)

    return run_historical_replay(
        day_inputs,
        orb_params=orb_params,
        cost_cfg=cost_cfg,
        risk_cfg=risk_cfg,
        math_cfg=math_cfg,
        locked=locked,
        engine_cfg=engine_cfg,
    )


def _validate_days(days: object) -> tuple[date, ...]:
    if (
        isinstance(days, (str, bytes, bytearray, Mapping))
        or not isinstance(days, Sequence)
    ):
        raise ValueError("days must be a sequence of dates")
    seq = tuple(days)
    if not seq:
        raise ValueError("days is empty: nothing to run")
    prev: date | None = None
    for d in seq:
        if isinstance(d, datetime) or not isinstance(d, date):
            raise ValueError("days entries must be dates (not datetime)")
        if prev is not None and d <= prev:
            raise ValueError(
                "days must be strictly increasing without duplicates: "
                f"{d.isoformat()} after {prev.isoformat()}"
            )
        prev = d
    return seq


def run_official_replay_sequential(
    build_inputs,
    days: Sequence[date],
    *,
    window: EvaluationWindow,
    cache_dir: Path | str,
    pmax: Decimal,
    expected_digests: EvaluationDigests,
    engine_cfg: EngineConfig,
    orb_params: OrbParams = OrbParams(),
    cost_cfg: CostConfig = CostConfig(),
    risk_cfg=None,
    math_cfg: G1MathConfig,
    locked: LockedSizingParams,
    natr_tables_by_date: Mapping[date, Mapping[str, Decimal | None]] | None = None,
    limit_flags_tables_by_date: Mapping[
        date, Mapping[str, tuple[int, int]]
    ]
    | None = None,
    alpha_stop_report: AlphaStopReport | None = None,
    alpha_stop_observations: Sequence[StopRatioObservation] | None = None,
    alpha_stop_layer_by_date: Mapping[date, str] | None = None,
) -> ReplayResult:
    """EIN-3 ステップE2: 動的持ち越しの順次ビルド手順 (fail-closed)。

    EIN-2 公式入力は replay 実行前に全日分を凍結するのが原則だが、
    close_only (EV-1 持ち越し) は前日までの replay 実績で初めて確定する。
    本手順はその循環を次の決定的な反復で解く:

      1. 宣言は全日 close_only=() で始める。
      2. build_inputs(day, carryover_codes) で全日分の公式入力を構築し、
         正式パイプライン (ステップA → S4 → replay) を実行する。
         ビルダーは要求した carryover_codes をそのまま subuniverse の
         close_only として宣言しなければならず、異なる宣言・異なる
         evaluation_day の返却は ValueError で拒否する (宣言の偽装防止)。
      3. subuniverse_diagnostics と宣言を日順に比べ、close_only が
         食い違う最古の日だけを replay 実績の close_only へ差し替えて
         2 へ戻る。ある日の実績 close_only はそれより前の日の入力だけで
         決まり、前の日は既に一致済みで不変なため、修正は前方へだけ
         進み、反復は営業日数+1 回以内に必ず収束する。収束しなければ
         ValueError。
      4. 全日の close_only が一致したらステップB 事後照合を通して返す。
         close_only 以外の欄の食い違いは本手順では直さず、ステップB の
         ValueError をそのまま伝播する。

    build_inputs は同一 (day, carryover_codes) に対して決定論的に同じ
    公式入力を返す前提で、再構築のたびに呼び直す。実データ実行時は
    EIN-2 ビルダーの build_day(carryover_codes=...) を束縛して渡す。
    """
    validate_formal_engine_config(engine_cfg)
    # CA-1 S6 サイジング監査 (供給時のみ)。反復ビルド・ファイルアクセス前、
    # ランナー全体で1回だけ通す (再宣言の反復では再監査しない)。
    _validate_sizing_audit(
        window=window,
        pmax=pmax,
        locked=locked,
        math_cfg=math_cfg,
        alpha_stop_report=alpha_stop_report,
        alpha_stop_observations=alpha_stop_observations,
        alpha_stop_layer_by_date=alpha_stop_layer_by_date,
    )
    ordered_days = _validate_days(days)
    if not callable(build_inputs):
        raise ValueError("build_inputs must be callable")

    carryover_by_day: dict[date, tuple[str, ...]] = {d: () for d in ordered_days}
    for _attempt in range(len(ordered_days) + 1):
        built: list[Ein2EvaluationDayInputs] = []
        for d in ordered_days:
            requested = carryover_by_day[d]
            inputs = build_inputs(d, requested)
            verified_one = require_official_evaluation_inputs(inputs)
            if verified_one.evaluation_day != d:
                raise ValueError(
                    "build_inputs returned inputs for a different day: "
                    f"requested {d.isoformat()}, got "
                    f"{verified_one.evaluation_day.isoformat()}"
                )
            declared = tuple(verified_one.subuniverse.close_only)
            if declared != requested:
                raise ValueError(
                    "build_inputs must declare exactly the requested "
                    f"carryover_codes as close_only for {d.isoformat()}: "
                    f"requested={requested}, declared={declared}"
                )
            built.append(verified_one)
        verified = _validate_inputs_seq(built)

        result = _replay_verified_inputs(
            verified,
            window=window,
            cache_dir=cache_dir,
            pmax=pmax,
            expected_digests=expected_digests,
            engine_cfg=engine_cfg,
            orb_params=orb_params,
            cost_cfg=cost_cfg,
            risk_cfg=risk_cfg,
            math_cfg=math_cfg,
            locked=locked,
            natr_tables_by_date=natr_tables_by_date,
            limit_flags_tables_by_date=limit_flags_tables_by_date,
        )

        mismatch_day: date | None = None
        for diag, inputs in zip(
            result.subuniverse_diagnostics, verified, strict=True
        ):
            actual = tuple(diag.selection.close_only)
            if actual != tuple(inputs.subuniverse.close_only):
                mismatch_day = inputs.evaluation_day
                carryover_by_day[mismatch_day] = actual
                break
        if mismatch_day is None:
            verify_replay_subuniverse_against_ein2(result, verified)
            return result

    raise ValueError(
        "sequential carryover resolution did not converge within "
        f"{len(ordered_days) + 1} attempts"
    )
