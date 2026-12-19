"""評価期間の明示裁定ガード。

分足キャッシュに欠落日がある時、その日を評価に含めるかどうかは技術裁定であり、
本モジュールは決めない。既定開始日・自動切り上げ・欠落日の自動除外は一切持たず、
呼び出し側が裁定の記録参照 (ruling_reference) と開始・終了日を明示した窓だけを、
u4_missing_report で完全性検証して凍結する。窓内に不在・隔離があれば部分窓を
返さず IncompleteEvaluationWindow で止める。0バー日は取得済みデータとして通す。
バックテスト実行・試行計上はしない。壁時計も含めない。
dataset_digest は manifest 全体ではなく、窓内 (codes × days) のファイル集合
だけで算出する (窓外の除外ファイルが評価 digest に混入しない)。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Mapping, Sequence

from .minute_pipeline import dataset_digest, load_day
from .u4_missing_report import build_missing_report


class IncompleteEvaluationWindow(ValueError):
    def __init__(self, details: dict):
        super().__init__(f"incomplete evaluation window: {details['reasons']}")
        self.details = details


@dataclass(frozen=True)
class EvaluationWindow:
    start: date
    end: date
    days: tuple[date, ...]
    codes: tuple[str, ...]  # 呼び出し側の順序を保持
    dataset_digest: str
    ruling_reference: str
    pair_count: int
    zero_bar_days: int

    def as_dict(self) -> dict:
        return {"start": self.start.isoformat(), "end": self.end.isoformat(),
                "days": [d.isoformat() for d in self.days],
                "codes": list(self.codes), "dataset_digest": self.dataset_digest,
                "ruling_reference": self.ruling_reference,
                "pair_count": self.pair_count, "zero_bar_days": self.zero_bar_days}


def _as_date(v, what: str) -> date:
    if isinstance(v, datetime) or not isinstance(v, (date, str)):
        raise ValueError(f"{what} must be date or ISO string")
    return v if isinstance(v, date) else date.fromisoformat(v)


def freeze_evaluation_window(manifest: Mapping, codes: Sequence[str],
                             trading_days: Sequence, *, start, end,
                             ruling_reference: str) -> EvaluationWindow:
    if not isinstance(ruling_reference, str) or not ruling_reference.strip():
        raise ValueError("ruling_reference is required (window choice must be a recorded ruling)")
    codes = tuple(codes)
    if not codes or len(set(codes)) != len(codes):
        raise ValueError("codes must be non-empty and unique")
    calendar = [_as_date(d, "trading_days") for d in trading_days]
    if not calendar or calendar != sorted(set(calendar)):
        raise ValueError("trading_days must be non-empty, unique, strictly ascending")
    start, end = _as_date(start, "start"), _as_date(end, "end")
    if start not in calendar or end not in calendar:
        raise ValueError("start/end must be trading days in the calendar")
    if start > end:
        raise ValueError("start must be <= end")
    days = tuple(d for d in calendar if start <= d <= end)
    report = build_missing_report(manifest, list(codes), list(days))
    if report["status"] != "complete":
        o = report["overall"]
        raise IncompleteEvaluationWindow({
            "reasons": report["reasons"], "absent_pairs": o["absent_pairs"],
            "absent_by_date": o["absent_by_date"],
            "quarantined_expected_pairs": o["quarantined_expected_pairs"],
            "start": start.isoformat(), "end": end.isoformat()})
    files = manifest.get("files")
    if not isinstance(files, Mapping):
        raise ValueError("manifest['files'] must be a mapping")
    scoped_files = {}
    for code in codes:
        for d in days:
            key = f"{code}/{d.isoformat()}"
            if key not in files:
                raise ValueError(f"missing expected manifest file entry: {key}")
            scoped_files[key] = files[key]
    return EvaluationWindow(start, end, days, codes,
                            dataset_digest(scoped_files),
                            ruling_reference.strip(),
                            report["overall"]["expected_pairs"],
                            report["overall"]["zero_bar_days"])


def load_evaluation_day(window: EvaluationWindow, cache_dir: Path | str,
                        code: str, day: date | str):
    """凍結済み評価窓に含まれる (code, day) の分足だけを読み込む。

    窓開始日前のウォームアップ日・窓終了後・窓内非営業日・窓外銘柄は
    ファイルアクセスより前に ValueError で拒否する。評価側の分足読込は
    minute_pipeline.load_day の直接呼び出しではなく本関数を通すこと。
    """
    if not isinstance(window, EvaluationWindow):
        raise ValueError("window must be an EvaluationWindow")
    if not isinstance(code, str) or code not in window.codes:
        raise ValueError(f"code outside evaluation window: {code!r}")
    target_day = _as_date(day, "day")
    if target_day not in window.days:
        raise ValueError(
            f"day outside evaluation window "
            f"({window.start.isoformat()}..{window.end.isoformat()}): "
            f"{target_day.isoformat()}")
    return load_day(Path(cache_dir), code, target_day)
