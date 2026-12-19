"""Pre-G2: リアルタイムジャーナル2種から17:00日次照合ジョブへの配線（1営業日分）。

当日記録した確定分足（preg2_realtime_bar_journal）とリアルタイムシグナル
（preg2_realtime_signal_journal）を読み戻し、照合ジョブ
（preg2_reconciliation_job.run_reconciliation_day）へ渡す
``Callable[[date], DailyReconciliation]`` を組み立てる配線だけを担う。
戻り値は preg2_reconciliation_runner.durable_reconcile の reconcile にそのまま渡せる。

境界:
- ジャーナルの検証（破損・別日・重複・OHLC 不整合等）と照合入力の検証
  （code_map・銘柄所属・当日性等）はそれぞれのモジュールが担い、本モジュールは
  再実装しない。ジャーナル・パス解決・preflight 判定の例外はそのまま伝播し、
  再試行も batch_ok=False の結果捏造もしない。
- 1ストア＝1営業日のため、ジャーナルのパスは日ごとに注入コールバックで解決する。
  ディレクトリ構成・ファイル名規約は本モジュールでは決めない。同一パスを
  両ジャーナルに使う解決は ValueError で拒否する。
- preflight 健全性は日ごとに変わるため preflight_ok_for(day) で日ごとに得る。
- 両ジャーナルの読み戻しは run_reconciliation_day（＝fetch_official）より前に
  行い、破損・別日のジャーナルは公式取得を誘発せずに fail-closed で止まる。
- 欠落ファイルはジャーナル自身の契約どおり空として読まれる。これは「何も
  記録されていない」ことを意味するだけで、リアルタイム処理が稼働した証明では
  ない。本配線は最低バー数・最低シグナル数のゲートを独自に作らない。稼働・
  プリフライトの健全性は呼び出し側の preflight_ok_for の責務。
- リアルタイムシグナルはシグナルジャーナルからだけ取り、リアルタイム分足から
  再計算しない。
- code_map は配線時に dict として複製し、以後の呼び出し側の変更で照合対象の
  銘柄が変わらないようにする（中身の検証は照合ジョブ側）。
本モジュールはネットワーク・認証情報・実口座・発注・壁時計に触れない。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Iterable, Tuple

from .preg2_daily_reconciliation import BarSnapshot, DailyReconciliation, SignalKey
from .preg2_realtime_bar_journal import RealtimeBarJournal
from .preg2_realtime_signal_journal import RealtimeSignalJournal
from .preg2_reconciliation_job import run_reconciliation_day


def journal_reconciler(
    *,
    bar_journal_path_for: Callable[[date], Path],
    signal_journal_path_for: Callable[[date], Path],
    code_map: Mapping[str, str],
    official_cache_dir: Path,
    fetch_official: Callable[[date, Tuple[str, ...]], object],
    official_signals_from_bars: Callable[[date, Tuple[BarSnapshot, ...]], Iterable[SignalKey]],
    preflight_ok_for: Callable[[date], bool],
) -> Callable[[date], DailyReconciliation]:
    """ジャーナル2種を読んで1営業日分を照合するコールバックを返す。

    配線時：5つのコールバックが callable で official_cache_dir が Path で
    あること、code_map が Mapping であることを確認し（違反は ValueError）、
    code_map を dict に複製する。

    返すコールバック run(day) の順序:
    1. day が date（datetime ではない）であることを確認する。
    2. bar_journal_path_for(day)・signal_journal_path_for(day) を各1回呼び、
       どちらも Path で、互いに異なることを確認する（1ファイルを両ジャーナルに
       することはできない）。
    3. preflight_ok_for(day) を1回呼ぶ（型検証は照合ジョブが行う）。
    4. 分足ジャーナル・シグナルジャーナルを読み戻す。破損・別日は例外で止まり、
       fetch_official は呼ばれない。欠落ファイルは空＝「記録なし」であって
       稼働の証明ではなく、本配線は最低件数ゲートを作らない。
    5. run_reconciliation_day に渡し、結果をそのまま返す。リアルタイム
       シグナルはジャーナルの記録だけで、分足から再計算しない。
    """
    for name, fn in (("bar_journal_path_for", bar_journal_path_for),
                     ("signal_journal_path_for", signal_journal_path_for),
                     ("fetch_official", fetch_official),
                     ("official_signals_from_bars", official_signals_from_bars),
                     ("preflight_ok_for", preflight_ok_for)):
        if not callable(fn):
            raise ValueError(f"{name} must be callable")
    if not isinstance(official_cache_dir, Path):
        raise ValueError("official_cache_dir must be a pathlib.Path")
    if not isinstance(code_map, Mapping):
        raise ValueError("code_map must be a Mapping")
    codes = dict(code_map)  # 配線時点のスナップショット

    def run(day: date) -> DailyReconciliation:
        if not isinstance(day, date) or isinstance(day, datetime):
            raise ValueError("business_date must be a date (not a datetime)")
        bar_path = bar_journal_path_for(day)
        signal_path = signal_journal_path_for(day)
        if not isinstance(bar_path, Path) or not isinstance(signal_path, Path):
            raise ValueError("journal path resolvers must return pathlib.Path")
        if bar_path == signal_path:
            raise ValueError("bar and signal journals must be different files")
        preflight_ok = preflight_ok_for(day)
        # 取得より前に両ジャーナルを読み、破損・別日なら公式取得を誘発しない
        bars = RealtimeBarJournal(bar_path, day).bars()
        signals = RealtimeSignalJournal(signal_path, day).signals()
        return run_reconciliation_day(
            day,
            realtime_bars=bars,
            realtime_signals=signals,
            code_map=codes,
            official_cache_dir=official_cache_dir,
            fetch_official=fetch_official,
            official_signals_from_bars=official_signals_from_bars,
            preflight_ok=preflight_ok,
        )

    return run
