"""差金決済ロック (C-1) の WAL 永続化と再起動時復元。

PLAN「状態永続化と引け決済エスカレーション」第1項目。注文状態の WAL は
X-2、起動照合ゲートは X-3、15:20→15:30 エスカレーションは EV-4 が正で、
本モジュールは C-1 ロック状態の永続化と復元だけを持つ (15:20 直列
ステートマシン化と SOR パラメータ単体テストは同タスクの残件)。

不変条件:
  - ロック定義は risk_gate と同一: 当日買い建てて当日1回以上売却
    (部分売却を含む) した銘柄への同日再買付を禁止。前日保有分の売却が
    当日買付より先ならロックしない (買戻し可)。約定の順序が効く。
  - 発注前の意図は同期書き込みするが、意図だけではロックしない
    (未約定注文は取引ではない)。ロックを動かすのは確認済み約定のみ。
    通信不定 (UNKNOWN) は X-2 の責務で、本モジュールは再送経路を持たず
    UNKNOWN を約定として数えない。
  - ジャーナルは append-only JSONL、fcntl.flock 内で追記→flush+fsync。
    破損行・未知キー・naive 時刻・不正値は ValueError で fail-closed。
  - 再起動後は、当日建玉と当日全注文履歴 (注入データ) の両方で復元が
    済むまで新規買いを fail-closed に遮断する。決済売りは遮断しない
    (決済優越)。履歴欠落 (None) を「空」とみなさない。
  - 時刻は全て明示引数 (tz-aware)。trade_date との照合はタイムスタンプ
    自身のオフセットでの日付で行う。壁時計は読まない。

実口座・実発注・ネットワークには接続しない。現物限定・ブラックリスト
には触れない。
"""
from __future__ import annotations

import fcntl
import json
import os
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

SCHEMA_VERSION = 1
REASON_NOT_RESTORED = "c1_not_restored"
REASON_LOCKED = "c1_settlement_locked"
_SIDES = frozenset({"buy", "sell"})
_INTENT_KEYS = frozenset({"schema_version", "type", "trade_date", "intent_id",
                          "symbol", "side", "at"})
_FILL_KEYS = frozenset({"schema_version", "type", "trade_date", "fill_id",
                        "symbol", "side", "qty", "at"})


def _clean(v, name):
    if not isinstance(v, str) or not v or v != v.strip():
        raise ValueError(f"{name} must be a non-blank string")
    return v


def _aware(v, name="at"):
    if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return v


def _qty(v):
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        raise ValueError("qty must be a positive int")
    return v


def _side(v):
    if v not in _SIDES:
        raise ValueError(f"side must be buy/sell: {v!r}")
    return v


def _trade_date(v):
    if not isinstance(v, str):
        raise ValueError("trade_date must be YYYY-MM-DD string")
    try:
        d = date.fromisoformat(v)
    except ValueError:
        raise ValueError(f"trade_date is not a real date: {v!r}") from None
    if d.isoformat() != v:
        raise ValueError(f"trade_date must be YYYY-MM-DD: {v!r}")
    return v


def _check_date(trade_date, at):
    if at.date().isoformat() != trade_date:
        raise ValueError("timestamp date does not match trade_date")


@dataclass(frozen=True)
class Fill:
    fill_id: str
    symbol: str
    side: str
    qty: int
    at: datetime

    def __post_init__(self):
        _clean(self.fill_id, "fill_id"); _clean(self.symbol, "symbol")
        _side(self.side); _qty(self.qty); _aware(self.at)


@dataclass(frozen=True)
class BrokerOrder:
    """注入される当日注文履歴1件。約定分だけが C-1 を動かす。"""
    order_id: str
    symbol: str
    side: str
    filled_qty: int          # 0 = 未約定・取消・拒否
    at: datetime             # 約定時刻 (未約定時は注文時刻)

    def __post_init__(self):
        _clean(self.order_id, "order_id"); _clean(self.symbol, "symbol")
        _side(self.side); _aware(self.at)
        if isinstance(self.filled_qty, bool) or not isinstance(self.filled_qty, int) \
                or self.filled_qty < 0:
            raise ValueError("filled_qty must be a non-negative int")


def _derive(fills):
    """時刻順 (同刻は記録順) の約定列から bought / exited を導く。"""
    bought, exited = set(), set()
    for f in fills:
        if f.side == "buy":
            bought.add(f.symbol)
        elif f.symbol in bought:
            exited.add(f.symbol)
    return frozenset(bought), frozenset(exited)


@dataclass(frozen=True)
class C1State:
    trade_date: str
    bought_today: frozenset
    exited_today: frozenset
    intent_ids: frozenset


