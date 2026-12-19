"""Pre-G2 日次照合の入力アダプタ（純粋変換のみ）。

PLAN.md Pre-G2「毎営業日17:00にリアルタイム分足とJ-Quants公式分足を
自動突合する」のうち、両側の分足を preg2_daily_reconciliation.BarSnapshot
へ揃えて reconcile_day に渡せる形にする変換だけを担う。

境界:
- 銘柄コード対応は呼び出し側が明示する code_map（リアルタイム4桁 kabu
  コード -> J-Quants 5桁コード）だけを使う。末尾 "0" の付加・末尾1文字の
  除去などによる導出は一切しない。小文字・前後空白の正規化もしない。
  code_map は空でなく、キー ^[0-9A-Z]{4}$・値 ^[0-9A-Z]{5}$・値の重複なし
  （全単射）でなければ、ファイルに触れる前に ValueError で落とす。
- 出力は両側ともリアルタイム側（4桁）のコードで BarSnapshot を作り、
  (code, start) 昇順の決定的な並びで返す。
- リアルタイム側: code_map に無い銘柄は黙って捨てず ValueError。
  開始時刻は tz-aware・JSTで trade_date 当日・秒以下0・
  minute_pipeline.expected_bar_times() の集合内であること。重複も ValueError。
- 公式側: 対応表の各銘柄について minute_pipeline.load_day を読む。
  キャッシュファイルが無いことは「空の日」ではない。この場合は
  FileNotFoundError（銘柄・日付を明記）を送出する。ファイルが存在し
  0本なら、その銘柄はその日正当に0本として扱う。
- OHLCV は変換時に一切修正しない（価格・出来高の検証は BarSnapshot に従う）。
  差異の判定は reconcile_day の責務。

本モジュールはデータ取得・タイマー・シグナル計算・合否判定・永続化を
行わない。実口座・ネットワーク・壁時計には触れない。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Dict, Tuple

from daytrade_bot import minute_pipeline
from daytrade_bot.preg2_daily_reconciliation import BarSnapshot
from daytrade_bot.preg2_minute_builder import MinuteBar as RealtimeMinuteBar

JST = timezone(timedelta(hours=9))

_REALTIME_CODE_RE = re.compile(r"^[0-9A-Z]{4}$")
_OFFICIAL_CODE_RE = re.compile(r"^[0-9A-Z]{5}$")
_BAR_TIMES = frozenset(minute_pipeline.expected_bar_times())


def _check_trade_date(trade_date: object) -> date:
    if not isinstance(trade_date, date) or isinstance(trade_date, datetime):
        raise ValueError("trade_date must be a date (not a datetime)")
    return trade_date


def _check_code_map(code_map: object) -> Dict[str, str]:
    if not isinstance(code_map, Mapping):
        raise ValueError("code_map must be a Mapping[str, str]")
    if not code_map:
        raise ValueError("code_map must not be empty")
    out: Dict[str, str] = {}
    seen_official: set = set()
    for rt, of in code_map.items():
        if not isinstance(rt, str) or not _REALTIME_CODE_RE.fullmatch(rt):
            raise ValueError(f"code_map key must match ^[0-9A-Z]{{4}}$: {rt!r}")
        if not isinstance(of, str) or not _OFFICIAL_CODE_RE.fullmatch(of):
            raise ValueError(f"code_map value must match ^[0-9A-Z]{{5}}$: {rt!r} -> {of!r}")
        if of in seen_official:
            raise ValueError(f"code_map official code is not unique: {of!r}")
        seen_official.add(of)
        out[rt] = of
    return out


def _check_start(name: str, v: object, trade_date: date) -> datetime:
    if not isinstance(v, datetime) or v.tzinfo is None or v.utcoffset() is None:
        raise ValueError(f"{name} must be a tz-aware datetime")
    j = v.astimezone(JST)
    if j.date() != trade_date:
        raise ValueError(f"{name} is not on trade_date {trade_date.isoformat()}: {v.isoformat()}")
    if j.second != 0 or j.microsecond != 0:
        raise ValueError(f"{name} is not on a minute boundary: {v.isoformat()}")
    if j.time().replace(tzinfo=None) not in _BAR_TIMES:
        raise ValueError(f"{name} is outside expected bar times: {v.isoformat()}")
    return j


def _sorted(snaps: Iterable[BarSnapshot]) -> Tuple[BarSnapshot, ...]:
    return tuple(sorted(snaps, key=lambda s: (s.code, s.start)))


def realtime_bar_snapshots(
    bars: Iterable[RealtimeMinuteBar],
    trade_date: date,
    code_map: Mapping[str, str],
) -> Tuple[BarSnapshot, ...]:
    """リアルタイム分足を (code, start) 昇順の BarSnapshot へ変換する。"""
    trade_date = _check_trade_date(trade_date)
    cmap = _check_code_map(code_map)
    seen: set = set()
    out = []
    for b in bars:
        if not isinstance(b, RealtimeMinuteBar):
            raise ValueError("bars must contain preg2_minute_builder.MinuteBar")
        if not isinstance(b.code, str) or b.code not in cmap:
            raise ValueError(f"realtime code is not in code_map: {b.code!r}")
        start = _check_start("realtime bar start", b.start, trade_date)
        key = (b.code, start)
        if key in seen:
            raise ValueError(f"duplicate realtime bar: {b.code} {start.isoformat()}")
        seen.add(key)
        out.append(BarSnapshot(b.code, start, b.open, b.high, b.low, b.close, b.volume))
    return _sorted(out)


def official_bar_snapshots(
    cache_dir: Path,
    trade_date: date,
    code_map: Mapping[str, str],
) -> Tuple[BarSnapshot, ...]:
    """公式分足キャッシュを読み、リアルタイム側コードの BarSnapshot へ変換する。

    キャッシュファイルが無い銘柄は FileNotFoundError（空の日とはみなさない）。
    """
    trade_date = _check_trade_date(trade_date)
    cmap = _check_code_map(code_map)
    cache_dir = Path(cache_dir)
    out = []
    for rt_code in sorted(cmap):
        of_code = cmap[rt_code]
        try:
            loaded = minute_pipeline.load_day(cache_dir, of_code, trade_date)
        except FileNotFoundError as e:
            raise FileNotFoundError(
                f"official minute cache missing for {rt_code} (official {of_code}) "
                f"on {trade_date.isoformat()}: "
                f"{minute_pipeline.day_file_path(cache_dir, of_code, trade_date)}"
            ) from e
        seen: set = set()
        for b in loaded:
            start = _check_start(f"official bar ts ({of_code})", b.ts, trade_date)
            if start in seen:
                raise ValueError(f"duplicate official bar: {of_code} {start.isoformat()}")
            seen.add(start)
            out.append(BarSnapshot(rt_code, start, b.open, b.high, b.low, b.close, b.volume))
    return _sorted(out)
