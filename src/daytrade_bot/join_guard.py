"""結合ガード共通ヘルパー (PLAN タスク D-1 ③)。

ユニバース表・銘柄マスタ・日次特徴量の結合では、右側 (参照側) のキー重複を
黙って上書きすると、同一銘柄が別行の値で評価される (m:1 の崩壊) ため、
重複は例外で即時停止する (fail-closed)。結合で左側の行を落とすことも
禁止し、結合前後で左の行数が不変であることを保証する。
"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from typing import Any


def index_unique(rows: Iterable[Mapping[str, Any]],
                 key: str | Callable[[Mapping[str, Any]], Any],
                 *, name: str = "rows") -> dict[Any, Mapping[str, Any]]:
    """rows を key で引く辞書にする。キーの重複・欠落は ValueError で即停止する。

    dict 内包表記による無言の上書き (後勝ち) を防ぐための単一実装。
    key は列名 (str) でもキー抽出関数でもよい。
    """
    keyfn: Callable[[Mapping[str, Any]], Any] = (
        (lambda r: r.get(key)) if isinstance(key, str) else key)
    out: dict[Any, Mapping[str, Any]] = {}
    for r in rows:
        k = keyfn(r)
        if k is None:
            raise ValueError(f"{name}: row missing join key {key!r}: {r!r}")
        if k in out:
            raise ValueError(f"{name}: duplicate join key {k!r} (m:1 violated)")
        out[k] = r
    return out


def join_m1(left_rows: Iterable[Mapping[str, Any]],
            right_rows: Iterable[Mapping[str, Any]],
            key: str | Callable[[Mapping[str, Any]], Any],
            *, right_name: str = "right",
            right_field: str = "_right") -> list[dict[str, Any]]:
    """左行へ右行を m:1 結合する。右側キー一意性を検証し、左の行数は不変。

    右に一致するキーが無い左行は right_field=None として残す (行を落とさない)。
    結合前後の左行数が変わったら AssertionError で停止する。
    """
    right = index_unique(right_rows, key, name=right_name)
    keyfn: Callable[[Mapping[str, Any]], Any] = (
        (lambda r: r.get(key)) if isinstance(key, str) else key)
    left = list(left_rows)
    joined: list[dict[str, Any]] = []
    for r in left:
        k = keyfn(r)
        if k is None:
            raise ValueError(f"left row missing join key {key!r}: {r!r}")
        merged = dict(r)
        merged[right_field] = right.get(k)
        joined.append(merged)
    if len(joined) != len(left):  # 行数不変アサート (構造上常時真だが契約として明示)
        raise AssertionError(
            f"join_m1 changed left row count: {len(left)} -> {len(joined)}")
    return joined
