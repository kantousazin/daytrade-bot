"""Pre-G2 日次照合の公式分足取得コールバック（fetch_official の実装）。

PLAN.md Pre-G2「毎営業日17:00に当日16:30公開のJ-Quants公式分足と自動突合する」
のうち、preg2_reconciliation_job.run_reconciliation_day へ渡す
fetch_official(trade_date, codes) を作る。取得結果は official_bar_snapshots が
読むのと同じ cache_dir に minute_pipeline の保存形式で書く。

run_minute_pipeline をそのまま使わない理由:
- 当日 (day >= today) を拒否するが、Pre-G2 はまさに当日分を取得する。
- ルートパス前提で、キャッシュ先を明示指定できない。
- 失敗を戻り値の dict に積むが、ジョブ契約は「取得失敗は必ず例外」。
minute_pipeline.py は変更せず、その部品 (write_day / load_manifest /
save_manifest / missing_stats) を再利用する。

境界:
- 本モジュールは認証情報を読まない。既定の取得器 minute_pipeline.MinuteFetcher
  は初回の実取得直前に遅延生成する (ファクトリ生成や入力検証で認証・HTTP を
  誘発しないため)。429 の間隔制御・再試行は取得器内部の責務で、ここでは
  再試行しない。
- 時刻ガード: 当日分は JST 17:00:00 以降のみ許可。スケジュール側
  (preg2_reconciliation_schedule) が既に 17:00 で起動を絞っており、これは
  多重防御 (確定前・公開前の不完全データを永久キャッシュ化しない)。
  過去日は滞留分の消化のため時刻を問わず許可。未来日は拒否。
- 17:00 以降に空応答が返った日は、既存パイプラインと同じく終日0バーの日
  として 0行ファイルを書く (ファイル不在＝未取得とは区別される)。
標準ライブラリのみ。ネットワーク以外の副作用は cache_dir 配下に限る。
"""
from __future__ import annotations

import fcntl
import hashlib
import re
from datetime import date, datetime, time as dtime
from pathlib import Path
from typing import Callable, Optional, Tuple, Union

from . import minute_pipeline
from .minute_pipeline import JST, SchemaError

_CODE_RE = re.compile(r"^[0-9A-Z]{5}$")
OFFICIAL_READY_TIME = dtime(17, 0, 0)
LOCK_NAME = ".preg2_official_fetch.lock"


def _jst_now() -> datetime:
    return datetime.now(JST)


def _validate(trade_date: object, codes: object) -> Tuple[str, ...]:
    if not isinstance(trade_date, date) or isinstance(trade_date, datetime):
        raise ValueError("trade_date must be a date (not a datetime)")
    if not isinstance(codes, (tuple, list)) or not codes:
        raise ValueError("codes must be a non-empty tuple or list")
    for c in codes:
        if not isinstance(c, str) or not _CODE_RE.fullmatch(c):
            raise ValueError(f"bad code (must match ^[0-9A-Z]{{5}}$): {c!r}")
    if len(set(codes)) != len(codes):
        raise ValueError("codes must be unique")
    if trade_date < minute_pipeline.EARLIEST_MINUTE_DATE:
        raise ValueError(
            f"trade_date before minute-data boundary {minute_pipeline.EARLIEST_MINUTE_DATE}")
    return tuple(sorted(codes))


def _check_time(trade_date: date, now: object) -> None:
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now_provider must return a tz-aware datetime")
    now_jst = now.astimezone(JST)
    today = now_jst.date()
    if trade_date > today:
        raise ValueError(f"trade_date {trade_date} is in the future (JST today {today})")
    if trade_date == today and now_jst.time() < OFFICIAL_READY_TIME:
        raise ValueError("same-day official minute bars are not final before 17:00 JST")


def _symbols_summary(files: dict) -> dict:
    """run_minute_pipeline と同じ規則の銘柄別集計。"""
    per_symbol: dict = {}
    for _key, info in sorted(files.items()):
        s = per_symbol.setdefault(info["code"], {"days": 0, "total_bars": 0, "zero_bar_days": 0})
        s["days"] += 1
        s["total_bars"] += info["record_count"]
        s["zero_bar_days"] += 1 if info.get("is_zero_bar_day") else 0
    return per_symbol


def make_official_fetch(
    cache_dir: Union[Path, str],
    *,
    fetcher: Optional[object] = None,
    now_provider: Optional[Callable[[], datetime]] = None,
) -> Callable[[date, Tuple[str, ...]], None]:
    """fetch_official(trade_date, codes) -> None を返す。

    fetcher は fetch_day(code, day) -> list[dict] (convert_row 形式) を持つもの。
    省略時は minute_pipeline.MinuteFetcher を初回の実取得直前に遅延生成する。
    now_provider 省略時は JST の現在時刻。tz-aware でなければ ValueError。

    コールバックの手順:
    1. 取得前に全検証 (trade_date・codes・境界日・時刻ガード)。
    2. cache_dir のロックファイルに排他 flock を取り、終了まで保持する。
    3. コードを昇順に処理。日ファイルが存在し manifest にキーがあり sha256 が
       一致するものだけスキップ (部分失敗後の再試行を冪等にする)。
    4. 取得したコードは write_day → missing_stats を統合 → manifest 登録 →
       同キーの隔離エントリ除去 → symbols 再集計 → 1コードごとに保存。
    5. SchemaError: 日ファイルとエントリを除去して隔離リストへ追記・保存し、
       同じ例外を再送出 (以降のコードは処理しない)。その他の例外は
       そのまま伝播 (それ以前のコードの進捗は保存済み)。
    """
    cache_path = Path(cache_dir)
    now_fn = now_provider or _jst_now
    holder = {"fetcher": fetcher}

    def get_fetcher():
        if holder["fetcher"] is None:
            holder["fetcher"] = minute_pipeline.MinuteFetcher()
        return holder["fetcher"]

    def fetch_official(trade_date: date, codes: Tuple[str, ...]) -> None:
        ordered = _validate(trade_date, codes)
        _check_time(trade_date, now_fn())
        cache_path.mkdir(parents=True, exist_ok=True)
        with open(cache_path / LOCK_NAME, "a") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                _run(trade_date, ordered)
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)

    def _run(trade_date: date, ordered: Tuple[str, ...]) -> None:
        manifest = minute_pipeline.load_manifest(cache_path)
        files: dict = manifest["files"]
        day_iso = trade_date.isoformat()
        for code in ordered:
            key = f"{code}/{day_iso}"
            path = minute_pipeline.day_file_path(cache_path, code, trade_date)
            if path.exists() and key in files:
                if hashlib.sha256(path.read_bytes()).hexdigest() == files[key]["sha256"]:
                    continue
            try:
                records = get_fetcher().fetch_day(code, trade_date)
                info = minute_pipeline.write_day(cache_path, code, trade_date, records)
            except SchemaError as e:
                # 隔離: 旧ファイル・旧エントリを残すと次回に正常データとして素通りする
                path.unlink(missing_ok=True)
                files.pop(key, None)
                manifest["quarantined"].append({"code": code, "date": day_iso, "error": str(e)})
                manifest["symbols"] = _symbols_summary(files)
                minute_pipeline.save_manifest(cache_path, manifest)
                raise
            info.update(minute_pipeline.missing_stats(records))
            files[key] = info
            manifest["quarantined"] = [
                q for q in manifest["quarantined"]
                if not (q.get("code") == code and q.get("date") == day_iso)]
            manifest["symbols"] = _symbols_summary(files)
            minute_pipeline.save_manifest(cache_path, manifest)

    return fetch_official
