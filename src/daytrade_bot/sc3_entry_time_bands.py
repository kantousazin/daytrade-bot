"""SC-3: エントリー時刻帯別の層別診断レポート。

診断専用モジュール。時刻別ストップ係数・自動フィルタ・執行ロジックへは
一切フィードバックしない (replay / risk_gate / paper / strategy_orb /
broker_kabu は import しない)。

定義 (コードで固定):
  - 時刻帯は entry_time の時分 (minute-of-day) で決める:
      09:00-09:29 = [540, 570)   09:30-09:59 = [570, 600)
      10:00-10:59 = [600, 660)   11:00-11:20 = [660, 681)
      12:30-13:59 = [750, 840)   14:00-15:20 = [840, 921)
    11:00-11:20 と 14:00-15:20 は終端の分 (11:20 / 15:20) を含むため
    上限を +1 分している (強制決済時刻ちょうどのエントリーも帯内)。
    E0 は全6帯、E4 は前場4帯が主対象だが、レポートは常時全6帯を出し、
    帯外の entry_time は "outside" バケットで可視化する (黙って捨てない)。
  - ストップ到達率 = is_stop_exit 件数 / 帯件数。
  - オーバーシュート幅 (1株あたり) = max(0, stop_price - exit_ref)。
    ギャップダウンで exit_ref が stop_price を下回った分だけを数え、
    平均はその帯のストップ決済トレードのみを分母とする
    (ストップ決済が無い帯は None で捏造しない)。
  - 曖昧トレード比率 = is_ambiguous 件数 / 帯件数。
  - グロス損益は呼び出し側が供給する gross_pnl (コスト控除前) をそのまま
    集計し、ネット損益 net_pnl と併記する。本モジュールはコストを再計算しない。
  - 空入力は status="not_evaluated" とし、比率・平均は None。
    件数0の帯も行を出し、比率は None とする。

標準ライブラリのみ・Decimal のみで計算する。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Iterable

# (label, start_minute_inclusive, end_minute_exclusive)
BANDS: tuple[tuple[str, int, int], ...] = (
    ("09:00-09:29", 9 * 60, 9 * 60 + 30),
    ("09:30-09:59", 9 * 60 + 30, 10 * 60),
    ("10:00-10:59", 10 * 60, 11 * 60),
    ("11:00-11:20", 11 * 60, 11 * 60 + 21),
    ("12:30-13:59", 12 * 60 + 30, 14 * 60),
    ("14:00-15:20", 14 * 60, 15 * 60 + 21),
)
BAND_LABELS = tuple(b[0] for b in BANDS)
OUTSIDE = "outside"
STATUS_EVALUATED = "evaluated"
STATUS_NOT_EVALUATED = "not_evaluated"


def band_of(entry_time: datetime) -> str:
    if not isinstance(entry_time, datetime):
        raise TypeError("entry_time must be datetime")
    minute = entry_time.hour * 60 + entry_time.minute
    for label, start, end in BANDS:
        if start <= minute < end:
            return label
    return OUTSIDE


def _require_finite_decimal(value: object, name: str) -> Decimal:
    if not isinstance(value, Decimal):
        raise TypeError(f"{name} must be Decimal, got {type(value).__name__}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite")
    return value


@dataclass(frozen=True)
class EntryTimeObservation:
    """1トレード分の時刻帯診断観測 (呼び出し側が用意する)。

    stop_price は is_stop_exit=True のとき必須 (オーバーシュート算出用)。
    exit_ref は約定参照価格 (replay の exit_ref)。gross_pnl はコスト控除前、
    net_pnl はコスト控除後の純損益 (いずれも円・トレード単位)。
    """
    code: str
    entry_time: datetime
    exit_ref: Decimal
    gross_pnl: Decimal
    net_pnl: Decimal
    is_stop_exit: bool = False
    stop_price: Decimal | None = None
    is_ambiguous: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not self.code:
            raise ValueError("code must be a non-empty str")
        if not isinstance(self.entry_time, datetime):
            raise TypeError("entry_time must be datetime")
        _require_finite_decimal(self.exit_ref, "exit_ref")
        _require_finite_decimal(self.gross_pnl, "gross_pnl")
        _require_finite_decimal(self.net_pnl, "net_pnl")
        if self.exit_ref <= 0:
            raise ValueError("exit_ref must be positive")
        if not isinstance(self.is_stop_exit, bool) or not isinstance(self.is_ambiguous, bool):
            raise TypeError("is_stop_exit / is_ambiguous must be bool")
        if self.is_stop_exit:
            if self.stop_price is None:
                raise ValueError("stop_price is required when is_stop_exit")
            _require_finite_decimal(self.stop_price, "stop_price")
            if self.stop_price <= 0:
                raise ValueError("stop_price must be positive")
        elif self.stop_price is not None:
            _require_finite_decimal(self.stop_price, "stop_price")

    @property
    def overshoot_width(self) -> Decimal | None:
        """ストップ決済時のオーバーシュート幅 (非ストップ決済は None)。"""
        if not self.is_stop_exit:
            return None
        assert self.stop_price is not None
        diff = self.stop_price - self.exit_ref
        return diff if diff > 0 else Decimal("0")


@dataclass(frozen=True)
class BandStats:
    band: str
    count: int
    share: Decimal | None
    stop_exit_count: int
    stop_rate: Decimal | None
    mean_overshoot_width: Decimal | None
    ambiguous_count: int
    ambiguous_ratio: Decimal | None
    gross_pnl: Decimal
    net_pnl: Decimal


@dataclass(frozen=True)
class EntryTimeBandReport:
    status: str
    total_count: int
    total_gross_pnl: Decimal
    total_net_pnl: Decimal
    bands: tuple[BandStats, ...]
    outside: BandStats


def _band_stats(label: str, items: list[EntryTimeObservation], total: int) -> BandStats:
    count = len(items)
    stops = [o for o in items if o.is_stop_exit]
    overshoots = [o.overshoot_width for o in stops if o.overshoot_width is not None]
    ambiguous = sum(1 for o in items if o.is_ambiguous)
    return BandStats(
        band=label, count=count,
        share=(Decimal(count) / Decimal(total)) if total else None,
        stop_exit_count=len(stops),
        stop_rate=(Decimal(len(stops)) / Decimal(count)) if count else None,
        mean_overshoot_width=(
            sum(overshoots, Decimal("0")) / Decimal(len(overshoots))
            if overshoots else None),
        ambiguous_count=ambiguous,
        ambiguous_ratio=(Decimal(ambiguous) / Decimal(count)) if count else None,
        gross_pnl=sum((o.gross_pnl for o in items), Decimal("0")),
        net_pnl=sum((o.net_pnl for o in items), Decimal("0")),
    )


def entry_time_band_report(
    observations: Iterable[EntryTimeObservation],
) -> EntryTimeBandReport:
    """エントリー時刻帯別の層別表を出力する (診断専用・ゲート非接続)。"""
    obs = list(observations)
    for o in obs:
        if not isinstance(o, EntryTimeObservation):
            raise TypeError("observations must be EntryTimeObservation")
    total = len(obs)
    by_band: dict[str, list[EntryTimeObservation]] = {label: [] for label in BAND_LABELS}
    outside: list[EntryTimeObservation] = []
    for o in obs:
        label = band_of(o.entry_time)
        if label == OUTSIDE:
            outside.append(o)
        else:
            by_band[label].append(o)
    return EntryTimeBandReport(
        status=STATUS_EVALUATED if total else STATUS_NOT_EVALUATED,
        total_count=total,
        total_gross_pnl=sum((o.gross_pnl for o in obs), Decimal("0")),
        total_net_pnl=sum((o.net_pnl for o in obs), Decimal("0")),
        bands=tuple(_band_stats(label, by_band[label], total) for label in BAND_LABELS),
        outside=_band_stats(OUTSIDE, outside, total),
    )
