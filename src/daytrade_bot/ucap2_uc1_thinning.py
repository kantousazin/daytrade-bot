"""UCAP-2: UC-1 間引き対照の母集合を UCAP-1 サブユニバース母集合へ統一するラッパー。

出典: PLAN.md UCAP-2 節（(c) V-1置換対照・均等基準線・UC-1間引き対照・V-2層別診断の
母集合を切り詰め後の最大45銘柄＝新規適格枠に統一する）。UC-1 間引き対照
（``uc1_thinning_control.run_thinning_control``／``evaluate_candidate_percentile``）へ
渡すトレードを、UCAP-1 で確定した当日の新規取引対象サブユニバース（切り詰め後の
最大45銘柄から close_only を除いたもの＝``ucap2_mother_set.mother_codes``＝
new_codes）内の銘柄に限定する。V-2 実配線（``ucap2_v2_stratification``）と同型で、
既存モジュールは変更せず本モジュールの新規ラッパーで配線する。

仕組み:
  - ``selections_by_date`` は Mapping でなければならない（それ以外は ValueError）。
  - トレード列は最初に一度だけ list 化する（一度きりの反復可能体でも、検証と
    下位関数への受け渡しで同じ列を使うため）。None・反復不能な入力は ValueError。
  - ``selections_by_date`` の日付集合は、対象トレードに現れる trading_date の集合と
    過不足なく一致しなければならない（欠落・余分は ValueError）。対象トレードは
    ``run_thinning_control_within_mother`` ではベースライン、
    ``evaluate_candidate_percentile_within_mother`` では候補とベースラインの和集合。
    対象トレードが空なら selections_by_date も空でなければならず、その場合は
    下位関数へそのまま委ねる（下位関数自身が空入力を ValueError で拒否する。
    成功結果を捏造しない）。
  - 営業日ごとに ``mother_codes(selection)`` で母集合を取り出す（selection 自体の
    形式・整合の検証は mother_codes に委ねる。不整合は ValueError）。
  - 各トレードの銘柄は、その営業日の母集合内でなければならない。母集合外
    （capped_out＝46位以降／close_only／selection 未登録の銘柄）は黙って除外せず、
    ValueError で呼び出し全体を拒否する（間引き対照の母集合を暗黙に変えないため）。
  - 検証を全て通過したら下位の UC-1 関数を無改変のまま呼び、戻り値
    （ThinningControlReport／dict）を加工せずに返す。

主張範囲:
  - 本ラッパー経由で実行した UC-1 間引き対照だけが母集合統一の対象である。
    ``uc1_thinning_control`` を直接呼び出した場合は従来どおりであり、母集合外の
    銘柄のトレードも対照分布に入りうる。
  - 実データ・台帳・実口座・発注には一切触れない。全ての検証は fail-closed
    （不正・不整合は ValueError）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence, Set
from datetime import date
from typing import Any

from .replay import ReplayTrade
from .subuniverse_selector import SubuniverseSelection
from .uc1_thinning_control import (
    DEFAULT_ITERATIONS,
    DEFAULT_SEED,
    ThinningControlReport,
    evaluate_candidate_percentile,
    run_thinning_control,
)
from .ucap2_mother_set import mother_codes


def _as_trade_list(trades: object, name: str) -> list[Any]:
    """トレード列を一度だけ list 化する。None・文字列・非順序コンテナ・反復不能は ValueError。"""
    if trades is None:
        raise ValueError(f"{name} must not be None")
    if isinstance(trades, (str, bytes, bytearray, Mapping, Set)):
        raise ValueError(f"{name} must be a sequence of trades, got {type(trades).__name__}")
    try:
        return list(trades)  # type: ignore[call-overload]
    except TypeError as exc:
        raise ValueError(f"{name} is not a sequence of trades: {trades!r}") from exc


def _trade_date_and_code(trade: object, name: str) -> tuple[date, str]:
    try:
        trading_date = trade.trading_date  # type: ignore[attr-defined]
        code = trade.code  # type: ignore[attr-defined]
    except AttributeError as exc:
        raise ValueError(f"{name}: trade lacks code/trading_date: {trade!r}") from exc
    return trading_date, code


def _validate_within_mother(
    trade_lists: Sequence[tuple[str, list[Any]]],
    selections_by_date: object,
) -> None:
    """全トレードがその営業日の UCAP-2 母集合内であることを検証する（fail-closed）。"""
    if not isinstance(selections_by_date, Mapping):
        raise ValueError("selections_by_date must be a mapping of date -> SubuniverseSelection")

    pairs: list[tuple[str, date, str]] = []
    for name, trades in trade_lists:
        for t in trades:
            d, code = _trade_date_and_code(t, name)
            pairs.append((name, d, code))

    trade_dates: set[date] = {d for _, d, _ in pairs}
    missing = [d for d in trade_dates if d not in selections_by_date]
    if missing:
        raise ValueError(
            f"no SubuniverseSelection for trade dates: {sorted(str(d) for d in missing)}")
    extra = [k for k in selections_by_date if k not in trade_dates]
    if extra:
        raise ValueError(
            f"SubuniverseSelection given for dates not in trades: "
            f"{sorted(str(k) for k in extra)}")

    mother_by_date: dict[date, frozenset[str]] = {
        d: frozenset(mother_codes(selections_by_date[d])) for d in trade_dates
    }

    for name, d, code in pairs:
        if code not in mother_by_date[d]:
            raise ValueError(
                f"{name}: trade code {code} on {d} is outside the UCAP-2 mother set")


def run_thinning_control_within_mother(
    baseline_trades: Sequence[ReplayTrade],
    target_count: int,
    *,
    selections_by_date: Mapping[date, SubuniverseSelection],
    iterations: int = DEFAULT_ITERATIONS,
    seed: int = DEFAULT_SEED,
    is_oos: bool = False,
) -> ThinningControlReport:
    """UCAP-2 母集合内のベースライントレードだけを受け付けて UC-1 間引き対照を実行する。

    ``selections_by_date`` はベースラインの各 trading_date に対応する
    SubuniverseSelection を過不足なく持たなければならない（欠落・余分は
    ValueError）。母集合外の銘柄のトレードが1件でもあれば ValueError。
    検証通過後は ``run_thinning_control`` を無改変で呼び、戻り値をそのまま返す。

    主張範囲: 本ラッパー経由の UC-1 には母集合統一が効くが、
    ``run_thinning_control`` の直接呼び出しは従来どおりである。
    """
    if not isinstance(selections_by_date, Mapping):
        raise ValueError("selections_by_date must be a mapping of date -> SubuniverseSelection")
    baseline = _as_trade_list(baseline_trades, "baseline_trades")
    _validate_within_mother([("baseline_trades", baseline)], selections_by_date)
    return run_thinning_control(
        baseline, target_count, iterations=iterations, seed=seed, is_oos=is_oos)


def evaluate_candidate_percentile_within_mother(
    candidate_trades: Sequence[ReplayTrade],
    baseline_trades: Sequence[ReplayTrade],
    *,
    selections_by_date: Mapping[date, SubuniverseSelection],
    iterations: int = DEFAULT_ITERATIONS,
    seed: int = DEFAULT_SEED,
) -> dict[str, Any]:
    """UCAP-2 母集合内の候補・ベースラインだけを受け付けて候補のパーセンタイルを評価する。

    ``selections_by_date`` は候補とベースラインの trading_date の和集合に対応する
    SubuniverseSelection を過不足なく持たなければならない（欠落・余分は
    ValueError）。候補・ベースラインのどちらかに母集合外の銘柄のトレードが
    1件でもあれば ValueError。検証通過後は ``evaluate_candidate_percentile`` を
    無改変で呼び、戻り値の dict をそのまま返す。

    主張範囲: 本ラッパー経由の UC-1 評価には母集合統一が効くが、
    ``evaluate_candidate_percentile`` の直接呼び出しは従来どおりである。
    """
    if not isinstance(selections_by_date, Mapping):
        raise ValueError("selections_by_date must be a mapping of date -> SubuniverseSelection")
    candidate = _as_trade_list(candidate_trades, "candidate_trades")
    baseline = _as_trade_list(baseline_trades, "baseline_trades")
    _validate_within_mother(
        [("candidate_trades", candidate), ("baseline_trades", baseline)],
        selections_by_date)
    return evaluate_candidate_percentile(
        candidate, baseline, iterations=iterations, seed=seed)
