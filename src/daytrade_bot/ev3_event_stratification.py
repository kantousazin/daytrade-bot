"""EV-3: V-2追補 — 決算・配当落ち・市場イベント層別診断 (+ 決算開示の前方記録)。

本モジュールは診断専用であり、売買ゲート・合否判定には一切接続しない
(層別結果で候補を救済・棄却することは禁止。PLAN V-2 / EV-3)。

- 事後に判明した DiscTime (開示時刻) による層別は「診断」であり、
  当日除外フィルターへ流用することは先読みリークとして禁止する。
- 将来イベント除外フィルターを導入する場合は、別ID候補として事前登録し
  DSR 試行回数へ +1 計上することが必須 (PLAN EV-3 の規約)。

J-Quants Light 疎通確認 (2026-12-10 司令塔実測):
- /v2/fins/statements は V2 に存在しない (403 endpoint does not exist)。
  決算要約は /v2/fins/summary で取得可 (200)。DiscDate / DiscTime 分離。
  72030 サンプル 20件で DiscDate/DiscTime 欠損 0/20。date 指定で当日全銘柄分。
- /v2/fins/announcement は V2 に存在しない → 前方記録は /v2/fins/summary の
  date 指定日次保存で代替する (save_daily_disclosures / main)。
- /v2/fins/dividend は現行契約で取得不可 (403 not available on your
  subscription) → 配当層はカレンダー近似 (3・6・9・12月末) で代替する。

bps の分母規約は stage_diagnostics.compute_stage_diagnostics と同一
(v2_stratification.StratifiedRow を再利用)。入力不正は捏造せず ValueError。
"""

from __future__ import annotations

import argparse
import json
from bisect import bisect_left
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Collection, Mapping, Sequence

from .data_pipeline import to_local_code
from .replay import ReplayTrade
from .stage_diagnostics import StageDiagnostics, compute_stage_diagnostics
from .v2_stratification import StratifiedRow, _validate_calendar

SUMMARY_PATH = "/v2/fins/summary"

OPEN_TIME = time(9, 0)
CLOSE_TIME = time(15, 30)

EARNINGS_LAYERS = (
    "earnings_before_open",
    "earnings_intraday",
    "earnings_after_close",
    "earnings_unknown_time",
    "earnings_next_trading_day",
    "no_earnings_event",
)
DIVIDEND_LAYERS = ("dividend_ex_window", "dividend_normal")
MARKET_EVENT_LAYERS = (
    "sq", "boj_day2", "index_rebalance", "multiple_events", "no_market_event",
)
QUARTER_END_MONTHS = (3, 6, 9, 12)


# ------------------------------------------------------------ 開示イベント

@dataclass(frozen=True)
class DisclosureEvent:
    code: str
    disclosed_date: date
    disclosed_time: time | None  # None = 時刻不明 (許容)

    def __post_init__(self) -> None:
        if not isinstance(self.code, str) or not self.code.strip():
            raise ValueError("code must be a non-empty str")
        if isinstance(self.disclosed_date, datetime) or not isinstance(self.disclosed_date, date):
            raise ValueError("disclosed_date must be a date")
        if self.disclosed_time is not None and not isinstance(self.disclosed_time, time):
            raise ValueError("disclosed_time must be a time or None")


def disclosure_time_bucket(event: DisclosureEvent) -> str:
    """開示時刻4区分: before_open (<09:00) / intraday ([09:00,15:30)) /
    after_close (>=15:30) / unknown (時刻不明)。"""
    t = event.disclosed_time
    if t is None:
        return "unknown"
    if t < OPEN_TIME:
        return "before_open"
    if t < CLOSE_TIME:
        return "intraday"
    return "after_close"


def _calendar_index(d: date, cal: tuple[date, ...]) -> int:
    i = bisect_left(cal, d)
    if i >= len(cal) or cal[i] != d:
        raise ValueError(f"{d} is not in trading_calendar")
    return i


def _earnings_layer(trade_date: date, code: str,
                    disclosures_by_code: Mapping[str, Sequence[DisclosureEvent]],
                    cal: tuple[date, ...]) -> str:
    i = _calendar_index(trade_date, cal)
    events = tuple(disclosures_by_code.get(code, ()))
    for e in events:
        if not isinstance(e, DisclosureEvent):
            raise ValueError("disclosures must be DisclosureEvent")
    same_day = [e for e in events if e.disclosed_date == trade_date]
    if same_day:
        timed = [e for e in same_day if e.disclosed_time is not None]
        if not timed:
            return "earnings_unknown_time"
        earliest = min(timed, key=lambda e: e.disclosed_time)
        return f"earnings_{disclosure_time_bucket(earliest)}"
    if i == 0:
        # 前営業日がカレンダー端で不明: next_trading_day を偽装しない
        return "no_earnings_event"
    prev = cal[i - 1]
    if any(e.disclosed_date == prev and disclosure_time_bucket(e) == "after_close"
           for e in events):
        return "earnings_next_trading_day"
    return "no_earnings_event"


