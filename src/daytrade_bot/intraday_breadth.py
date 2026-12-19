"""RG-1: 日中地合い診断 — 内部 A/D 比 (対始値騰落比率)。

疎通確認結果 (2026-12-09, 現行 J-Quants 契約 = Light + 分足アドオン):
  - TOPIX 1分足のエンドポイントは J-Quants V2 に存在しない。
    /v2/indices/bars/minute/topix と /v2/indices/bars/minute はいずれも
    HTTP 403 "The requested endpoint does not exist" (契約範囲外ではなく
    エンドポイント自体が無い)。よって追加課金でもこの経路では取得不可。
  - TOPIX 日足 /v2/indices/bars/daily/topix は現行契約で取得可
    (2024-12-09〜 の分足時代も含め取得を確認)。日足は V-2 の
    TOPIX 寄付きギャップ層別 (前日終値→当日始値) に使えるが、
    日中地合いの分単位診断には使えない。
  - したがって日中地合いは本モジュールの内部 A/D 比で確定する
    (追加コストゼロ、既存個別株1分足のみ)。

仕様 (先読みゼロ):
  - ユニバースは「前日確定」流動性ユニバース (呼び出し側が前営業日までに
    確定したコード集合を渡す。当日の情報で構成を変えない)。
  - 評価時刻 t に対して使えるバーは「確定済み」バーだけ:
    バー開始時刻 s のバーは s+1分 に確定するため、s < t のバーのみ参照する
    (t ちょうどのバーと t 以降のバーは一切参照しない)。
  - 寄付き成立済み: 確定済みバーが1本以上ある銘柄だけを分母に入れる。
    未寄付き (特別気配等) 銘柄は、後から始値が判明しても分母・分子に
    入れない (事後始値の参照禁止)。
  - 始値 = その銘柄の当日最初の実在バーの open (確定済みの範囲内)。
  - 最新値 = 確定済みバーのうち最も新しいバーの close。
  - up: 最新値 > 始値 / down: 最新値 < 始値 / flat: 等しい。
  - breadth_ratio = up / eligible (eligible=0 なら None = not_evaluated、
    0 で捏造しない)。ad_balance = (up - down) / eligible も併記する。
  - 3層分類は診断専用の固定帯 (成績で選ばない、売買ゲート非接続):
    ratio < 0.40 = deteriorating / 0.40〜0.60 = neutral / > 0.60 = improving。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Mapping, Sequence

from .strategy_orb import MinuteBar

LAYER_DETERIORATING = "deteriorating"
LAYER_NEUTRAL = "neutral"
LAYER_IMPROVING = "improving"
LAYER_NOT_EVALUATED = "not_evaluated"

# 診断専用の固定帯 (0.5 を中心とする対称帯。パラメータ探索の対象にしない)
_NEUTRAL_LOW = Decimal("0.40")
_NEUTRAL_HIGH = Decimal("0.60")


@dataclass(frozen=True)
class BreadthSnapshot:
    eligible: int
    up: int
    down: int
    flat: int
    breadth_ratio: Decimal | None   # up / eligible, None = not_evaluated
    ad_balance: Decimal | None      # (up - down) / eligible
    layer: str

    def to_dict(self) -> dict:
        return {
            "eligible": self.eligible, "up": self.up, "down": self.down,
            "flat": self.flat,
            "breadth_ratio": (str(self.breadth_ratio) if self.breadth_ratio is not None else None),
            "ad_balance": (str(self.ad_balance) if self.ad_balance is not None else None),
            "layer": self.layer,
        }


def classify_breadth(ratio: Decimal | None) -> str:
    if ratio is None:
        return LAYER_NOT_EVALUATED
    if ratio < _NEUTRAL_LOW:
        return LAYER_DETERIORATING
    if ratio > _NEUTRAL_HIGH:
        return LAYER_IMPROVING
    return LAYER_NEUTRAL


def compute_intraday_breadth(
    bars_by_code: Mapping[str, Sequence[MinuteBar]],
    universe_codes: Sequence[str],
    at: datetime,
) -> BreadthSnapshot:
    """評価時刻 at の内部 A/D 比。at 以前に確定したバーだけを使う。

    バーの確定条件: bar.ts < at (バー開始 +1分 <= at と等価)。
    universe 外の銘柄は bars_by_code にあっても数えない。
    同一コードの重複指定は1回だけ数える。
    """
    up = down = flat = 0
    seen: set[str] = set()
    for code in universe_codes:
        if code in seen:
            continue
        seen.add(code)
        bars = bars_by_code.get(code) or []
        confirmed = sorted((b for b in bars if b.ts < at), key=lambda b: b.ts)
        if not confirmed:
            continue  # 未寄付き: 事後始値を参照せず分母に入れない
        open_ref = confirmed[0].open
        latest = confirmed[-1].close
        if latest > open_ref:
            up += 1
        elif latest < open_ref:
            down += 1
        else:
            flat += 1
    eligible = up + down + flat
    if eligible == 0:
        return BreadthSnapshot(0, 0, 0, 0, None, None, LAYER_NOT_EVALUATED)
    ratio = Decimal(up) / Decimal(eligible)
    balance = Decimal(up - down) / Decimal(eligible)
    return BreadthSnapshot(eligible, up, down, flat, ratio, balance,
                           classify_breadth(ratio))
