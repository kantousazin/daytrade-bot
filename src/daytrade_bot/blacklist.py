"""ブラックリスト読み込み (config/blacklist.yaml が正).

依存を増やさないため、blacklist.yaml の entries 形式だけを読む最小パーサを持つ。
ファイルが見つからない場合は「フェイルクローズド」として組み込みの確定分
(9984/9434/4689 等) のみで動作し、警告を返す。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

# ユーザー裁定 (2026-12-07) の最低限の確定分。YAMLが読めなくてもこれだけは必ず弾く。
FALLBACK_CODES: frozenset[str] = frozenset(
    {"9984", "9434", "4689", "4498", "2148", "7036", "3092", "2678",
     "2491", "2484", "299A", "7115"}
)

# 東証の銘柄コードは数字4桁のほか、英字を含む形式 (例: 299A) があるため英数字4文字で読む
_CODE_RE = re.compile(r'-\s+code:\s*"?([0-9A-Z]{4})"?')


@dataclass(frozen=True)
class Blacklist:
    codes: frozenset[str]
    source: str  # 読み込んだファイルパス、または "fallback"

    def contains(self, symbol: str) -> bool:
        return str(symbol).strip() in self.codes


def default_blacklist_path() -> Path:
    # ~/workspace/daytrade-bot/config/blacklist.yaml を src レイアウトから辿る
    here = Path(__file__).resolve()
    for parent in here.parents:
        candidate = parent / "config" / "blacklist.yaml"
        if candidate.exists():
            return candidate
    return Path("config/blacklist.yaml")


def load_blacklist(path: str | Path | None = None) -> Blacklist:
    p = Path(path) if path is not None else default_blacklist_path()
    if not p.exists():
        return Blacklist(codes=FALLBACK_CODES, source="fallback")
    codes: set[str] = set()
    in_entries = False
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.startswith("entries:"):
            in_entries = True
            continue
        if in_entries:
            if line and not line.startswith((" ", "#", "-")):
                break  # 次のトップレベルキーに移ったら終了
            m = _CODE_RE.search(line)
            if m:
                codes.add(m.group(1))
    if not codes:
        return Blacklist(codes=FALLBACK_CODES, source="fallback")
    # 組み込み確定分は YAML 側で消されていても復活させる (削除はユーザー裁定でのみ可、という運用のコード側担保)
    return Blacklist(codes=frozenset(codes | FALLBACK_CODES), source=str(p))
