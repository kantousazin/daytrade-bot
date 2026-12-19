"""J-Quants 分足 (1分足) 取得基盤 — REPLAY_DESIGN.md のスキーマ実装。

保存形式 (設計どおり):
  data/cache/minute/<5桁コード>/<YYYY-MM-DD>.jsonl.gz  (1銘柄×1営業日, 時刻昇順)
  data/cache/minute/manifest.json                       (sha256・欠損率・dataset_digest)

実データ確認 (2026-12-07, 72030 / 2026-12-04 で実測):
  - API /v2/equities/bars/minute の行は Date/Time(HH:MM)/Code/O/H/L/C/Vo/Va。
    Va (売買代金) が提供されるため turnover に保存する。価格は調整前 (生値)。
  - 1営業日の最大バー数は 327 本: 前場 09:00-11:30 (11:30 の前引け板寄せが
    独立バーとして収録される) 151本 + 後場 12:30-15:24 の 175本 + 15:30 大引け 1本。
    15:25-15:29 のバーは存在しない。
  - 収録開始境界: 2024-12-06 は HTTP 400 (範囲外), 2024-12-09 は取得可。
    「過去2年」= 2026-12-07 時点で実質 2024-12-09 始まり (2年前の直後営業日)。

欠損の扱い (設計どおり): 出来高ゼロ分はレコード自体が無い。0埋めはしない。
終日0バーの日は 0行の .jsonl.gz を作り「未取得 (ファイル不在)」と区別する。
不整合レコード (high < low 等) は SchemaError で当該 (code, date) を隔離し、
暗黙補完しない。
"""
from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from zoneinfo import ZoneInfo

from .data_pipeline import Fetcher, project_root
from .strategy_orb import MinuteBar

JST = ZoneInfo("Asia/Tokyo")
MINUTE_PATH = "/v2/equities/bars/minute"
SCHEMA_VERSION = 1

# 収録開始境界 (実測: 2024-12-06 は HTTP 400, 2024-12-09 は取得可)。
# これより前の日付は API がエラーを返すため事前に拒否する (fail-closed)。
EARLIEST_MINUTE_DATE = date(2024, 12, 9)

_CODE_RE = re.compile(r"^[0-9A-Z]{5}$")
_TIME_RE = re.compile(r"^\d{2}:\d{2}$")

# 1営業日の標準最大バー数 (実測: 72030/2026-12-04 = 327本, 欠落なし)
EXPECTED_BARS_PER_DAY = 327


def expected_bar_times() -> list[dtime]:
    """標準のバー開始時刻一覧 (前場 09:00-11:30 / 後場 12:30-15:24 / 15:30)。"""
    times: list[dtime] = []
    t = datetime(2000, 1, 1, 9, 0)
    end = datetime(2000, 1, 1, 11, 30)
    while t <= end:
        times.append(t.time())
        t += timedelta(minutes=1)
    t = datetime(2000, 1, 1, 12, 30)
    end = datetime(2000, 1, 1, 15, 24)
    while t <= end:
        times.append(t.time())
        t += timedelta(minutes=1)
    times.append(dtime(15, 30))
    return times


_EXPECTED_TIME_SET = frozenset(expected_bar_times())


class SchemaError(ValueError):
    """分足レコードのスキーマ不整合。当該 (code, date) を隔離するために送出する。"""


def _decimal(value, field_name: str) -> Decimal:
    try:
        d = Decimal(str(value))
    except (InvalidOperation, ValueError) as e:
        raise SchemaError(f"{field_name} is not numeric: {value!r}") from e
    if not d.is_finite():
        raise SchemaError(f"{field_name} is not finite: {value!r}")
    return d


def _fmt_decimal(d: Decimal) -> str:
    """Decimal を指数表記なしの文字列にする (価格の保存形式)。"""
    return format(d.normalize(), "f") if d == d.to_integral_value() else format(d, "f")


