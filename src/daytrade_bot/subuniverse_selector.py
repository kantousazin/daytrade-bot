"""UCAP-1: 寄付き前決定論サブユニバース選択の共通純粋関数。

入力は当月 PiT ランキング順の銘柄列、前営業日生値終値、Pmax、異常持ち越し
銘柄だけである。当日バー・当日価格を受け取る引数を意図的に持たないため、
当日0バーかどうかで登録枠が繰り上がる先読みは構造的に起きない。

本モジュールは選択規則だけを担う。replay / PiT 出力 / 実運用登録への配線、
持ち越し決済の実行、実口座接続は行わない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Sequence

from .price_series import RawPrice, pmax_allows

MAX_SUBUNIVERSE_SYMBOLS = 45


@dataclass(frozen=True)
class SubuniverseSelection:
    close_only: tuple[str, ...]
    new_codes: tuple[str, ...]
    eligible_before_cap: tuple[str, ...]
    capped_out: tuple[str, ...]
    pmax_missing_close: tuple[str, ...]
    pmax_excluded: tuple[str, ...]

    @property
    def registered(self) -> tuple[str, ...]:
        """登録順。異常持ち越しを先頭に置き、残りは PiT 順を保つ。"""
        return self.close_only + self.new_codes


def _codes(values: Sequence[str], name: str) -> tuple[str, ...]:
    if isinstance(values, (str, bytes)) or not isinstance(values, Sequence):
        raise ValueError(f"{name} must be an ordered sequence of codes")
    codes = tuple(values)
    if any(not isinstance(code, str) or not code for code in codes):
        raise ValueError(f"{name} must contain non-empty string codes")
    if len(set(codes)) != len(codes):
        raise ValueError(f"{name} contains duplicates")
    return codes


def select_preopen_subuniverse(
    ranked_codes: Sequence[str],
    prev_closes: Mapping[str, Decimal | None],
    pmax: Decimal,
    *,
    carryover_codes: Sequence[str] = (),
) -> SubuniverseSelection:
    """d-1 確定情報だけで当日の最大45銘柄を決定する。

    ``ranked_codes`` は当月 PiT ``selected`` の順序そのものとして扱い、
    再ソートしない。持ち越しは Pmax やランキング外でも ``close_only``
    として先頭確保し、新規候補からは除く。前営業日終値が欠ける銘柄は
    fail-closed で除外して ``pmax_missing_close`` に分離する。
    """
    ranked = _codes(ranked_codes, "ranked_codes")
    carryover = _codes(carryover_codes, "carryover_codes")
    if len(carryover) > MAX_SUBUNIVERSE_SYMBOLS:
        raise ValueError("carryover codes exceed the 45-symbol registration cap")
    if not isinstance(prev_closes, Mapping):
        raise ValueError("prev_closes must be a mapping")
    # pmax 自体の検証は、候補が空でも省略しない。
    pmax_allows(RawPrice(Decimal("1")), pmax)

    carryover_set = set(carryover)
    eligible: list[str] = []
    missing: list[str] = []
    excluded: list[str] = []
    for code in ranked:
        if code in carryover_set:
            continue
        close = prev_closes.get(code)
        if close is None:
            missing.append(code)
            continue
        if not isinstance(close, Decimal):
            raise ValueError(f"prev close must be Decimal for {code}: {close!r}")
        if pmax_allows(RawPrice(close), pmax):
            eligible.append(code)
        else:
            excluded.append(code)

    slots = MAX_SUBUNIVERSE_SYMBOLS - len(carryover)
    return SubuniverseSelection(
        close_only=carryover,
        new_codes=tuple(eligible[:slots]),
        eligible_before_cap=tuple(eligible),
        capped_out=tuple(eligible[slots:]),
        pmax_missing_close=tuple(missing),
        pmax_excluded=tuple(excluded),
    )
