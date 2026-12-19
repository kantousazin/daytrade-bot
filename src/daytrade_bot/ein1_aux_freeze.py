"""EIN-1: 分足以外の評価入力の凍結マニフェストと事前スキーマ監査。

日足・月次マスタ・取引カレンダー・PiTロール・ブラックリストのファイル集合を
サイズ・sha256 付きで凍結し、分足 dataset_digest と分離した
aux_dataset_digest を算出する。監査は構造件数のみを出し、価格値・損益・
シグナル・戦略指標は一切算出しない。異常件数を隠して「完全」とは主張しない。

取得時刻が記録されていないファイルは fetched_at="unrecorded" と明記する
(カレンダーの fetched_on のみ実値)。不正な在庫・形式は ValueError で止める。
"""
from __future__ import annotations

import hashlib
import json
import math
import re
from collections import Counter
from datetime import date
from pathlib import Path

from .pit_universe import rolls_digest

SCHEMA_VERSION = 1
WINDOW_START = "2024-12-10"  # 分足評価窓の開始 (2024-12-09 分足完全除外裁定の翌営業日)
_CATEGORIES = {"daily", "master", "calendar", "pit_universe", "blacklist"}
_FIXED_PATHS = {"data/raw/markets_calendar.json": "calendar",
                "data/pit_universe.json": "pit_universe",
                "config/blacklist.yaml": "blacklist"}
_KNOWN_HOLDIV = {"0", "1", "2", "3"}  # pit_universe の既知 HolDiv と同一
# 東証33業種コード (実マスタの S33Nm で確認。9999=その他・"-" は業種ではない)
_KNOWN_S33 = {"0050", "1050", "2050", "3050", "3100", "3150", "3200", "3250",
              "3300", "3350", "3400", "3450", "3500", "3550", "3600", "3650",
              "3700", "3750", "3800", "4050", "5050", "5100", "5150", "5200",
              "5250", "6050", "6100", "7050", "7100", "7150", "7200", "8050",
              "9050"}
# "-" は規模区分なし (非TOPIX500) の正規列挙値
_KNOWN_SCALE_CAT = {"TOPIX Core30", "TOPIX Large70", "TOPIX Mid400",
                    "TOPIX Small 1", "TOPIX Small 2", "-"}
_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
_CODE_RE = re.compile(r"\A[0-9A-Z]{5}\Z")
_SHA_RE = re.compile(r"\A[0-9a-f]{64}\Z")


def _valid_date(s: object) -> bool:
    if not isinstance(s, str) or not _DATE_RE.match(s):
        return False
    try:
        date.fromisoformat(s)
    except ValueError:
        return False
    return True


