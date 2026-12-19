"""Watchdog ファイル受け渡しの1周期配線。

観測ファイル→鮮度確認→既存 Watchdog 評価→結果ファイル、だけを繋ぐ。
常駐化・壁時計・sleep・ネットワーク・実観測・発注経路は持たず、now と
max_age_seconds は呼び出し側明示必須（本番既定値なし）。欠落・破損・
古い観測は handoff 層の fail-closed 例外をそのまま伝播し、結果は公開
しない。キルスイッチ理由コードの発明もしない（作動は Watchdog のみ）。

処理済み sequence は既存の有効な結果ファイルから復元するので、再起動
しても同一観測を再評価・再公開しない。破損した結果ファイルは「未処理」
と読まず例外で止める。標準ライブラリのみ。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from .watchdog import Watchdog, WatchdogResult
from .watchdog_handoff import (
    WatchdogHandoffError, publish_result, read_observation, read_result,
    require_fresh)

STATUS_EVALUATED = "evaluated"
STATUS_SKIPPED_DUPLICATE = "skipped_duplicate"


@dataclass(frozen=True)
class WatchdogCycleOutcome:
    status: str
    sequence: int
    result: WatchdogResult | None  # skipped の時は None（再評価していない）


class WatchdogCycle:
    def __init__(self, watchdog: Watchdog, observation_path, result_path) -> None:
        if not isinstance(watchdog, Watchdog):
            raise WatchdogHandoffError("watchdog must be Watchdog")
        for name, value in (("observation_path", observation_path),
                            ("result_path", result_path)):
            if not isinstance(value, (str, Path)) or not str(value):
                raise WatchdogHandoffError(f"{name} must be a non-empty str or Path")
        self._obs, self._res = Path(observation_path), Path(result_path)
        if self._obs.resolve() == self._res.resolve():
            raise WatchdogHandoffError("observation and result paths must differ")
        self._watchdog = watchdog
        # 既存結果があれば処理済み sequence を復元。破損は read_result が止める。
        self._last: int | None = read_result(self._res).sequence if self._res.exists() else None

    @property
    def last_sequence(self) -> int | None:
        return self._last

    @property
    def poll_interval_seconds(self) -> float:
        # 常駐駆動が別途の間隔を持たないよう、判定側の設定をそのまま公開する。
        return self._watchdog.config.poll_interval_seconds

    def run_once(self, *, now: datetime, max_age_seconds: float) -> WatchdogCycleOutcome:
        env = require_fresh(read_observation(self._obs), now=now,
                            max_age_seconds=max_age_seconds)
        if self._last is not None and env.sequence <= self._last:
            return WatchdogCycleOutcome(STATUS_SKIPPED_DUPLICATE, env.sequence, None)
        result = self._watchdog.evaluate(env.observation)
        publish_result(self._res, env.sequence, result)
        self._last = env.sequence
        return WatchdogCycleOutcome(STATUS_EVALUATED, env.sequence, result)
