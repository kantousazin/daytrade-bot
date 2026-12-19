"""EV-4: 引け際の順位放棄防止と翌日持ち越し清算ステートマシン (SOR-1 条件付け済み)。

フェーズ1の執行ステートマシン。単独モジュールで、replay / risk_gate / paper /
broker_kabu には依存しない (ブローカーは Protocol で注入する)。

設計不変条件:
  - bot起因の順位放棄をしない: 損切り成行売り (STOP_SELL) と 15:20 強制決済成行売り
    (FORCED_CLOSE_1520) が売り特別気配・ストップ安で未約定のまま 15:25
    (プレクロージング、約定なし) を跨いでも、取消しない・引成へ出し直さない。
    そのまま 15:30 大引け板寄せ (ストップ配分) へ移行する。
    本モジュールが保証するのは「bot起因の取消・再発注による順位放棄をしない」
    ことだけであり、東証時間優先が実際に維持されるかは SOR 成行の東証直接滞留・
    非失効が確認できることが条件である (SOR-2/SOR-4 で未確認の間は東証時間優先の
    維持を主張しない)。E4 変種の前場引け決済 (E4_MORNING_CLOSE) は
    11:25 -> 11:30 前場引け板寄せで同じ規則を適用する。境界通過で
    broker.cancel_order / replace_order / place_closing_order を呼ぶ経路は
    本モジュールに一切存在しない。
  - SOR 失効時のフォールバック: SOR 側で注文が失効し板寄せへ到達しなかった
    場合でも、保有現物は翌営業日寄前清算へ落ちる。すなわち翌営業日の寄前照合
    (detect_carryover、期限 08:50) で持ち越しとして検出し、当日エントリー遮断・
    最優先寄前清算売り・CRITICAL アラートを行う既存経路が受け皿であり、
    当日中に取消・再発注で取り戻す経路は作らない。
  - E4 の前場引け板寄せで未約定なら、注文は生きたまま後場へ持ち越され
    (WORKING に戻り境界が 15:25/15:30 に切り替わる)、以降は大引けの規則に従う。
  - 大引け板寄せで未約定の現物は CARRIED_OVERNIGHT (翌日持ち越し) となる。
    翌営業日の寄前照合 (期限 08:50) で検出したら、その銘柄について
    (a) 当日の新規エントリーを終日遮断 (差金決済・二重保有防止)、
    (b) 09:00 寄前板寄せへ全株成行売りを最優先で1回だけ発注、
    (c) CRITICAL 重大アラートを発報する。
    同一日・同一銘柄の再検出は冪等 (売り・アラートを重複させない)。
  - 持ち越し状態は清算売りの FILLED 確認まで解除しない。未約定の間は翌日以降も
    エントリーを遮断し続け、清算売りが再び未約定 (連日ストップ安) なら
    CARRIED_OVERNIGHT に戻り翌日の検出サイクルを繰り返す。
  - 清算が約定しても、その日のエントリー遮断は当日中は残す (同日再エントリーに
    よる差金決済を防ぐ)。翌日へは新たな持ち越し検出が無い限り延長しない。
  - 結果未報告の清算売り (LIQUIDATION_PENDING のまま翌日) には新たな売りを
    出さない (現物限定: 保有超過の売り＝空売り相当を絶対に作らない)。
    遮断と CRITICAL アラートだけを行う。
  - 現物限定。売りは保有現物の残数量に対してのみ出す。空売りの概念は持たない。
  - 時刻はすべて引数で明示する tz-aware datetime (壁時計を読まない)。
    境界判定は JST に変換して行う。
  - 理由コード・アラートは構造化 dataclass で記録し、黙って捨てる経路は無い。
  - 不正入力 (naive datetime・未知の order_id・非正数量・重複登録・終端状態からの
    遷移・時刻の逆行) はすべて ValueError で fail-closed。

本モジュールは標準ライブラリのみを使い、実口座・実発注・ネットワークには
一切接続しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Callable, Dict, List, Mapping, Optional, Protocol, Tuple

JST = timezone(timedelta(hours=9))

# ---------------------------------------------------------------------------
# 時刻境界
# ---------------------------------------------------------------------------
AFTERNOON_PRE_CLOSE = time(15, 25)
AFTERNOON_CLOSE_AUCTION = time(15, 30)
MORNING_PRE_CLOSE = time(11, 25)
MORNING_CLOSE_AUCTION = time(11, 30)
PRE_OPEN_RECONCILE_DEADLINE = time(8, 50)
OPENING_AUCTION = time(9, 0)

# ---------------------------------------------------------------------------
# 理由コード・発注属性
# ---------------------------------------------------------------------------
SEVERITY_CRITICAL = "CRITICAL"
SEVERITY_WARN = "WARN"
SEVERITIES = (SEVERITY_CRITICAL, SEVERITY_WARN)

REASON_OVERNIGHT_CARRYOVER = "overnight_carryover"
REASON_CARRYOVER_DETECTED_LATE = "carryover_detected_after_deadline"
REASON_CARRYOVER_QTY_MISMATCH = "carryover_qty_mismatch"
REASON_CARRYOVER_POSITION_MISSING = "carryover_position_missing"
REASON_LIQUIDATION_RESULT_UNKNOWN = "liquidation_result_unknown"
REASON_LIQUIDATION_UNFILLED = "liquidation_unfilled"
REASON_LIQUIDATION_ORDER_FAILED = "liquidation_order_failed"
REASON_CLOSING_AUCTION_UNFILLED = "closing_auction_unfilled"

PRIORITY_HIGHEST = "highest"
SESSION_PRE_OPEN_AUCTION = "pre_open_auction"
SESSION_CONTINUOUS = "continuous"


# ---------------------------------------------------------------------------
# 型
# ---------------------------------------------------------------------------
class ExitKind(str, Enum):
    STOP_SELL = "STOP_SELL"
    FORCED_CLOSE_1520 = "FORCED_CLOSE_1520"
    E4_MORNING_CLOSE = "E4_MORNING_CLOSE"


class ExitState(str, Enum):
    WORKING = "WORKING"  # ザラ場で約定待ち
    CARRIED_TO_CLOSING_AUCTION = "CARRIED_TO_CLOSING_AUCTION"  # 境界通過・取消禁止
    FILLED = "FILLED"
    CARRIED_OVERNIGHT = "CARRIED_OVERNIGHT"  # 翌日持ち越し
    LIQUIDATION_PENDING = "LIQUIDATION_PENDING"  # 寄前清算売り発注済み
    LIQUIDATED = "LIQUIDATED"  # 清算完了

    @property
    def is_terminal(self) -> bool:
        return self in (ExitState.FILLED, ExitState.LIQUIDATED)


def _require_clean_str(value, name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-blank string without surrounding whitespace")
    return value


def _require_aware(value, name: str) -> datetime:
    if not isinstance(value, datetime) or value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return value


def _require_qty(value, name: str = "qty") -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int")
    return value


def _require_bool(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def _require_day(value, name: str = "trading_day") -> date:
    if isinstance(value, datetime) or not isinstance(value, date):
        raise ValueError(f"{name} must be a datetime.date (not datetime)")
    return value


def _jst(now: datetime, name: str = "now") -> datetime:
    return _require_aware(now, name).astimezone(JST)


def _at(day: date, t: time) -> datetime:
    return datetime.combine(day, t, tzinfo=JST)


@dataclass(frozen=True)
class ExitOrder:
    """決済注文 (現物売り)。kind/symbol/qty の不正は構築時に ValueError。"""

    order_id: str
    symbol: str
    qty: int
    kind: ExitKind

    def __post_init__(self) -> None:
        _require_clean_str(self.order_id, "order_id")
        _require_clean_str(self.symbol, "symbol")
        _require_qty(self.qty)
        if not isinstance(self.kind, ExitKind):
            raise ValueError(f"unknown exit kind: {self.kind!r}")


@dataclass(frozen=True)
class Alert:
    symbol: str
    severity: str
    reason_code: str
    at: datetime
    detail: str = ""

    def __post_init__(self) -> None:
        _require_clean_str(self.symbol, "symbol")
        if self.severity not in SEVERITIES:
            raise ValueError(f"unknown severity: {self.severity!r}")
        _require_clean_str(self.reason_code, "reason_code")
        _require_aware(self.at, "at")


@dataclass(frozen=True)
class EntryBlock:
    symbol: str
    trading_day: date
    reason_code: str


@dataclass(frozen=True)
class Transition:
    """監査用の遷移記録。key は order_id または銘柄 (持ち越し記録)。"""

    key: str
    from_state: Optional[ExitState]
    to_state: ExitState
    at: datetime
    reason_code: str


@dataclass(frozen=True)
class ExitOrderStatus:
    order: ExitOrder
    state: ExitState
    residual_qty: int
    registered_at: datetime
    in_afternoon: bool


@dataclass(frozen=True)
class CarryoverStatus:
    symbol: str
    state: ExitState
    qty: int
    since_day: date
    liquidation_order_id: Optional[str]
    liquidation_day: Optional[date]


class Broker(Protocol):
    """kabu 風ブローカーの最小面。本モジュールが呼ぶのは place_market_sell のみ。

    cancel_order / replace_order / place_closing_order は「呼ばれないこと」を
    テストで観測するために型に含めている。
    """

    def cancel_order(self, order_id: str) -> None: ...

    def replace_order(self, order_id: str, **kwargs) -> str: ...

    def place_closing_order(self, symbol: str, qty: int, **kwargs) -> str: ...

    def place_market_sell(
        self, symbol: str, qty: int, *, priority: str, session: str, reason: str
    ) -> str: ...


# ---------------------------------------------------------------------------
# 内部の可変記録
# ---------------------------------------------------------------------------
class _OrderEntry:
    __slots__ = ("order", "state", "residual_qty", "registered_at", "day", "in_afternoon", "last_at")

    def __init__(self, order: ExitOrder, now_jst: datetime) -> None:
        self.order = order
        self.state = ExitState.WORKING
        self.residual_qty = order.qty
        self.registered_at = now_jst
        self.day = now_jst.date()
        # E4 以外は最初から後場 (大引け) の境界を使う
        self.in_afternoon = order.kind is not ExitKind.E4_MORNING_CLOSE
        self.last_at = now_jst

    def pre_close(self) -> datetime:
        return _at(self.day, AFTERNOON_PRE_CLOSE if self.in_afternoon else MORNING_PRE_CLOSE)

    def close_auction(self) -> datetime:
        return _at(self.day, AFTERNOON_CLOSE_AUCTION if self.in_afternoon else MORNING_CLOSE_AUCTION)

    def snapshot(self) -> ExitOrderStatus:
        return ExitOrderStatus(self.order, self.state, self.residual_qty, self.registered_at, self.in_afternoon)


class _Carryover:
    __slots__ = ("symbol", "state", "qty", "since_day", "liq_order_id", "liq_day", "order_ids")

    def __init__(self, symbol: str, qty: int, since_day: date) -> None:
        self.symbol = symbol
        self.state = ExitState.CARRIED_OVERNIGHT
        self.qty = qty
        self.since_day = since_day
        self.liq_order_id: Optional[str] = None
        self.liq_day: Optional[date] = None
        self.order_ids: List[str] = []

    def snapshot(self) -> CarryoverStatus:
        return CarryoverStatus(self.symbol, self.state, self.qty, self.since_day, self.liq_order_id, self.liq_day)


# ---------------------------------------------------------------------------
# 本体
# ---------------------------------------------------------------------------
class ClosingEscalationManager:
    def __init__(self, broker: Broker, alert_sink: Optional[Callable[[Alert], None]] = None) -> None:
        if broker is None:
            raise ValueError("broker is required")
        if alert_sink is not None and not callable(alert_sink):
            raise ValueError("alert_sink must be callable")
        self._broker = broker
        self._sink = alert_sink
        self._orders: Dict[str, _OrderEntry] = {}
        self._carry: Dict[str, _Carryover] = {}
        self._blocks: Dict[Tuple[str, date], EntryBlock] = {}
        self.alerts: List[Alert] = []
        self.transitions: List[Transition] = []
        # ALT-1: sink 例外の隔離件数。通知障害が状態遷移・決済へ波及しない
        # ことを観測するためのカウンタで、合否・遷移には一切接続しない。
        self.alert_sink_failures: int = 0

    # -- 内部 ----------------------------------------------------------------
    def _alert(self, symbol: str, severity: str, reason: str, at: datetime, detail: str = "") -> None:
        a = Alert(symbol, severity, reason, at, detail)
        self.alerts.append(a)
        if self._sink is not None:
            # ALT-1: sink の例外は完全に隔離する。持ち越し CRITICAL は寄前
            # 清算売りの直前で発火するため、通知障害が状態遷移・清算発注・
            # 決済系通過へ波及してはならない。失敗はカウンタにのみ残す。
            try:
                self._sink(a)
            except Exception:
                self.alert_sink_failures += 1

    def _move(self, key: str, obj, to: ExitState, at: datetime, reason: str) -> None:
        self.transitions.append(Transition(key, obj.state, to, at, reason))
        obj.state = to

    def _entry(self, order_id) -> _OrderEntry:
        _require_clean_str(order_id, "order_id")
        e = self._orders.get(order_id)
        if e is None:
            raise ValueError(f"unknown order_id: {order_id!r}")
        return e

    @staticmethod
    def _tick(e: _OrderEntry, now_jst: datetime) -> None:
        if now_jst < e.last_at:
            raise ValueError("time went backwards for order {!r}".format(e.order.order_id))
        if now_jst.date() != e.day:
            raise ValueError(
                f"order {e.order.order_id!r} is a day order for {e.day}; got {now_jst.date()} "
                "(closing auction result was never reported)"
            )
        e.last_at = now_jst

    def _block(self, symbol: str, day: date, reason: str) -> None:
        self._blocks.setdefault((symbol, day), EntryBlock(symbol, day, reason))

    # -- 注文登録・ザラ場 -----------------------------------------------------
    def register(self, order: ExitOrder, now: datetime) -> ExitOrderStatus:
        if not isinstance(order, ExitOrder):
            raise ValueError("order must be an ExitOrder")
        now_jst = _jst(now)
        if order.order_id in self._orders:
            raise ValueError(f"duplicate order registration: {order.order_id!r}")
        if now_jst >= _at(now_jst.date(), AFTERNOON_CLOSE_AUCTION):
            raise ValueError("cannot register an exit order at/after the 15:30 closing auction")
        e = _OrderEntry(order, now_jst)
        if order.kind is ExitKind.E4_MORNING_CLOSE and now_jst >= _at(e.day, MORNING_CLOSE_AUCTION):
            raise ValueError("E4_MORNING_CLOSE cannot be registered at/after the 11:30 morning auction")
        self._orders[order.order_id] = e
        self.transitions.append(Transition(order.order_id, None, ExitState.WORKING, now_jst, "registered"))
        # 境界を過ぎてから登録された場合も即座に板寄せ扱いへ (取消・出し直しはしない)
        self.on_clock(order.order_id, now_jst)
        return e.snapshot()

    def mark_filled(self, order_id: str, now: datetime) -> ExitOrderStatus:
        """ザラ場での約定。板寄せ待ち (プレクロージング中は約定しない) からは不可。"""
        e = self._entry(order_id)
        now_jst = _jst(now)
        self._tick(e, now_jst)
        if e.state is not ExitState.WORKING:
            raise ValueError(f"cannot mark_filled from state {e.state.value}")
        if now_jst >= e.pre_close():
            raise ValueError("no continuous executions during pre-closing; use on_closing_auction_result")
        e.residual_qty = 0
        self._move(order_id, e, ExitState.FILLED, now_jst, "filled_continuous")
        return e.snapshot()

    def on_clock(self, order_id: str, now: datetime) -> ExitState:
        """境界 (15:25 / E4 前場は 11:25) 通過で CARRIED_TO_CLOSING_AUCTION へ。

        ブローカーへの取消・訂正・引成出し直しは一切行わない。
        FILLED 等 WORKING 以外の注文は変化しない。
        """
        e = self._entry(order_id)
        now_jst = _jst(now)
        if e.state is not ExitState.WORKING:
            # 終端・持ち越し後の注文には時計は作用しない (日跨ぎの時計も許容)
            return e.state
        self._tick(e, now_jst)
        if now_jst >= e.pre_close():
            self._move(order_id, e, ExitState.CARRIED_TO_CLOSING_AUCTION, now_jst, "pre_close_crossed_keep_priority")
        return e.state

    def advance(self, now: datetime) -> List[str]:
        """全 WORKING 注文に on_clock を適用し、板寄せへ移行した order_id を返す。"""
        _jst(now)
        moved = []
        for oid, e in list(self._orders.items()):
            if e.state is ExitState.WORKING:
                if self.on_clock(oid, now) is ExitState.CARRIED_TO_CLOSING_AUCTION:
                    moved.append(oid)
        return moved

    def on_closing_auction_result(
        self, order_id: str, filled: bool, now: datetime, residual_qty: Optional[int] = None
    ) -> ExitOrderStatus:
        """板寄せ結果。filled=True -> FILLED。

        未約定: 大引けなら CARRIED_OVERNIGHT (残数量記録)。E4 の前場引けなら注文は
        生きたまま後場へ (WORKING, 境界は 15:25/15:30 に切替)。
        residual_qty は未約定時のみ指定可 (部分約定、既定は全残)。
        """
        e = self._entry(order_id)
        _require_bool(filled, "filled")
        now_jst = _jst(now)
        if e.state.is_terminal:
            raise ValueError(f"order {order_id!r} is terminal ({e.state.value})")
        if e.state is ExitState.WORKING:
            self.on_clock(order_id, now_jst)
        if e.state is not ExitState.CARRIED_TO_CLOSING_AUCTION:
            raise ValueError(f"no closing auction pending for {order_id!r} (state {e.state.value})")
        self._tick(e, now_jst)
        if now_jst < e.close_auction():
            raise ValueError("closing auction result reported before the auction time")
        if filled:
            if residual_qty is not None:
                raise ValueError("residual_qty must be omitted when filled")
            e.residual_qty = 0
            self._move(order_id, e, ExitState.FILLED, now_jst, "filled_closing_auction")
            return e.snapshot()
        res = e.residual_qty if residual_qty is None else _require_qty(residual_qty, "residual_qty")
        if res > e.residual_qty:
            raise ValueError("residual_qty exceeds the order's remaining qty")
        e.residual_qty = res
        if not e.in_afternoon:
            e.in_afternoon = True
            self._move(order_id, e, ExitState.WORKING, now_jst, "morning_auction_unfilled_continue_afternoon")
            return e.snapshot()
        self._move(order_id, e, ExitState.CARRIED_OVERNIGHT, now_jst, REASON_CLOSING_AUCTION_UNFILLED)
        c = self._carry.get(e.order.symbol)
        if c is None or c.state is ExitState.LIQUIDATED:
            c = _Carryover(e.order.symbol, res, e.day)
            self._carry[e.order.symbol] = c
        else:
            c.qty += res
        c.order_ids.append(order_id)
        self._alert(e.order.symbol, SEVERITY_CRITICAL, REASON_CLOSING_AUCTION_UNFILLED, now_jst,
                    f"order {order_id} residual {res} carried overnight")
        return e.snapshot()

    # -- 翌日寄前 ---------------------------------------------------------------
    def detect_carryover(self, positions: Mapping[str, int], trading_day: date, now: datetime) -> List[str]:
        """寄前照合。positions は未約定決済に起因する現物残 {symbol: qty} のスナップショット。

        戻り値は今回新たに清算売りを発注した銘柄。同一日・同一銘柄は冪等。
        """
        day = _require_day(trading_day)
        now_jst = _jst(now)
        if now_jst.date() != day:
            raise ValueError("now must fall on trading_day (JST)")
        if not isinstance(positions, Mapping):
            raise ValueError("positions must be a mapping {symbol: qty}")
        snap: Dict[str, int] = {}
        for sym, qty in positions.items():
            _require_clean_str(sym, "symbol")
            snap[sym] = _require_qty(qty, f"qty[{sym}]")

        late = now_jst > _at(day, PRE_OPEN_RECONCILE_DEADLINE)
        session = SESSION_PRE_OPEN_AUCTION if now_jst < _at(day, OPENING_AUCTION) else SESSION_CONTINUOUS

        # 既知の持ち越しでスナップショットに無いもの: 遮断は続け、売らない (空売り防止)
        for sym, c in self._carry.items():
            if c.state is ExitState.LIQUIDATED or day <= c.since_day or sym in snap:
                continue
            self._block(sym, day, REASON_OVERNIGHT_CARRYOVER)
            self._alert(sym, SEVERITY_CRITICAL, REASON_CARRYOVER_POSITION_MISSING, now_jst,
                        f"recorded carryover qty {c.qty} not in pre-open snapshot")

        placed: List[str] = []
        for sym in sorted(snap):
            qty = snap[sym]
            c = self._carry.get(sym)
            if c is None or c.state is ExitState.LIQUIDATED:
                # 未記録でも現物残があれば持ち越しとして扱う (fail-closed)
                c = _Carryover(sym, qty, day - timedelta(days=1))
                self._carry[sym] = c
            if day <= c.since_day:
                raise ValueError(f"carryover for {sym} originated on {c.since_day}; cannot liquidate same day")
            if c.state is ExitState.LIQUIDATION_PENDING:
                self._block(sym, day, REASON_OVERNIGHT_CARRYOVER)
                if c.liq_day == day:
                    continue  # 冪等: 同日の再検出
                self._alert(sym, SEVERITY_CRITICAL, REASON_LIQUIDATION_RESULT_UNKNOWN, now_jst,
                            f"liquidation {c.liq_order_id} from {c.liq_day} has no reported result")
                continue
            # CARRIED_OVERNIGHT
            self._block(sym, day, REASON_OVERNIGHT_CARRYOVER)
            if c.liq_day == day:
                continue  # 冪等: 当日の清算は既に未約定で確定済み。次の発注は翌営業日
            if qty != c.qty:
                self._alert(sym, SEVERITY_CRITICAL, REASON_CARRYOVER_QTY_MISMATCH, now_jst,
                            f"recorded {c.qty}, snapshot {qty}; selling held snapshot qty")
                c.qty = qty
            self._alert(sym, SEVERITY_CRITICAL, REASON_OVERNIGHT_CARRYOVER, now_jst,
                        f"carryover {qty} shares; entries blocked {day}; liquidation at {session}")
            if late:
                self._alert(sym, SEVERITY_CRITICAL, REASON_CARRYOVER_DETECTED_LATE, now_jst,
                            f"detected after {PRE_OPEN_RECONCILE_DEADLINE.isoformat()} JST")
            try:
                liq_id = self._broker.place_market_sell(
                    sym, qty, priority=PRIORITY_HIGHEST, session=session, reason=REASON_OVERNIGHT_CARRYOVER
                )
            except Exception as exc:
                self._alert(sym, SEVERITY_CRITICAL, REASON_LIQUIDATION_ORDER_FAILED, now_jst, repr(exc))
                raise
            if not isinstance(liq_id, str) or not liq_id.strip():
                self._alert(sym, SEVERITY_CRITICAL, REASON_LIQUIDATION_ORDER_FAILED, now_jst,
                            f"broker returned invalid order id {liq_id!r}")
                raise ValueError("broker returned an invalid liquidation order id")
            c.liq_order_id = liq_id
            c.liq_day = day
            self._move(sym, c, ExitState.LIQUIDATION_PENDING, now_jst, REASON_OVERNIGHT_CARRYOVER)
            for oid in c.order_ids:
                o = self._orders[oid]
                if o.state is ExitState.CARRIED_OVERNIGHT:
                    self._move(oid, o, ExitState.LIQUIDATION_PENDING, now_jst, REASON_OVERNIGHT_CARRYOVER)
            placed.append(sym)
        return placed

    def on_liquidation_result(self, symbol: str, filled: bool, now: datetime) -> CarryoverStatus:
        """清算売りの結果。filled -> LIQUIDATED (当日遮断は残す)。
        未約定 -> CARRIED_OVERNIGHT に戻し翌日のサイクルへ (遮断継続)。
        """
        _require_clean_str(symbol, "symbol")
        _require_bool(filled, "filled")
        now_jst = _jst(now)
        c = self._carry.get(symbol)
        if c is None:
            raise ValueError(f"no carryover for symbol {symbol!r}")
        if c.state is not ExitState.LIQUIDATION_PENDING:
            raise ValueError(f"no liquidation pending for {symbol!r} (state {c.state.value})")
        if now_jst.date() < c.liq_day:
            raise ValueError("liquidation result reported before the liquidation day")
        to = ExitState.LIQUIDATED if filled else ExitState.CARRIED_OVERNIGHT
        reason = "liquidation_filled" if filled else REASON_LIQUIDATION_UNFILLED
        self._move(symbol, c, to, now_jst, reason)
        for oid in c.order_ids:
            o = self._orders[oid]
            if o.state is ExitState.LIQUIDATION_PENDING:
                self._move(oid, o, to, now_jst, reason)
        if filled:
            for oid in c.order_ids:
                self._orders[oid].residual_qty = 0
        else:
            c.liq_order_id = None
            self._alert(symbol, SEVERITY_CRITICAL, REASON_LIQUIDATION_UNFILLED, now_jst,
                        f"{c.qty} shares still held; carryover persists to next trading day")
        return c.snapshot()

    # -- 照会 -------------------------------------------------------------------
    def is_entry_blocked(self, symbol: str, trading_day: date) -> bool:
        _require_clean_str(symbol, "symbol")
        day = _require_day(trading_day)
        if (symbol, day) in self._blocks:
            return True
        c = self._carry.get(symbol)
        # 清算未完了の持ち越しは、検出前でも翌日以降を遮断する (fail-closed)
        return c is not None and c.state is not ExitState.LIQUIDATED and day > c.since_day

    def entry_blocks(self) -> List[EntryBlock]:
        return list(self._blocks.values())

    def status(self, order_id: str) -> ExitOrderStatus:
        return self._entry(order_id).snapshot()

    def carryover_status(self, symbol: str) -> Optional[CarryoverStatus]:
        _require_clean_str(symbol, "symbol")
        c = self._carry.get(symbol)
        return None if c is None else c.snapshot()