class C1SettlementWal:
    def __init__(self, path):
        self.path = Path(path)
        self._events = []
        if self.path.exists():
            for line in self.path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    raise ValueError("blank line in C-1 journal")
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError as e:
                    raise ValueError(f"corrupt C-1 journal line: {e}") from None
                self._validate(rec)
                self._events.append(rec)
        self._check_unique()

    def _check_unique(self):
        for kind, key in (("intent", "intent_id"), ("fill", "fill_id")):
            ids = [e[key] for e in self._events if e["type"] == kind]
            if len(ids) != len(set(ids)):
                raise ValueError(f"duplicate {key} in C-1 journal")

    @staticmethod
    def _validate(rec):
        if not isinstance(rec, dict) or rec.get("schema_version") != SCHEMA_VERSION:
            raise ValueError("bad C-1 journal record / schema_version")
        kind = rec.get("type")
        keys = {"intent": _INTENT_KEYS, "fill": _FILL_KEYS}.get(kind)
        if keys is None or set(rec) != keys:
            raise ValueError(f"unknown type or keys in C-1 journal: {kind!r}")
        _trade_date(rec["trade_date"]); _clean(rec["symbol"], "symbol")
        _side(rec["side"])
        _clean(rec["intent_id" if kind == "intent" else "fill_id"], "id")
        if kind == "fill":
            _qty(rec["qty"])
        try:
            at = datetime.fromisoformat(rec["at"])
        except (TypeError, ValueError):
            raise ValueError("bad timestamp in C-1 journal") from None
        _check_date(rec["trade_date"], _aware(at))
        return rec

    def _append(self, rec):
        self._validate(rec)
        key = "intent_id" if rec["type"] == "intent" else "fill_id"
        if any(e["type"] == rec["type"] and e[key] == rec[key] for e in self._events):
            raise ValueError(f"duplicate {key}: {rec[key]}")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fcntl.flock(fh, fcntl.LOCK_EX)
            fh.write(json.dumps(rec, ensure_ascii=False, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        self._events.append(rec)

    def record_intent(self, trade_date, intent_id, symbol, side, at):
        _aware(at)
        self._append({"schema_version": SCHEMA_VERSION, "type": "intent",
                      "trade_date": trade_date, "intent_id": intent_id,
                      "symbol": symbol, "side": side, "at": at.isoformat()})

    def record_fill(self, trade_date, fill: Fill):
        self._append({"schema_version": SCHEMA_VERSION, "type": "fill",
                      "trade_date": trade_date, "fill_id": fill.fill_id,
                      "symbol": fill.symbol, "side": fill.side,
                      "qty": fill.qty, "at": fill.at.isoformat()})

    def fills(self, trade_date):
        _trade_date(trade_date)
        out = [Fill(e["fill_id"], e["symbol"], e["side"], e["qty"],
                    datetime.fromisoformat(e["at"]))
               for e in self._events
               if e["type"] == "fill" and e["trade_date"] == trade_date]
        return tuple(sorted(out, key=lambda f: f.at))  # stable: 同刻は記録順

    def state(self, trade_date) -> C1State:
        bought, exited = _derive(self.fills(trade_date))
        return C1State(trade_date, bought, exited, frozenset(
            e["intent_id"] for e in self._events
            if e["type"] == "intent" and e["trade_date"] == trade_date))


@dataclass(frozen=True)
class Restoration:
    trade_date: str
    exited_today: frozenset
    broker_fills_missing_from_journal: tuple   # order_id 列
    journal_fills_missing_from_broker: tuple   # fill_id 列


@dataclass(frozen=True)
class GuardDecision:
    allowed: bool
    reason_code: str | None = None


class C1Guard:
    """復元完了まで新規買い fail-closed。決済売りは常に通す。"""

    def __init__(self, wal: C1SettlementWal, trade_date: str):
        self.wal = wal
        self.trade_date = _trade_date(trade_date)
        self._restoration: Restoration | None = None
        self._restored_fills: tuple = ()

    @property
    def restored(self):
        return self._restoration is not None

    def restore(self, positions, broker_orders) -> Restoration:
        """positions: 当日建玉の注入スナップショット (中身は照合側 X-3 の
        責務で、ここでは取得済みであることだけを要求する)。
        broker_orders: 当日全注文履歴。どちらか None なら復元しない。"""
        if positions is None or broker_orders is None:
            raise ValueError("positions and broker_orders are both required; "
                             "missing history is not empty history")
        orders = list(broker_orders)
        if any(not isinstance(o, BrokerOrder) for o in orders):
            raise ValueError("broker_orders must be BrokerOrder items")
        if len({o.order_id for o in orders}) != len(orders):
            raise ValueError("duplicate broker order_id")
        for o in orders:
            _check_date(self.trade_date, o.at)
        broker_fills = [Fill(o.order_id, o.symbol, o.side, o.filled_qty, o.at)
                        for o in orders if o.filled_qty > 0]
        journal = list(self.wal.fills(self.trade_date))
        j_ids = {f.fill_id for f in journal}
        b_ids = {f.fill_id for f in broker_fills}
        # 同一 ID は1回だけ数え、片側にしか無い約定もロック判定には含める
        # (欠落を理由にロックを緩めない)。乖離は報告する。
        merged = journal + [f for f in broker_fills if f.fill_id not in j_ids]
        merged.sort(key=lambda f: f.at)
        _, exited = _derive(merged)
        self._restored_fills = tuple(merged)
        self._restoration = Restoration(
            self.trade_date, exited,
            tuple(sorted(b_ids - j_ids)), tuple(sorted(j_ids - b_ids)))
        return self._restoration

    def check(self, symbol, side) -> GuardDecision:
        _clean(symbol, "symbol"); _side(side)
        if side == "sell":
            return GuardDecision(True)
        if self._restoration is None:
            return GuardDecision(False, REASON_NOT_RESTORED)
        # 復元後の新規約定も、復元時に統合した約定列と合わせて再導出する
        # (ブローカー側にしか無かった買付の後の売却でもロックする)
        known = {f.fill_id for f in self._restored_fills}
        fills = list(self._restored_fills) + [
            f for f in self.wal.fills(self.trade_date) if f.fill_id not in known]
        fills.sort(key=lambda f: f.at)
        _, locked = _derive(fills)
        if symbol in locked:
            return GuardDecision(False, REASON_LOCKED)
        return GuardDecision(True)
