"""EIN-3 ステップA: EIN-2 公式入力から replay.DayInput を組み立てる正式入口。

EIN-2 ビルダー出力 (Ein2EvaluationDayInputs) と凍結済み評価窓だけを入力に、
replay が補助マップのキー欠落を既定値 (adj=1.0・業種 UNKNOWN・RVOL 不発火)
で黙って素通りする穴を、組み立て時点の fail-closed 検証で塞ぐ。

検証順序 (2026-12-18 担当裁定 §2-1/2-2):
  1. require_official_evaluation_inputs で公式入力のみ受理。
  2. window 型・window.dataset_digest == inputs.minute_dataset_digest・
     expected_digests (ein4 EvaluationDigests) の三つ組が inputs と一致・
     evaluation_day ∈ window.days。
  3. (ステップE) close_only (宣言済み持ち越し) を受理する。
     carryover_master_fallback_asof はキーが全て close_only の内側の
     ときだけ受理し (EIN-2 が監査用に残した旧マスタ出所そのもの)、
     close_only 外への注入は拒否する。宣言された持ち越しが replay の
     実際の持ち越しと一致するかはステップB事後照合が担保する。
  4. 全キー・要素の5文字J-Quantsコード検証。
  5. 欄別被覆検証 (R=registered=close_only+new_codes,
     N=new_codes, U=untradable_adj_absent_codes)。
  6. (SP-18 S5) natr_table 指定時のみ NATR 表の受け渡し検証: Mapping であること、
     全キーが5文字正準コード、キー集合 == N (欠落・余分とも拒否)、値は None
     (履歴不足の明示値) または有限・非負 Decimal (bool・float・NaN・±inf・負値は
     拒否)。未指定 (None) なら DayInput.natr_by_code は従来どおり空。
     NATR 表は Ein2EvaluationDayInputs の欄ではなく、呼び出し側が
     Ein2EvaluationInputBuilder.build_natr_table の結果を別途保持して渡す。
  6b. (PLM-2 S3) limit_flags_table 指定時のみ UL/LL 封印表の受け渡し検証:
     Mapping であること、全キーが5文字正準コード、キー集合 == R − U
     (当日日足行が無く列射影の対象外の untradable を除く registered 全体。
     欠落・余分とも拒否)、値は (UL, LL) の長さ2列で各要素が bool でない
     整数 0/1。通れば DayInput.limit_flags_by_code へ渡す。未指定 (None)
     なら従来どおり空 (replay 側はフラグ無し銘柄の従来判定へ倒れる)。
     封印表は Ein2EvaluationDayInputs の欄ではなく、呼び出し側が
     Ein2EvaluationInputBuilder.build_limit_flags_table の結果を別途保持
     して渡す (NATR 表の先例)。CA-1 S4 照合には含めない: 封印欄は EIN-2
     公式入力との完全一致対象ではなく、本検証＋正式ランナー入口の被覆
     検証 (validate_limit_flags_coverage) で担保する (PLM-2 S3 裁定)。
  7. UCAP-1 再選択一致 (select_preopen_subuniverse の再計算 == inputs.subuniverse)。
  8. R ⊆ window.codes。
  9. 以上が全て済んでから、R (registered 順) で load_evaluation_day
     経由でのみ分足を読む (close_only 銘柄の決済用バーも含む)。
  10. U の各銘柄は当日バー0本。DayInput.untradable_codes へ U を渡し、
     replay 正式モードの adj 完全性検証と整合させる。

EIN-3 ステップB: verify_replay_subuniverse_against_ein2 は replay 実行後の
事後照合 (純粋関数)。ReplayResult.subuniverse_diagnostics の日付列と日別
selection を EIN-2 公式入力の evaluation_day / subuniverse と突き合わせる。
replay は変更せず、結果を読むだけ。

CA-1 監査モジュール (ca1_causal_audit) には依存しない (S4 照合はテスト側のみ)。
実データ実行・OOS開封・実口座接続・実発注は含まない。
"""
from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from .ein2_evaluation_inputs import (
    Ein2EvaluationDayInputs,
    require_official_evaluation_inputs,
    validate_jquants_code5,
)
from .ein4_digest_gate import DIGEST_FIELDS, EvaluationDigests
from .evaluation_window import EvaluationWindow, load_evaluation_day
from .replay import DailySubuniverseDiagnostic, DayInput, ReplayResult
from .subuniverse_selector import SubuniverseSelection, select_preopen_subuniverse

