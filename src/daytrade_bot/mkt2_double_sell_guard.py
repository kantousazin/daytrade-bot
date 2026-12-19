"""MKT-2: 注文状態不明時の二重売り防止ロック・EV-4寄前事前三点照合・
停止中ハードストップ評価。

実運用 (EV-4 寄前決済 / 注文照合) の前段に置く純粋な判定モジュール。
Pre-G2/G3 への実配線は後段で行う。

設計不変条件 (PLAN MKT-2 / 2026-12-13 agy Carbon High 判定):
  - 1 建玉あたり有効売り注文は最大 1 本。既に有効な売り注文がある
    建玉へ 2 本目を出す経路は本モジュールに存在しない。
  - 注文状態が不明 (UNKNOWN) になった建玉は、照会で状態が確定する
    までロックし、リトライ連打を構造的に禁止する。確定は
    filled / cancelled / still_open のいずれかの照会結果でのみ行い、
    推測でロックを解除しない。
  - 翌営業日 EV-4 寄前発注前には三点照合 (実保有残高・売却可能数量・
    未約定有効注文 0 件) を必須とする。裏で約定済み (実保有 0) なら
    スキップ、既存売り注文残存・数量不一致・翌日停止継続はいずれも
    ハードロック (発注 0 件) とする。
  - 保有銘柄の停止・価格欠損中は新規発注を全面遮断する。価格欠損時に
    0 を代入せず、直前有効価格で暫定評価し、暫定段階と約定確定後の
    両段階で 15,000 円ハードストップを判定する。実損失は 100% 計上
    する (取引所起因等の自動免除・割引は無い)。
  - 現物限定。売りは照合で実在と売却可能性が確認できた保有現物に
    対してのみ出す。空売りの概念は持たない (売却可能数量を超える
    発注経路は無い)。
  - 不正入力 (非正数量・bool・有限でない価格/原価・負の未約定数等)
    は全て ValueError で fail-closed。
  - 新規戦略パラメータ 0 個。15,000 円は既存のフェーズ2最大許容
    損失 (固定値) であり、閾値パラメータではない。

本モジュールは標準ライブラリのみを使い、実口座・実発注・ネット
ワーク・壁時計には一切触れない (ブローカーは Protocol で注入する
境界のみ)。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, List, Optional, Protocol, Tuple

HARD_STOP_LIMIT_YEN = Decimal("15000")

REASON_ALREADY_FILLED = "already_filled_behind"
REASON_OPEN_SELL_EXISTS = "open_sell_order_exists"
REASON_RECONCILIATION_MISMATCH = "preopen_reconciliation_mismatch"
REASON_HALT_CONTINUES = "trading_halt_continues_next_day"
REASON_PREOPEN_EXIT = "ev4_preopen_carryover_exit"
REASON_ORDER_UNKNOWN_LOCKED = "order_state_unknown_locked"
REASON_ORDER_ACTIVE = "active_sell_order_exists"
REASON_HARD_STOP_PROVISIONAL = "hard_stop_reached_provisional_last_valid_price"
REASON_HARD_STOP_CONFIRMED = "hard_stop_reached_confirmed_fill"

# 照会で確定できる注文状態
RESOLUTION_FILLED = "filled"
RESOLUTION_CANCELLED = "cancelled"
RESOLUTION_STILL_OPEN = "still_open"
_RESOLUTIONS = frozenset({RESOLUTION_FILLED, RESOLUTION_CANCELLED, RESOLUTION_STILL_OPEN})


def _require_code(value, name: str = "code") -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-blank string without surrounding whitespace")
    return value


def _require_bool(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def _require_qty(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int")
    return value


def _require_nonneg_int(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"{name} must be a non-negative int")
    return value


def _require_money(value, name: str) -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{name} must be a Decimal (float/bool not allowed)")
    if isinstance(value, int):
        value = Decimal(value)
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a finite Decimal >= 0")
    return value


def _require_price(value, name: str) -> Decimal:
    value = _require_money(value, name)
    if value <= 0:
        raise ValueError(f"{name} must be > 0 (zero-price substitution is forbidden)")
    return value


class SellBroker(Protocol):
    """決済売りの最小面。呼ぶのは照合済み保有現物の成行売りのみ。"""

    def place_market_sell(self, symbol: str, qty: int, *, reason: str) -> str: ...


# ---------------------------------------------------------------------------
# 1 建玉 1 本ロック + 状態不明ロック
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class SellAttempt:
    code: str
    placed: bool
    order_id: Optional[str]
    reasons: Tuple[str, ...]


class SingleSellOrderLock:
    """建玉 (銘柄) ごとに有効売り注文を最大 1 本へ制限するロック台帳。"""

    def __init__(self) -> None:
        self._active: Dict[str, str] = {}   # code -> order_id (有効な売り注文)
        self._unknown: set = set()          # 状態不明でロック中の code

    def active_order(self, code) -> Optional[str]:
        _require_code(code)
        return self._active.get(code)

    def is_unknown_locked(self, code) -> bool:
        _require_code(code)
        return code in self._unknown

    def place_sell(self, code, qty: int, *, broker: SellBroker,
                   reason: str = REASON_PREOPEN_EXIT) -> SellAttempt:
        """有効注文が無く不明ロックも無い場合に限り 1 本だけ発注する。

        遮断時はブローカーを一切呼ばない (リトライ連打の経路を持たない)。
        ブローカー例外はそのまま伝播させる (再試行しない)。
        """
        _require_code(code)
        _require_qty(qty, "qty")
        if broker is None:
            raise ValueError("broker is required")
        reasons: List[str] = []
        if code in self._unknown:
            reasons.append(REASON_ORDER_UNKNOWN_LOCKED)
        if code in self._active:
            reasons.append(REASON_ORDER_ACTIVE)
        if reasons:
            return SellAttempt(code, False, None, tuple(reasons))
        order_id = broker.place_market_sell(code, qty, reason=reason)
        if not isinstance(order_id, str) or not order_id.strip():
            raise ValueError("broker returned an invalid order id")
        self._active[code] = order_id
        return SellAttempt(code, True, order_id, ())

    def mark_unknown(self, code) -> None:
        """注文状態不明を記録し、当該建玉を照会確定までロックする。"""
        _require_code(code)
        self._unknown.add(code)

    def resolve_unknown(self, code, resolution: str) -> None:
        """照会結果でのみ不明ロックを解く。

        filled: 有効注文は消滅したものとして台帳からも除く。
        cancelled: 有効注文を除き、再発注可能に戻す。
        still_open: 有効注文は残る (台帳に無ければ照会で判明した
            order は呼び出し側が register_active で登録すること。
            本メソッドは不明ロックだけを解き、有効注文の有無は
            台帳の状態を正とする)。
        未知の resolution は ValueError (推測で解除しない)。
        """
        _require_code(code)
        if resolution not in _RESOLUTIONS:
            raise ValueError(f"unknown resolution: {resolution!r}")
        self._unknown.discard(code)
        if resolution in (RESOLUTION_FILLED, RESOLUTION_CANCELLED):
            self._active.pop(code, None)

    def register_active(self, code, order_id: str) -> None:
        """照会で判明した既存の有効売り注文を台帳へ登録する (上書き禁止)。"""
        _require_code(code)
        if not isinstance(order_id, str) or not order_id.strip():
            raise ValueError("order_id must be a non-blank string")
        if code in self._active:
            raise ValueError(f"an active sell order already exists for {code!r}")
        self._active[code] = order_id

    def clear_filled(self, code) -> None:
        """約定確定した有効注文を台帳から除く。"""
        _require_code(code)
        self._active.pop(code, None)


# ---------------------------------------------------------------------------
# EV-4 寄前三点照合ゲート
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class PreopenExitDecision:
    code: str
    placed: bool
    skipped_filled: bool        # 裏約定済みで発注不要だった
    hard_locked: bool           # 不一致/残存/停止継続で発注を遮断した
    order_id: Optional[str]
    sell_qty: int
    reasons: Tuple[str, ...]


def evaluate_preopen_exit(
    code,
    *,
    recorded_qty: int,
    actual_qty: int,
    sellable_qty: int,
    open_sell_order_count: int,
    trading_halted_next_day: bool,
    broker: SellBroker,
    lock: Optional[SingleSellOrderLock] = None,
) -> PreopenExitDecision:
    """翌営業日寄前: 三点照合を通った場合に限り決済売りを 1 本だけ出す。

    照合項目: 実保有残高 (actual_qty) / 売却可能数量 (sellable_qty) /
    未約定有効注文 (open_sell_order_count == 0)。
      - actual_qty == 0: 裏で約定済みとみなしスキップ (発注しない)。
        ただし open_sell_order_count > 0 が同時に立つのは不整合
        (保有 0 なのに有効注文が残る) としてハードロックを優先する。
      - open_sell_order_count > 0: 既存売り注文残存としてハードロック。
      - actual_qty != recorded_qty または sellable_qty != actual_qty:
        照会不整合としてハードロック。
      - trading_halted_next_day: 翌日停止継続としてハードロック。
      - 全て一致した場合のみ recorded_qty 全量を 1 本発注する
        (売却可能数量を超える経路は無い = 空売り制約違反 0)。
    ブローカー例外はそのまま伝播させる (再試行しない)。
    """
    _require_code(code)
    _require_qty(recorded_qty, "recorded_qty")
    _require_nonneg_int(actual_qty, "actual_qty")
    _require_nonneg_int(sellable_qty, "sellable_qty")
    _require_nonneg_int(open_sell_order_count, "open_sell_order_count")
    _require_bool(trading_halted_next_day, "trading_halted_next_day")
    if broker is None:
        raise ValueError("broker is required")

    if open_sell_order_count > 0:
        return PreopenExitDecision(code, False, False, True, None, 0,
                                   (REASON_OPEN_SELL_EXISTS,))
    if actual_qty == 0:
        return PreopenExitDecision(code, False, True, False, None, 0,
                                   (REASON_ALREADY_FILLED,))
    if trading_halted_next_day:
        return PreopenExitDecision(code, False, False, True, None, 0,
                                   (REASON_HALT_CONTINUES,))
    if actual_qty != recorded_qty or sellable_qty != actual_qty:
        return PreopenExitDecision(code, False, False, True, None, 0,
                                   (REASON_RECONCILIATION_MISMATCH,))

    if lock is not None:
        attempt = lock.place_sell(code, recorded_qty, broker=broker,
                                  reason=REASON_PREOPEN_EXIT)
        if not attempt.placed:
            return PreopenExitDecision(code, False, False, True, None, 0,
                                       attempt.reasons)
        return PreopenExitDecision(code, True, False, False, attempt.order_id,
                                   recorded_qty, ())
    order_id = broker.place_market_sell(code, recorded_qty, reason=REASON_PREOPEN_EXIT)
    if not isinstance(order_id, str) or not order_id.strip():
        raise ValueError("broker returned an invalid order id")
    return PreopenExitDecision(code, True, False, False, order_id,
                               recorded_qty, ())


# ---------------------------------------------------------------------------
# 停止中ハードストップ評価 (暫定 / 確定の 2 段階)
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class HardStopEvaluation:
    code: str
    stage: str                       # "provisional" | "confirmed"
    valuation_price: Decimal         # 暫定=直前有効価格 / 確定=約定価格
    qty: int
    entry_cost_total: Decimal
    proceeds: Decimal
    loss_yen: Decimal                # 損失 (利益時は 0)
    counted_loss_yen: Decimal        # 15,000 円枠への計上額 (実損失の 100%)
    hard_stop_reached: bool
    reason: Optional[str]


def _evaluate(code, qty, entry_cost_total, price, stage, reason) -> HardStopEvaluation:
    proceeds = price * qty
    loss = entry_cost_total - proceeds
    if loss < 0:
        loss = Decimal("0")
    reached = loss >= HARD_STOP_LIMIT_YEN
    return HardStopEvaluation(
        code=code, stage=stage, valuation_price=price, qty=qty,
        entry_cost_total=entry_cost_total, proceeds=proceeds,
        loss_yen=loss, counted_loss_yen=loss,  # 100% 計上 (免除・割引なし)
        hard_stop_reached=reached, reason=reason if reached else None)


def evaluate_hard_stop_provisional(code, *, qty: int, entry_cost_total,
                                   last_valid_price,
                                   current_price=None) -> HardStopEvaluation:
    """停止・価格欠損中の暫定評価。現在価格が欠損していても 0 を代入せず、

    直前有効価格 (last_valid_price) で評価する。last_valid_price 自体が
    無い/0 の場合は ValueError (評価不能を黙って通さない)。
    current_price が実在する場合はそちらが直前有効価格より新しく、
    呼び出し側が last_valid_price へ渡す前提のため、ここでは
    last_valid_price のみを使う。
    """
    _require_code(code)
    _require_qty(qty, "qty")
    cost = _require_money(entry_cost_total, "entry_cost_total")
    if current_price is not None:
        _require_price(current_price, "current_price")
    price = _require_price(last_valid_price, "last_valid_price")
    return _evaluate(code, qty, cost, price, "provisional",
                     REASON_HARD_STOP_PROVISIONAL)


def evaluate_hard_stop_confirmed(code, *, qty: int, entry_cost_total,
                                 fill_price) -> HardStopEvaluation:
    """約定確定後の確定評価。実損失を 100% 計上して判定する。"""
    _require_code(code)
    _require_qty(qty, "qty")
    cost = _require_money(entry_cost_total, "entry_cost_total")
    price = _require_price(fill_price, "fill_price")
    return _evaluate(code, qty, cost, price, "confirmed",
                     REASON_HARD_STOP_CONFIRMED)
