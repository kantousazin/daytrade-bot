"""LivePaperAdapter — Linux VM側で動く Paper 実行アダプタのインターフェース + インメモリ実装。

役割: 本番リアルタイム板 (将来 Windows ゲートウェイ経由で受信) を入力に、
発注だけをローカルの仮想マッチングに送る。実ブローカーには一切接続しない。
約定判定は backtester の保守モデルをそのまま使う (Paper と Backtest の乖離を最小化するため)。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from typing import Protocol

from .backtester import Bar, CostModel
from .risk_gate import OrderIntent


class ExecutionAdapter(Protocol):
    """Backtest / Paper / Live が共通で実装する実行インターフェース。"""

    def submit(self, intent: OrderIntent) -> str:
        """注文を受け付け、内部注文IDを返す。"""
        ...

    def cancel_all(self) -> None:
        ...

    def positions(self) -> dict[str, int]:
        ...


@dataclass
class _PaperPosition:
    qty: int = 0
    avg_price: Decimal = Decimal("0")


@dataclass
class LivePaperAdapter:
    """インメモリ Paper 実装。成行はバーの終値+スリッページ、指値は貫通時のみ約定。

    C-1 差金決済ガード (多重防御): 当日に買い建てた銘柄を当日中に売却した
    (部分売却を含む) 時点で _exited_today に記録し、同日の再買付 submit を
    ValueError で拒否する。差金決済は全量売却でなく1株の売却後の再買付でも
    成立しうるため (agy レビュー BLOCKER, 2026-12-07)。
    Paper は当日中に全決済する前提 (reset_day が建玉残存を弾く) のため、
    保有建玉は全て当日買付分として扱う。
    risk_gate 側の同ガード (AccountState.exited_today) が主防御で、こちらは
    ゲートを経ない直接 submit への備え。
    """

    cost_model: CostModel = field(default_factory=CostModel)
    realized_pnl: Decimal = Decimal("0")
    _positions: dict[str, _PaperPosition] = field(default_factory=dict)
    _pending_limits: list[tuple[str, OrderIntent]] = field(default_factory=list)
    _seq: int = 0
    _exited_today: set[str] = field(default_factory=set)
    # C-1 で約定前に取り消した指値注文のID (on_bar で往復完了後に残っていた買い指値)
    cancelled_order_ids: list[str] = field(default_factory=list)

    @property
    def exited_today(self) -> frozenset[str]:
        """当日に往復が完了した銘柄 (risk_gate の AccountState へ写す用)。"""
        return frozenset(self._exited_today)

    def reset_day(self) -> None:
        """日次リセット。建玉・未約定注文が残る状態での呼び出しは前提違反として弾く
        (未約定の買い指値を翌日へ持ち越すと C-1 をすり抜けるため fail-closed)。"""
        if self.positions() or self._pending_limits:
            raise ValueError("reset_day requires flat positions and no pending orders")
        self._exited_today.clear()
        self.cancelled_order_ids.clear()

    def submit(self, intent: OrderIntent) -> str:
        # 入力検証 (fail-closed): 不正な side / qty は売買取り違えや
        # 符号反転によるガード回避に直結するため入口で弾く
        if intent.side not in ("buy", "sell"):
            raise ValueError(f"invalid order side: {intent.side!r}")
        if intent.qty <= 0:
            raise ValueError(f"qty must be positive: {intent.qty}")
        if intent.side == "buy" and intent.symbol in self._exited_today:
            raise ValueError(
                "C-1 settlement rule: same-day re-entry is prohibited "
                f"for this symbol: {intent.symbol}"
            )
        self._seq += 1
        order_id = f"paper-{self._seq}"
        if intent.limit_price is None:
            # 成行: 直近バーを知らないため呼び出し側が on_bar で確定させる設計も可能だが、
            # 雛形では ref_price を基準に即時約定として扱う
            fill = self.cost_model.market_fill_price(intent.side, intent.ref_price)
            self._apply_fill(intent, fill)
        else:
            self._pending_limits.append((order_id, intent))
        return order_id

    def on_bar(self, symbol: str, bar: Bar) -> list[str]:
        """新しいバーで未約定指値を判定し、約定した注文IDを返す。"""
        filled: list[str] = []
        remaining: list[tuple[str, OrderIntent]] = []
        for order_id, intent in self._pending_limits:
            if intent.symbol != symbol:
                remaining.append((order_id, intent))
                continue
            if intent.side == "buy" and intent.symbol in self._exited_today:
                # 往復完了後に残っていた買い指値は C-1 違反の再エントリーになるため
                # 約定させず取り消す (呼び出し側は cancelled_order_ids で検知できる)
                self.cancelled_order_ids.append(order_id)
                continue
            price = self.cost_model.limit_fill_price(intent.side, intent.limit_price, bar)  # type: ignore[arg-type]
            if price is None:
                remaining.append((order_id, intent))
            else:
                self._apply_fill(intent, price)
                filled.append(order_id)
        # _apply_fill 内の C-1 即時取消 (売却約定と同一バー) を反映する:
        # 走査順の都合で remaining に入った買い指値も cancelled 済みなら落とす
        cancelled = set(self.cancelled_order_ids)
        self._pending_limits = [(oid, i) for oid, i in remaining if oid not in cancelled]
        return filled

    def _apply_fill(self, intent: OrderIntent, price: Decimal) -> None:
        pos = self._positions.setdefault(intent.symbol, _PaperPosition())
        was_long = pos.qty > 0
        if intent.side == "sell" and intent.qty > pos.qty:
            # 保有を超える売りは現物前提に反する (空売り/ドテン) ため拒否
            raise ValueError(
                f"sell qty {intent.qty} exceeds long position {pos.qty} for {intent.symbol}"
            )
        signed_qty = intent.qty if intent.side == "buy" else -intent.qty
        if pos.qty == 0 or (pos.qty > 0) == (signed_qty > 0):
            total_cost = pos.avg_price * abs(pos.qty) + price * intent.qty
            pos.qty += signed_qty
            if pos.qty != 0:
                pos.avg_price = total_cost / abs(pos.qty)
        else:
            closing = min(abs(pos.qty), intent.qty)
            if pos.qty > 0:
                self.realized_pnl += (price - pos.avg_price) * closing
            else:
                self.realized_pnl += (pos.avg_price - price) * closing
            pos.qty += signed_qty
            if pos.qty == 0:
                pos.avg_price = Decimal("0")
        # C-1: 当日買いのロングを1株でも売却したら、その時点で再買付を禁止する
        # (部分売却後の再買付も同一資金では差金決済に該当しうる)。
        # あわせて同一銘柄の未約定買い指値を即座に取り消す (on_bar の走査順に
        # 依存して残留させない)。
        if was_long and intent.side == "sell":
            self._exited_today.add(intent.symbol)
            kept: list[tuple[str, OrderIntent]] = []
            for order_id, pending in self._pending_limits:
                if pending.symbol == intent.symbol and pending.side == "buy":
                    self.cancelled_order_ids.append(order_id)
                else:
                    kept.append((order_id, pending))
            self._pending_limits = kept

    def cancel_all(self) -> None:
        self._pending_limits.clear()

    def positions(self) -> dict[str, int]:
        return {s: p.qty for s, p in self._positions.items() if p.qty != 0}
