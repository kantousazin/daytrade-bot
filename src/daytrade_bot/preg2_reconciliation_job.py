"""Pre-G2 日次照合ジョブ本体（1営業日分の配線のみ）。

PLAN.md Pre-G2「毎営業日17:00に当日16:30公開のJ-Quants公式分足と
自動突合する」のうち、既存部品を1日分つなぐ本体だけを担う：
当日記録したリアルタイム分足・リアルタイムシグナルを受け取り、注入された
公式データ取得コールバックをちょうど1回呼び、既存の入力アダプタで公式
分足キャッシュを読み、注入されたコールバックで公式シグナルを再計算し、
preg2_daily_reconciliation.reconcile_day の DailyReconciliation をそのまま返す。

境界:
- タイマー・スケジューリング・ジャーナル永続化・J-Quants の実HTTP取得は
  別モジュールの責務（または範囲外）。本モジュールは認証情報を読まず、
  ネットワーク・実口座・発注・壁時計に触れない。
- リアルタイムシグナルは当日実際に記録されたものを使い、リアルタイム
  分足から再計算しない。シグナル計算コールバックは公式分足にだけ適用する。
- 安価な入力検証は取得コールバックより前に全て行い、不正な呼び出しが
  取得を誘発しないようにする。
- 呼び出し側の入力は変更せず、反復可能オブジェクトは高々1回だけ消費する。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Sequence, Tuple

from .preg2_daily_reconciliation import BarSnapshot, DailyReconciliation, SignalKey, reconcile_day
from .preg2_minute_builder import MinuteBar
from .preg2_reconciliation_inputs import official_bar_snapshots, realtime_bar_snapshots


def _signals(name: str, items: object, trade_date: date, codes: frozenset) -> Tuple[SignalKey, ...]:
    if isinstance(items, (str, bytes)) or not isinstance(items, Iterable):
        raise ValueError(f"{name} must be an iterable of SignalKey")
    out = tuple(items)  # 1回だけ消費
    seen: set = set()
    for s in out:
        if not isinstance(s, SignalKey):
            raise ValueError(f"{name} must contain SignalKey")
        if s.at.date() != trade_date:
            raise ValueError(f"{name} contains a signal outside trade_date: {s!r}")
        if s.code not in codes:
            raise ValueError(f"{name} contains a code not in code_map: {s.code!r}")
        if s in seen:
            raise ValueError(f"{name} contains a duplicate signal: {s!r}")
        seen.add(s)
    return out


def run_reconciliation_day(
    trade_date: date,
    *,
    realtime_bars: Iterable[MinuteBar],
    realtime_signals: Iterable[SignalKey],
    code_map: Mapping[str, str],
    official_cache_dir: Path,
    fetch_official: Callable[[date, Tuple[str, ...]], object],
    official_signals_from_bars: Callable[[date, Tuple[BarSnapshot, ...]], Iterable[SignalKey]],
    preflight_ok: bool,
) -> DailyReconciliation:
    """1営業日分の Pre-G2 照合を実行し、reconcile_day の結果をそのまま返す。

    呼び出し順:
    1. trade_date・preflight_ok・コールバック・リアルタイムシグナル・
       リアルタイム分足（realtime_bar_snapshots が code_map も検証）を検証。
       ここで落ちれば fetch_official は呼ばれない。
    2. fetch_official(trade_date, code_map の値を昇順にしたタプル) を
       ちょうど1回呼ぶ。契約：取得失敗は必ず例外で知らせること。戻り値は
       一切見ない（False 等を返しても成功扱いになる）。例外はそのまま
       伝播し、再試行・握りつぶし・batch_ok=False の結果捏造はしない。
    3. official_bar_snapshots で公式キャッシュを読む。キャッシュ欠損の
       FileNotFoundError はそのまま伝播する。
    4. official_signals_from_bars(trade_date, 公式分足タプル) をちょうど
       1回呼び、結果をリアルタイム側と同じ規則で検証する（SignalKey・
       当日・重複なし・code_map のキー内）。違反は ValueError、
       コールバックの例外はそのまま伝播する。
    5. reconcile_day へ batch_ok=True で渡す。ここに到達したこと自体が
       取得・読込・再計算の全成功を意味し、どれかの失敗は例外として
       ここまで来ないため。preflight_ok は与えられた値をそのまま渡す。
    """
    if not isinstance(trade_date, date) or isinstance(trade_date, datetime):
        raise ValueError("trade_date must be a date (not a datetime)")
    if not isinstance(preflight_ok, bool):
        raise ValueError("preflight_ok must be a bool")
    if not callable(fetch_official) or not callable(official_signals_from_bars):
        raise ValueError("fetch_official and official_signals_from_bars must be callable")
    rt_bars = realtime_bar_snapshots(realtime_bars, trade_date, code_map)  # code_map も検証
    codes = frozenset(code_map)
    rt_signals = _signals("realtime_signals", realtime_signals, trade_date, codes)
    official_codes: Sequence[str] = tuple(sorted(code_map.values()))

    fetch_official(trade_date, official_codes)  # 戻り値は無視。失敗は例外で伝播

    of_bars = official_bar_snapshots(official_cache_dir, trade_date, code_map)
    of_signals = _signals(
        "official_signals", official_signals_from_bars(trade_date, of_bars), trade_date, codes)
    return reconcile_day(
        trade_date,
        realtime_signals=rt_signals,
        official_signals=of_signals,
        realtime_bars=rt_bars,
        official_bars=of_bars,
        preflight_ok=preflight_ok,
        batch_ok=True,
    )