def classify_earnings_layer(trade_date: date, code: str,
                            disclosures_by_code: Mapping[str, Sequence[DisclosureEvent]],
                            trading_calendar: Sequence[date]) -> str:
    """決算層を返す (診断専用。当日除外フィルターへの流用は先読みリークで禁止)。

    優先順: 同日開示 (最も早い時刻のバケット。時刻不明のみなら
    earnings_unknown_time) > 前営業日 after_close 開示の翌営業日
    (earnings_next_trading_day) > no_earnings_event。
    trade_date がカレンダー先頭で前営業日が不明な場合は next_trading_day 判定を
    行わず no_earnings_event とする (判定不能を該当ありに偽装しない)。
    """
    cal = _validate_calendar(trading_calendar)
    return _earnings_layer(trade_date, code, disclosures_by_code, cal)


# ------------------------------------------------------------ 配当層

def _quarter_end_last_trading_days(cal: tuple[date, ...]) -> set[date]:
    last: dict[tuple[int, int], date] = {}
    for d in cal:
        if d.month in QUARTER_END_MONTHS:
            last[(d.year, d.month)] = d  # cal はソート済み → 最後が最終営業日
    return set(last.values())


def _dividend_layer(trade_date: date, cal: tuple[date, ...],
                    ex_dates: Collection[date] | None,
                    quarter_ends: set[date] | None = None) -> str:
    i = _calendar_index(trade_date, cal)
    if ex_dates is not None:
        return "dividend_ex_window" if trade_date in ex_dates else "dividend_normal"
    qe = quarter_ends if quarter_ends is not None else _quarter_end_last_trading_days(cal)
    if trade_date in qe or (i > 0 and cal[i - 1] in qe):
        return "dividend_ex_window"
    return "dividend_normal"


def classify_dividend_layer(trade_date: date, trading_calendar: Sequence[date],
                            ex_dates: Collection[date] | None = None) -> str:
    """配当権利落ち層を返す。

    ex_dates を与えた場合はその集合に含まれる日だけ dividend_ex_window
    (個別日モード)。ex_dates=None はカレンダー近似モードで、trade_date が
    3・6・9・12月の最終営業日 (カレンダー上) か、その翌営業日 (権利落ち日候補)
    なら dividend_ex_window。これは /v2/fins/dividend が現行契約で取得不可
    (403) なための近似である。カレンダー末尾で月の最終営業日が確定しない
    場合はカレンダー上の最終日をその月の最終営業日として扱う点に注意。
    """
    cal = _validate_calendar(trading_calendar)
    return _dividend_layer(trade_date, cal, ex_dates)


# ------------------------------------------------------------ 市場イベント層

def second_friday(year: int, month: int) -> date:
    """その月の第2金曜日。"""
    first = date(year, month, 1)
    offset = (4 - first.weekday()) % 7  # 金曜 = 4
    return first + timedelta(days=offset + 7)


def classify_market_event_layer(trade_date: date,
                                boj_day2_dates: Collection[date] | None = None,
                                rebalance_dates: Collection[date] | None = None) -> str:
    """市場イベント層を返す。

    SQ はメジャーSQ (3・6・9・12月の第2金曜日) のみ対象で、月次SQは対象外。
    SQ日が休日の場合の前倒しは扱わない (第2金曜日そのもののみ)。
    boj_day2_dates / rebalance_dates は呼び出し側が公式日程から供給する入力集合で、
    None は未供給 = 該当なしとして扱う (日程を捏造しない)。
    該当0個 no_market_event / 1個はその層名 / 2個以上 multiple_events。
    """
    if isinstance(trade_date, datetime) or not isinstance(trade_date, date):
        raise ValueError("trade_date must be a date")
    flags = []
    if (trade_date.month in QUARTER_END_MONTHS
            and trade_date == second_friday(trade_date.year, trade_date.month)):
        flags.append("sq")
    if boj_day2_dates is not None and trade_date in boj_day2_dates:
        flags.append("boj_day2")
    if rebalance_dates is not None and trade_date in rebalance_dates:
        flags.append("index_rebalance")
    if not flags:
        return "no_market_event"
    if len(flags) == 1:
        return flags[0]
    return "multiple_events"


# ------------------------------------------------------------ レポート

@dataclass(frozen=True)
class VariantEventReport:
    overall: StageDiagnostics
    earnings_rows: tuple[StratifiedRow, ...]
    dividend_rows: tuple[StratifiedRow, ...]
    market_event_rows: tuple[StratifiedRow, ...]

    def to_dict(self) -> dict:
        return {
            "overall": self.overall.to_dict(),
            "earnings_rows": [r.to_dict() for r in self.earnings_rows],
            "dividend_rows": [r.to_dict() for r in self.dividend_rows],
            "market_event_rows": [r.to_dict() for r in self.market_event_rows],
        }


@dataclass(frozen=True)
class Ev3Report:
    variant_reports: Mapping[str, VariantEventReport]

    def to_dict(self) -> dict:
        return {label: rep.to_dict() for label, rep in self.variant_reports.items()}