def convert_row(row: dict) -> dict:
    """API の1行を保存レコードへ変換し、整合性を検証する純粋関数 (テスト対象)。"""
    raw_code, raw_date, raw_time = row.get("Code"), row.get("Date"), row.get("Time")
    if raw_code is None or raw_date is None or raw_time is None:
        raise SchemaError(f"missing Code/Date/Time: {row!r}")
    code = str(raw_code).strip()
    date_str = str(raw_date).strip()
    time_str = str(raw_time).strip()
    if not _CODE_RE.match(code):
        raise SchemaError(f"bad Code format: {code!r}")
    if not _TIME_RE.match(time_str):
        raise SchemaError(f"bad Time format: {time_str!r}")
    try:
        day = date.fromisoformat(date_str)
        hh, mm = (int(x) for x in time_str.split(":"))
        bar_time = dtime(hh, mm)
    except ValueError as e:
        raise SchemaError(f"bad Date/Time: {date_str} {time_str}") from e
    if bar_time not in _EXPECTED_TIME_SET:
        # 昼休み・クロージングオークション中・立会外の異常時刻は隔離する
        raise SchemaError(f"bar time outside trading sessions: {time_str}")
    o, h, l, c = (_decimal(row.get(k), k) for k in ("O", "H", "L", "C"))
    vo = _decimal(row.get("Vo"), "Vo")
    if vo != vo.to_integral_value():
        raise SchemaError(f"Vo is not integral: {row.get('Vo')!r}")
    volume = int(vo)
    for name, v in (("O", o), ("H", h), ("L", l), ("C", c)):
        if v <= 0:
            raise SchemaError(f"{name} must be > 0: {v}")
    if volume <= 0:
        raise SchemaError(f"Vo must be > 0 (zero-volume bars must be absent): {volume}")
    if h < max(o, c) or l > min(o, c) or h < l:
        raise SchemaError(f"OHLC inconsistent: O={o} H={h} L={l} C={c}")
    turnover = None
    if row.get("Va") is not None:
        va = _decimal(row["Va"], "Va")
        if va <= 0:
            raise SchemaError(f"Va must be > 0 when present: {va}")
        turnover = _fmt_decimal(va)
    ts = datetime.combine(day, bar_time, tzinfo=JST)
    record = {
        "code": code,
        "ts": ts.isoformat(),
        "open": _fmt_decimal(o),
        "high": _fmt_decimal(h),
        "low": _fmt_decimal(l),
        "close": _fmt_decimal(c),
        "volume": volume,
        "turnover": turnover,
    }
    return record


def record_to_bar(record: dict) -> MinuteBar:
    """保存レコードを MinuteBar へ戻す。読込経路でも検証する (D-1 ②)。

    json.loads は NaN / Infinity を素通りさせ Decimal('NaN') バーが
    下流へ流れうるため、convert_row と同じ検証 (有限・正・OHLC整合) を
    ここでも行い、不正は SchemaError で隔離側へ送出する。出来高も
    convert_row と同じく正の整数のみ: 出来高ゼロ分はレコード自体が
    無い設計のため、出来高0の保存レコードは破損として拒否する
    (実在バーとして通すと欠損バーの扱いや前バー出来高参照を歪める)。
    """
    try:
        ts = datetime.fromisoformat(record["ts"])
        o, h, l, c = (_decimal(record[k], k)
                      for k in ("open", "high", "low", "close"))
        vo = _decimal(record["volume"], "volume")
    except KeyError as e:
        raise SchemaError(f"record missing field {e}: {record!r}") from e
    except ValueError as e:
        if isinstance(e, SchemaError):
            raise
        raise SchemaError(f"bad record ts: {record!r}") from e
    if vo != vo.to_integral_value() or vo <= 0:
        raise SchemaError(
            f"volume must be a positive integer (zero-volume bars must be absent): "
            f"{record['volume']!r}")
    for name, v in (("open", o), ("high", h), ("low", l), ("close", c)):
        if v <= 0:
            raise SchemaError(f"{name} must be > 0: {v}")
    if h < max(o, c) or l > min(o, c) or h < l:
        raise SchemaError(f"OHLC inconsistent: O={o} H={h} L={l} C={c}")
    return MinuteBar(ts=ts, open=o, high=h, low=l, close=c, volume=int(vo))


