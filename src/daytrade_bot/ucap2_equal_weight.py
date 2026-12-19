"""UCAP-2: 日中全銘柄均等基準線を UCAP-1 サブユニバース母集合へ統一するラッパー。

出典: PLAN.md UCAP-2 節（(c) V-1置換対照・均等基準線・UC-1間引き対照・V-2層別診断の
母集合を切り詰め後の最大45銘柄＝新規適格枠に統一する）。日中全銘柄均等基準線
（``s1_supplement.intraday_equal_weight_benchmark``）の集計対象を、UCAP-1 で確定した
当日の新規取引対象サブユニバース（切り詰め後の最大45銘柄から close_only を除いた
もの＝``ucap2_mother_set.mother_codes``）内の銘柄に限定する。V-1 実配線
（``ucap2_v1_control``）／V-2 実配線（``ucap2_v2_stratification``）と同型で、
既存モジュールは変更せず本モジュールの新規ラッパーで配線する。

仕組み:
  - ``days`` の各 DayInput の trading_date は重複してはならない（重複は ValueError）。
  - ``selections_by_date`` は days に現れる trading_date ごとの
    SubuniverseSelection を過不足なく持たなければならない（欠落・余分は
    ValueError。days が空なら selections_by_date も空でなければならない）。
  - 営業日ごとに ``mother_codes(selection)`` で母集合を取り出す（selection 自体の
    形式・整合の検証は mother_codes に委ねる。不整合は ValueError）。
  - 各 DayInput は、bars_by_code をその日の母集合内の銘柄だけに絞った複製
    （``dataclasses.replace``。他の欄は元のまま、元の DayInput は変更しない）に
    置き換える。母集合外（capped_out／close_only／selection 未登録）のバーは
    集計から構造的に除外される。
  - トレード系ラッパー（V-1／V-2）と違い、母集合外のバーは拒否せず絞り込む。
    基準線は「母集合の平均」であり、母集合外バーの存在自体は入力不正ではない
    （日中の全銘柄バーがまとめて渡されるのが通常の形であるため）。
  - 検証を全て通過したら ``intraday_equal_weight_benchmark`` を絞り込み済み days で
    呼び、戻り値を加工せずに返す。exit_variant の検証は本体に委ねる（不正値は
    本体の ValueError が伝播する）。

主張範囲:
  - 本ラッパー経由で算出した均等基準線だけが母集合統一の対象である。
    ``intraday_equal_weight_benchmark`` を直接呼び出した場合は従来どおりであり、
    渡された全銘柄（母集合外を含む）のバーが平均に入りうる。
  - 既存の直接呼び出し経路（既存モジュール内で本体を呼ぶ箇所）は、まだ本ラッパーを
    通っていない。
  - UC-1 への母集合統一の配線は未実施である。UC-1 自体にも既存の実装モジュールは
    まだ無い。
  - 実データ・台帳・実口座・発注には一切触れない。全ての検証は fail-closed
    （不正・不整合は ValueError）。
"""
from __future__ import annotations

import dataclasses
from collections.abc import Iterable, Mapping
from datetime import date
from decimal import Decimal

from .replay import DayInput
from .s1_supplement import intraday_equal_weight_benchmark
from .subuniverse_selector import SubuniverseSelection
from .ucap2_mother_set import mother_codes


def intraday_equal_weight_benchmark_within_mother(
    days: Iterable[DayInput],
    *,
    selections_by_date: Mapping[date, SubuniverseSelection],
    exit_variant: str = "E0",
) -> Decimal | None:
    """UCAP-2 母集合内の銘柄だけで日中全銘柄均等基準線を算出する。

    ``selections_by_date`` は days の各 trading_date に対応する
    SubuniverseSelection を過不足なく持たなければならない（欠落・余分は
    ValueError）。days の trading_date 重複も ValueError。各日の bars_by_code は
    その日の母集合内の銘柄だけに絞った複製で本体へ渡す（母集合外バーは拒否せず
    除外。元の DayInput は変更しない）。戻り値は本体のものをそのまま返す。

    主張範囲: 本ラッパー経由の均等基準線には母集合統一が効くが、
    ``intraday_equal_weight_benchmark`` の直接呼び出しは従来どおりであり、
    既存の直接呼び出し経路もまだ本ラッパーを通っていない。UC-1 への配線は
    未実施（UC-1 自体に既存実装モジュールは無い）。実データ・台帳・実口座・
    発注には触れない。
    """
    if not isinstance(selections_by_date, Mapping):
        raise ValueError("selections_by_date must be a mapping of date -> SubuniverseSelection")

    # 反復可能体が一度きりでも検証と集計で同じ列を使うよう、先に確定させる
    days = list(days)

    seen: set[date] = set()
    duplicated: set[date] = set()
    for day in days:
        d = day.trading_date
        if d in seen:
            duplicated.add(d)
        seen.add(d)
    if duplicated:
        raise ValueError(
            f"duplicate DayInput trading_date: {sorted(str(d) for d in duplicated)}")

    missing = [d for d in seen if d not in selections_by_date]
    if missing:
        raise ValueError(
            f"no SubuniverseSelection for day dates: {sorted(str(d) for d in missing)}")
    extra = [k for k in selections_by_date if k not in seen]
    if extra:
        raise ValueError(
            f"SubuniverseSelection given for dates not in days: "
            f"{sorted(str(k) for k in extra)}")

    mother_by_date: dict[date, frozenset[str]] = {
        d: frozenset(mother_codes(selections_by_date[d])) for d in seen
    }

    restricted = [
        dataclasses.replace(
            day,
            bars_by_code={
                code: bars for code, bars in day.bars_by_code.items()
                if code in mother_by_date[day.trading_date]
            },
        )
        for day in days
    ]

    return intraday_equal_weight_benchmark(restricted, exit_variant=exit_variant)