def _rows(trades: Sequence[ReplayTrade], layer_names: Sequence[str],
          labels: Sequence[str]) -> tuple[StratifiedRow, ...]:
    total = len(trades)
    rows = []
    for name in layer_names:
        subset = [t for t, lab in zip(trades, labels) if lab == name]
        share = (Decimal(len(subset)) / Decimal(total)) if total else Decimal("0")
        rows.append(StratifiedRow(name, compute_stage_diagnostics(subset), share))
    return tuple(rows)


def build_ev3_report(trades_by_variant: Mapping[str, Sequence[ReplayTrade]],
                     trading_calendar: Sequence[date],
                     disclosures_by_code: Mapping[str, Sequence[DisclosureEvent]],
                     boj_day2_dates: Collection[date] | None = None,
                     rebalance_dates: Collection[date] | None = None,
                     dividend_ex_dates: Collection[date] | None = None) -> Ev3Report:
    """変種 (例 E0／E4) ごとに決算・配当・市場イベント層別を並べて集計する。

    診断専用。入力トレード列は変更しない。/fins/* が取得不可でも
    disclosures_by_code={} とカレンダーだけで完走する。
    """
    if not trades_by_variant:
        raise ValueError("trades_by_variant must not be empty")
    cal = _validate_calendar(trading_calendar)
    quarter_ends = _quarter_end_last_trading_days(cal)
    reports: dict[str, VariantEventReport] = {}
    for label, seq in trades_by_variant.items():
        if not isinstance(label, str) or not label:
            raise ValueError("variant label must be a non-empty str")
        trades = list(seq)
        for t in trades:
            if not isinstance(t, ReplayTrade):
                raise ValueError("trades must be ReplayTrade")
        earn = [_earnings_layer(t.trading_date, t.code, disclosures_by_code, cal)
                for t in trades]
        div = [_dividend_layer(t.trading_date, cal, dividend_ex_dates, quarter_ends)
               for t in trades]
        mkt = [classify_market_event_layer(t.trading_date, boj_day2_dates, rebalance_dates)
               for t in trades]
        reports[label] = VariantEventReport(
            overall=compute_stage_diagnostics(trades),
            earnings_rows=_rows(trades, EARNINGS_LAYERS, earn),
            dividend_rows=_rows(trades, DIVIDEND_LAYERS, div),
            market_event_rows=_rows(trades, MARKET_EVENT_LAYERS, mkt),
        )
    return Ev3Report(variant_reports=reports)


# ------------------------------------------------------------ 前方記録 (日次保存)

def parse_summary_rows(rows: Sequence[Mapping]) -> list[DisclosureEvent]:
    """/v2/fins/summary の生行を DisclosureEvent へ変換する (fail-closed)。

    Code は5桁末尾0形式を to_local_code で通常コードへ。DiscDate は YYYY-MM-DD、
    DiscTime は HH:MM:SS (HH:MM も許容)、空文字/None は時刻不明。
    形式不正は暗黙に捨てず ValueError。
    """
    out: list[DisclosureEvent] = []
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError("summary row must be a mapping")
        code = row.get("Code")
        if not isinstance(code, str) or not code.strip():
            raise ValueError(f"invalid Code: {code!r}")
        raw_date = row.get("DiscDate")
        if not isinstance(raw_date, str):
            raise ValueError(f"invalid DiscDate: {raw_date!r}")
        try:
            d = datetime.strptime(raw_date, "%Y-%m-%d").date()
        except ValueError as exc:
            raise ValueError(f"invalid DiscDate: {raw_date!r}") from exc
        raw_time = row.get("DiscTime")
        t: time | None
        if raw_time is None or raw_time == "":
            t = None
        elif isinstance(raw_time, str):
            for fmt in ("%H:%M:%S", "%H:%M"):
                try:
                    t = datetime.strptime(raw_time, fmt).time()
                    break
                except ValueError:
                    continue
            else:
                raise ValueError(f"invalid DiscTime: {raw_time!r}")
        else:
            raise ValueError(f"invalid DiscTime: {raw_time!r}")
        out.append(DisclosureEvent(to_local_code(code), d, t))
    return out


def save_daily_disclosures(fetcher, day: date, out_dir: Path) -> Path:
    """/v2/fins/summary の date 指定取得結果 (生行) を日次 JSON で保存する。"""
    rows = fetcher.fetch(SUMMARY_PATH, {"date": day.isoformat()})
    if not isinstance(rows, list):
        raise ValueError("fetcher.fetch must return a list")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{day.isoformat()}.json"
    path.write_text(json.dumps(rows, ensure_ascii=False, sort_keys=True, indent=1),
                    encoding="utf-8")
    return path


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="EV-3: /v2/fins/summary の開示日次保存 (前方記録)")
    parser.add_argument("--date", required=True, help="YYYY-MM-DD")
    parser.add_argument("--out-dir", default="data/fins_summary")
    args = parser.parse_args(argv)
    try:
        day = datetime.strptime(args.date, "%Y-%m-%d").date()
    except ValueError:
        parser.error(f"invalid --date: {args.date!r}")
    from .data_pipeline import Fetcher
    path = save_daily_disclosures(Fetcher(), day, Path(args.out_dir))
    print(path)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
