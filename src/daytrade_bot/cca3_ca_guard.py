"""CCA-3: CA跨ぎ持ち越しの単元株切り出し清算ガードと遮断保全。

実運用 (EV-4 清算 / Reconciler 照合) の前段に置く純粋な判定モジュール。
寄前スナップショットの実保有株数を、記録建玉と照合したうえで
「単元株整数倍部分 (即時成行売りの対象)」と「単元未満残数 (市場発注せず
CRITICAL + 遮断継続)」に分離する。

設計不変条件 (PLAN CCA-3 / 2026-12-13 agy Carbon High 判定):
  - 売買単位は kabu API 銘柄情報からの取得可否が未確認のため、既定は
    100株固定とする。単元未満を含む数量を 1 本の成行売りとして出す経路は
    本モジュールに存在しない (単元エラーで注文全体が拒否され、売れるはずの
    単元部分まで売れ残る経路を構造的に作らない)。
  - 記録 qty とスナップショット qty の不一致時 (分割 100->200 等) は、
    差分を「原価 0 円の孤児建玉」や「勝手に約定済み」と誤認しない。
    元ポジションの entry_cost_total を保全したまま CRITICAL を出し、
    遮断は人間が解除するまで継続する (自動フラット化・原価上書き・
    遮断自動解除はいずれも禁止)。
  - 記録銘柄がスナップショットから消失した場合 (合併・コード変更・
    1株未満化を含む) は売らず、遮断継続 + CRITICAL とする。
  - スナップショットに未記録銘柄が出現した場合も同様に売らず、
    記録を自動作成せず遮断継続 + CRITICAL とする。
  - 現物限定。売りはスナップショットで実在が確認できた保有現物の
    単元株整数倍部分に対してのみ出す。空売りの概念は持たない。
  - 不正入力 (非正数量・bool・有限でない/負の原価・記録キー不一致等) は
    すべて ValueError で fail-closed。

本モジュールは標準ライブラリのみを使い、実口座・実発注・ネットワークには
一切接続しない (ブローカーは Protocol で注入するモック可能な境界のみ)。
EV-4 本体・Reconciler 本体への配線は Pre-G2 で行う。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import Dict, List, Mapping, Optional, Protocol, Tuple

DEFAULT_UNIT_SHARES = 100

SEVERITY_CRITICAL = "CRITICAL"

REASON_CA_QTY_MISMATCH = "ca_qty_mismatch"
REASON_SUBLOT_SUPPRESSED = "sublot_shares_suppressed"
REASON_POSITION_MISSING = "position_missing_from_snapshot"
REASON_UNRECORDED_POSITION = "unrecorded_position_in_snapshot"
REASON_LIQUIDATION = "ca_carryover_liquidation"
REASON_NORMAL_LIQUIDATION = "carryover_liquidation"


def _require_symbol(value, name: str = "symbol") -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-blank string without surrounding whitespace")
    return value


def _require_qty(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int")
    return value


def _require_cost(value, name: str = "entry_cost_total") -> Decimal:
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{name} must be a Decimal (float/bool not allowed)")
    if isinstance(value, int):
        value = Decimal(value)
    if not isinstance(value, Decimal) or not value.is_finite() or value < 0:
        raise ValueError(f"{name} must be a finite Decimal >= 0")
    return value


@dataclass(frozen=True)
class RecordedPosition:
    """台帳側の記録建玉。entry_cost_total は本モジュールでは決して書き換えない。"""

    symbol: str
    qty: int
    entry_cost_total: Decimal

    def __post_init__(self) -> None:
        _require_symbol(self.symbol)
        _require_qty(self.qty, "qty")
        object.__setattr__(self, "entry_cost_total", _require_cost(self.entry_cost_total))


@dataclass(frozen=True)
class Cca3Alert:
    symbol: str
    severity: str
    reason_code: str
    detail: str = ""

    def __post_init__(self) -> None:
        _require_symbol(self.symbol)
        if self.severity != SEVERITY_CRITICAL:
            raise ValueError(f"severity must be {SEVERITY_CRITICAL}")
        _require_symbol(self.reason_code, "reason_code")


@dataclass(frozen=True)
class LiquidationDecision:
    symbol: str
    recorded_qty: Optional[int]        # 未記録銘柄は None
    snapshot_qty: Optional[int]        # 消失銘柄は None
    sell_qty: int                      # 即時成行売りの対象 (単元整数倍のみ)
    sublot_qty: int                    # 市場発注せず抑止する単元未満残数
    order_id: Optional[str]
    blocked: bool                      # 遮断継続 (解除は人間判断のみ)
    reasons: Tuple[str, ...]
    entry_cost_total: Optional[Decimal]  # 保全された記録原価 (未記録は None)


@dataclass(frozen=True)
class Cca3Evaluation:
    decisions: Tuple[LiquidationDecision, ...]
    alerts: Tuple[Cca3Alert, ...]

    @property
    def blocked_symbols(self) -> Tuple[str, ...]:
        return tuple(d.symbol for d in self.decisions if d.blocked)

    @property
    def preserved_costs(self) -> Dict[str, Decimal]:
        return {d.symbol: d.entry_cost_total for d in self.decisions
                if d.entry_cost_total is not None}


class Broker(Protocol):
    """清算売りの最小面。本モジュールが呼ぶのは単元整数倍の成行売りのみ。"""

    def place_market_sell(self, symbol: str, qty: int, *, reason: str) -> str: ...


def evaluate_ca_liquidation(
    recorded: Mapping[str, RecordedPosition],
    snapshot: Mapping[str, int],
    broker: Broker,
    *,
    unit_shares: int = DEFAULT_UNIT_SHARES,
) -> Cca3Evaluation:
    """記録建玉と寄前スナップショットを照合し、単元切り出し清算を判定・発注する。

    記録は一切変更しない (戻り値の entry_cost_total は入力と同値)。
    ブローカー例外はそのまま伝播させる (再試行しない。単元エラー時の
    再試行停止もこの「1 回だけ・例外は上げる」形で担保する)。
    """
    if broker is None:
        raise ValueError("broker is required")
    _require_qty(unit_shares, "unit_shares")
    if not isinstance(recorded, Mapping) or not isinstance(snapshot, Mapping):
        raise ValueError("recorded and snapshot must be mappings")
    rec: Dict[str, RecordedPosition] = {}
    for key, pos in recorded.items():
        _require_symbol(key, "recorded key")
        if not isinstance(pos, RecordedPosition):
            raise ValueError("recorded values must be RecordedPosition")
        if pos.symbol != key:
            raise ValueError(f"recorded key {key!r} != position symbol {pos.symbol!r}")
        rec[key] = pos
    snap: Dict[str, int] = {}
    for key, qty in snapshot.items():
        _require_symbol(key, "snapshot key")
        snap[key] = _require_qty(qty, f"snapshot[{key}]")

    decisions: List[LiquidationDecision] = []
    alerts: List[Cca3Alert] = []

    for symbol in sorted(rec):
        pos = rec[symbol]
        if symbol not in snap:
            alerts.append(Cca3Alert(symbol, SEVERITY_CRITICAL, REASON_POSITION_MISSING,
                                    f"recorded qty {pos.qty} not in snapshot; not selling"))
            decisions.append(LiquidationDecision(
                symbol, pos.qty, None, 0, 0, None, True,
                (REASON_POSITION_MISSING,), pos.entry_cost_total))
            continue
        snap_qty = snap[symbol]
        reasons: List[str] = []
        blocked = False
        if snap_qty != pos.qty:
            reasons.append(REASON_CA_QTY_MISMATCH)
            blocked = True
            alerts.append(Cca3Alert(symbol, SEVERITY_CRITICAL, REASON_CA_QTY_MISMATCH,
                                    f"recorded {pos.qty}, snapshot {snap_qty}; cost preserved"))
        sell_qty = (snap_qty // unit_shares) * unit_shares
        sublot_qty = snap_qty - sell_qty
        if sublot_qty > 0:
            reasons.append(REASON_SUBLOT_SUPPRESSED)
            blocked = True
            alerts.append(Cca3Alert(symbol, SEVERITY_CRITICAL, REASON_SUBLOT_SUPPRESSED,
                                    f"{sublot_qty} sub-lot shares not sent to market"))
        order_id: Optional[str] = None
        if sell_qty > 0:
            reason = REASON_LIQUIDATION if reasons else REASON_NORMAL_LIQUIDATION
            order_id = broker.place_market_sell(symbol, sell_qty, reason=reason)
            if not isinstance(order_id, str) or not order_id.strip():
                raise ValueError("broker returned an invalid order id")
        decisions.append(LiquidationDecision(
            symbol, pos.qty, snap_qty, sell_qty, sublot_qty, order_id, blocked,
            tuple(reasons), pos.entry_cost_total))

    for symbol in sorted(set(snap) - set(rec)):
        alerts.append(Cca3Alert(symbol, SEVERITY_CRITICAL, REASON_UNRECORDED_POSITION,
                                f"snapshot qty {snap[symbol]} has no record; not selling"))
        decisions.append(LiquidationDecision(
            symbol, None, snap[symbol], 0, 0, None, True,
            (REASON_UNRECORDED_POSITION,), None))

    return Cca3Evaluation(tuple(decisions), tuple(alerts))
