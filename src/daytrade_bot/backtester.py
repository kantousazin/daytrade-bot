"""保守的バックテスター — 約定仮定とコストモデルが実際に動く中核。

保守仮定 (REPORT §6.5 / §8.3):
  - 成行: 想定価格から不利方向へ slippage_ticks 分のティック + スプレッド半分を必ず払う
  - 指値: 指値価格を「1ティック下抜けた (買い) / 上抜けた (売り)」場合のみ約定。
           触れただけ (同値) では約定しない。約定価格は指値ちょうど (改善しない)
  - 手数料: 注文ごとに commission_per_order_yen (SOR前提の既定0円、設定可能)
  - cost_multiplier: G1判定時に 2 を指定すると全コストを2倍にして評価する
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from .config import CostConfig, tick_size


@dataclass(frozen=True)
class Bar:
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    spread: Decimal = Decimal("0")  # そのバーの実効スプレッド (不明なら0、スリッページで代替)


class CostModel:
    def __init__(self, config: CostConfig = CostConfig()):
        self.config = config

    def _slippage(self, price: Decimal) -> Decimal:
        return tick_size(price) * self.config.slippage_ticks * self.config.cost_multiplier

    def market_fill_price(self, side: str, ref_price: Decimal, spread: Decimal = Decimal("0")) -> Decimal:
        """成行の約定価格 (不利方向に滑る)。"""
        slip = self._slippage(ref_price) + (spread / 2) * self.config.cost_multiplier
        if side == "buy":
            return ref_price + slip
        if side == "sell":
            return ref_price - slip
        raise ValueError(f"unknown side: {side}")

    def limit_filled(self, side: str, limit_price: Decimal, bar: Bar) -> bool:
        """指値の約定判定 (保守的): 価格を1ティック貫通した場合のみ約定。"""
        tick = tick_size(limit_price)
        if side == "buy":
            return bar.low <= limit_price - tick
        if side == "sell":
            return bar.high >= limit_price + tick
        raise ValueError(f"unknown side: {side}")

    def limit_fill_price(self, side: str, limit_price: Decimal, bar: Bar) -> Decimal | None:
        if not self.limit_filled(side, limit_price, bar):
            return None
        return limit_price  # 価格改善は仮定しない

    def commission(self, n_orders: int) -> Decimal:
        return self.config.commission_per_order_yen * n_orders * self.config.cost_multiplier


@dataclass(frozen=True)
class TradeInput:
    side: str            # "buy" = ロング, "sell" = ショート
    qty: int
    entry_ref: Decimal   # シグナル時点の想定エントリー価格
    exit_ref: Decimal    # 想定エグジット価格
    entry_spread: Decimal = Decimal("0")
    exit_spread: Decimal = Decimal("0")


@dataclass
class BacktestResult:
    n_trades: int
    gross_pnl: Decimal
    total_cost: Decimal
    net_pnl: Decimal
    profit_factor: Decimal | None   # 総利益/総損失。損失ゼロなら None
    max_drawdown: Decimal           # 実現損益曲線の最大下落額 (正の数)
    net_by_trade: list[Decimal] = field(default_factory=list)


def evaluate_trades(trades: list[TradeInput], cost: CostModel | None = None) -> BacktestResult:
    """成行エントリー/エグジット前提で、コスト控除後の成績を集計する。"""
    cm = cost if cost is not None else CostModel()
    nets: list[Decimal] = []
    total_cost = Decimal("0")
    gross_total = Decimal("0")
    for t in trades:
        entry = cm.market_fill_price(t.side, t.entry_ref, t.entry_spread)
        exit_side = "sell" if t.side == "buy" else "buy"
        exit_price = cm.market_fill_price(exit_side, t.exit_ref, t.exit_spread)
        if t.side == "buy":
            gross = (t.exit_ref - t.entry_ref) * t.qty
            net = (exit_price - entry) * t.qty
        else:
            gross = (t.entry_ref - t.exit_ref) * t.qty
            net = (entry - exit_price) * t.qty
        commission = cm.commission(2)  # エントリー+エグジット
        net -= commission
        gross_total += gross
        total_cost += (gross - net)
        nets.append(net)

    gross_profit = sum((n for n in nets if n > 0), Decimal("0"))
    gross_loss = -sum((n for n in nets if n < 0), Decimal("0"))
    pf = (gross_profit / gross_loss) if gross_loss > 0 else None

    # 最大ドローダウン (実現損益の累積曲線)
    equity = Decimal("0")
    peak = Decimal("0")
    max_dd = Decimal("0")
    for n in nets:
        equity += n
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)

    return BacktestResult(
        n_trades=len(trades),
        gross_pnl=gross_total,
        total_cost=total_cost,
        net_pnl=sum(nets, Decimal("0")),
        profit_factor=pf,
        max_drawdown=max_dd,
        net_by_trade=nets,
    )
