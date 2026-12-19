"""TAX-3: 買付余力の片側保守税拘束バッファ。

PLAN.md TAX-3 の確定範囲だけを、実口座へ接続しない独立した計算部品として
実装する。発注可能余力は
``min(API実買付余力, 悲観台帳現金 - 保守税拘束バッファ)`` とする。
未受渡・当日の確定利益には最大源泉徴収相当額（利益×税率を円へ切り上げ）を
即時に拘束し、その後の損失による還付見込は、実反映が確認された金額が
明示的に渡されるまでバッファを減らさない。

税率は制度定数であり戦略パラメータではない。既定値は TAX-1/TAX-2 で
確認済み範囲の20.315%だが、本モジュールは取引日を持たないため、税率が
変わる期間へ接続する側は適用税率を明示しなければならない。証券会社の
相殺・還付・余力反映の細部は未確認であり、ここでは推測しない。
合否・候補選抜・DSRには接続しない。実口座・ネットワーク・壁時計・
実発注には触れず、現物限定・ブラックリストは変更しない。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal, ROUND_CEILING

DEFAULT_TAX_RATE = Decimal("0.20315")


def _decimal(name, value, *, non_negative=False):
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    if non_negative and value < 0:
        raise ValueError(f"{name} must be non-negative")
    return value


@dataclass
class ConservativePendingTaxBuffer:
    """未反映の税拘束額だけを保持する片側保守バッファ。"""

    tax_rate: Decimal = DEFAULT_TAX_RATE
    _buffer_yen: Decimal = field(default=Decimal("0"), init=False)

    def __post_init__(self):
        _decimal("tax_rate", self.tax_rate)
        if not Decimal("0") < self.tax_rate <= Decimal("1"):
            raise ValueError("tax_rate must be in (0, 1]")

    @property
    def buffer_yen(self) -> Decimal:
        return self._buffer_yen

    def record_realized_pnl(self, pnl_yen: Decimal) -> Decimal:
        """確定損益を記録し、記録後のバッファを返す。

        利益はその都度、円へ切り上げた最大源泉徴収相当額を加える。
        損失とゼロは還付見込として扱わず、バッファを一切減らさない。
        """
        _decimal("pnl_yen", pnl_yen)
        if pnl_yen > 0:
            self._buffer_yen += (pnl_yen * self.tax_rate).to_integral_value(
                rounding=ROUND_CEILING)
        return self._buffer_yen

    def confirm_tax_reflection(self, amount_yen: Decimal) -> Decimal:
        """実反映が確認された税額分だけ拘束を解く。

        確認額が現在の拘束額を超える入力は、台帳との不整合を無言で
        吸収しないよう拒否する。
        """
        _decimal("amount_yen", amount_yen, non_negative=True)
        if amount_yen > self._buffer_yen:
            raise ValueError(
                "confirmed tax reflection exceeds pending tax buffer")
        self._buffer_yen -= amount_yen
        return self._buffer_yen

    def effective_buying_power(
            self, *, api_buying_power_yen: Decimal,
            pessimistic_ledger_cash_yen: Decimal) -> Decimal:
        """PLAN確定式どおりの発注可能余力を返す（下限への丸めはしない）。"""
        _decimal("api_buying_power_yen", api_buying_power_yen,
                 non_negative=True)
        _decimal("pessimistic_ledger_cash_yen",
                 pessimistic_ledger_cash_yen, non_negative=True)
        return min(api_buying_power_yen,
                   pessimistic_ledger_cash_yen - self._buffer_yen)
