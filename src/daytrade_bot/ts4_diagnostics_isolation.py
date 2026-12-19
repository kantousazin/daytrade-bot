"""TS-4: 診断出力の合否ゲート完全非干渉と IS-Train／IS-Validation 物理分離出力。

規約 (出典 PLAN.md TS-4、TS-1 台帳 ts1_diagnostics_registry.py の凍結定義):
  - D1〜D6 (TS-2 compute_mfe_mae_report／TS-3 compute_ts3_report) の診断出力は
    合否ゲート (Stage1 粗利幅ふるい・Stage2・G1 判定) から完全に切り離した
    診断専用であり、gate_connected=False・閾値なし・DSR 追加 0・
    新規パラメータ 0 個で凍結する。
  - Stage2 の診断出力は IS-Train (12ヶ月) と IS-Validation (6ヶ月) を
    物理分離し、diagnostics_is_train.json／diagnostics_is_validation.json の
    2ファイルにのみ書き出す。各ペイロードは自層のデータだけを持ち、
    他層の日付・トレードを一切含まない。
  - 本モジュールは g1_runner／trial_ledger／stage_diagnostics／replay／
    risk_gate／paper を import せず、ゲート・判定関数を呼ばず、
    閾値・判定 API を公開しない。試行台帳 (DSR カウンタ) へも書かない。
  - 対象 0 件の集計値は None (JSON では null) のまま出力し、値を捏造しない。
"""
from __future__ import annotations

import dataclasses
import json
import os
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping, Sequence

from .mfe_mae import TradePathInput, compute_mfe_mae_report
from .ts3_structural import compute_ts3_report

LAYER_TRAIN = "is_train"
LAYER_VALIDATION = "is_validation"
TRAIN_FILENAME = "diagnostics_is_train.json"
VALIDATION_FILENAME = "diagnostics_is_validation.json"

# 集計サマリーから除外する個別明細フィールド (サマリーは集計値のみを持つ)
_PER_TRADE_FIELDS = frozenset({"trades", "gaps", "per_trade"})


def _jsonable(obj: Any) -> Any:
    """決定論的な JSON 化 (Decimal->str, date/datetime->isoformat, None 保持)。"""
    if obj is None or isinstance(obj, (bool, int, str)):
        return obj
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        return {f.name: _jsonable(getattr(obj, f.name))
                for f in dataclasses.fields(obj) if f.name not in _PER_TRADE_FIELDS}
    if isinstance(obj, Mapping):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    raise TypeError(f"unsupported type for diagnostics serialization: {type(obj)!r}")


def _layer_payload(layer: str, inputs: Sequence[TradePathInput]) -> dict:
    trades = tuple(inputs)
    return {
        "layer": layer,
        "trade_count": len(trades),
        "trading_dates": sorted({t.trading_date.isoformat() for t in trades}),
        "d1_d3": _jsonable(compute_mfe_mae_report(trades)),
        "d4_d6": _jsonable(compute_ts3_report(trades)),
    }


@dataclass(frozen=True)
class SplitDiagnostics:
    train_payload: dict
    validation_payload: dict


def build_split_diagnostics(*, is_train: Sequence[TradePathInput],
                            is_validation: Sequence[TradePathInput]) -> SplitDiagnostics:
    """IS-Train／IS-Validation を層ごとに独立して診断する純関数。

    各層の算出は自層の入力だけを受け取るため、他層の日付・トレードが
    ペイロードへ混入する経路は構造的に存在しない。
    """
    return SplitDiagnostics(
        train_payload=_layer_payload(LAYER_TRAIN, is_train),
        validation_payload=_layer_payload(LAYER_VALIDATION, is_validation),
    )


def _write_json_atomic(path: Path, payload: dict) -> None:
    tmp = path.with_name(path.name + ".tmp")
    text = json.dumps(payload, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def write_split_diagnostics(out_dir: Path, *, is_train: Sequence[TradePathInput],
                            is_validation: Sequence[TradePathInput]) -> tuple[Path, Path]:
    """diagnostics_is_train.json と diagnostics_is_validation.json の2ファイルだけを書く。"""
    split = build_split_diagnostics(is_train=is_train, is_validation=is_validation)
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)
    train_path = out / TRAIN_FILENAME
    val_path = out / VALIDATION_FILENAME
    _write_json_atomic(train_path, split.train_payload)
    _write_json_atomic(val_path, split.validation_payload)
    return train_path, val_path
