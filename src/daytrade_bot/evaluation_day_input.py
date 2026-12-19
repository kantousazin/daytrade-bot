"""凍結済み評価窓に拘束された評価用 DayInput 組み立てローダ。

分足の読み込みは evaluation_window.load_evaluation_day() だけを通し、
minute_pipeline.load_day を直接呼ばない。窓外の営業日・銘柄および対象外銘柄の
混入、不正な前日終値などは、最初のファイルアクセスより前にすべて ValueError で
拒否する。evaluation_window 側へ replay 依存を持ち込まないため独立モジュールに置く。

EIN-3（ガード連動の入力完全性検証）:
  replay 側は補助マップのキー欠落を「adj=1.0・業種 UNKNOWN 独立・RVOL 不発火」として
  黙って素通りするため、ガードを有効にした評価でマップが欠けていても気付けない。
  そこで enabled_guards に有効化するガード名を渡すと、そのガードが参照する入力が
  対象銘柄 codes に対して完全であることを、最初のファイルアクセスより前に検証する
  （欠落は銘柄コードを明示して ValueError）。enabled_guards が空なら従来挙動と完全一致。

  連動表（ガード名 → 必須入力と値の規約）:
    EV-1        → adj_factors 必須（None 不可）、キー集合 == codes、
                  各値は有限かつ > 0 の Decimal
    PH-3        → sector_map 必須（None 不可）、キー集合 == codes、
                  各値は str または None（None は明示的な業種不明。キー欠落とは区別）
    IMP-1       → rvol_by_code 必須（None 不可）、キー集合 == codes、
                  各値は有限かつ >= 0 の Decimal または None（None は正当な不発火。
                  キー欠落とは区別）
    UCAP-1      → ranked_codes 必須（None 不可。挿入順フォールバックを禁止）
    PRICE_LIMIT → prev_closes のキー集合 == codes（Pmax 判定と制限値幅ガードが
                  同一の前日終値を参照する前提）
    TOPIX500    → topix500_codes の明示指定必須（未指定 None 不可）。空集合の明示は
                  「当日 TOPIX500 構成銘柄なし」として正当に通過する（未指定と区別）。
                  ガード未指定時は従来どおり未指定を空集合として扱う

  銘柄コードの5文字表記検証（無条件。ガード連動ではない）:
    codes の全要素、prev_closes／sector_map／rvol_by_code／adj_factors の全キー
    （None のマップはスキップ）、topix500_codes・ranked_codes の全要素が
    J-Quants 正準コード [0-9A-Z]{5} であることを、所属検証（窓内・codes 内）より前、
    かつ最初のファイルアクセスより前に検証する。4文字コード・小文字・前後空白・
    非str はすべて ValueError（メッセージに対象名と問題のコードを含む）。
    検証は ein2_evaluation_inputs.validate_jquants_code5 を再利用する。

  ranked_codes（UCAP-1 の当月 PiT ランキング順）は指定時、str/bytes でない
  Sequence・全要素 str・重複なし・集合が codes と完全一致（順序は codes と
  異なってよい）であることを検証し、DayInput.ranked_codes へ tuple で渡す。
  未指定なら DayInput.ranked_codes は None（replay の挿入順フォールバック）。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from .ein2_evaluation_inputs import validate_jquants_code5
from .evaluation_window import EvaluationWindow, load_evaluation_day
from .replay import DayInput


def _parse_day(value: date | str) -> date:
    if isinstance(value, datetime) or not isinstance(value, (date, str)):
        raise ValueError("day must be date or ISO string (datetime is not allowed)")
    return value if isinstance(value, date) else date.fromisoformat(value)


def _validate_codes(
    window: EvaluationWindow, codes: Sequence[str]
) -> tuple[str, ...]:
    if isinstance(codes, (str, bytes, bytearray)) or not isinstance(codes, Sequence):
        raise ValueError("codes must be a non-empty sequence of code strings")
    code_tuple = tuple(codes)
    if not code_tuple:
        raise ValueError("codes must be non-empty")
    if not all(isinstance(c, str) for c in code_tuple):
        raise ValueError("all elements in codes must be str")
    # 5文字表記検証は窓内所属検証より前（形式不正は形式エラーで落とす）
    for c in code_tuple:
        validate_jquants_code5(c, "codes")
    if len(set(code_tuple)) != len(code_tuple):
        raise ValueError("codes must be unique")
    window_codes = frozenset(window.codes)
    outside = [c for c in code_tuple if c not in window_codes]
    if outside:
        raise ValueError(f"codes outside evaluation window: {outside!r}")
    return code_tuple


def _validate_and_copy_mapping(
    value: Mapping[str, Any] | None,
    name: str,
    code_set: frozenset[str],
    *,
    required: bool,
) -> dict[str, Any]:
    if value is None:
        if required:
            raise ValueError(f"{name} must be a Mapping")
        return {}
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a Mapping")
    for k in value:
        validate_jquants_code5(k, f"{name} key")
    extra = [k for k in value if k not in code_set]
    if extra:
        raise ValueError(f"{name} contains codes outside target codes: {extra!r}")
    return dict(value)


def _validate_prev_closes(
    prev_closes: Mapping[str, Decimal], code_set: frozenset[str]
) -> dict[str, Decimal]:
    copied = _validate_and_copy_mapping(
        prev_closes, "prev_closes", code_set, required=True
    )
    for code, close in copied.items():
        if not isinstance(close, Decimal) or not close.is_finite() or close <= 0:
            raise ValueError(
                f"prev_closes[{code!r}] must be a finite positive Decimal, got {close!r}"
            )
    return copied


def _validate_topix500_codes(
    topix500_codes: Iterable[str] | None, code_set: frozenset[str]
) -> frozenset[str]:
    if topix500_codes is None:
        # 未指定はガード未指定時の従来挙動どおり空集合（TOPIX500 ガードでの拒否は別途）
        return frozenset()
    if isinstance(topix500_codes, (str, bytes, bytearray, Mapping)) or not isinstance(
        topix500_codes, Iterable
    ):
        raise ValueError("topix500_codes must be an iterable of code strings")
    # 集合化（ハッシュ）より前に要素を確定させ、非ハッシュ要素も形式エラーで落とす
    elements = tuple(topix500_codes)
    for c in elements:
        validate_jquants_code5(c, "topix500_codes")
    frozen = frozenset(elements)
    extra = [c for c in frozen if c not in code_set]
    if extra:
        raise ValueError(
            f"topix500_codes contains codes outside target codes: {sorted(extra, key=repr)!r}"
        )
    return frozen


GUARD_EV1 = "EV-1"
GUARD_PH3 = "PH-3"
GUARD_IMP1 = "IMP-1"
GUARD_UCAP1 = "UCAP-1"
GUARD_PRICE_LIMIT = "PRICE_LIMIT"
GUARD_TOPIX500 = "TOPIX500"
KNOWN_GUARDS: frozenset[str] = frozenset(
    {
        GUARD_EV1,
        GUARD_PH3,
        GUARD_IMP1,
        GUARD_UCAP1,
        GUARD_PRICE_LIMIT,
        GUARD_TOPIX500,
    }
)


def _validate_ranked_codes(
    ranked_codes: Sequence[str] | None, code_tuple: tuple[str, ...]
) -> tuple[str, ...] | None:
    if ranked_codes is None:
        return None
    if isinstance(ranked_codes, (str, bytes, bytearray)) or not isinstance(
        ranked_codes, Sequence
    ):
        raise ValueError("ranked_codes must be a sequence of code strings")
    ranked_tuple = tuple(ranked_codes)
    if not all(isinstance(c, str) for c in ranked_tuple):
        raise ValueError("all elements in ranked_codes must be str")
    for c in ranked_tuple:
        validate_jquants_code5(c, "ranked_codes")
    if len(set(ranked_tuple)) != len(ranked_tuple):
        raise ValueError("ranked_codes must be unique")
    code_set = frozenset(code_tuple)
    ranked_set = frozenset(ranked_tuple)
    missing = [c for c in code_tuple if c not in ranked_set]
    extra = [c for c in ranked_tuple if c not in code_set]
    if missing or extra:
        raise ValueError(
            f"ranked_codes must match codes as a set: "
            f"missing={missing!r}, extra={extra!r}"
        )
    return ranked_tuple


def _validate_enabled_guards(enabled_guards: Iterable[str]) -> frozenset[str]:
    if isinstance(enabled_guards, (str, bytes, bytearray, Mapping)) or not isinstance(
        enabled_guards, Iterable
    ):
        raise ValueError("enabled_guards must be an iterable of guard names")
    guards = tuple(enabled_guards)
    unknown = [g for g in guards if not isinstance(g, str) or g not in KNOWN_GUARDS]
    if unknown:
        raise ValueError(
            f"enabled_guards contains unknown guards: {unknown!r} "
            f"(allowed: {sorted(KNOWN_GUARDS)!r})"
        )
    return frozenset(guards)


def _require_complete_keys(
    value: Mapping[str, Any] | None,
    name: str,
    guard: str,
    code_tuple: tuple[str, ...],
) -> None:
    """ガード有効時、マップが存在しキーが codes を欠落なく覆うことを要求する。

    codes 外のキーは _validate_and_copy_mapping で既に拒否済みなので、
    ここでは None と欠落キーだけを見ればキー集合の完全一致になる。
    """
    if value is None:
        raise ValueError(f"{guard} requires {name} (got None)")
    missing = [c for c in code_tuple if c not in value]
    if missing:
        raise ValueError(f"{guard} requires {name} for all codes; missing: {missing!r}")


def _validate_guard_completeness(
    guards: frozenset[str],
    code_tuple: tuple[str, ...],
    *,
    prev_closes: Mapping[str, Decimal],
    sector_map: Mapping[str, str | None] | None,
    rvol_by_code: Mapping[str, Decimal | None] | None,
    adj_factors: Mapping[str, Decimal] | None,
    ranked_codes: tuple[str, ...] | None,
    topix500_specified: bool,
) -> None:
    if GUARD_EV1 in guards:
        _require_complete_keys(adj_factors, "adj_factors", GUARD_EV1, code_tuple)
        assert adj_factors is not None
        for code in code_tuple:
            v = adj_factors[code]
            if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
                raise ValueError(
                    f"{GUARD_EV1} requires adj_factors[{code!r}] to be a finite "
                    f"positive Decimal, got {v!r}"
                )
    if GUARD_PH3 in guards:
        _require_complete_keys(sector_map, "sector_map", GUARD_PH3, code_tuple)
        assert sector_map is not None
        for code in code_tuple:
            v = sector_map[code]
            if v is not None and not isinstance(v, str):
                raise ValueError(
                    f"{GUARD_PH3} requires sector_map[{code!r}] to be str or None, "
                    f"got {v!r}"
                )
    if GUARD_IMP1 in guards:
        _require_complete_keys(rvol_by_code, "rvol_by_code", GUARD_IMP1, code_tuple)
        assert rvol_by_code is not None
        for code in code_tuple:
            v = rvol_by_code[code]
            if v is None:
                continue
            if not isinstance(v, Decimal) or not v.is_finite() or v < 0:
                raise ValueError(
                    f"{GUARD_IMP1} requires rvol_by_code[{code!r}] to be a finite "
                    f"non-negative Decimal or None, got {v!r}"
                )
    if GUARD_UCAP1 in guards and ranked_codes is None:
        raise ValueError(f"{GUARD_UCAP1} requires ranked_codes (got None)")
    if GUARD_PRICE_LIMIT in guards:
        _require_complete_keys(
            prev_closes, "prev_closes", GUARD_PRICE_LIMIT, code_tuple
        )
    if GUARD_TOPIX500 in guards and not topix500_specified:
        raise ValueError(
            f"{GUARD_TOPIX500} requires topix500_codes to be explicitly specified "
            f"(got None; pass an empty set explicitly if no codes are constituents)"
        )


def build_evaluation_day_input(
    window: EvaluationWindow,
    cache_dir: Path | str,
    day: date | str,
    codes: Sequence[str],
    prev_closes: Mapping[str, Decimal],
    *,
    topix500_codes: Iterable[str] | None = None,
    sector_map: Mapping[str, str | None] | None = None,
    rvol_by_code: Mapping[str, Decimal | None] | None = None,
    adj_factors: Mapping[str, Decimal] | None = None,
    ranked_codes: Sequence[str] | None = None,
    enabled_guards: Iterable[str] = (),
) -> DayInput:
    """凍結済み評価窓内の1営業日分の DayInput を組み立てる。

    引数検証はすべて最初のファイルアクセスより前に完了させる。
    分足は codes の順序どおり load_evaluation_day() のみで読み込み、
    0バー日は空リストのまま保持する。
    enabled_guards で有効化したガードについては、モジュール docstring の
    EIN-3 連動表に従って必須入力の完全性を検証する（空なら従来挙動と一致）。
    全入力の銘柄コードは5文字正準表記であることを無条件に検証する。
    topix500_codes は None（未指定）と空集合の明示を区別し、DayInput へは
    frozenset（未指定時は空集合）で渡す。
    """
    if not isinstance(window, EvaluationWindow):
        raise ValueError("window must be an EvaluationWindow")
    target_day = _parse_day(day)
    if target_day not in window.days:
        raise ValueError(
            f"day outside evaluation window "
            f"({window.start.isoformat()}..{window.end.isoformat()}): "
            f"{target_day.isoformat()}"
        )
    code_tuple = _validate_codes(window, codes)
    code_set = frozenset(code_tuple)

    prev_closes_copy = _validate_prev_closes(prev_closes, code_set)
    topix500_frozen = _validate_topix500_codes(topix500_codes, code_set)
    sector_map_copy = _validate_and_copy_mapping(
        sector_map, "sector_map", code_set, required=False
    )
    rvol_by_code_copy = _validate_and_copy_mapping(
        rvol_by_code, "rvol_by_code", code_set, required=False
    )
    adj_factors_copy = _validate_and_copy_mapping(
        adj_factors, "adj_factors", code_set, required=False
    )
    ranked_tuple = _validate_ranked_codes(ranked_codes, code_tuple)
    guards = _validate_enabled_guards(enabled_guards)
    _validate_guard_completeness(
        guards,
        code_tuple,
        prev_closes=prev_closes_copy,
        # 検証対象は DayInput へ渡すコピー側。None（未指定）とキー欠落を区別するため
        # 元引数が None のときだけ None を渡す
        sector_map=sector_map_copy if sector_map is not None else None,
        rvol_by_code=rvol_by_code_copy if rvol_by_code is not None else None,
        adj_factors=adj_factors_copy if adj_factors is not None else None,
        ranked_codes=ranked_tuple,
        topix500_specified=topix500_codes is not None,
    )

    bars_by_code = {
        code: list(load_evaluation_day(window, cache_dir, code, target_day))
        for code in code_tuple
    }

    return DayInput(
        trading_date=target_day,
        bars_by_code=bars_by_code,
        prev_closes=prev_closes_copy,
        topix500_codes=topix500_frozen,
        sector_map=sector_map_copy,
        rvol_by_code=rvol_by_code_copy,
        adj_factors=adj_factors_copy,
        ranked_codes=ranked_tuple,
    )
