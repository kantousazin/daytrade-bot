"""TAX-5: フェーズ2 15,000円ハードストップの二重ガード。

PLAN.md TAX-5 の確定範囲だけを、実口座へ接続しない独立した判定部品として
実装する。監視値は

    min(税引前累積純損益[実現＋評価],
        口座実純資産増減[実現金＋未受渡精算見込＋保有評価額 - C2])

とし、-15,000円以下でハードストップ発動、-7,500円以下で中間
チェックポイントの損失基準到達とする。閾値は既存 G3 早期撤退コアの
定数を単一情報源として再利用し、変更しない。

中間判定の発動時期（50往復／20営業日）と PF 条件は本部品の範囲外で、
ここでは損失基準へ到達したかどうかだけを返す。配線側が既存条件と
組み合わせなければならない。税額そのものは推測せず、実純資産の構成
要素は呼び出し側が明示する。合否閾値の緩和ではなく、年跨ぎ課税・
還付ラグ下でも実資金の損失上限を超えさせない保守側の固定である。
実口座・ネットワーク・壁時計・実発注には触れず、現物限定・
ブラックリストは変更しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Tuple

from .g3_early_withdrawal import CHECKPOINT_LOSS_YEN, MAX_CUMULATIVE_LOSS_YEN


def _decimal(name, value, *, positive=False, non_negative=False):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if positive and value <= 0:
        raise ValueError(f"{name} must be positive")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


@dataclass(frozen=True)
class Tax5HardStopVerdict:
    pretax_cumulative_pnl_yen: Decimal
    actual_net_asset_change_yen: Decimal
    guarded_value_yen: Decimal
    hard_stop_triggered: bool
    checkpoint_loss_reached: bool
    reasons: Tuple[str, ...]


def evaluate_tax5_hard_stop(
        *, pretax_realized_pnl_yen: Decimal,
        pretax_unrealized_pnl_yen: Decimal,
        actual_cash_yen: Decimal,
        unsettled_settlement_yen: Decimal,
        holdings_market_value_yen: Decimal,
        initial_capital_yen: Decimal) -> Tax5HardStopVerdict:
    """確定式の二重ガードを評価する。

    ``unsettled_settlement_yen`` は未受渡の精算見込の符号付き合計
    （受取見込は正、支払見込は負）、``holdings_market_value_yen`` は
    評価損益ではなく保有銘柄の評価額そのもの、``initial_capital_yen``
    はフェーズ2投入資金 C2 である。
    """
    _decimal("pretax_realized_pnl_yen", pretax_realized_pnl_yen)
    _decimal("pretax_unrealized_pnl_yen", pretax_unrealized_pnl_yen)
    _decimal("actual_cash_yen", actual_cash_yen, non_negative=True)
    _decimal("unsettled_settlement_yen", unsettled_settlement_yen)
    _decimal("holdings_market_value_yen", holdings_market_value_yen,
             non_negative=True)
    _decimal("initial_capital_yen", initial_capital_yen, positive=True)

    pretax = pretax_realized_pnl_yen + pretax_unrealized_pnl_yen
    actual = (actual_cash_yen + unsettled_settlement_yen
              + holdings_market_value_yen - initial_capital_yen)
    guarded = min(pretax, actual)

    reasons = []
    if pretax <= -MAX_CUMULATIVE_LOSS_YEN:
        reasons.append("pretax_cumulative_loss_reached_15000_yen")
    if actual <= -MAX_CUMULATIVE_LOSS_YEN:
        reasons.append("actual_net_asset_loss_reached_15000_yen")
    if not reasons:
        if pretax <= -CHECKPOINT_LOSS_YEN:
            reasons.append("pretax_checkpoint_loss_reached_7500_yen")
        if actual <= -CHECKPOINT_LOSS_YEN:
            reasons.append("actual_net_asset_checkpoint_loss_reached_7500_yen")

    return Tax5HardStopVerdict(
        pretax_cumulative_pnl_yen=pretax,
        actual_net_asset_change_yen=actual,
        guarded_value_yen=guarded,
        hard_stop_triggered=guarded <= -MAX_CUMULATIVE_LOSS_YEN,
        checkpoint_loss_reached=guarded <= -CHECKPOINT_LOSS_YEN,
        reasons=tuple(reasons),
    )