def day_file_path(cache_dir: Path, code: str, day: date) -> Path:
    return cache_dir / code / f"{day.isoformat()}.jsonl.gz"


def write_day(cache_dir: Path, code: str, day: date, records: list[dict]) -> dict:
    """1日分を gzip JSONL でアトミックに書く。sha256 等のファイル情報を返す。

    gzip は mtime=0・FNAME なしの決定的バイト列にする (同一データなら
    いつ再生成しても sha256 / dataset_digest が一致する。再現性の担保)。
    os.replace の原子性だけでは電源断後の耐久性は保証されないため、
    一時ファイルの中身を fsync してから置換し、親ディレクトリも fsync する
    (後続の状態・マニフェストだけが残って分足が消える状態を防ぐ)。
    """
    records = sorted(records, key=lambda r: r["ts"])
    seen_ts: set[str] = set()
    for r in records:
        if r["code"] != code or not r["ts"].startswith(day.isoformat()):
            raise SchemaError(f"record does not match {code}/{day}: {r!r}")
        if r["ts"] in seen_ts:
            raise SchemaError(f"duplicate bar timestamp: {r['ts']}")
        seen_ts.add(r["ts"])
    path = day_file_path(cache_dir, code, day)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = "".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records).encode("utf-8")
    blob = gzip.compress(payload, mtime=0)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("wb") as handle:
            handle.write(blob)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return {
        "code": code,
        "date": day.isoformat(),
        "record_count": len(records),
        "sha256": hashlib.sha256(blob).hexdigest(),
        "fetched_at": datetime.now(JST).isoformat(timespec="seconds"),
    }


def load_day(cache_dir: Path, code: str, day: date) -> list[MinuteBar]:
    """1日分を読み戻し、書き込み側と同じ不変条件で検証する。

    write_day は code／日付／重複 ts を、convert_row は立会時間内の
    分足時刻を検証するが、読み戻しがファイル名だけを信用すると、
    銘柄間で取り違えた同日キャッシュや別日レコード、重複・立会外
    バーを要求した銘柄・日のものとして下流へ渡しうる。MinuteBar は
    code を持たないため、銘柄取り違えは下流では検知できない。
    不整合は SchemaError で止める (fail-closed)。0バー日 (空ファイル)
    は従来どおり空リスト。
    """
    path = day_file_path(cache_dir, code, day)
    bars: list[MinuteBar] = []
    seen_ts: set[datetime] = set()
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            record = json.loads(line)
            if not isinstance(record, dict) or record.get("code") != code:
                raise SchemaError(
                    f"cached record does not match {code}/{day}: {record!r}")
            bar = record_to_bar(record)
            if bar.ts.utcoffset() is None:
                raise SchemaError(f"cached bar ts must be tz-aware: {record!r}")
            local = bar.ts.astimezone(JST)
            if local.date() != day or local.time() not in _EXPECTED_TIME_SET:
                raise SchemaError(
                    f"cached bar outside {day} trading sessions: {record!r}")
            if local in seen_ts:
                raise SchemaError(f"duplicate cached bar timestamp: {local}")
            seen_ts.add(local)
            bars.append(bar)
    return bars


def missing_stats(records: list[dict]) -> dict:
    """欠損率 (全体 / 寄付き15分) を返す。分母は壁時計ベースの標準バー数。

    欠損率は期待時刻集合に対する実在ユニーク時刻の積集合で数える
    (重複・時間外バーで欠損が相殺されて過小評価されないように)。
    """
    present = {datetime.fromisoformat(r["ts"]).strftime("%H:%M") for r in records}
    expected = [t.strftime("%H:%M") for t in expected_bar_times()]
    expected_set = set(expected)
    present_expected = len(present & expected_set)
    opening = [t for t in expected if "09:00" <= t <= "09:14"]
    opening_present = sum(1 for t in opening if t in present)
    n = len(records)
    return {
        "record_count": n,
        "expected_bars": EXPECTED_BARS_PER_DAY,
        "missing_bar_ratio": round(1 - present_expected / EXPECTED_BARS_PER_DAY, 4),
        "opening_15m_present": opening_present,
        "opening_15m_missing_ratio": round(1 - opening_present / len(opening), 4),
        "is_zero_bar_day": n == 0,
    }


