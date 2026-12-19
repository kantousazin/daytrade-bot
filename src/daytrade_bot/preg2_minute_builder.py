"""Pre-G2: リアルタイム分足ビルダーの純粋コア (フェーズ1)。

PLAN.md Pre-G2「本番ポート (18080) 読み取り専用でリアルタイム分足
ビルダーを構築 (取引所時刻 CurrentPriceTime 基準＋遅延ウォーターマークで
バー確定)」のうち、実板配線を除く確定ロジックだけを先行実装する。

規約:
- 入力は注入された板観測のみ (銘柄・取引所時刻・現在値・当日累積出来高)。
  実口座・ネットワーク・壁時計には一切触れない。現在時刻は advance() へ
  明示注入する。
- バー開始時刻は公式分足と同一集合 (minute_pipeline.expected_bar_times():
  前場 09:00-11:30 / 後場 12:30-15:24 / 大引け 15:30)。11:30 と 15:30 の
  板寄せバーも名目1分区間 [start, start+1m) として扱う。昼休み・
  プレクロージング (15:25-15:29) 等の場外観測はバーにしない。
- 出来高は累積出来高の差分を当該観測のバーへ帰属させる。初回観測の
  累積出来高はそのまま当該バーの出来高とする (寄前ベースラインが
  無いため)。差分0の観測は約定なしとしてバーを作らず、差分0なのに
  価格だけ変わる観測は不整合として落とす。
- バー確定は遅延ウォーターマーク方式: advance(now) で
  バー終了時刻 <= now - watermark_delay のバーを確定する。遅延の
  本番値は本モジュールで捏造せず呼び出し側明示必須。ウォーターマーク
  通過後 (バーが存在しなかった分も含む) に届いた遅着観測は、確定済み
  バーを決して書き換えず late_after_watermark として計上する。
- 場外・別日・時刻逆行・累積出来高減少・遅着等は黙って捨てず理由コード
  付きで計上する (dropped_counts)。型不正は ValueError で fail-closed。

限界 (Pre-G2 日次照合で実測する対象): OHLC は観測できた現在値だけから
作るため、ポーリング間隔内の高値・安値は取りこぼしうる。本モジュールは
公式分足との一致を主張しない。一致率の判定は日次照合側の責務。

標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Dict, Optional, Tuple

from daytrade_bot.minute_pipeline import expected_bar_times

JST = timezone(timedelta(hours=9))

REASON_WRONG_DATE = "wrong_date"
REASON_OUTSIDE_SESSION = "outside_session"
REASON_LATE = "late_after_watermark"
REASON_TIME_REGRESSION = "exchange_time_regression"
REASON_VOLUME_DECREASE = "cumulative_volume_decrease"
REASON_NO_TRADE = "no_trade"
REASON_PRICE_WITHOUT_VOLUME = "price_change_without_volume"

_BAR_TIMES = frozenset(expected_bar_times())
_ONE_MINUTE = timedelta(minutes=1)


def _aware(name: str, v: object) -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    return v.astimezone(JST)


def _price(v: object) -> Decimal:
    if isinstance(v, bool) or not isinstance(v, (Decimal, int)):
        raise ValueError("price must be a Decimal or int (float is not accepted)")
    d = Decimal(v)
    if not d.is_finite() or d <= 0:
        raise ValueError("price must be finite and positive")
    return d


@dataclass(frozen=True)
class BoardObservation:
    code: str
    exchange_time: datetime  # CurrentPriceTime 相当 (tz-aware)
    price: Decimal
    cumulative_volume: int


@dataclass(frozen=True)
class MinuteBar:
    code: str
    start: datetime  # JST、分区間 [start, start+1m) の開始
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    observation_count: int


@dataclass(frozen=True)
class IngestResult:
    accepted: bool
    reason: Optional[str] = None
    bar_start: Optional[datetime] = None


class _BarState:
    __slots__ = ("open", "high", "low", "close", "volume", "count")

    def __init__(self, price: Decimal, volume: int) -> None:
        self.open = self.high = self.low = self.close = price
        self.volume = volume
        self.count = 1

    def add(self, price: Decimal, volume: int) -> None:
        self.high = max(self.high, price)
        self.low = min(self.low, price)
        self.close = price
        self.volume += volume
        self.count += 1


class RealtimeMinuteBuilder:
    """1営業日分の分足ビルダー。銘柄をまたいで1インスタンスでよい。"""

    def __init__(self, trade_date: date, watermark_delay: timedelta) -> None:
        if not isinstance(trade_date, date) or isinstance(trade_date, datetime):
            raise ValueError("trade_date must be a date")
        if not isinstance(watermark_delay, timedelta) or watermark_delay < timedelta(0):
            raise ValueError("watermark_delay must be a non-negative timedelta")
        self.trade_date = trade_date
        self.watermark_delay = watermark_delay
        self._pending: Dict[Tuple[str, datetime], _BarState] = {}
        self._finalized: list[MinuteBar] = []
        self._last: Dict[str, Tuple[datetime, Decimal, int]] = {}
        self._watermark: Optional[datetime] = None
        self._last_advance: Optional[datetime] = None
        self._dropped: Dict[str, int] = {}

    @property
    def dropped_counts(self) -> Dict[str, int]:
        return dict(self._dropped)

    @property
    def finalized_bars(self) -> Tuple[MinuteBar, ...]:
        return tuple(self._finalized)

    @property
    def pending_count(self) -> int:
        return len(self._pending)

    def _drop(self, reason: str) -> IngestResult:
        self._dropped[reason] = self._dropped.get(reason, 0) + 1
        return IngestResult(False, reason)

    def ingest(self, obs: BoardObservation) -> IngestResult:
        if not isinstance(obs, BoardObservation):
            raise ValueError("obs must be a BoardObservation")
        code = obs.code
        if not isinstance(code, str) or not code or code != code.strip():
            raise ValueError("code must be a non-blank string without surrounding whitespace")
        if isinstance(obs.cumulative_volume, bool) or not isinstance(obs.cumulative_volume, int) \
                or obs.cumulative_volume < 0:
            raise ValueError("cumulative_volume must be a non-negative int")
        price = _price(obs.price)
        ts = _aware("exchange_time", obs.exchange_time)
        if ts.date() != self.trade_date:
            return self._drop(REASON_WRONG_DATE)
        start = ts.replace(second=0, microsecond=0)
        if start.time() not in _BAR_TIMES:
            return self._drop(REASON_OUTSIDE_SESSION)
        if self._watermark is not None and start + _ONE_MINUTE <= self._watermark:
            return self._drop(REASON_LATE)
        last = self._last.get(code)
        if last is not None:
            last_ts, last_price, last_cum = last
            if ts < last_ts:
                return self._drop(REASON_TIME_REGRESSION)
            if obs.cumulative_volume < last_cum:
                return self._drop(REASON_VOLUME_DECREASE)
            delta = obs.cumulative_volume - last_cum
            if delta == 0:
                if price != last_price:
                    return self._drop(REASON_PRICE_WITHOUT_VOLUME)
                return self._drop(REASON_NO_TRADE)
        else:
            delta = obs.cumulative_volume
            if delta == 0:
                # 寄付き前の現在値 (前日終値等) をバーにしない。ただし
                # ベースラインとして記録し、以降の差分・逆行判定に使う。
                self._last[code] = (ts, price, 0)
                return self._drop(REASON_NO_TRADE)
        self._last[code] = (ts, price, obs.cumulative_volume)
        key = (code, start)
        state = self._pending.get(key)
        if state is None:
            self._pending[key] = _BarState(price, delta)
        else:
            state.add(price, delta)
        return IngestResult(True, None, start)

    def advance(self, now: datetime) -> Tuple[MinuteBar, ...]:
        """ウォーターマークを進め、今回新たに確定したバーを返す。"""
        now = _aware("now", now)
        if self._last_advance is not None and now < self._last_advance:
            raise ValueError("advance(now) must not go backwards")
        self._last_advance = now
        self._watermark = now - self.watermark_delay
        ready = sorted(
            (key for key in self._pending if key[1] + _ONE_MINUTE <= self._watermark),
            key=lambda k: (k[1], k[0]),
        )
        bars = []
        for code, start in ready:
            s = self._pending.pop((code, start))
            bars.append(MinuteBar(code, start, s.open, s.high, s.low, s.close,
                                  s.volume, s.count))
        self._finalized.extend(bars)
        return tuple(bars)
