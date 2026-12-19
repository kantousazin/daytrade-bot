"""東証33業種コードの PiT 参照と業種構成比診断 (PLAN タスク PH-2)。

J-Quants 銘柄マスタの S33 (33業種コード) / S33Nm (名称) を、asof 時点の
PiT スナップショット (pit_universe.build_roll の selected エントリ、または
asof 日付のマスタ行) から引く。ユニバース選定ロジックには関与しない。

欠損規約 (安全側): S33 が欠損・空・未知コードの銘柄は、銘柄ごとに独立した
業種キー ``UNKNOWN:<code_local>`` として扱う。複数の未知銘柄を1つの
"UNKNOWN" クラスターへ潰すと、業種クラスター上限 (PH-3) の判定で互いに
同業種とみなされたり、逆に既知業種と区別できなくなるため、未知銘柄同士は
決して同一業種にならない規約とする。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from .data_pipeline import to_local_code
from .join_guard import index_unique

UNKNOWN_PREFIX = "UNKNOWN:"


def _norm(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _sector_key(sector33: Any, local_code: str) -> str:
    s = _norm(sector33)
    return s if s is not None else f"{UNKNOWN_PREFIX}{local_code}"


def build_sector_map(master_rows: Iterable[Mapping[str, Any]]) -> dict[str, str | None]:
    """マスタ行から {local_code: S33 or None} を作る。

    同一 local code の重複行は無言上書きせず ValueError (fail-closed、
    join_guard.index_unique)。S33 の欠損・空文字は None として保持する。
    """
    by_local = index_unique(
        master_rows,
        lambda r: to_local_code(r["Code"]) if r.get("Code") is not None else None,
        name="sector33 master")
    return {local: _norm(r.get("S33")) for local, r in by_local.items()}


def sector_for(sector_map: Mapping[str, str | None], local_code: str) -> str:
    """local_code の33業種コードを返す。

    マップに無い・None・空の場合は独立コード ``UNKNOWN:<local_code>`` を返す
    (複数の未知銘柄が同一クラスターに潰れない安全側規約)。
    """
    return _sector_key(sector_map.get(local_code), local_code)


def sector_distribution(entries: list[Mapping[str, Any]]) -> list[dict]:
    """selected エントリ群の33業種構成比を返す (月次診断用)。

    集計キーは sector_for と同じ規約 (S33 欠損銘柄は銘柄ごとに
    UNKNOWN:<code_local>)。並びは件数降順・同数は業種キー昇順で決定論的。
    各要素: {"sector33", "sector33_name" (None 可), "count", "share"}。
    空リスト・code_local 欠落・code_local 重複・同一業種コードで名称が
    食い違う入力は ValueError (fail-closed)。
    """
    if not entries:
        raise ValueError("sector_distribution: entries is empty")
    counts: dict[str, int] = {}
    names: dict[str, str | None] = {}
    seen: set[str] = set()
    for e in entries:
        local = e.get("code_local")
        if local is None:
            raise ValueError(f"sector_distribution: entry missing code_local: {e!r}")
        if local in seen:
            raise ValueError(f"sector_distribution: duplicate code_local {local!r}")
        seen.add(local)
        key = _sector_key(e.get("sector33"), local)
        name = _norm(e.get("sector33_name")) if not key.startswith(UNKNOWN_PREFIX) else None
        counts[key] = counts.get(key, 0) + 1
        if name is not None:
            prev = names.get(key)
            if prev is not None and prev != name:
                raise ValueError(
                    f"sector_distribution: conflicting names for {key!r}: {prev!r} vs {name!r}")
            names[key] = name
        else:
            names.setdefault(key, None)
    total = len(entries)
    out = [{"sector33": k, "sector33_name": names[k], "count": c, "share": c / total}
           for k, c in counts.items()]
    out.sort(key=lambda d: (-d["count"], d["sector33"]))
    return out


def roll_sector_report(roll: Mapping[str, Any]) -> dict:
    """1ロール分の業種構成比診断: 上位 selected と Pmax サブユニバース。

    subuniverse_pmax が None (pmax 未指定) なら None、空リストなら空リストを
    返す (分布を捏造しない)。サブユニバースに selected に無いコードが
    含まれる場合は ValueError (不整合を黙って落とさない)。
    """
    selected = list(roll["selected"])
    sub = roll.get("subuniverse_pmax")
    if sub is None:
        sub_report = None
    elif not sub:
        sub_report = []
    else:
        by_local = index_unique(selected, "code_local", name="roll selected")
        missing = [c for c in sub if c not in by_local]
        if missing:
            raise ValueError(f"subuniverse_pmax codes not in selected: {sorted(missing)}")
        if len(set(sub)) != len(sub):
            raise ValueError("subuniverse_pmax contains duplicate codes")
        sub_report = sector_distribution([by_local[c] for c in sub])
    return {"selected": sector_distribution(selected), "subuniverse_pmax": sub_report}
