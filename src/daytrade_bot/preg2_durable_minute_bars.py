"""Pre-G2: 分足ビルダーの確定バーを報告前にジャーナルへ永続化する配線（フェーズ1）。

RealtimeMinuteBuilder.advance() が確定したバーを、呼び出し側へ返す前に
RealtimeBarJournal へ記録する。記録が曖昧に失敗しても（書いた後に
fsync 等で例外になった場合も含む）バーを失わず、二重記録もしない。

- flush() は毎回ジャーナルを読み直し、ビルダーの確定バーのうち未記録の
  ものだけを確定順に1回の record_finalized で書く。前回の記録が
  書き込み後に例外で終わっていても、次の flush() で記録済みと認識する。
  記録例外はそのまま伝播し、内部で再試行しない。
- advance(now) は先に未記録の確定バーを flush() し、それが失敗すれば
  ウォーターマークを進めない（未記録のまま後続バーを確定させない）。
  その後ビルダーを進め、新規確定バーを記録できた時だけ返す。記録に
  失敗した新規確定バーはビルダーに残るため、後の flush() で回収できる。
- 構築時と毎回の同期時に、ジャーナル上の全バーがビルダーの確定バー
  （同一の銘柄・開始時刻）と完全一致することを検証し、不一致は
  ValueError で fail-closed にする。

限界: 本モジュールはプロセス再起動後のビルダー状態を復元しない。
ウォーターマーク・未確定バー・銘柄ごとの直前累積出来高はジャーナルに
無いため、与えられたビルダーが確定していないバーを含むジャーナル
（例: 再起動後の新しいビルダー＋当日の既存ジャーナル）は再開せず拒否する。
単一プロセスからの書き込みを前提とする（読み直しと追記は同一ロック内
ではない）。板の異常判定・シグナル・戦略・ポーリング・発注には触れない。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
"""
from __future__ import annotations

from datetime import datetime
from typing import Set, Tuple

from .preg2_minute_builder import (
    BoardObservation, IngestResult, MinuteBar, RealtimeMinuteBuilder,
)
from .preg2_realtime_bar_journal import RealtimeBarJournal


class DurableMinuteBars:
    """ビルダー1つとジャーナル1つ（同一営業日）を束ねる。"""

    def __init__(self, builder: RealtimeMinuteBuilder,
                 journal: RealtimeBarJournal) -> None:
        if not isinstance(builder, RealtimeMinuteBuilder):
            raise ValueError("builder must be a RealtimeMinuteBuilder")
        if not isinstance(journal, RealtimeBarJournal):
            raise ValueError("journal must be a RealtimeBarJournal")
        if builder.trade_date != journal.business_date:
            raise ValueError("builder trade_date and journal business_date differ")
        self._builder, self._journal = builder, journal
        self._recorded_keys()  # 書き込まずに互換性だけ検証する

    def _recorded_keys(self) -> Set[Tuple[str, datetime]]:
        finalized = {(b.code, b.start): b for b in self._builder.finalized_bars}
        keys = set()
        for bar in self._journal.bars():
            key = (bar.code, bar.start)
            mine = finalized.get(key)
            if mine is None:
                raise ValueError("journal holds a bar this builder never finalized")
            if mine != bar:
                raise ValueError("journaled bar differs from the builder's finalized bar")
            keys.add(key)
        return keys

    def ingest(self, observation: BoardObservation) -> IngestResult:
        return self._builder.ingest(observation)

    def flush(self) -> Tuple[MinuteBar, ...]:
        """未記録の確定バーを記録し、今回記録したバーを返す。"""
        recorded = self._recorded_keys()
        missing = tuple(b for b in self._builder.finalized_bars
                        if (b.code, b.start) not in recorded)
        if missing:
            self._journal.record_finalized(missing)
        return missing

    def advance(self, now: datetime) -> Tuple[MinuteBar, ...]:
        """未記録分を先に記録してから進め、新規確定バーを記録後に返す。"""
        self.flush()
        bars = self._builder.advance(now)
        self.flush()
        return bars
