"""ユニバース選定: 候補銘柄からブラックリスト等を除外する入口フィルタ。

二重防御の1層目。ここを通っても risk_gate が発注直前に再チェックする。
"""
from __future__ import annotations

from .blacklist import Blacklist, load_blacklist

# 地方市場のみ上場の銘柄は SOR 対象外 (手数料無料にならない) ため初期ユニバースから外す前提。
# 判定データは J-Quants 銘柄マスタ取得後に付与する (フェーズ0後半タスク)。
EXCLUDED_MARKETS = frozenset({"名証", "福証", "札証"})


def filter_universe(
    symbols: list[str],
    blacklist: Blacklist | None = None,
    market_by_symbol: dict[str, str] | None = None,
) -> tuple[list[str], list[str]]:
    """(採用リスト, 除外リスト) を返す。除外理由の内訳は呼び出し側でログに残すこと。"""
    bl = blacklist if blacklist is not None else load_blacklist()
    kept: list[str] = []
    dropped: list[str] = []
    for s in symbols:
        if bl.contains(s):
            dropped.append(s)
            continue
        if market_by_symbol and market_by_symbol.get(s) in EXCLUDED_MARKETS:
            dropped.append(s)
            continue
        kept.append(s)
    return kept, dropped
