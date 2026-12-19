"""Watchdog 常駐ループの周期駆動。

1周期配線 (watchdog_cycle) を、判定側 WatchdogConfig の
poll_interval_seconds ちょうどの周期で繰り返すだけの層。間隔の既定値や
別設定は持たないので、Watchdog が結果に明示する検知遅延上限
(= poll_interval_seconds <= 30秒) と実駆動周期が食い違わない。周期内の
処理時間は sleep から差し引き、処理自体が周期を超えたら上限を守れた
ことにせず例外で止める。

壁時計・sleep・停止要求はすべて呼び出し側注入 (本モジュールは time を
import しない)。実観測の取得・ネットワーク・発注経路は持たない。欠落・
破損・古い観測の fail-closed 例外は握り潰さずそのまま伝播するので、
「観測が来ないまま健全として回り続ける」状態にはならない。停止は
周期の前後で確認し、停止要求後は追加の周期も sleep も行わない。
結果は無制限に溜めず件数だけを返す (個別結果は on_outcome で受け取る)。
標準ライブラリのみ。
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime

from .watchdog_cycle import STATUS_EVALUATED, WatchdogCycle

STOP_REQUESTED = "stop_requested"
STOP_MAX_CYCLES = "max_cycles"


class WatchdogLoopError(ValueError):
    """周期超過・時計逆行・不正な駆動引数。健全扱いにせず止める。"""


@dataclass(frozen=True)
class WatchdogLoopSummary:
    cycles: int
    evaluated: int
    skipped_duplicate: int
    stop_reason: str


def _aware(value) -> datetime:
    if (not isinstance(value, datetime) or value.tzinfo is None
            or value.tzinfo.utcoffset(value) is None):
        raise WatchdogLoopError("clock must return a timezone-aware datetime")
    return value


def run_watchdog_loop(cycle, *, clock, sleep, should_stop,
                      max_age_seconds, max_cycles=None,
                      on_outcome=None) -> WatchdogLoopSummary:
    if not isinstance(cycle, WatchdogCycle):
        raise WatchdogLoopError("cycle must be WatchdogCycle")
    for name, fn in (("clock", clock), ("sleep", sleep),
                     ("should_stop", should_stop)):
        if not callable(fn):
            raise WatchdogLoopError(f"{name} must be callable")
    if on_outcome is not None and not callable(on_outcome):
        raise WatchdogLoopError("on_outcome must be callable or None")
    if (isinstance(max_age_seconds, bool)
            or not isinstance(max_age_seconds, (int, float))
            or not math.isfinite(max_age_seconds) or max_age_seconds <= 0):
        raise WatchdogLoopError("max_age_seconds must be positive and finite")
    if max_cycles is not None and (isinstance(max_cycles, bool)
                                   or not isinstance(max_cycles, int)
                                   or max_cycles <= 0):
        raise WatchdogLoopError("max_cycles must be a positive int or None")

    interval = cycle.poll_interval_seconds
    cycles = evaluated = skipped = 0
    previous = None

    def read_clock() -> datetime:
        nonlocal previous
        now = _aware(clock())
        if previous is not None and now < previous:
            raise WatchdogLoopError("clock went backwards")
        previous = now
        return now

    while True:
        if should_stop():
            return WatchdogLoopSummary(cycles, evaluated, skipped, STOP_REQUESTED)
        started = read_clock()
        outcome = cycle.run_once(now=started, max_age_seconds=max_age_seconds)
        cycles += 1
        if outcome.status == STATUS_EVALUATED:
            evaluated += 1
        else:
            skipped += 1
        if on_outcome is not None:
            on_outcome(outcome)
        elapsed = (read_clock() - started).total_seconds()
        if elapsed > interval:
            raise WatchdogLoopError(
                f"cycle took {elapsed}s > poll interval {interval}s; "
                "detection latency bound no longer holds")
        if max_cycles is not None and cycles >= max_cycles:
            return WatchdogLoopSummary(cycles, evaluated, skipped, STOP_MAX_CYCLES)
        if should_stop():
            return WatchdogLoopSummary(cycles, evaluated, skipped, STOP_REQUESTED)
        sleep(interval - elapsed)
