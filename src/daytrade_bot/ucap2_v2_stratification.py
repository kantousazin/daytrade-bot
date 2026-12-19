"""UCAP-2: V-2 層別診断の対象トレードを UCAP-1 サブユニバース母集合へ統一するラッパー。

出典: PLAN.md UCAP-2 節（(c) V-1置換対照・均等基準線・UC-1間引き対照・V-2層別診断の
母集合を切り詰め後の最大45銘柄＝新規適格枠に統一する）。V-2 層別診断
（``v2_stratification.build_v2_report``）へ渡すトレードを、UCAP-1 で確定した当日の
新規取引対象サブユニバース（切り詰め後の最大45銘柄から close_only を除いたもの＝
``ucap2_mother_set.mother_codes``）内の銘柄に限定する。V-1 実配線
（``ucap2_v1_control``）と同型で、既存モジュールは変更せず本モジュールの新規
ラッパーで配線する。

仕組み:
  - ``selections_by_date`` は trades に現れる trading_date ごとの
    SubuniverseSelection を過不足なく持たなければならない（欠落・余分は
    ValueError。trades が空なら selections_by_date も空でなければならない）。
  - 営業日ごとに ``mother_codes(selection)`` で母集合を取り出す（selection 自体の
    形式・整合の検証は mother_codes に委ねる。不整合は ValueError）。
  - 各トレードの銘柄は、その営業日の母集合内でなければならない。母集合外
    （capped_out／close_only／selection 未登録の銘柄）は黙って除外せず、
    ValueError で全体を拒否する（層別診断の母集合を暗黙に変えないため）。
  - 検証を全て通過したら ``build_v2_report`` をそのまま呼び、戻り値の V2Report を
    加工せずに返す。

主張範囲:
  - 本ラッパー経由で構築した V-2 層別診断だけが母集合統一の対象である。
    ``build_v2_report`` を直接呼び出した場合は従来どおりであり、母集合外の
    銘柄のトレードも層別集計に入りうる。
  - 均等基準線（s1_supplement）／UC-1 への母集合統一の配線は未実施である。
  - 実データ・台帳・実口座・発注には一切触れない。全ての検証は fail-closed
    （不正・不整合は ValueError）。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date
from decimal import Decimal

from .replay import ReplayTrade
from .subuniverse_selector import SubuniverseSelection
from .ucap2_mother_set import mother_codes
from .v2_stratification import GapThresholds, V2Report, build_v2_report


def build_v2_report_within_mother(
    trades: Sequence[ReplayTrade],
    trading_calendar: Sequence[date],
    topix_gaps: Mapping[date, Decimal],
    gap_thresholds: GapThresholds,
    *,
    selections_by_date: Mapping[date, SubuniverseSelection],
) -> V2Report:
    """UCAP-2 母集合内のトレードだけを受け付けて V-2 層別診断を構築する。

    ``selections_by_date`` は trades の各 trading_date に対応する
    SubuniverseSelection を過不足なく持たなければならない（欠落・余分は
    ValueError）。母集合外の銘柄のトレードが1件でもあれば ValueError。

    主張範囲: 本ラッパー経由の V-2 構築には母集合統一が効くが、
    ``build_v2_report`` の直接呼び出しは従来どおりである。
    均等基準線／UC-1 への配線は未実施。
    """
    if not isinstance(selections_by_date, Mapping):
        raise ValueError("selections_by_date must be a mapping of date -> SubuniverseSelection")

    # 反復可能体が一度きりでも検証と集計で同じ列を使うよう、先に確定させる
    trades = list(trades)

    trade_dates: set[date] = {t.trading_date for t in trades}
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

    for t in trades:
        if t.code not in mother_by_date[t.trading_date]:
            raise ValueError(
                f"trade code {t.code} on {t.trading_date} is outside "
                f"the UCAP-2 mother set")

    return build_v2_report(trades, trading_calendar, topix_gaps, gap_thresholds)