def dataset_digest(files: dict[str, dict]) -> str:
    h = hashlib.sha256()
    for key in sorted(files):
        h.update(key.encode("utf-8"))
        h.update(files[key]["sha256"].encode("utf-8"))
    return h.hexdigest()


@dataclass
class MinuteFetcher:
    """data_pipeline.Fetcher (間隔・429再試行) を分足エンドポイント向けに使う薄ラッパー。"""
    _fetcher: Fetcher = field(default_factory=Fetcher)

    def fetch_day(self, code: str, day: date) -> list[dict]:
        rows = self._fetcher.fetch(MINUTE_PATH, {"code": code, "date": day.strftime("%Y%m%d")})
        records = [convert_row(r) for r in rows]
        for r in records:
            if r["code"] != code:
                raise SchemaError(f"API returned different code: requested {code}, got {r['code']}")
            if not r["ts"].startswith(day.isoformat()):
                raise SchemaError(f"API returned different date: requested {day}, got {r['ts']}")
        return records


def _manifest_path(cache_dir: Path) -> Path:
    return cache_dir / "manifest.json"


def load_manifest(cache_dir: Path) -> dict:
    path = _manifest_path(cache_dir)
    if path.exists():
        manifest = json.loads(path.read_text(encoding="utf-8"))
        if manifest.get("schema_version") != SCHEMA_VERSION:
            raise SchemaError(
                f"manifest schema_version mismatch: {manifest.get('schema_version')!r}")
        if manifest.get("price_adjustment") != "UNADJUSTED":
            raise SchemaError(
                f"manifest price_adjustment mismatch: {manifest.get('price_adjustment')!r}")
        manifest.setdefault("files", {})
        manifest.setdefault("quarantined", [])
        return manifest
    return {"schema_version": SCHEMA_VERSION, "price_adjustment": "UNADJUSTED",
            "files": {}, "quarantined": []}