# SubuniverseSelection の照合対象欄 (エラーメッセージには欄名だけを出す)。
_SELECTION_FIELDS: tuple[str, ...] = (
    "close_only",
    "new_codes",
    "eligible_before_cap",
    "capped_out",
    "pmax_missing_close",
    "pmax_excluded",
)

# ein4 EvaluationDigests の各欄 → Ein2EvaluationDayInputs 側の対応欄。
_DIGEST_TO_INPUTS_FIELD: Mapping[str, str] = {
    "dataset_digest": "minute_dataset_digest",
    "aux_dataset_digest": "aux_dataset_digest",
    "rolls_digest": "rolls_digest",
}
if tuple(_DIGEST_TO_INPUTS_FIELD) != DIGEST_FIELDS:  # ein4 側の欄変更を import 時に検知
    raise ImportError("ein4 DIGEST_FIELDS changed; update EIN-3 digest mapping")


def _is_finite_decimal(value: object) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, Decimal)
        and value.is_finite()
    )


def _require_mapping(value: object, what: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{what} must be a mapping")
    return value


def _require_code_sequence(value: object, what: str) -> tuple[str, ...]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(value, Sequence):
        raise ValueError(f"{what} must be an ordered sequence of codes")
    out = tuple(value)
    for c in out:
        validate_jquants_code5(c, what)
    return out


def _check_digests(
    inputs: Ein2EvaluationDayInputs,
    window: EvaluationWindow,
    expected_digests: EvaluationDigests,
) -> None:
    if window.dataset_digest != inputs.minute_dataset_digest:
        raise ValueError(
            "window.dataset_digest does not match inputs.minute_dataset_digest"
        )
    if not isinstance(expected_digests, EvaluationDigests):
        raise ValueError("expected_digests must be EvaluationDigests")
    mismatched = [
        name
        for name, inputs_field in _DIGEST_TO_INPUTS_FIELD.items()
        if getattr(expected_digests, name) != getattr(inputs, inputs_field)
    ]
    if mismatched:
        raise ValueError(f"expected_digests mismatch against inputs: {mismatched}")


def _validate_all_codes5(inputs: Ein2EvaluationDayInputs) -> None:
    """全キー・全要素の5文字正準コード検証 (所属・被覆検証より前)。"""
    _require_code_sequence(inputs.ranked_codes, "ranked_codes")
    _require_code_sequence(
        inputs.untradable_adj_absent_codes, "untradable_adj_absent_codes"
    )
    sub = inputs.subuniverse
    for what in _SELECTION_FIELDS:
        _require_code_sequence(getattr(sub, what), f"subuniverse.{what}")
    for what in ("prev_closes", "sector_map", "topix500", "adj_factors", "rvol", "ex_rt"):
        mapping = _require_mapping(getattr(inputs, what), what)
        for key in mapping:
            validate_jquants_code5(key, f"{what} key")
    fallback = _require_mapping(
        inputs.carryover_master_fallback_asof, "carryover_master_fallback_asof"
    )
    for key in fallback:
        validate_jquants_code5(key, "carryover_master_fallback_asof key")


def _validate_coverage(inputs: Ein2EvaluationDayInputs) -> None:
    """欄別被覆検証。R=registered, N=new_codes, U=untradable_adj_absent_codes。"""
    registered = tuple(inputs.subuniverse.registered)
    new_codes = tuple(inputs.subuniverse.new_codes)
    close_only = tuple(inputs.subuniverse.close_only)
    untradable = tuple(inputs.untradable_adj_absent_codes)
    r_set, n_set, u_set = set(registered), set(new_codes), set(untradable)
    if len(r_set) != len(registered):
        raise ValueError("subuniverse.registered contains duplicate codes")
    if len(u_set) != len(untradable):
        raise ValueError("untradable_adj_absent_codes contains duplicate codes")
    # close_only と new_codes は素でなければならない (selector の不変条件。
    # registered の重複検査でも落ちるが、欄名を明示して先に止める)。
    overlap = sorted(set(close_only) & n_set)
    if overlap:
        raise ValueError(
            f"subuniverse.close_only overlaps new_codes: {overlap}"
        )
    if set(close_only) | n_set != r_set:
        raise ValueError(
            "subuniverse.registered must equal close_only + new_codes"
        )
    # 旧マスタ出所 (fallback) は持ち越し銘柄だけに付く (EIN-2 の不変条件を
    # replace 注入に対しても再検証する)。
    fallback_outside = sorted(
        set(inputs.carryover_master_fallback_asof) - set(close_only)
    )
    if fallback_outside:
        raise ValueError(
            "carryover_master_fallback_asof keys must be within "
            f"subuniverse.close_only: {fallback_outside}"
        )
    # 当日バー0本検証は R の読込結果で行うため U ⊆ R を要求する
    # (ステップE: U は新規枠だけでなく持ち越し銘柄にも付きうる)。
    if not u_set <= r_set:
        raise ValueError(
            f"untradable_adj_absent_codes outside registered: "
            f"{sorted(u_set - r_set)}"
        )

    # adj_factors: キー集合 == R − U、値は有限正 Decimal。
    adj = inputs.adj_factors
    expected_adj = r_set - u_set
    if set(adj) != expected_adj:
        raise ValueError(
            f"adj_factors keys must equal registered - untradable: "
            f"missing={sorted(expected_adj - set(adj))}, "
            f"extra={sorted(set(adj) - expected_adj)}"
        )
    for code, v in adj.items():
        if not _is_finite_decimal(v) or v <= 0:
            raise ValueError(
                f"adj_factors[{code}] must be a finite positive Decimal, got {v!r}"
            )

    # CCA-1 S3 (裁定 D6): ex_rt は adj_factors と同一の被覆 (R − U) を要求し、
    # 値は {1, 2, 3, None} のみ (bool は int として受理しない)。
    ex_rt = inputs.ex_rt
    if set(ex_rt) != expected_adj:
        raise ValueError(
            f"ex_rt keys must equal registered - untradable: "
            f"missing={sorted(expected_adj - set(ex_rt))}, "
            f"extra={sorted(set(ex_rt) - expected_adj)}"
        )
    for code, v in ex_rt.items():
        if v is not None and (isinstance(v, bool) or v not in (1, 2, 3)):
            raise ValueError(
                f"ex_rt[{code}] must be 1, 2, 3 or None, got {v!r}"
            )

    # rvol: キー集合 == N、値は None または有限 >= 0 Decimal。
    rvol = inputs.rvol
    if set(rvol) != n_set:
        raise ValueError(
            f"rvol keys must equal new_codes: "
            f"missing={sorted(n_set - set(rvol))}, extra={sorted(set(rvol) - n_set)}"
        )
    for code, v in rvol.items():
        if v is None:
            continue
        if not _is_finite_decimal(v) or v < 0:
            raise ValueError(
                f"rvol[{code}] must be None or a finite non-negative Decimal, "
                f"got {v!r}"
            )

    # sector_map / topix500 / prev_closes: R を包含 (余剰キーは許す)、値型を全キーで検証。
    for what, mapping in (
        ("sector_map", inputs.sector_map),
        ("topix500", inputs.topix500),
        ("prev_closes", inputs.prev_closes),
    ):
        missing = [c for c in registered if c not in mapping]
        if missing:
            raise ValueError(f"{what} missing registered codes: {missing}")
    for code, v in inputs.sector_map.items():
        if not isinstance(v, str):
            raise ValueError(f"sector_map[{code}] must be str, got {v!r}")
    for code, v in inputs.topix500.items():
        if not isinstance(v, bool):
            raise ValueError(f"topix500[{code}] must be bool, got {v!r}")
    for code, v in inputs.prev_closes.items():
        if not _is_finite_decimal(v) or v <= 0:
            raise ValueError(
                f"prev_closes[{code}] must be a finite positive Decimal, got {v!r}"
            )

    # ranked_codes: 重複なし、N を包含。
    ranked = tuple(inputs.ranked_codes)
    if len(set(ranked)) != len(ranked):
        raise ValueError("ranked_codes contains duplicate codes")
    missing_ranked = [c for c in new_codes if c not in set(ranked)]
    if missing_ranked:
        raise ValueError(f"ranked_codes missing new_codes: {missing_ranked}")


def _validate_natr_table(
    natr_table: object, new_codes: Sequence[str]
) -> dict[str, Decimal | None]:
    """SP-18 S5: NATR 表の受け渡し検証 (分足アクセスより前)。

    キー集合 == new_codes、値は None または有限・非負 Decimal。
    エラーメッセージにはコードと型名だけを出し、数値は出さない。
    """
    if isinstance(natr_table, (str, bytes, bytearray)) or not isinstance(
        natr_table, Mapping
    ):
        raise ValueError(
            f"natr_table must be a mapping of code -> Decimal|None, "
            f"got {type(natr_table).__name__}"
        )
    for key in natr_table:
        validate_jquants_code5(key, "natr_table key")
    n_set = set(new_codes)
    keys = set(natr_table)
    if keys != n_set:
        raise ValueError(
            f"natr_table keys must equal new_codes: "
            f"missing={sorted(n_set - keys)}, extra={sorted(keys - n_set)}"
        )
    for code, v in natr_table.items():
        if v is None:
            continue
        if not _is_finite_decimal(v) or v < 0:
            raise ValueError(
                f"natr_table[{code}] must be None or a finite non-negative "
                f"Decimal (got {type(v).__name__})"
            )
    return dict(natr_table)


def _validate_limit_flags_table(
    limit_flags_table: object,
    registered: Sequence[str],
    untradable: Sequence[str],
) -> dict[str, tuple[int, int]]:
    """PLM-2 S3: UL/LL 封印表の受け渡し検証 (分足アクセスより前)。

    キー集合 == registered − untradable (行不在の untradable は列射影の
    対象外)、値は (UL, LL) の長さ2列で各要素は bool でない整数 0/1。
    """
    if isinstance(limit_flags_table, (str, bytes, bytearray)) or not isinstance(
        limit_flags_table, Mapping
    ):
        raise ValueError(
            f"limit_flags_table must be a mapping of code -> (UL, LL), "
            f"got {type(limit_flags_table).__name__}"
        )
    for key in limit_flags_table:
        validate_jquants_code5(key, "limit_flags_table key")
    expected = set(registered) - set(untradable)
    keys = set(limit_flags_table)
    if keys != expected:
        raise ValueError(
            f"limit_flags_table keys must equal registered - untradable: "
            f"missing={sorted(expected - keys)}, extra={sorted(keys - expected)}"
        )
    out: dict[str, tuple[int, int]] = {}
    for code, pair in limit_flags_table.items():
        if (
            isinstance(pair, (str, bytes, bytearray))
            or not isinstance(pair, Sequence)
            or len(pair) != 2
            or any(
                isinstance(v, bool) or not isinstance(v, int) or v not in (0, 1)
                for v in pair
            )
        ):
            raise ValueError(
                f"limit_flags_table[{code}] must be (UL, LL) with each 0 or 1"
            )
        out[code] = (pair[0], pair[1])
    return out


def build_official_day_input(
    inputs: Ein2EvaluationDayInputs,
    *,
    window: EvaluationWindow,
    cache_dir: Path | str,
    pmax: Decimal,
    expected_digests: EvaluationDigests,
    natr_table: Mapping[str, Decimal | None] | None = None,
    limit_flags_table: Mapping[str, tuple[int, int]] | None = None,
) -> DayInput:
    """EIN-2 公式入力から正式評価用 DayInput を組み立てる (fail-closed)。

    分足ファイルへのアクセスは全検証の完了後に、N の順で
    load_evaluation_day 経由でのみ行う。

    natr_table (SP-18 S5、任意): build_natr_table が返す {code: Decimal|None}。
    指定時はキー集合 == new_codes と値型を分足アクセス前に検証し、通れば
    DayInput.natr_by_code へ渡す。None なら natr_by_code は既定の空マップ
    (従来挙動と完全一致)。表を渡すだけでは replay の NATR フィルターは
    有効化されない (EngineConfig 側の設定に従う)。

    limit_flags_table (PLM-2 S3、任意): build_limit_flags_table が返す
    {code: (UL, LL)}。指定時はキー集合 == registered − untradable と値域を
    分足アクセス前に検証し、通れば DayInput.limit_flags_by_code へ渡す。
    None なら limit_flags_by_code は既定の空マップ (従来挙動と完全一致)。
    """
    
    # 1. 公式入力のみ受理。
    verified = require_official_evaluation_inputs(inputs)

    # 2. 窓・digest 三つ組・評価日。
    if not isinstance(window, EvaluationWindow):
        raise ValueError("window must be an EvaluationWindow")
    _check_digests(verified, window, expected_digests)
    d = verified.evaluation_day
    if isinstance(d, datetime) or not isinstance(d, date):
        raise ValueError("inputs.evaluation_day must be a date")
    if d not in window.days:
        raise ValueError(
            f"evaluation_day outside evaluation window "
            f"({window.start.isoformat()}..{window.end.isoformat()}): "
            f"{d.isoformat()}"
        )

    # 3. (ステップE) close_only は受理する。fallback の close_only 内側
    # 検証は被覆検証 (手順5) で行う。

    # 4. 5文字正準コード。
    _validate_all_codes5(verified)

    # 5. 欄別被覆。
    _validate_coverage(verified)

    # 6. NATR 表の受け渡し検証 (指定時のみ。分足アクセスより前)。
    natr_by_code: dict[str, Decimal | None] | None = None
    if natr_table is not None:
        natr_by_code = _validate_natr_table(
            natr_table, tuple(verified.subuniverse.new_codes)
        )

    # 6b. PLM-2 S3: UL/LL 封印表の受け渡し検証 (指定時のみ。分足アクセスより前)。
    limit_flags_by_code: dict[str, tuple[int, int]] | None = None
    if limit_flags_table is not None:
        limit_flags_by_code = _validate_limit_flags_table(
            limit_flags_table,
            tuple(verified.subuniverse.registered),
            tuple(verified.untradable_adj_absent_codes),
        )

    # 7. UCAP-1 再選択一致。
    reselected = select_preopen_subuniverse(
        verified.ranked_codes,
        verified.prev_closes,
        pmax,
        carryover_codes=verified.subuniverse.close_only,
    )
    if reselected != verified.subuniverse:
        raise ValueError(
            "UCAP-1 reselection mismatch: subuniverse recomputed from "
            "ranked_codes/prev_closes/pmax differs from inputs.subuniverse"
        )

    # 8. R ⊆ window.codes (ステップE: close_only も窓内を要求する)。
    new_codes = tuple(verified.subuniverse.new_codes)
    registered = tuple(verified.subuniverse.registered)
    window_codes = frozenset(window.codes)
    outside = [c for c in registered if c not in window_codes]
    if outside:
        raise ValueError(f"registered codes outside evaluation window: {outside}")

    # 9. ここで初めて分足を読む (R の順、load_evaluation_day 経由のみ)。
    bars_by_code = {
        code: list(load_evaluation_day(window, cache_dir, code, d))
        for code in registered
    }

    # 10. untradable 銘柄は当日バー0本。
    with_bars = [
        c for c in verified.untradable_adj_absent_codes if bars_by_code[c]
    ]
    if with_bars:
        raise ValueError(
            f"untradable_adj_absent codes must have zero bars on "
            f"{d.isoformat()}: {with_bars}"
        )

    extra: dict[str, Any] = {}
    if natr_by_code is not None:
        extra["natr_by_code"] = natr_by_code  # None 指定時は DayInput の既定 (空) のまま
    if limit_flags_by_code is not None:
        extra["limit_flags_by_code"] = limit_flags_by_code
    return DayInput(
        trading_date=d,
        bars_by_code=bars_by_code,
        prev_closes=dict(verified.prev_closes),
        topix500_codes=verified.topix500_codes,
        sector_map=dict(verified.sector_map),
        rvol_by_code=dict(verified.rvol),
        adj_factors=dict(verified.adj_factors),
        ex_rt_by_code=dict(verified.ex_rt),
        ranked_codes=verified.ranked_codes,
        untradable_codes=tuple(verified.untradable_adj_absent_codes),
        **extra,
    )


def verify_replay_subuniverse_against_ein2(
    result: ReplayResult,
    inputs_seq: Sequence[Ein2EvaluationDayInputs],
) -> None:
    """replay 結果の日別サブユニバース選択を EIN-2 公式入力と照合する (fail-closed)。

    照合対象は result.subuniverse_diagnostics だけ (trades 等の他欄は読まない)。
    日付列 (件数・順序) と各日の selection == inputs.subuniverse を要求し、
    食い違いは ValueError (評価日と欄名のみを含み、価格等の数値は出さない)。
    EV-1 持ち越しで replay 側 close_only が非空になった翌日は、EIN-2 側
    subuniverse に同じ持ち越しが宣言されていなければここで検知される
    (ステップE: 宣言と実績が一致する場合は通過する)。
    """
    if not isinstance(result, ReplayResult):
        raise ValueError("result must be a replay.ReplayResult")
    if (
        isinstance(inputs_seq, (str, bytes, bytearray, Mapping))
        or not isinstance(inputs_seq, Sequence)
    ):
        raise ValueError("inputs_seq must be a sequence of EIN-2 official inputs")
    seq = tuple(inputs_seq)
    if not seq:
        raise ValueError("inputs_seq is empty: nothing to verify")
    verified = tuple(require_official_evaluation_inputs(x) for x in seq)

    days: list[date] = []
    for inputs in verified:
        d = inputs.evaluation_day
        if isinstance(d, datetime) or not isinstance(d, date):
            raise ValueError("inputs.evaluation_day must be a date")
        if days and d <= days[-1]:
            raise ValueError(
                "inputs_seq evaluation_day must be strictly increasing: "
                f"{d.isoformat()} after {days[-1].isoformat()}"
            )
        days.append(d)

    diagnostics = result.subuniverse_diagnostics
    if (
        isinstance(diagnostics, (str, bytes, bytearray))
        or not isinstance(diagnostics, Sequence)
    ):
        raise ValueError("result.subuniverse_diagnostics must be a sequence")
    if len(diagnostics) != len(verified):
        raise ValueError(
            "subuniverse_diagnostics length does not match inputs_seq: "
            f"{len(diagnostics)} != {len(verified)}"
        )

    for diag, inputs, d in zip(diagnostics, verified, days):
        if not isinstance(diag, DailySubuniverseDiagnostic):
            raise ValueError(
                f"subuniverse_diagnostics entry for {d.isoformat()} must be "
                "DailySubuniverseDiagnostic"
            )
        diag_day = diag.trading_date
        if (
            isinstance(diag_day, datetime)
            or not isinstance(diag_day, date)
            or diag_day != d
        ):
            raise ValueError(
                f"subuniverse_diagnostics trading_date mismatch: "
                f"expected {d.isoformat()}, got {diag_day!r}"
            )
        selection = diag.selection
        if not isinstance(selection, SubuniverseSelection):
            raise ValueError(
                f"subuniverse_diagnostics selection on {d.isoformat()} must be "
                "SubuniverseSelection"
            )
        expected = inputs.subuniverse
        mismatched = [
            name
            for name in _SELECTION_FIELDS
            if getattr(selection, name) != getattr(expected, name)
        ]
        if mismatched or selection != expected:
            raise ValueError(
                f"replay subuniverse selection mismatch against EIN-2 on "
                f"{d.isoformat()}: fields={mismatched or ['<other>']}"
            )
