"""U-4: 分足キャッシュの欠損レポート生成 (194銘柄の Actions 取得完了後の検収用)。

目的: data/cache/minute/manifest.json と期待集合 (union_codes × trading_days) から、
決定的で JSON 化可能な欠損レポートを作る。「完了」を誤って主張しないことが最優先。

不変条件 (invariants):
  I1. 入力が少しでも不正なら ValueError で止める (fail-closed)。部分的なレポートは出さない。
      - union_codes: 空・重複・5桁コード形式外は拒否。
      - trading_days: 空・重複・未ソート・不正日付は拒否 (自動ソートはしない。
        入力ファイルの取り違えを黙って吸収しないため、厳密昇順を要求する)。
        型は datetime.date (datetime.datetime は不可) または "YYYY-MM-DD" 文字列。
      - manifest: schema_version / price_adjustment 不一致、dataset_digest が
        minute_pipeline.dataset_digest(files) と不一致、キー形式不正・キーと
        code/date の不一致、件数の不正 (bool は int とみなさない・負数・
        record_count > expected_bars・expected_bars != EXPECTED_BARS_PER_DAY・
        opening_15m_present が 0..15 外または record_count 超・is_zero_bar_day と
        record_count の不整合)、sha256 形式不正、quarantined の形式不正・重複。
  I2. すべて manifest.files から導出する。manifest.symbols は一切読まない
      (マージ後に古くなり得るため)。保存済みの丸め比率 (missing_bar_ratio 等) も使わず、
      件数から厳密に計算する。
  I3. 「不在 (absent)」と「0バー日 (zero-bar)」を混同しない。
      - absent: 期待ペアが manifest.files にキーごと存在しない (未取得・API 窓外へ
        転がり落ちた最古日など)。完了を阻む。
      - zero-bar: files に存在し record_count == 0 (取得済みの事実)。完了を阻まない。
  I4. status は "complete" のときに限り:
        全期待ペアが present かつ 期待ペアに隔離 (quarantined) が 1 件も無い かつ
        (ファイル検証を要求した場合) 全期待ファイルが実在し sha256 が一致。
      それ以外は "incomplete" で、reasons に理由コードと件数を構造化して載せる。
      隔離された期待ペアは、files に存在していても完了を阻む (隔離リストは追記型で
      再取得後も残るため、人手で裁定するまで完了扱いにしない保守側の判断)。
  I5. 期待集合外のエントリ (union 外コード / trading_days 外日付) は extra として
      列挙し、期待カバレッジの分子からは除外する。完了は阻まない
      (カバレッジ完全性とは独立な情報のため。ただし必ず列挙して見落とさせない)。
  I6. ファイル検証を要求しないとき、file_verification.status は "not_evaluated" と
      明示し、completeness_basis も "manifest_only" とする (検証済みを装わない)。
  I7. 壁時計の時刻を含めない。同一入力 (dict の挿入順が違っても) なら同一出力。

比率の表現: {"numerator": int, "denominator": int, "ratio": str | None}。
  ratio は Decimal で numerator/denominator を小数10桁 (ROUND_HALF_EVEN) に量子化した
  文字列。分母 0 のときは None。厳密値が要るときは numerator/denominator を使う
  (float の誤差を避けるため JSON 数値にはしない)。

missing bars は件数ベース: 存在日ごとに expected_bars - record_count の合計。

売買・発注・ブラックリストの判断は含まない (検収レポート専用)。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sys
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal
from pathlib import Path
from collections.abc import Iterable, Mapping, Sequence

from .minute_pipeline import (
    EXPECTED_BARS_PER_DAY,
    SCHEMA_VERSION,
    dataset_digest,
    day_file_path,
)

REPORT_SCHEMA = "u4_minute_missing_report/1"
PRICE_ADJUSTMENT = "UNADJUSTED"
OPENING_15M_BARS = 15  # 09:00..09:14

_CODE_RE = re.compile(r"^[0-9A-Z]{5}$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_KEY_RE = re.compile(r"^([0-9A-Z]{5})/(\d{4}-\d{2}-\d{2})$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RATIO_Q = Decimal("0.0000000001")

# reasons の並び順 (決定性のため固定)
REASON_ORDER = (
    "absent_pairs",
    "quarantined_expected_pairs",
    "file_missing",
    "file_unreadable",
    "file_sha256_mismatch",
)


# ---------------------------------------------------------------- 検証ヘルパ

def _is_int(v) -> bool:
    return type(v) is int  # bool を除外する


def _parse_iso_date(s, what: str) -> date:
    if not isinstance(s, str) or not _DATE_RE.match(s):
        raise ValueError(f"{what}: not a YYYY-MM-DD string: {s!r}")
    try:
        d = date.fromisoformat(s)
    except ValueError as e:
        raise ValueError(f"{what}: invalid date {s!r}: {e}") from None
    if d.isoformat() != s:
        raise ValueError(f"{what}: non-canonical date {s!r}")
    return d


def _normalize_codes(union_codes: Sequence[str]) -> list[str]:
    if isinstance(union_codes, (str, bytes)) or not isinstance(union_codes, Iterable):
        raise ValueError("union_codes must be a sequence of 5-char code strings")
    codes = list(union_codes)
    if not codes:
        raise ValueError("union_codes is empty")
    seen: set[str] = set()
    for c in codes:
        if not isinstance(c, str) or not _CODE_RE.match(c):
            raise ValueError(f"union_codes: malformed code {c!r}")
        if c in seen:
            raise ValueError(f"union_codes: duplicate code {c!r}")
        seen.add(c)
    return sorted(codes)


def _normalize_days(trading_days: Sequence) -> list[str]:
    if isinstance(trading_days, (str, bytes)) or not isinstance(trading_days, Iterable):
        raise ValueError("trading_days must be a sequence of date or YYYY-MM-DD strings")
    days = list(trading_days)
    if not days:
        raise ValueError("trading_days is empty")
    out: list[date] = []
    for d in days:
        if isinstance(d, datetime):
            raise ValueError(f"trading_days: datetime is not accepted (use date): {d!r}")
        if isinstance(d, date):
            out.append(d)
        else:
            out.append(_parse_iso_date(d, "trading_days"))
    for prev, cur in zip(out, out[1:]):
        if cur == prev:
            raise ValueError(f"trading_days: duplicate date {cur.isoformat()}")
        if cur < prev:
            raise ValueError(
                f"trading_days: not sorted ascending ({prev.isoformat()} then {cur.isoformat()})")
    return [d.isoformat() for d in out]


def _validate_entry(key, info) -> tuple[str, str]:
    if not isinstance(key, str):
        raise ValueError(f"manifest.files: non-string key {key!r}")
    m = _KEY_RE.match(key)
    if not m:
        raise ValueError(f"manifest.files: malformed key {key!r}")
    code, day = m.group(1), m.group(2)
    _parse_iso_date(day, f"manifest.files[{key}] key date")
    if not isinstance(info, Mapping):
        raise ValueError(f"manifest.files[{key}]: entry is not an object")
    if info.get("code") != code:
        raise ValueError(f"manifest.files[{key}]: code mismatch {info.get('code')!r}")
    if info.get("date") != day:
        raise ValueError(f"manifest.files[{key}]: date mismatch {info.get('date')!r}")
    for f in ("record_count", "expected_bars", "opening_15m_present"):
        if f not in info:
            raise ValueError(f"manifest.files[{key}]: missing {f}")
        if not _is_int(info[f]):
            raise ValueError(f"manifest.files[{key}]: {f} is not an int: {info[f]!r}")
        if info[f] < 0:
            raise ValueError(f"manifest.files[{key}]: {f} is negative: {info[f]}")
    rc, eb, op = info["record_count"], info["expected_bars"], info["opening_15m_present"]
    if eb != EXPECTED_BARS_PER_DAY:
        raise ValueError(
            f"manifest.files[{key}]: expected_bars {eb} != {EXPECTED_BARS_PER_DAY}")
    if rc > eb:
        raise ValueError(f"manifest.files[{key}]: record_count {rc} > expected_bars {eb}")
    if op > OPENING_15M_BARS:
        raise ValueError(f"manifest.files[{key}]: opening_15m_present {op} > {OPENING_15M_BARS}")
    if op > rc:
        raise ValueError(f"manifest.files[{key}]: opening_15m_present {op} > record_count {rc}")
    zb = info.get("is_zero_bar_day")
    if type(zb) is not bool:
        raise ValueError(f"manifest.files[{key}]: is_zero_bar_day is not a bool: {zb!r}")
    if zb != (rc == 0):
        raise ValueError(
            f"manifest.files[{key}]: is_zero_bar_day={zb} inconsistent with record_count={rc}")
    sha = info.get("sha256")
    if not isinstance(sha, str) or not _SHA256_RE.match(sha):
        raise ValueError(f"manifest.files[{key}]: malformed sha256 {sha!r}")
    return code, day


def _validate_manifest(manifest) -> tuple[dict, list[tuple[str, str]]]:
    if not isinstance(manifest, Mapping):
        raise ValueError("manifest is not an object")
    if manifest.get("schema_version") != SCHEMA_VERSION or not _is_int(
            manifest.get("schema_version")):
        raise ValueError(f"manifest schema_version mismatch: {manifest.get('schema_version')!r}")
    if manifest.get("price_adjustment") != PRICE_ADJUSTMENT:
        raise ValueError(
            f"manifest price_adjustment mismatch: {manifest.get('price_adjustment')!r}")
    files = manifest.get("files")
    if not isinstance(files, Mapping):
        raise ValueError("manifest.files missing or not an object")
    entries: dict[str, tuple[str, str, Mapping]] = {}
    for key, info in files.items():
        code, day = _validate_entry(key, info)
        entries[key] = (code, day, info)
    digest = manifest.get("dataset_digest")
    if not isinstance(digest, str):
        raise ValueError("manifest.dataset_digest missing")
    actual = dataset_digest(dict(files))
    if digest != actual:
        raise ValueError(f"manifest dataset_digest mismatch: stored {digest} != computed {actual}")
    quarantined = manifest.get("quarantined")
    if not isinstance(quarantined, list):
        raise ValueError("manifest.quarantined missing or not a list")
    q_pairs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for i, q in enumerate(quarantined):
        if not isinstance(q, Mapping):
            raise ValueError(f"manifest.quarantined[{i}] is not an object")
        code = q.get("code")
        if not isinstance(code, str) or not _CODE_RE.match(code):
            raise ValueError(f"manifest.quarantined[{i}]: malformed code {code!r}")
        day = q.get("date")
        _parse_iso_date(day, f"manifest.quarantined[{i}] date")
        if "error" in q and not isinstance(q["error"], str):
            raise ValueError(f"manifest.quarantined[{i}]: error is not a string")
        if (code, day) in seen:
            raise ValueError(f"manifest.quarantined: duplicate entry {code}/{day}")
        seen.add((code, day))
        q_pairs.append((code, day))
    return entries, sorted(q_pairs)


# ---------------------------------------------------------------- 集計ヘルパ

def _ratio(num: int, den: int) -> dict:
    r = None
    if den:
        r = str((Decimal(num) / Decimal(den)).quantize(_RATIO_Q, rounding=ROUND_HALF_EVEN))
    return {"numerator": num, "denominator": den, "ratio": r}


def _new_acc() -> dict:
    return {"present": 0, "absent_dates": [], "quarantined_dates": [],
            "zero_bar_dates": [], "records": 0, "opening_present": 0}


def _finish(acc: dict, expected_pairs: int) -> dict:
    present = acc["present"]
    exp_bars = present * EXPECTED_BARS_PER_DAY
    missing_bars = exp_bars - acc["records"]
    op_exp = present * OPENING_15M_BARS
    op_missing = op_exp - acc["opening_present"]
    return {
        "expected_pairs": expected_pairs,
        "present_pairs": present,
        "absent_pairs": len(acc["absent_dates"]),
        "quarantined_expected_pairs": len(acc["quarantined_dates"]),
        "zero_bar_days": len(acc["zero_bar_dates"]),
        "total_record_count": acc["records"],
        "expected_bars_over_present_days": exp_bars,
        "missing_bars_over_present_days": missing_bars,
        "missing_bar_ratio_over_present_days": _ratio(missing_bars, exp_bars),
        "opening_15m_present": acc["opening_present"],
        "opening_15m_expected_over_present_days": op_exp,
        "opening_15m_missing": op_missing,
        "opening_15m_missing_ratio_over_present_days": _ratio(op_missing, op_exp),
    }


def _verify_files(cache_dir: Path, present_keys: list[tuple[str, str, str]],
                  entries: dict) -> dict:
    missing: list[str] = []
    unreadable: list[dict] = []
    mismatch: list[dict] = []
    ok = 0
    for key, code, day in present_keys:
        path = day_file_path(Path(cache_dir), code, date.fromisoformat(day))
        expected = entries[key][2]["sha256"]
        if not path.is_file():
            if path.exists():
                unreadable.append({"key": key, "error": "not a regular file"})
            else:
                missing.append(key)
            continue
        try:
            actual = hashlib.sha256(path.read_bytes()).hexdigest()
        except OSError as e:
            unreadable.append({"key": key, "error": type(e).__name__})
            continue
        if actual != expected:
            mismatch.append({"key": key, "expected": expected, "actual": actual})
        else:
            ok += 1
    failed = bool(missing or unreadable or mismatch)
    return {
        "status": "failed" if failed else "ok",
        "checked": len(present_keys),
        "ok": ok,
        "missing": missing,
        "unreadable": unreadable,
        "sha256_mismatch": mismatch,
    }


# ---------------------------------------------------------------- 本体

def build_missing_report(manifest: Mapping, union_codes: Sequence[str],
                         trading_days: Sequence, cache_dir: Path | str | None = None) -> dict:
    """欠損レポートを作る (純関数。cache_dir を渡したときだけファイルを読む)。

    cache_dir=None ならファイル検証は "not_evaluated"。
    入力不正は ValueError (fail-closed, 不変条件 I1)。
    """
    codes = _normalize_codes(union_codes)
    days = _normalize_days(trading_days)
    entries, q_pairs = _validate_manifest(manifest)
    code_set, day_set = set(codes), set(days)

    acc = {c: _new_acc() for c in codes}
    present_keys: list[tuple[str, str, str]] = []
    extra_entries: list[dict] = []
    for key in sorted(entries):
        code, day, info = entries[key]
        reasons = []
        if code not in code_set:
            reasons.append("code_not_in_union")
        if day not in day_set:
            reasons.append("date_not_in_trading_days")
        if reasons:
            extra_entries.append({"key": key, "code": code, "date": day,
                                  "record_count": info["record_count"], "reasons": reasons})

    absent_by_date: dict[str, int] = {}
    for code in codes:
        a = acc[code]
        for day in days:
            key = f"{code}/{day}"
            if key in entries:
                info = entries[key][2]
                a["present"] += 1
                a["records"] += info["record_count"]
                a["opening_present"] += info["opening_15m_present"]
                if info["record_count"] == 0:
                    a["zero_bar_dates"].append(day)
                present_keys.append((key, code, day))
            else:
                a["absent_dates"].append(day)
                absent_by_date[day] = absent_by_date.get(day, 0) + 1

    extra_quarantined: list[dict] = []
    q_present = q_absent = 0
    for code, day in q_pairs:
        if code in code_set and day in day_set:
            acc[code]["quarantined_dates"].append(day)
            if f"{code}/{day}" in entries:
                q_present += 1
            else:
                q_absent += 1
        else:
            reasons = []
            if code not in code_set:
                reasons.append("code_not_in_union")
            if day not in day_set:
                reasons.append("date_not_in_trading_days")
            extra_quarantined.append({"key": f"{code}/{day}", "code": code, "date": day,
                                      "reasons": reasons})

    per_code = {}
    total = _new_acc()
    for code in codes:
        a = acc[code]
        a["quarantined_dates"].sort()
        row = _finish(a, len(days))
        row["absent_dates"] = list(a["absent_dates"])
        row["quarantined_dates"] = list(a["quarantined_dates"])
        row["zero_bar_dates"] = list(a["zero_bar_dates"])
        per_code[code] = row
        total["present"] += a["present"]
        total["records"] += a["records"]
        total["opening_present"] += a["opening_present"]
        total["absent_dates"].extend(a["absent_dates"])
        total["quarantined_dates"].extend(a["quarantined_dates"])
        total["zero_bar_dates"].extend(a["zero_bar_dates"])
    overall = _finish(total, len(codes) * len(days))
    overall["quarantined_expected_present_in_files"] = q_present
    overall["quarantined_expected_absent_from_files"] = q_absent
    overall["codes_with_absent_pairs"] = sorted(c for c in codes if acc[c]["absent_dates"])
    overall["absent_by_date"] = {d: absent_by_date[d] for d in sorted(absent_by_date)}

    if cache_dir is None:
        verification = {"status": "not_evaluated"}
    else:
        verification = _verify_files(Path(cache_dir), present_keys, entries)

    counts = {
        "absent_pairs": overall["absent_pairs"],
        "quarantined_expected_pairs": overall["quarantined_expected_pairs"],
        "file_missing": len(verification.get("missing", [])),
        "file_unreadable": len(verification.get("unreadable", [])),
        "file_sha256_mismatch": len(verification.get("sha256_mismatch", [])),
    }
    reasons = [{"code": r, "count": counts[r]} for r in REASON_ORDER if counts[r] > 0]
    status = "complete" if not reasons else "incomplete"

    return {
        "report_schema": REPORT_SCHEMA,
        "status": status,
        "reasons": reasons,
        "completeness_basis": "manifest_only" if cache_dir is None else "manifest_and_files",
        "manifest_symbols_used": False,
        "inputs": {
            "dataset_digest": manifest["dataset_digest"],
            "schema_version": SCHEMA_VERSION,
            "price_adjustment": PRICE_ADJUSTMENT,
            "manifest_file_entries": len(entries),
            "manifest_quarantined_entries": len(q_pairs),
            "union_code_count": len(codes),
            "trading_day_count": len(days),
            "trading_day_first": days[0],
            "trading_day_last": days[-1],
            "expected_bars_per_day": EXPECTED_BARS_PER_DAY,
            "opening_15m_bars_per_day": OPENING_15M_BARS,
        },
        "overall": overall,
        "per_code": per_code,
        "extra_entries": extra_entries,
        "extra_quarantined": extra_quarantined,
        "file_verification": verification,
    }


def dumps_report(report: dict) -> str:
    """決定的な JSON 文字列 (キー順固定・末尾改行)。"""
    return json.dumps(report, ensure_ascii=False, indent=1, sort_keys=True) + "\n"


# ---------------------------------------------------------------- 入出力

def read_union_codes(path: Path) -> list[str]:
    pit = json.loads(Path(path).read_text(encoding="utf-8"))
    if not isinstance(pit, dict) or not isinstance(pit.get("union_codes"), list):
        raise ValueError(f"{path}: union_codes missing or not a list")
    return pit["union_codes"]


def read_trading_days(path: Path) -> list[str]:
    """空行以外の各行を YYYY-MM-DD として返す (前後空白は除去。検証は builder 側)。"""
    text = Path(path).read_text(encoding="utf-8")
    return [line.strip() for line in text.splitlines() if line.strip()]


def build_report_from_root(root: Path, verify_files: bool = False) -> dict:
    """ci/inputs と data/cache/minute/manifest.json を読んでレポートを作る。"""
    root = Path(root)
    cache_dir = root / "data" / "cache" / "minute"
    manifest_path = cache_dir / "manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"manifest not found: {manifest_path}")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    codes = read_union_codes(root / "ci" / "inputs" / "pit_universe.json")
    days = read_trading_days(root / "ci" / "inputs" / "trading_days.txt")
    return build_missing_report(manifest, codes, days,
                                cache_dir=cache_dir if verify_files else None)


def write_report(report: dict, output: Path) -> None:
    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    tmp = output.with_name(output.name + ".tmp")
    try:
        tmp.write_text(dumps_report(report), encoding="utf-8")
        os.replace(tmp, output)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def main(argv: list[str] | None = None) -> int:
    """終了コード: 0=complete, 3=incomplete, 2=入力不正 (レポートは書かない)。

    入力不正時は出力パスに何も書かない。既存の古いレポートが残っていても
    それを信用しないこと (終了コードが正)。
    """
    parser = argparse.ArgumentParser(description="U-4 minute-cache missing-data report")
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--verify-files", action="store_true",
                        help="check existence and sha256 of every expected present file")
    ns = parser.parse_args(argv)
    root = ns.root.resolve()
    inputs = {root / "ci" / "inputs" / "pit_universe.json",
              root / "ci" / "inputs" / "trading_days.txt",
              root / "data" / "cache" / "minute" / "manifest.json"}
    if ns.output.resolve() in inputs:
        print("ERROR: --output must not overwrite an input file", file=sys.stderr)
        return 2
    try:
        report = build_report_from_root(root, verify_files=ns.verify_files)
    except (ValueError, OSError) as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        return 2
    write_report(report, ns.output)
    o = report["overall"]
    print(f"status={report['status']} expected={o['expected_pairs']} present={o['present_pairs']} "
          f"absent={o['absent_pairs']} quarantined={o['quarantined_expected_pairs']} "
          f"zero_bar={o['zero_bar_days']} extra={len(report['extra_entries'])} "
          f"files={report['file_verification']['status']} "
          f"digest={report['inputs']['dataset_digest'][:12]}")
    return 0 if report["status"] == "complete" else 3


if __name__ == "__main__":
    raise SystemExit(main())
