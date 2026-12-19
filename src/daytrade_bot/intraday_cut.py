"""P-1追補: 日内分足時刻でのデータ切断再計算検査 + ゴールデン一致検査.

P-1 (日次境界の切断再計算) の日内版。任意の営業日内時刻 t (壁時計の確認時刻、
例 09:30 / 10:30 / 13:30) で入力を物理切断して再実行した際、t までに確定した
出力 (約定完了トレードと時刻付きイベント) が通期実行と完全一致することを検証
する。一致しない場合は、t より後のバーや当日日足確定値を参照する未来参照
(先読み) が混入している証拠であり、CutConsistencyError で即時停止する。

時刻の規約:
- バーの ts は開始時刻であり、そのバーの終値が確定するのは ts + 1分。
  cutoff は壁時計の確認時刻なので、残すバーは ts < cutoff のもの
  (ts + 1分 <= cutoff と等価)。
- 出力の「t までに確定」は trade.exit_time < cutoff、
  event.at is not None and event.at < cutoff で定義する。
  rejected_counts は時刻情報を持たないため切断比較の対象外とする
  (件数の内訳はゴールデンダイジェスト側で固定する)。
- 切断実行では t 時点で未決済の建玉が日跨ぎ異常等として現れるが、それらは
  at=None または at >= cutoff の出力になるため比較対象から構造的に外れる。

ゴールデン一致検査:
replay.py / 戦略プラグインの改修時に、改修前出力の golden_digest をテストへ
固定しておくことで、意図しない挙動変化を完全一致で検出する回帰要件とする。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from typing import Callable, Iterable, Sequence

from .replay import DayInput, ReplayEvent, ReplayResult, ReplayTrade

Runner = Callable[[Sequence[DayInput]], ReplayResult]


class CutConsistencyError(AssertionError):
    """日内切断再計算で <=t 出力が通期実行と一致しなかった (未来参照の疑い)。"""


def _validate_cutoff(day: DayInput, cutoff: datetime) -> None:
    if cutoff.tzinfo is None or cutoff.tzinfo.utcoffset(cutoff) is None:
        raise ValueError("cutoff must be timezone-aware")
    if cutoff.date() != day.trading_date:
        raise ValueError(
            f"cutoff date {cutoff.date()} != trading_date {day.trading_date}")


def truncate_day_at(day: DayInput, cutoff: datetime) -> DayInput:
    """1営業日のバーを cutoff (壁時計確認時刻) で物理切断する。

    prev_closes (前営業日終値) と topix500_codes (当日時点構成) は
    cutoff 時点で既知の情報のため変更しない。当日終値のような
    cutoff 以後にしか確定しない値は DayInput に存在しない (構造的保証)。
    """
    _validate_cutoff(day, cutoff)
    bars = {
        code: tuple(b for b in seq if b.ts < cutoff)
        for code, seq in day.bars_by_code.items()
    }
    return DayInput(trading_date=day.trading_date, bars_by_code=bars,
                    prev_closes=day.prev_closes,
                    topix500_codes=day.topix500_codes)


def truncate_days_at(days: Iterable[DayInput],
                     cutoff: datetime) -> list[DayInput]:
    """cutoff 日を日内切断し、それより後の営業日を除外する。"""
    out: list[DayInput] = []
    for day in days:
        if day.trading_date < cutoff.date():
            out.append(day)
        elif day.trading_date == cutoff.date():
            out.append(truncate_day_at(day, cutoff))
        # cutoff より後の日は物理的に除外する
    return out


def outputs_up_to(result: ReplayResult,
                  cutoff: datetime) -> tuple[tuple[ReplayTrade, ...],
                                             tuple[ReplayEvent, ...]]:
    """result から cutoff までに確定した出力だけを取り出す。"""
    trades = tuple(t for t in result.trades if t.exit_time < cutoff)
    events = tuple(e for e in result.events
                   if e.at is not None and e.at < cutoff)
    return trades, events


def assert_cut_consistency(days: Sequence[DayInput], cutoff: datetime,
                           runner: Runner) -> None:
    """通期実行と日内切断実行の <=cutoff 出力が完全一致することを検証する。

    runner は days を受けて ReplayResult を返す呼び出し可能オブジェクトで、
    検査対象のエンジン/特徴量パイプラインを差し替え可能にする
    (当日終値を参照するダミー特徴量の混入検出テスト等に使う)。
    不一致時は CutConsistencyError を送出する (パイプライン即時異常停止)。
    """
    days = list(days)
    full = runner(days)
    cut = runner(truncate_days_at(days, cutoff))
    full_out = outputs_up_to(full, cutoff)
    cut_out = outputs_up_to(cut, cutoff)
    if full_out != cut_out:
        raise CutConsistencyError(
            f"intraday cut mismatch at {cutoff.isoformat()}: "
            f"full trades={len(full_out[0])} events={len(full_out[1])} vs "
            f"cut trades={len(cut_out[0])} events={len(cut_out[1])}")


def golden_digest(result: ReplayResult) -> str:
    """ReplayResult 全体の正規化ダイジェスト (ゴールデン一致検査用)。

    フィールド順・Decimal 表記を正規化した JSON の sha256。
    改修前後でこの値が変われば挙動変化があったことを意味する。
    """
    def dec(v) -> str:
        return str(v) if v is not None else None

    payload = {
        "trades": [
            [t.code, t.trading_date.isoformat(), t.qty,
             t.entry_time.isoformat(), t.exit_time.isoformat(),
             dec(t.entry_ref), dec(t.exit_ref), dec(t.entry_exec_price),
             dec(t.exit_exec_price), dec(t.net_pnl),
             t.exit_reason.value, t.ambiguity.value]
            for t in result.trades
        ],
        "events": [
            [e.kind, e.trading_date.isoformat(), e.code,
             e.at.isoformat() if e.at is not None else None]
            for e in result.events
        ],
        "rejected_counts": sorted(result.rejected_counts.items()),
        "subuniverse_shortage_days": [d.isoformat()
                                      for d in result.subuniverse_shortage_days],
        "eod_leak_days": [d.isoformat() for d in result.eod_leak_days],
        "ambiguous_ratio": dec(result.ambiguous_ratio),
        "net_profit": dec(result.net_profit),
        "profit_factor": dec(result.profit_factor),
        "max_drawdown": dec(result.max_drawdown),
    }
    blob = json.dumps(payload, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()
