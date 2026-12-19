"""保守的バックテスター — 約定仮定とコストモデルが実際に動く中核。

保守仮定 (REPORT §6.5 / §8.3):
  - 成行: 想定価格から不利方向へ片道コスト (M1) + スプレッド半分を必ず払う
  - 片道コスト M1 (CM-1):
      max(tick_size(price, is_topix500, on_date) × slippage_ticks,
          price × ONE_WAY_COST_FLOOR_RATE (=5.0bps)) × cost_multiplier
    ティック基準が価格比 5.0bps を下回る場合 (TOPIX500 の細かい呼値等) は 5.0bps を下限とする
  - 指値: 指値価格を「1ティック下抜けた (買い) / 上抜けた (売り)」場合のみ約定。
           触れただけ (同値) では約定しない。約定価格は指値ちょうど (改善しない)
  - 手数料: 注文ごとに commission_per_order_yen (SOR前提の既定0円、設定可能)
  - cost_multiplier: G1判定時に 2 を指定すると全コストを2倍にして評価する
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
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

    def one_way_cost(self, price: Decimal, *, is_topix500: bool = False,
                     on_date: date | None = None) -> Decimal:
        """片道コスト M1 (CM-1, 円/株) を返す。

        M1 = max(tick_size(price, is_topix500, on_date) × slippage_ticks,
                 price × one_way_cost_floor_rate) × cost_multiplier
        one_way_cost_floor_rate の既定は config.ONE_WAY_COST_FLOOR_RATE (5.0bps)。

        is_topix500 / on_date は tick_size へそのまま伝播する。
        is_topix500 の既定 False は「その他の銘柄」列 (呼値が粗い＝コスト大) を使う
        保守側フォールバックであり、銘柄マスタ未登録銘柄もこの扱いになる
        (警告機構は持たない。呼び出し側がマスタから区分を渡す責任を負う)。
        on_date の既定 None は現行呼値表を使う。
        スプレッドはここには含めない (market_fill_price の spread 引数で別途加算)。
        """
        tick = tick_size(price, is_topix500=is_topix500, on_date=on_date)
        tick_cost = tick * self.config.slippage_ticks
        floor_cost = price * self.config.one_way_cost_floor_rate
        return max(tick_cost, floor_cost) * self.config.cost_multiplier

    def _slippage(self, price: Decimal, *, is_topix500: bool = False,
                  on_date: date | None = None) -> Decimal:
        """後方互換の内部名。one_way_cost (M1) に委譲する。"""
        return self.one_way_cost(price, is_topix500=is_topix500, on_date=on_date)

    def market_fill_price(self, side: str, ref_price: Decimal, spread: Decimal = Decimal("0"),
                          *, is_topix500: bool = False,
                          on_date: date | None = None) -> Decimal:
        """成行の約定価格 (不利方向に滑る)。

        約定価格 = ref_price ± (one_way_cost(ref_price) + spread/2 × cost_multiplier)。
        spread: Pre-G2 で実測スプレッドを注入するためのフック (既定0＝未注入)。
            指定時は spread/2 × cost_multiplier を片道コスト M1 に加算する。
        is_topix500: 既定 False は「その他の銘柄」列を使う保守側フォールバック
            (マスタ未登録銘柄もこれに倒れる。警告は出さない)。
        """
        slip = (self._slippage(ref_price, is_topix500=is_topix500, on_date=on_date)
                + (spread / 2) * self.config.cost_multiplier)
        if side == "buy":
            return ref_price + slip
        if side == "sell":
            return ref_price - slip
        raise ValueError(f"unknown side: {side}")

    def limit_filled(self, side: str, limit_price: Decimal, bar: Bar, *,
                     is_topix500: bool = False, on_date: date | None = None) -> bool:
        """指値の約定判定 (保守的): 価格を1ティック貫通した場合のみ約定。"""
        tick = tick_size(limit_price, is_topix500=is_topix500, on_date=on_date)
        if side == "buy":
            return bar.low <= limit_price - tick
        if side == "sell":
            return bar.high >= limit_price + tick
        raise ValueError(f"unknown side: {side}")

    def limit_fill_price(self, side: str, limit_price: Decimal, bar: Bar, *,
                         is_topix500: bool = False,
                         on_date: date | None = None) -> Decimal | None:
        if not self.limit_filled(side, limit_price, bar,
                                 is_topix500=is_topix500, on_date=on_date):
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
