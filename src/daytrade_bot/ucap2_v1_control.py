"""UCAP-2: V-1 対照の置換候補母集合を UCAP-1 サブユニバースへ統一するラッパー。

出典: PLAN.md UCAP-2 節。V-1 対照（``v1_control.run_control_test``）の置換候補
母集合を、UCAP-1 で確定した当日の新規取引対象サブユニバース（切り詰め後の
最大45銘柄から close_only を除いたもの＝``ucap2_mother_set.mother_codes``）へ
揃える。既存モジュールは変更せず、本モジュールの新規ラッパーで配線する。

仕組み:
  - 営業日ごとに ``mother_codes(selection)`` で母集合を取り出す（selection の
    検証は mother_codes に委ねる。不整合は ValueError）。
  - 実トレードは、その営業日の母集合内の銘柄でなければならない（母集合外は
    ValueError）。
  - ``run_control_test`` へ渡す DayInput は ``bars_by_code`` を母集合内の銘柄
    だけに絞った複製（``dataclasses.replace``、他の欄は元のまま）とする。
    これにより置換候補は構造的に母集合内だけになる。元の DayInput は変更しない。
  - 実行後、``report.picks`` を営業日ごとに分けて ``validate_control_picks`` で
    事後検証する（絞り込みが壊れた場合も検知する二重化）。
  - 戻り値は ``run_control_test`` の ControlReport そのもの（加工しない）。

主張範囲:
  - 本ラッパー経由で実行した V-1 対照だけが母集合統一の対象である。
    ``run_control_test`` を直接呼び出した場合は従来どおり無防備であり、
    母集合外（capped_out 等）の銘柄が置換先になりうる。
  - 均等基準線（s1_supplement）／UC-1／V-2（v2_stratification）への母集合統一の
    配線は未実施である。
  - 実データ・台帳・実口座・発注には一切触れない。全ての検証は fail-closed
    （不正・不整合は ValueError）。
"""
from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from datetime import date

from .replay import DayInput, ReplayTrade
from .strategy_orb import OrbParams
from .subuniverse_selector import SubuniverseSelection
from .ucap2_mother_set import mother_codes, validate_control_picks
from .v1_control import ControlReport, run_control_test


def run_control_test_within_mother(
    days: Sequence[DayInput],
    real_trades: Sequence[ReplayTrade],
    params: OrbParams,
    *,
    selections_by_date: Mapping[date, SubuniverseSelection],
) -> ControlReport:
    """UCAP-2 母集合内に置換候補を限定して V-1 対照を実行する。

    ``selections_by_date`` は ``days`` の各 trading_date に対応する
    SubuniverseSelection を過不足なく持たなければならない（欠落・余分は
    ValueError）。同一 trading_date の DayInput 重複も ValueError。

    主張範囲: 本ラッパー経由の V-1 実行には母集合統一が効くが、
    ``run_control_test`` の直接呼び出しは従来どおり無防備である。
    均等基準線／UC-1／V-2 への配線は未実施。
    """
    if not isinstance(selections_by_date, Mapping):
        raise ValueError("selections_by_date must be a mapping of date -> SubuniverseSelection")

    day_by_date: dict[date, DayInput] = {}
    for d in days:
        if d.trading_date in day_by_date:
            raise ValueError(f"duplicate DayInput for {d.trading_date}")
        day_by_date[d.trading_date] = d

    missing = [d for d in day_by_date if d not in selections_by_date]
    if missing:
        raise ValueError(
            f"no SubuniverseSelection for trading dates: {sorted(str(d) for d in missing)}")
    extra = [k for k in selections_by_date if k not in day_by_date]
    if extra:
        raise ValueError(
            f"SubuniverseSelection given for dates not in days: {sorted(str(k) for k in extra)}")

    mother_by_date: dict[date, tuple[str, ...]] = {
        d: mother_codes(selections_by_date[d]) for d in day_by_date
    }

    for t in real_trades:
        mother = mother_by_date.get(t.trading_date)
        if mother is None:
            raise ValueError(f"no DayInput for trade date {t.trading_date}")
        if t.code not in mother:
            raise ValueError(
                f"real trade code {t.code} on {t.trading_date} is outside "
                f"the UCAP-2 mother set")

    restricted_days: list[DayInput] = []
    for d in days:
        mother_set = set(mother_by_date[d.trading_date])
        bars = {code: series for code, series in d.bars_by_code.items()
                if code in mother_set}
        restricted_days.append(dataclasses.replace(d, bars_by_code=bars))

    # SP-4/SP-13 の呼び出し規律に従い、iterations/seed は既定値のまま
    # 3位置引数だけで呼ぶ（ラッパーからも調整可能にしない）
    report = run_control_test(restricted_days, real_trades, params)

    # 事後検証: 置換先を営業日ごとに分け、その日の selection で包含を検証する
    iso_to_date = {d.isoformat(): d for d in day_by_date}
    for iteration in report.picks:
        for pick in iteration:
            if pick.trading_date not in iso_to_date:
                raise ValueError(
                    f"control pick dated {pick.trading_date} is not in days")
    for iso, d in iso_to_date.items():
        per_iteration = [
            tuple(p.control_code for p in iteration if p.trading_date == iso)
            for iteration in report.picks
        ]
        validate_control_picks(per_iteration, selections_by_date[d])

    return report