def save_manifest(cache_dir: Path, manifest: dict) -> None:
    """マニフェストをアトミックに書く (途中終了で不正 JSON を残さない)。

    分足ファイル (write_day) と同じ耐久性規律に揃える: 一時ファイルの
    中身を fsync してから置換し、親ディレクトリも fsync する
    (電源断後に分足だけ残ってマニフェストが空・旧内容になる状態を防ぐ)。
    """
    manifest["dataset_digest"] = dataset_digest(manifest["files"])
    manifest["generated_at"] = datetime.now(JST).isoformat(timespec="seconds")
    text = json.dumps(manifest, ensure_ascii=False, indent=1, sort_keys=True)
    cache_dir.mkdir(parents=True, exist_ok=True)
    path = _manifest_path(cache_dir)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def run_minute_pipeline(root: Path | None = None, codes: list[str] | None = None,
                        days: list[date] | None = None, force: bool = False,
                        fetcher: MinuteFetcher | None = None) -> dict:
    """指定した (code, date) の分足を取得しキャッシュ＋マニフェストを更新する。

    既存ファイルがあり manifest の sha256 と一致すれば再取得しない (冪等)。
    スキーマ不整合の日は隔離し、errors に記録して他は続行する。
    """
    root = root or project_root()
    cache_dir = root / "data" / "cache" / "minute"
    cache_dir.mkdir(parents=True, exist_ok=True)
    if codes is None:
        universe = json.loads((root / "data" / "universe.json").read_text(encoding="utf-8"))
        codes = [item["code"] for item in universe["selected"]]
    if days is None:
        raise ValueError("days must be specified (no implicit full-history fetch)")
    fetcher = fetcher or MinuteFetcher()
    manifest = load_manifest(cache_dir)
    files: dict[str, dict] = manifest["files"]
    quarantined: list[dict] = manifest.setdefault("quarantined", [])
    errors: list[dict] = []
    fetched = skipped = 0
    today_jst = datetime.now(JST).date()
    try:
        for code in codes:
            for day in days:
                key = f"{code}/{day.isoformat()}"
                # 日付ガード (fail-closed): 収録境界外・未確定日 (当日/未来) は
                # 不完全データを永久キャッシュ化しないよう取得前に拒否する
                if day < EARLIEST_MINUTE_DATE:
                    errors.append({"code": code, "date": day.isoformat(),
                                   "error": f"date before minute-data boundary {EARLIEST_MINUTE_DATE}"})
                    continue
                if day >= today_jst:
                    errors.append({"code": code, "date": day.isoformat(),
                                   "error": "date is today or in the future (data not final)"})
                    continue
                path = day_file_path(cache_dir, code, day)
                if not force and path.exists() and key in files:
                    actual = hashlib.sha256(path.read_bytes()).hexdigest()
                    if actual == files[key]["sha256"]:
                        skipped += 1
                        continue
                try:
                    records = fetcher.fetch_day(code, day)
                    info = write_day(cache_dir, code, day, records)
                except SchemaError as e:
                    # 隔離: 既存ファイルと旧マニフェストエントリを残すと次回実行で
                    # 正常データとして素通りする (fail-open) ため、必ず除去して
                    # 隔離リストへ永続化する
                    path.unlink(missing_ok=True)
                    files.pop(key, None)
                    entry = {"code": code, "date": day.isoformat(), "error": str(e)}
                    errors.append(entry)
                    quarantined.append(entry)
                    continue
                except Exception as e:  # HTTP 400 等で全体を落とさず他を続行する
                    errors.append({"code": code, "date": day.isoformat(),
                                   "error": f"{type(e).__name__}: {e}"})
                    continue
                info.update(missing_stats(records))
                files[key] = info
                fetched += 1
    finally:
        # 中断時にも取得済み進捗と隔離情報を失わないよう、集計と保存は finally で行う
        manifest["files"] = files
        manifest["quarantined"] = quarantined
        per_symbol = {}
        for key, info in sorted(files.items()):
            s = per_symbol.setdefault(info["code"],
                                      {"days": 0, "total_bars": 0, "zero_bar_days": 0})
            s["days"] += 1
            s["total_bars"] += info["record_count"]
            s["zero_bar_days"] += 1 if info.get("is_zero_bar_day") else 0
        manifest["symbols"] = per_symbol
        save_manifest(cache_dir, manifest)
    return {"fetched": fetched, "skipped": skipped, "errors": errors,
            "dataset_digest": manifest["dataset_digest"], "symbols": per_symbol}


def main(argv: list[str] | None = None) -> int:
    # argparse: 未知オプションや値欠落は即エラー終了 (タイプミスで全銘柄を
    # 誤フェッチする事故を防ぐ fail-closed な CLI)
    import argparse

    parser = argparse.ArgumentParser(description="J-Quants minute-bar fetch pipeline")
    parser.add_argument("--code", action="append", default=[], dest="codes")
    parser.add_argument("--date", action="append", default=[], dest="dates")
    parser.add_argument("--force", action="store_true")
    ns = parser.parse_args(argv)
    codes = ns.codes
    try:
        days = [date.fromisoformat(d) for d in ns.dates]
    except ValueError as e:
        parser.error(str(e))
    result = run_minute_pipeline(codes=codes or None, days=days or None, force=ns.force)
    print(f"fetched={result['fetched']} skipped={result['skipped']} "
          f"errors={len(result['errors'])} digest={result['dataset_digest'][:12]}")
    for e in result["errors"]:
        print(f"ERROR {e['code']} {e['date']}: {e['error']}")
    return 1 if result["errors"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
