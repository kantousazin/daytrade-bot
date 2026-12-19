"""kabu Station API BoardSuccess (OpenAPI v1.5) の純粋パーサ。

後続の LivePaperAdapter (読み取り専用) 配線向け。ネットワーク・口座・
発注・認証情報・壁時計には一切触れない。入力は /board 応答の JSON
オブジェクト (dict) だけで、不正入力は全て ValueError で fail-closed。

規約:
- BBO は Sell1 (売気配=ask) と Buy1 (買気配=bid) からのみ取る。
  公式定義では BidPrice=Sell1 / AskPrice=Buy1 と名称が逆転しているため、
  BidPrice/AskPrice/BidQty/AskQty/BidSign/AskSign は一切読まない。
- 気配フラグ (Sign) は公式の既知集合のみ受理し、未知値は ValueError。
  special_quote = いずれかの側が 0102 (特別気配) / 0108 (停止前特別気配)。
  continuous_quote = いずれかの側が 0118 (連続約定気配) / 0119 (停止前の連続約定気配)。
- trading_halted は CurrentPriceStatus の保守的マッピング:
  4 (システム障害), 5 (中断), 6 (売買停止), 9 (システム停止),
  12 (サーキットブレイカ), 16 (一時留保), 18 (ファイル障害),
  21 (ダイナミックサーキットブレイカ) を停止扱いとする。
- snapshot.ts は payload 内の取引所タイムスタンプ (Sell1.Time /
  Buy1.Time / CurrentPriceTime) のうち最新のもの。受信時刻ではない。
  いずれも無ければ ValueError (壁時計で補完しない)。
- BoardSuccess には値幅制限が無いため upper_limit/lower_limit は None。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Mapping

from daytrade_bot.p3_board_guard import BoardSnapshot
from daytrade_bot.preg2_minute_builder import BoardObservation

TSE_EXCHANGE = 1

KNOWN_SIGNS = frozenset({
    "0000", "0101", "0102", "0103", "0107", "0108", "0109",
    "0116", "0117", "0118", "0119", "0120",
})
SPECIAL_QUOTE_SIGNS = frozenset({"0102", "0108"})
CONTINUOUS_QUOTE_SIGNS = frozenset({"0118", "0119"})

# 保守的マッピング (モジュール docstring 参照)。
HALTED_STATUSES = frozenset({4, 5, 6, 9, 12, 16, 18, 21})
_STATUS_MIN, _STATUS_MAX = 1, 23

_MISSING = object()


@dataclass(frozen=True)
class KabuBoard:
    snapshot: BoardSnapshot
    current_price: Decimal | None
    current_price_time: datetime | None
    cumulative_volume: int | None
    current_price_status: int | None

    def observation(self) -> BoardObservation | None:
        """分足ビルダー入力。現在値>0・時刻・累積出来高が揃う時だけ返す。"""
        if (
            self.current_price is None
            or self.current_price <= 0
            or self.current_price_time is None
            or self.cumulative_volume is None
        ):
            return None
        return BoardObservation(
            code=self.snapshot.code,
            exchange_time=self.current_price_time,
            price=self.current_price,
            cumulative_volume=self.cumulative_volume,
        )


def _get(m: Mapping[str, Any], key: str) -> Any:
    v = m.get(key, _MISSING)
    return None if v is _MISSING else v


def _price(value: Any, name: str) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"{name} must be finite")
    if value < 0:
        raise ValueError(f"{name} must not be negative")
    return Decimal(str(value))


def _integral(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be an integral number")
    if isinstance(value, float):
        if not math.isfinite(value) or not value.is_integer():
            raise ValueError(f"{name} must be an integral number")
        value = int(value)
    if value < 0:
        raise ValueError(f"{name} must not be negative")
    return value


def _time(value: Any, name: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be an ISO-8601 string")
    text = value[:-1] + "+00:00" if value.endswith(("Z", "z")) else value
    try:
        dt = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"{name} is not valid ISO-8601: {value!r}") from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{name} must be tz-aware")
    return dt


def _sign(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or value not in KNOWN_SIGNS:
        raise ValueError(f"{name} is not a known Sign: {value!r}")
    return value


@dataclass(frozen=True)
class _Level:
    price: Decimal | None
    qty: int
    time: datetime | None
    sign: str | None


def _level(payload: Mapping[str, Any], key: str) -> _Level:
    raw = _get(payload, key)
    if raw is None:
        return _Level(None, 0, None, None)
    if not isinstance(raw, Mapping):
        raise ValueError(f"{key} must be an object or null")
    qty_raw = _get(raw, "Qty")
    return _Level(
        price=_price(_get(raw, "Price"), f"{key}.Price"),
        qty=0 if qty_raw is None else _integral(qty_raw, f"{key}.Qty"),
        time=_time(_get(raw, "Time"), f"{key}.Time"),
        sign=_sign(_get(raw, "Sign"), f"{key}.Sign"),
    )


def parse_board(payload: Any, *, expected_symbol: str) -> KabuBoard:
    """BoardSuccess を KabuBoard へ変換する。不正入力は ValueError。"""
    if not isinstance(expected_symbol, str) or not expected_symbol:
        raise ValueError("expected_symbol must be a non-empty string")
    if not isinstance(payload, Mapping):
        raise ValueError("payload must be a mapping")
    symbol = _get(payload, "Symbol")
    if not isinstance(symbol, str) or symbol != expected_symbol:
        raise ValueError(
            f"Symbol mismatch: expected {expected_symbol!r}, got {symbol!r}")
    exchange = _get(payload, "Exchange")
    if exchange is not None and (
        isinstance(exchange, bool)
        or not isinstance(exchange, int)
        or exchange != TSE_EXCHANGE
    ):
        raise ValueError(f"Exchange must be 1 (TSE), got {exchange!r}")

    # BBO: Sell1=ask, Buy1=bid。Bid*/Ask* フィールドは名称逆転のため読まない。
    ask = _level(payload, "Sell1")
    bid = _level(payload, "Buy1")

    current_price = _price(_get(payload, "CurrentPrice"), "CurrentPrice")
    current_price_time = _time(
        _get(payload, "CurrentPriceTime"), "CurrentPriceTime")
    vol_raw = _get(payload, "TradingVolume")
    cumulative_volume = (
        None if vol_raw is None else _integral(vol_raw, "TradingVolume"))
    status_raw = _get(payload, "CurrentPriceStatus")
    if status_raw is None:
        status = None
    elif (
        isinstance(status_raw, bool)
        or not isinstance(status_raw, int)
        or not _STATUS_MIN <= status_raw <= _STATUS_MAX
    ):
        raise ValueError(
            f"CurrentPriceStatus must be an int in 1..23, got {status_raw!r}")
    else:
        status = status_raw

    times = [t for t in (ask.time, bid.time, current_price_time) if t is not None]
    if not times:
        raise ValueError("payload has no exchange timestamp")
    ts = max(times)

    signs = {s for s in (ask.sign, bid.sign) if s is not None}
    snapshot = BoardSnapshot(
        code=expected_symbol,
        ts=ts,
        bid=bid.price,
        ask=ask.price,
        bid_qty=bid.qty,
        ask_qty=ask.qty,
        special_quote=bool(signs & SPECIAL_QUOTE_SIGNS),
        continuous_quote=bool(signs & CONTINUOUS_QUOTE_SIGNS),
        trading_halted=status is not None and status in HALTED_STATUSES,
    )
    return KabuBoard(
        snapshot=snapshot,
        current_price=current_price,
        current_price_time=current_price_time,
        cumulative_volume=cumulative_volume,
        current_price_status=status,
    )
