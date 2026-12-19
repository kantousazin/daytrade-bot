"""EV-2: JPX制限値幅の残余値幅ガード (執行ガードモジュール).

確定仕様 (2026-12-08 決算・イベント日レビュー・agy Carbon High 判定, PLAN EV-2):
  - NATR14 フィルター (natr_filter.py) とは独立のモジュール。前営業日終値
    を基準値段の近似としてのみ使い、JPX 標準制限値幅テーブルで当日上限
    UpperLimit を算出する (真の基準値段とのずれによる限界は下記のとおり)。
    当日の High や当日フラグ (J-Quants UL/LL 等) は引数として受け取らない
    構造とし、先読みを物理的に不可能にする。
  - 判定: シグナル参照価格 P_ref・事前登録ストップ S・R = P_ref - S (>0) に
    対し、UpperLimit - P_ref < R のエントリーを一律棄却する。残余 == R は
    通過 (境界は含む)。倍率は外部パラメータ化しない (1R 固定の不変実装。
    1R 以外の倍率を設定・比較する場合はパラメータ+1・別ID候補として
    DSR 計上必須という規約は PLAN EV-2 に明記)。
  - prev_close 欠損 (None)・非 Decimal・非有限・<=0 は ValueError で
    fail-closed。前日終値欠損日は当日対象外として呼び出し側で除外する。
  - 値幅拡大ルール (2営業日連続ストップ等で翌営業日から片側4倍) は本
    ガードでは判定しない。拡大は上限側だけでなく下限側にも起こる
    (下限拡大の存在)。ただし本ガードは上限側の残余だけを見るため、
    下限拡大そのものは本ガードの判定を直接は変えない。
  - 本ガードは「常に保守側」ではない。限界は次の3点で、使う側はこの
    前提で読むこと:
    1. ガード漏れ: 制度上の基準値段は前営業日終値と一致しない日がある
       (配当落ち・権利落ち・特別気配等)。基準値段が前日終値より低い日に
       は、prev_close から算出した標準上限が真の上限より高くなり、残余
       値幅を過大評価して、本来棄却すべきエントリーを通しうる。
    2. 見送りバイアス: 真の上限が高い日 (値幅拡大の適用日等) は、標準
       上限で算出した残余が真の残余より小さくなり、通るべきエント
       リーを見送る方向へ偏る。損失回避の意味では保守的でも、判定の
       正確さとしては偏りであり、収益機会の系統的な取りこぼしになる。
    3. 下限側は本ガードの対象外: 下限拡大や真の下限のずれは、保有決済・
       ストップ執行側の問題であり、本ガードの通過をもって下限側が安全
       とは読まない (決済側は PLM-2 のフラグ判定等が担う)。
    代わりに count_limit_exceedances で過去日足から「標準幅では説明で
    きない日 (当日 High > 標準 UpperLimit)」を数え、検証ログとして記録
    できるようにする。

出典: JPX 公式「制限値幅 | 内国株の売買制度」
https://www.jpx.co.jp/equities/trading/domestic/06.html
(2026-12-10 司令塔が一次確認。全34価格帯)
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

# (基準値段の上限 [この値未満], 制限値幅) の昇順テーブル。最終帯は上限 None
# (= 50,000,000円以上)。
PRICE_LIMIT_TABLE: tuple[tuple[Decimal | None, Decimal], ...] = tuple(
    (Decimal(upper) if upper is not None else None, Decimal(limit))
    for upper, limit in (
        ("100", "30"),
        ("200", "50"),
        ("500", "80"),
        ("700", "100"),
        ("1000", "150"),
        ("1500", "300"),
        ("2000", "400"),
        ("3000", "500"),
        ("5000", "700"),
        ("7000", "1000"),
        ("10000", "1500"),
        ("15000", "3000"),
        ("20000", "4000"),
        ("30000", "5000"),
        ("50000", "7000"),
        ("70000", "10000"),
        ("100000", "15000"),
        ("150000", "30000"),
        ("200000", "40000"),
        ("300000", "50000"),
        ("500000", "70000"),
        ("700000", "100000"),
        ("1000000", "150000"),
        ("1500000", "300000"),
        ("2000000", "400000"),
        ("3000000", "500000"),
        ("5000000", "700000"),
        ("7000000", "1000000"),
        ("10000000", "1500000"),
        ("15000000", "3000000"),
        ("20000000", "4000000"),
        ("30000000", "5000000"),
        ("50000000", "7000000"),
        (None, "10000000"),
    )
)


def _dec(value, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{name} must be Decimal: {value!r}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite: {value!r}")
    return value


def _positive_price(value, name: str) -> Decimal:
    value = _dec(value, name)
    if value <= 0:
        raise ValueError(f"{name} must be > 0: {value!r}")
    return value


def daily_price_limit(prev_close: Decimal) -> Decimal:
    """前営業日終値 (基準値段) から JPX 標準制限値幅を返す。

    prev_close は生値のみ (調整済み系列の混入は呼び出し側の責務で禁止)。
    欠損・不正は ValueError (fail-closed)。
    """
    prev_close = _positive_price(prev_close, "prev_close")
    for upper, limit in PRICE_LIMIT_TABLE:
        if upper is None or prev_close < upper:
            return limit
    raise AssertionError("unreachable: table must end with open band")


def upper_limit(prev_close: Decimal) -> Decimal:
    """当日上限値段 = 基準値段 + 制限値幅。"""
    prev_close = _positive_price(prev_close, "prev_close")
    return prev_close + daily_price_limit(prev_close)


def lower_limit(prev_close: Decimal) -> Decimal:
    """当日下限値段 = 基準値段 - 制限値幅 (負値になり得るのは制度どおり)。"""
    prev_close = _positive_price(prev_close, "prev_close")
    return prev_close - daily_price_limit(prev_close)


@dataclass(frozen=True)
class LimitGuardResult:
    allowed: bool
    upper_limit: Decimal
    remaining: Decimal  # UpperLimit - P_ref
    risk_r: Decimal  # P_ref - stop_price
    reason: str  # "ok" / "insufficient_remaining_limit_width"


def evaluate_entry(
    prev_close: Decimal, p_ref: Decimal, stop_price: Decimal
) -> LimitGuardResult:
    """残余値幅ガードの判定。棄却条件は remaining < R (1R固定・倍率なし)。"""
    prev_close = _positive_price(prev_close, "prev_close")
    p_ref = _positive_price(p_ref, "p_ref")
    stop_price = _positive_price(stop_price, "stop_price")
    risk_r = p_ref - stop_price
    if risk_r <= 0:
        raise ValueError(
            f"risk R must be > 0 (p_ref={p_ref}, stop_price={stop_price})"
        )
    up = upper_limit(prev_close)
    remaining = up - p_ref
    allowed = remaining >= risk_r
    return LimitGuardResult(
        allowed=allowed,
        upper_limit=up,
        remaining=remaining,
        risk_r=risk_r,
        reason="ok" if allowed else "insufficient_remaining_limit_width",
    )


def allows_entry(prev_close: Decimal, p_ref: Decimal, stop_price: Decimal) -> bool:
    return evaluate_entry(prev_close, p_ref, stop_price).allowed


@dataclass(frozen=True)
class LimitExceedanceReport:
    total_days: int  # 判定対象となった営業日数 (先頭日・欠損日を除く)
    exceedance_count: int
    exceedance_dates: tuple[str, ...]


def _row_decimal(row: dict, key: str) -> Decimal | None:
    value = row.get(key)
    if value is None or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value))
    except Exception:
        return None
    return dec if dec.is_finite() else None


def count_limit_exceedances(rows) -> LimitExceedanceReport:
    """過去日足で標準制限値幅を超過した日 (拡大適用日等) を数える検証用関数。

    rows は Date/H/C を持つ日足 dict の列 (J-Quants 生値) で、日付昇順を
    前提とする。各営業日の上限は前営業日の生値終値のみから算出し
    (当日終値・当日フラグは参照しない)、当日 High > 標準 UpperLimit の
    日を超過として数える。先頭日と、前日終値または当日 High が欠損した
    日は判定対象外。
    """
    rows = list(rows)
    dates: list[str] = []
    total = 0
    for i in range(1, len(rows)):
        prev_close = _row_decimal(rows[i - 1], "C")
        high = _row_decimal(rows[i], "H")
        if prev_close is None or prev_close <= 0 or high is None:
            continue
        total += 1
        if high > upper_limit(prev_close):
            dates.append(str(rows[i].get("Date")))
    return LimitExceedanceReport(
        total_days=total,
        exceedance_count=len(dates),
        exceedance_dates=tuple(dates),
    )