def _load_json(path: Path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as e:
        raise ValueError(f"cannot read JSON {path}: {e}") from e


def _collect(root: Path, *, require: bool,
             unexpected: list[str] | None = None) -> list[dict]:
    """補助入力を列挙する。unexpected リストを渡すと形式外・非通常の

    エントリは例外でなくそこへ収集する (凍結後混入を verify が extra と
    して返せるようにするための緩和モード。凍結・監査では従来どおり拒否)。
    """
    root = Path(root)
    out: list[dict] = []

    def reject(p: Path, what: str) -> None:
        if unexpected is None:
            raise ValueError(f"unexpected {what}: {p.name}")
        unexpected.append(p.relative_to(root).as_posix())

    daily_dir = root / "data" / "raw" / "daily_all"
    if daily_dir.is_dir():
        for p in sorted(daily_dir.iterdir()):
            if not p.is_file():
                reject(p, "entry in daily_all")
            elif not (p.suffix == ".json" and _valid_date(p.stem)):
                reject(p, "daily file name")
            else:
                out.append({"path": p.relative_to(root).as_posix(), "category": "daily"})
    raw = root / "data" / "raw"
    if raw.is_dir():
        for p in sorted(raw.iterdir()):
            if p.name.startswith("master_"):
                stem = p.name[len("master_"):-len(".json")] if p.suffix == ".json" else ""
                if not p.is_file():
                    reject(p, "master entry")
                elif not _valid_date(stem):
                    reject(p, "master file name")
                else:
                    out.append({"path": p.relative_to(root).as_posix(),
                                "category": "master"})
    for rel, cat in _FIXED_PATHS.items():
        if (root / rel).is_file():
            out.append({"path": rel, "category": cat})
    out.sort(key=lambda e: e["path"])
    if require:
        present = {e["category"] for e in out}
        missing = _CATEGORIES - present
        if missing:
            raise ValueError(f"aux inventory missing categories: {sorted(missing)}")
    return out


def _canonical_category(path: str) -> str | None:
    """正規補助入力パスのカテゴリを返す。規則外 (トラバーサル含む) は None。"""
    if path in _FIXED_PATHS:
        return _FIXED_PATHS[path]
    m = re.fullmatch(r"data/raw/daily_all/(\d{4}-\d{2}-\d{2})\.json", path)
    if m:
        return "daily" if _valid_date(m.group(1)) else None
    m = re.fullmatch(r"data/raw/master_(\d{4}-\d{2}-\d{2})\.json", path)
    if m:
        return "master" if _valid_date(m.group(1)) else None
    return None


def collect_aux_files(root: Path) -> list[dict]:
    """凍結対象の相対パスとカテゴリを決定論順で返す。欠落カテゴリは拒否。"""
    return _collect(Path(root), require=True)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _pit(root: Path) -> dict:
    pit = _load_json(root / "data" / "pit_universe.json")
    if not isinstance(pit, dict):
        raise ValueError("pit_universe.json must be an object")
    rolls, codes = pit.get("rolls"), pit.get("union_codes")
    if not isinstance(rolls, list) or not rolls:
        raise ValueError("pit rolls must be a non-empty list")
    if (not isinstance(codes, list) or not codes
            or len(set(codes)) != len(codes)
            or any(not isinstance(c, str) or not _CODE_RE.match(c) for c in codes)):
        raise ValueError("pit union_codes must be unique 5-character codes")
    selected_union: set[str] = set()
    for r in rolls:
        if not isinstance(r, dict) or not _valid_date(r.get("roll_date")) \
                or not _valid_date(r.get("asof")) \
                or not isinstance(r.get("selected"), list) or not r["selected"]:
            raise ValueError(f"malformed roll: {r!r}")
        roll_codes = []
        for x in r["selected"]:
            code = x.get("code") if isinstance(x, dict) else None
            if not isinstance(code, str) or not _CODE_RE.match(code):
                raise ValueError(f"malformed selected entry: {x!r}")
            roll_codes.append(code)
        if len(set(roll_codes)) != len(roll_codes):
            raise ValueError(f"duplicate selected codes in roll {r['roll_date']}")
        selected_union.update(roll_codes)
    if set(codes) != selected_union:
        raise ValueError("pit union_codes must equal the union of rolls selected codes")
    if pit.get("dataset_digest") != rolls_digest(rolls):
        raise ValueError("pit dataset_digest does not match rolls_digest(rolls)")
    return pit


def _aux_digest(files: list[dict], rdigest: str) -> str:
    canonical = json.dumps({"files": files, "rolls_digest": rdigest},
                           ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_freeze_manifest(root: Path, *, frozen_at: str) -> dict:
    root = Path(root)
    if not isinstance(frozen_at, str) or not frozen_at.strip():
        raise ValueError("frozen_at must be a non-empty string")
    pit = _pit(root)
    _calendar_rows(root)  # fetched_on・非空 rows・Date を監査と対称に検証
    cal = _load_json(root / "data" / "raw" / "markets_calendar.json")
    files = []
    for e in collect_aux_files(root):
        p = root / e["path"]
        files.append({**e, "size": p.stat().st_size, "sha256": _sha256_file(p),
                      "fetched_at": cal["fetched_on"] if e["category"] == "calendar"
                      else "unrecorded"})
    rdigest = rolls_digest(pit["rolls"])
    return {"schema_version": SCHEMA_VERSION, "frozen_at": frozen_at,
            "files": files,
            "file_counts": dict(sorted(Counter(f["category"] for f in files).items())),
            "rolls_digest": rdigest,
            "aux_dataset_digest": _aux_digest(files, rdigest)}


def verify_freeze_manifest(root: Path, manifest: dict) -> dict:
    """形式不正マニフェストは ValueError、凍結後の在庫差異 (形式外ファイル

    混入・カレンダー fetched_on 不一致を含む) は ok=False の結果で返す。
    """
    root = Path(root)
    if not isinstance(manifest, dict) \
            or set(manifest) != {"schema_version", "frozen_at", "files",
                                 "file_counts", "rolls_digest",
                                 "aux_dataset_digest"} \
            or type(manifest.get("schema_version")) is not int \
            or manifest["schema_version"] != SCHEMA_VERSION:
        raise ValueError("manifest schema_version mismatch")
    if not isinstance(manifest.get("frozen_at"), str) or not manifest["frozen_at"].strip():
        raise ValueError("manifest frozen_at must be a non-empty string")
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise ValueError("manifest files must be a non-empty list")
    seen = set()
    for f in files:
        if (not isinstance(f, dict)
                or set(f) != {"path", "category", "size", "sha256", "fetched_at"}
                or not isinstance(f["path"], str) or f["path"] in seen
                or _canonical_category(f["path"]) != f["category"]
                or type(f["size"]) is not int or f["size"] < 0
                or not isinstance(f["sha256"], str) or not _SHA_RE.match(f["sha256"])
                or not (_valid_date(f["fetched_at"]) if f["category"] == "calendar"
                        else f["fetched_at"] == "unrecorded")):
            raise ValueError(f"invalid manifest file entry: {f!r}")
        seen.add(f["path"])
    if {f["category"] for f in files} != _CATEGORIES:
        raise ValueError("manifest must contain all aux categories")
    if [f["path"] for f in files] != sorted(f["path"] for f in files):
        raise ValueError("manifest files must be sorted by path")
    counts = manifest.get("file_counts")
    if not isinstance(counts, dict) \
            or any(type(v) is not int for v in counts.values()) \
            or counts != dict(sorted(Counter(f["category"] for f in files).items())):
        raise ValueError("manifest file_counts does not match files")
    if not isinstance(manifest.get("rolls_digest"), str) \
            or not _SHA_RE.match(manifest["rolls_digest"]):
        raise ValueError("invalid rolls_digest")
    if not isinstance(manifest["aux_dataset_digest"], str) \
            or not _SHA_RE.match(manifest["aux_dataset_digest"]):
        raise ValueError("invalid aux_dataset_digest")
    missing, changed = [], []
    for f in files:
        p = root / f["path"]
        if not p.is_file():
            missing.append(f["path"])
        elif p.stat().st_size != f["size"] or _sha256_file(p) != f["sha256"]:
            changed.append(f["path"])
    unexpected: list[str] = []
    extra = sorted([e["path"] for e in _collect(root, require=False,
                                                 unexpected=unexpected)
                    if e["path"] not in seen] + unexpected)
    cal_entry = next(f for f in files if f["category"] == "calendar")
    cal_path = root / cal_entry["path"]
    calendar_fetched_ok: bool | None = None  # 実在時のみ確認 (不在は missing で落ちる)
    if cal_path.is_file():
        try:
            cal = _load_json(cal_path)
            calendar_fetched_ok = isinstance(cal, dict) \
                and cal.get("fetched_on") == cal_entry["fetched_at"]
        except ValueError:
            calendar_fetched_ok = False
    aux_ok = manifest.get("aux_dataset_digest") == _aux_digest(files, manifest["rolls_digest"])
    try:
        rolls_ok = rolls_digest(_pit(root)["rolls"]) == manifest["rolls_digest"]
    except ValueError:
        rolls_ok = False
    return {"ok": not (missing or changed or extra) and aux_ok and rolls_ok
            and calendar_fetched_ok is not False,
            "missing": sorted(missing), "changed": sorted(changed), "extra": extra,
            "aux_dataset_digest_ok": aux_ok, "rolls_digest_ok": rolls_ok,
            "calendar_fetched_at_ok": calendar_fetched_ok}


def _number(v: object) -> float | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    return float(v) if math.isfinite(v) else None


def _union_rows(rows: object, union: set, label: str) -> tuple[dict, int]:
    if not isinstance(rows, list) or any(not isinstance(r, dict) for r in rows):
        raise ValueError(f"{label} must be a list of objects")
    first: dict[str, dict] = {}
    duplicates = 0
    for r in rows:
        code = r.get("Code")
        if code in union:
            if code in first:
                duplicates += 1
            else:
                first[code] = r
    return first, duplicates


def _calendar_rows(root: Path) -> tuple[list[dict], int, int]:
    """カレンダー行と Date 重複件数・HolDiv 不正 (非文字列/想定外値) 件数。"""
    cal = _load_json(root / "data" / "raw" / "markets_calendar.json")
    if not isinstance(cal, dict) or not _valid_date(cal.get("fetched_on")) \
            or not isinstance(cal.get("rows"), list) or not cal["rows"] \
            or any(not isinstance(r, dict) or not _valid_date(r.get("Date"))
                   for r in cal["rows"]):
        raise ValueError("calendar rows must be objects with valid Date")
    dates = [r["Date"] for r in cal["rows"]]
    invalid = sum(1 for r in cal["rows"]
                  if not isinstance(r.get("HolDiv"), str)
                  or r["HolDiv"] not in _KNOWN_HOLDIV)
    return cal["rows"], len(dates) - len(set(dates)), invalid


def audit_aux_schema(root: Path) -> dict:
    """構造件数のみの監査。異常は先頭行基準で数え、重複は別件数にする。"""
    root = Path(root)
    pit = _pit(root)
    union = list(pit["union_codes"])
    union_set = set(union)
    inventory = collect_aux_files(root)

    daily = {"files": 0, "first_date": None, "last_date": None,
             "pre_window": {"present": 0, "absent": 0},
             "in_window": {"present": 0, "absent": 0},
             "duplicate_union_rows": 0, "date_mismatch": 0,
             "volume_zero": 0, "volume_invalid": 0,
             "close_invalid": 0, "adj_factor_invalid": 0,
             "ex_rt_invalid": 0, "ex_rt_missing_for_ca": 0,
             "absent_by_code": {c: 0 for c in union}}
    for e in inventory:
        if e["category"] != "daily":
            continue
        day = Path(e["path"]).stem
        daily["files"] += 1
        daily["first_date"] = day if daily["first_date"] is None else min(daily["first_date"], day)
        daily["last_date"] = day if daily["last_date"] is None else max(daily["last_date"], day)
        rows, dup = _union_rows(_load_json(root / e["path"]), union_set, e["path"])
        daily["duplicate_union_rows"] += dup
        bucket = daily["pre_window" if day < WINDOW_START else "in_window"]
        bucket["present"] += len(rows)
        bucket["absent"] += len(union) - len(rows)
        for c in union:
            r = rows.get(c)
            if r is None:
                daily["absent_by_code"][c] += 1
                continue
            if r.get("Date") != day:
                daily["date_mismatch"] += 1
            vo = _number(r.get("Vo"))
            if vo is None or vo < 0:
                daily["volume_invalid"] += 1
            elif vo == 0:
                daily["volume_zero"] += 1
            close = _number(r.get("C"))
            if close is None or close <= 0:
                daily["close_invalid"] += 1
            adj = _number(r.get("AdjFactor"))
            if adj is None or adj <= 0:
                daily["adj_factor_invalid"] += 1
            # CCA-1 S4 (裁定 D7): ExRT は在庫形式 (文字列 "1"/"2"/"3" か null)
            # のみを正とし、int/float/bool 等の形式変化は invalid として検知する
            ex_rt = r.get("ExRT")
            if ex_rt is not None and ex_rt not in ("1", "2", "3"):
                daily["ex_rt_invalid"] += 1
            # 診断件数 (schema_ok には含めない。入力側の全体停止は EIN-2 の D3)
            if adj is not None and adj != 1 and ex_rt is None:
                daily["ex_rt_missing_for_ca"] += 1

    master = {"files": 0, "dates": [], "present": 0, "absent": 0,
              "duplicate_union_rows": 0, "date_mismatch": 0,
              "s33_missing": 0, "scale_cat_missing": 0,
              "s33_invalid": 0, "scale_cat_invalid": 0,
              "s33_counts": Counter(), "scale_cat_counts": Counter()}
    for e in inventory:
        if e["category"] != "master":
            continue
        day = Path(e["path"]).stem[len("master_"):]
        master["files"] += 1
        master["dates"].append(day)
        rows, dup = _union_rows(_load_json(root / e["path"]), union_set, e["path"])
        master["duplicate_union_rows"] += dup
        master["present"] += len(rows)
        master["absent"] += len(union) - len(rows)
        for r in rows.values():
            if r.get("Date") != day:
                master["date_mismatch"] += 1
            for key, miss, inv, counts, known in (
                    ("S33", "s33_missing", "s33_invalid", "s33_counts", _KNOWN_S33),
                    ("ScaleCat", "scale_cat_missing", "scale_cat_invalid",
                     "scale_cat_counts", _KNOWN_SCALE_CAT)):
                v = r.get(key)
                if not isinstance(v, str) or not v.strip():
                    master[miss] += 1
                else:
                    master[counts][v] += 1
                    if v not in known:
                        master[inv] += 1
    master["dates"].sort()
    master["s33_counts"] = dict(sorted(master["s33_counts"].items()))
    master["scale_cat_counts"] = dict(sorted(master["scale_cat_counts"].items()))

    cal_rows, cal_dup, cal_invalid = _calendar_rows(root)
    calendar = {"rows": len(cal_rows), "duplicate_dates": cal_dup,
                "invalid_holdiv": cal_invalid,
                "holdiv_counts": dict(sorted(Counter(
                    r["HolDiv"] if isinstance(r.get("HolDiv"), str) else "<invalid>"
                    for r in cal_rows).items()))}
    # 出来高0と absent は正当な表現・対象外規則の対象なので異常に含めない
    # (absent の整合は audit_absent_consistency が別途判定する)
    schema_ok = not (daily["duplicate_union_rows"] or daily["date_mismatch"]
                     or daily["volume_invalid"] or daily["close_invalid"]
                     or daily["adj_factor_invalid"] or daily["ex_rt_invalid"]
                     or master["duplicate_union_rows"] or master["date_mismatch"]
                     or master["s33_missing"] or master["scale_cat_missing"]
                     or master["s33_invalid"] or master["scale_cat_invalid"]
                     or cal_dup or cal_invalid)
    return {"schema_version": SCHEMA_VERSION, "window_start": WINDOW_START,
            "union_codes": len(union), "daily": daily,
            "master": master, "calendar": calendar, "schema_ok": schema_ok}


def _span_classification(dates: list[str], present: set[str]) -> dict:
    """absent を先頭区間/末尾区間/中間欠落に分ける。全日不在は中間とは呼ばない。"""
    idx = [i for i, d in enumerate(dates) if d in present]
    if not idx:
        return {"present": 0, "first": None, "last": None, "prefix_absent": 0,
                "suffix_absent": 0, "interior_absent": 0, "all_absent": len(dates)}
    first, last = idx[0], idx[-1]
    return {"present": len(idx), "first": dates[first], "last": dates[last],
            "prefix_absent": first, "suffix_absent": len(dates) - 1 - last,
            "interior_absent": (last - first + 1) - len(idx), "all_absent": 0}


def audit_absent_consistency(root: Path) -> dict:
    """absent が対象外規則と整合するか構造件数のみで監査する。

    整合の定義は厳しめに固定する: (1) 日足ファイル日付が取引カレンダーの
    営業日 (HolDiv='1') とその範囲内で完全一致し、カレンダーに Date 重複・
    HolDiv 不正がない、(2) 和集合銘柄の日足/マスタ absent が先頭区間または
    末尾区間のみ (中間欠落・全日不在なし)、(3) 全ロールの asof マスタが
    実在し selected がその部分集合、(4) selected の asof 日足行が実在する、
    (5) roll_date が厳密昇順で asof < roll_date、日足が窓前から最終
    roll_date 以降までをカバーする、(6) ロール有効区間 [roll_date, 次
    roll_date) (最終は日足末尾まで) の窓内営業日で「前営業日に日足あり・
    当日不在」の selected 銘柄 (当日 AdjFactor 欠落境界。当日対象外に
    ならず枠確定後の AdjFactor 参照でキー欠落になる) のうち、単調末尾
    不在 (日足 interior/all absent 0・前営業日が最終実在日・当日以降の
    全月次マスタ不在) でない異常境界が 0 件。規則整合な末尾境界は
    2026-12-13 agy裁定により枠繰り上げなし・当日のみ取引不能として
    suffix_untradable_boundaries に分離記録する (前日は Vo>0 かつ C>0 の
    有効終値のみ境界判定に使う)。窓先頭をカバーするロールも必須。
    構造違反は例外でなく件数として出力し consistent=False にする
    (監査レポートとして全件を一度に確認できる形)。日足ファイル欠落日は
    不在扱い。窓開始時点で有効なロールの selected の窓前 absent
    (日足在庫範囲内の営業日が分母) は構造件数として分離出力するのみで
    整合条件には含めない (RVOL ウォームアップ不足は None 不発火の正当な
    算出不能であり、欠損と同一視しない)。先頭/末尾 absent の原因
    (上場/廃止等) は推測しない。中間欠落も規則上は当日対象外に倒れるが、
    異常欠損として整合とは呼ばない。
    """
    root = Path(root)
    pit = _pit(root)
    union = list(pit["union_codes"])
    union_set = set(union)
    inventory = collect_aux_files(root)

    daily_dates, daily_codes, daily_valid = [], {}, {}
    master_dates, master_codes = [], {}
    for e in inventory:
        if e["category"] == "daily":
            day = Path(e["path"]).stem
            rows, _ = _union_rows(_load_json(root / e["path"]), union_set, e["path"])
            daily_dates.append(day); daily_codes[day] = set(rows)
            daily_valid[day] = {c for c, r in rows.items()
                                if (_number(r.get("Vo")) or 0) > 0
                                and (_number(r.get("C")) or 0) > 0}
        elif e["category"] == "master":
            day = Path(e["path"]).stem[len("master_"):]
            rows, _ = _union_rows(_load_json(root / e["path"]), union_set, e["path"])
            master_dates.append(day); master_codes[day] = set(rows)
    daily_dates.sort(); master_dates.sort()
    if not daily_dates or not master_dates:
        raise ValueError("daily and master inventory must be non-empty")

    cal_rows, cal_dup, cal_invalid = _calendar_rows(root)
    business = {r["Date"] for r in cal_rows if r.get("HolDiv") == "1"}
    business_sorted = sorted(business)
    prev_business = {d: business_sorted[i - 1] if i else None
                     for i, d in enumerate(business_sorted)}
    non_business = sorted(d for d in daily_dates if d not in business)
    missing_business = sorted(d for d in business
                               if daily_dates[0] <= d <= daily_dates[-1]
                               and d not in daily_codes)

    def spans(dates, codes_by_date):
        out = {}
        for c in union:
            s = _span_classification(dates, {d for d in dates if c in codes_by_date[d]})
            if s["present"] != len(dates):
                out[c] = s
        return out

    daily_spans = spans(daily_dates, daily_codes)
    daily_span_all = {c: _span_classification(
        daily_dates, {d for d in daily_dates if c in daily_codes[d]}) for c in union}
    master_spans = spans(master_dates, master_codes)

    rolls = pit["rolls"]  # スキーマ (日付・5文字コード・重複) は _pit 検証済み
    codes_by_roll = [[x["code"] for x in r["selected"]] for r in rolls]
    structure = {
        "roll_date_order_violations": sum(
            1 for a, b in zip(rolls, rolls[1:]) if b["roll_date"] <= a["roll_date"]),
        "asof_not_before_roll_date": [r["roll_date"] for r in rolls
                                      if r["asof"] >= r["roll_date"]],
        "first_roll_at_or_before_window_start":
            min(r["roll_date"] for r in rolls) <= WINDOW_START,
        "daily_first_before_window_start": daily_dates[0] < WINDOW_START,
        "daily_last_at_or_after_window_start": daily_dates[-1] >= WINDOW_START,
        "daily_last_at_or_after_final_roll_date":
            daily_dates[-1] >= max(r["roll_date"] for r in rolls)}
    # 有効区間は roll_date 昇順で定める (順序違反時も決定的に算出し、
    # 違反自体は structure 件数で consistent=False にする)
    order = sorted(range(len(rolls)), key=lambda i: (rolls[i]["roll_date"], i))
    period = {}
    for pos, i in enumerate(order):
        nxt = rolls[order[pos + 1]]["roll_date"] if pos + 1 < len(order) else None
        days = [d for d in business_sorted
                if d >= max(rolls[i]["roll_date"], WINDOW_START)
                and (d < nxt if nxt is not None else d <= daily_dates[-1])]
        boundaries = suffix = anomalous = absent = 0
        for d in days:
            today = daily_codes.get(d, set())
            prev_day = prev_business[d]
            prev = daily_valid.get(prev_day, set()) if prev_day else set()
            for c in codes_by_roll[i]:
                if c not in today:
                    absent += 1
                    if c in prev:
                        boundaries += 1
                        sp = daily_span_all[c]
                        if (sp["interior_absent"] == 0 and sp["all_absent"] == 0
                                and sp["last"] == prev_day
                                and all(c not in master_codes[m]
                                        for m in master_dates if m >= d)):
                            suffix += 1
                        else:
                            anomalous += 1
        period[i] = (boundaries, absent, suffix, anomalous)

    roll_rows = []
    for i, r in enumerate(rolls):
        codes = codes_by_roll[i]
        master = master_codes.get(r["asof"])
        daily = daily_codes.get(r["asof"])
        roll_rows.append({
            "roll_date": r["roll_date"], "asof": r["asof"], "selected": len(codes),
            "asof_master_present": master is not None,
            "selected_not_in_master": sorted(c for c in codes if master is None or c not in master),
            "asof_daily_present": daily is not None,
            "selected_absent_daily_asof": sorted(c for c in codes if daily is None or c not in daily),
            "adj_factor_missing_boundaries": period[i][0],
            "suffix_untradable_boundaries": period[i][2],
            "anomalous_adj_factor_missing_boundaries": period[i][3],
            "selected_absent_in_window_roll_period": period[i][1]})

    effective = [i for i in order if rolls[i]["roll_date"] <= WINDOW_START]
    pre_days = [d for d in business_sorted if daily_dates[0] <= d < WINDOW_START]
    pre_window = {"roll_date": rolls[effective[-1]]["roll_date"] if effective else None,
                  "business_days": len(pre_days),
                  "selected_absent": (
                      sum(1 for d in pre_days for c in codes_by_roll[effective[-1]]
                          if c not in daily_codes.get(d, set())) if effective else None)}

    def bad_spans(s):
        return sum(v["interior_absent"] + (1 if v["all_absent"] else 0) for v in s.values())

    boundaries_total = sum(x["adj_factor_missing_boundaries"] for x in roll_rows)
    suffix_total = sum(x["suffix_untradable_boundaries"] for x in roll_rows)
    anomalous_total = sum(x["anomalous_adj_factor_missing_boundaries"]
                          for x in roll_rows)
    consistent = (not non_business and not missing_business
                  and cal_dup == 0 and cal_invalid == 0
                  and bad_spans(daily_spans) == 0 and bad_spans(master_spans) == 0
                  and structure["roll_date_order_violations"] == 0
                  and not structure["asof_not_before_roll_date"]
                  and structure["first_roll_at_or_before_window_start"]
                  and structure["daily_first_before_window_start"]
                  and structure["daily_last_at_or_after_window_start"]
                  and structure["daily_last_at_or_after_final_roll_date"]
                  and anomalous_total == 0
                  and all(x["asof_master_present"] and x["asof_daily_present"]
                          and not x["selected_not_in_master"]
                          and not x["selected_absent_daily_asof"] for x in roll_rows))
    return {"schema_version": SCHEMA_VERSION,
            "daily_dates": {"count": len(daily_dates), "first": daily_dates[0],
                            "last": daily_dates[-1],
                            "non_business": non_business,
                            "missing_business_in_range": missing_business},
            "calendar": {"duplicate_dates": cal_dup, "invalid_holdiv": cal_invalid},
            "structure": structure,
            "adj_factor_missing_boundaries": boundaries_total,
            "suffix_untradable_boundaries": suffix_total,
            "anomalous_adj_factor_missing_boundaries": anomalous_total,
            "selected_absent_in_window_roll_periods": sum(
                x["selected_absent_in_window_roll_period"] for x in roll_rows),
            "pre_window_selected_absent": pre_window,
            "daily_absent_spans": daily_spans,
            "master_dates": master_dates,
            "master_absent_spans": master_spans,
            "rolls": roll_rows,
            "consistent_with_exclusion_rules": consistent}


def check_ein1_gate(root: Path, manifest: dict) -> dict:
    """起動時前提ゲート: 凍結検証・スキーマ・absent整合を一括判定する。"""
    verify = verify_freeze_manifest(root, manifest)
    schema_ok = audit_aux_schema(root)["schema_ok"]
    consistent = audit_absent_consistency(root)["consistent_with_exclusion_rules"]
    return {"ok": bool(verify["ok"] and schema_ok and consistent),
            "verify": verify, "schema_ok": schema_ok,
            "consistent_with_exclusion_rules": consistent}
