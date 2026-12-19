"""EV-1: コーポレートアクション既定値＋日跨ぎ価格/株数調整ブリッジ.

確定仕様 (PLAN EV-1):
  - J-Quants 日足の AdjFactor は「その営業日に発生したコーポレートアクションの
    係数」である (実データ確認済み: 1:2 分割で権利落ち日のみ AdjFactor=0.5、他日は
    1.0)。is_corporate_action_day は adj_factor != 1 のとき True。普通現金配当の
    権利落ち日は AdjFactor=1.0 のため対象外 (仕様どおり)。
  - bridge_daily_rows: 過去日の価格・出来高を target_index 時点のスケールへ
    揃える。scale_i = rows[i+1..target_index] (target 行自身の factor を含む
    範囲) の AdjFactor の積。i == target_index では空積 = 1。価格は ×scale、
    出来高は ÷scale (売買代金不変)。これにより分割跨ぎの ATR14/NATR14・RVOL
    参照窓が株数・価格水準の非連続で歪むことを防ぐ。
  - 執行 (注文価格・株数・CostModel・実現損益) は生値のまま変更しない
    (REPLAY_DESIGN.md §5 の基本方針どおり)。ブリッジは特徴量計算の補助のみ。
  - 責務境界 (CCA-2): 日中執行は生値・実株数のまま扱い、変換を行うのは
    日跨ぎ境界 (営業日開始時・寄前) のみで、対象は前日持ち越し _Position
    の実株数・実価格への変換に限る (replay._convert_carryover_position_ca)。
    本モジュールのブリッジ (特徴量用スケール揃え) と混同しないこと。
"""
from __future__ import annotations

from decimal import Decimal
from typing import Mapping, Sequence

_PRICE_KEYS = ("O", "H", "L", "C")


def _to_decimal(value, name: str) -> Decimal:
    if value is None:
        raise ValueError(f"{name} must not be None")
    if isinstance(value, bool):
        raise ValueError(f"{name} must not be bool")
    if isinstance(value, Decimal):
        v = value
    else:
        try:
            v = Decimal(str(value))
        except Exception as exc:
            raise ValueError(f"{name} must be Decimal-convertible: {value!r}") from exc
    if not v.is_finite():
        raise ValueError(f"{name} must be finite: {value!r}")
    return v


def is_corporate_action_day(adj_factor) -> bool:
    """当日に分割・併合・無償割当等のコーポレートアクションが発生したか。

    adj_factor は Decimal 化して検証する (None・非数値・非有限・<=0 は
    ValueError で fail-closed)。adj_factor != 1 のとき True。
    """
    value = _to_decimal(adj_factor, "adj_factor")
    if value <= 0:
        raise ValueError(f"adj_factor must be positive: {adj_factor!r}")
    return value != Decimal("1")


def bridge_daily_rows(rows: Sequence[Mapping], target_index: int) -> list[dict]:
    """rows[0..target_index] を target_index 時点の価格スケールへ揃えた複製を返す。

    rows は日付昇順の日足 dict 列 (キー Date/O/H/L/C/Vo/AdjFactor、値は
    float/int/str/Decimal 可)。各行 i の scale_i は rows[i+1..target_index]
    (target 行自身の factor を含む) の AdjFactor の積 (i == target_index では
    空積 = 1)。O/H/L/C は ×scale_i、Vo は ÷scale_i、AdjFactor は 1 に正規化
    した新しい dict を返す。元の rows は変更しない。target_index が範囲外、
    または AdjFactor が不正な行は ValueError (fail-closed)。
    """
    rows = list(rows)
    if not (0 <= target_index < len(rows)):
        raise ValueError(f"target_index out of range: {target_index!r}")
    # scale 計算に使うのは rows[0..target_index] の factor だけなので、それ以降の
    # 行 (このブリッジでは使わない) の AdjFactor 不正までは咎めない
    factors: list[Decimal] = []
    for row in rows[:target_index + 1]:
        f = _to_decimal(row.get("AdjFactor"), "AdjFactor")
        if f <= 0:
            raise ValueError(f"AdjFactor must be positive: {f!r}")
        factors.append(f)

    out: list[dict] = []
    for i in range(target_index + 1):
        scale = Decimal("1")
        for j in range(i + 1, target_index + 1):
            scale *= factors[j]
        row = rows[i]
        new_row = dict(row)
        for key in _PRICE_KEYS:
            new_row[key] = _to_decimal(row.get(key), key) * scale
        new_row["Vo"] = _to_decimal(row.get("Vo"), "Vo") / scale
        new_row["AdjFactor"] = Decimal("1")
        out.append(new_row)
    return out


def bridged_prev_close(rows: Sequence[Mapping], target_index: int) -> Decimal | None:
    """target_index の前営業日 (target_index-1) の終値を target スケールへ
    ブリッジした値。target_index<=0 は前営業日が無いため None。"""
    if target_index <= 0:
        return None
    bridged = bridge_daily_rows(rows, target_index)
    return bridged[target_index - 1]["C"]
