"""V-1 — Stage2対照ゲート: 時点未ブレイク銘柄置換による対照テスト (フェーズ0).

出典: PLAN.md V-1 (2026-12-07 日次自己改善・ripbacktest ORB対照の現物ロング変換)。

規約:
  - 実トレード (営業日 t・発火時刻 τ・銘柄 i) ごとに、τ 時点で当日 OR 高値を
    まだ上抜けていない銘柄群から無作為に置換先を選ぶ。同時刻 (同日・同一 τ) の
    複数発火は非復元抽出とし、同一対照反復内で置換先が重複しない。
  - ここで τ は実トレードの entry_time (約定バーの時刻) とする。適格性判定に
    使うのは τ より前のバーだけであり、τ 以後の情報は適格性に一切影響しない
    (先読み防止)。OR (寄付きレンジ) は strategy_orb.opening_range の定義どおり
    [09:00, 09:00+range_minutes) の実在バーのみから算出する。
  - 置換先のエントリー参照価格は τ バーの open (実戦略の約定バー open と同一
    規約)。ストップはエントリー価格基準で、置換先自身の OR 幅に実戦略と同一の
    stop_fraction を掛けた距離とする。数量は実トレードと同一 (サイズ同一)。
  - エグジットは実トレードの exit_time を強制決済時刻として同一に適用する:
    それ以前のバーでストップに触れたらストップ決済 (寄りでストップ以下なら
    その open でギャップ決済)、到達しなければ exit_time 以後の最初の実在バー
    の open で決済し、存在しなければ最終バーの close で決済する。
  - 統計量は Gross_Mid_bps (stage_diagnostics と同一分母規約: 仲値想定元本で
    割った仲値損益 bps) を反復ごとに全対照トレードで集計したもの。
  - 合格条件: 実戦略の Gross_Mid_bps が対照分布の95パーセンタイルを超え、
    かつ片側 p̂ = P(対照 >= 実績) <= 0.05。対照トレードが1件も作れない反復は
    分布から除外し、有効反復が0なら not_evaluated として値を捏造しない。
  - 対照反復は DSR 試行回数に計上しない (trial_ledger の control_repeat は
    常に非計上であることが K-1 で固定済み。本モジュールは台帳へ書かない)。

現物限定・ブラックリストには触れない。実口座接続・実発注のコードは含まない。
"""
from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Mapping, Sequence

from .replay import DayInput, ReplayTrade
from .stage_diagnostics import compute_stage_diagnostics
from .strategy_orb import MinuteBar, OrbParams, opening_range

DEFAULT_ITERATIONS = 1000


@dataclass(frozen=True)
class ControlPick:
    trading_date: str
    tau: str
    real_code: str
    control_code: str


@dataclass(frozen=True)
class ControlTrade:
    """対照トレード (Gross_Mid 集計に必要な参照価格だけを持つ)。"""
    code: str
    entry_ref: Decimal
    exit_ref: Decimal
    qty: int


def _sorted_bars(day: DayInput, code: str) -> tuple[MinuteBar, ...]:
    return tuple(sorted(day.bars_by_code.get(code, ()), key=lambda b: b.ts))


def eligible_replacements(day: DayInput, real: ReplayTrade,
                          params: OrbParams) -> tuple[str, ...]:
    """τ 時点で OR 高値未上抜けの置換候補 (実銘柄自身は除く・コード昇順).

    判定に使う情報は τ より前のバーと OR 窓内のバーだけ (先読み防止)。
    OR が成立しない銘柄 (実在バー不足) は候補にしない (fail-closed)。
    """
    tau = real.entry_time
    out: list[str] = []
    for code in sorted(day.bars_by_code):
        if code == real.code:
            continue
        bars = _sorted_bars(day, code)
        rng = opening_range(list(bars), params)
        if rng is None:
            continue
        or_high, _or_low, _avg = rng
        from datetime import timedelta
        window_end = bars[0].ts.replace(hour=9, minute=0, second=0, microsecond=0) + timedelta(minutes=params.range_minutes)
        # レンジ窓以降・τ より前に終値で OR 高値を上抜けていたら既ブレイク
        broke = any(window_end <= b.ts < tau and b.close > or_high for b in bars)
        if broke:
            continue
        # τ バー (約定バー) が存在しなければエントリーできない
        if not any(b.ts == tau for b in bars):
            continue
        out.append(code)
    return tuple(out)


def simulate_control_trade(day: DayInput, real: ReplayTrade, control_code: str,
                           params: OrbParams) -> ControlTrade | None:
    """置換先銘柄で対照トレードを模擬する。模擬不能なら None。"""
    bars = _sorted_bars(day, control_code)
    rng = opening_range(list(bars), params)
    if rng is None:
        return None
    or_high, or_low, _avg = rng
    or_width = or_high - or_low
    if or_width <= 0:
        return None
    tau = real.entry_time
    entry_bar = next((b for b in bars if b.ts == tau), None)
    if entry_bar is None:
        return None
    entry_ref = entry_bar.open
    stop = entry_ref - params.stop_fraction * or_width
    exit_ref: Decimal | None = None
    for b in bars:
        if b.ts < tau:
            continue
        if b.ts >= real.exit_time:
            # 強制決済バー: open で決済 (open がストップ以下でも open が約定価格)
            exit_ref = b.open
            break
        if b.open <= stop:
            exit_ref = b.open
            break
        if b.low <= stop:
            exit_ref = stop
            break
    if exit_ref is None:
        if not bars:
            return None
        exit_ref = bars[-1].close
    return ControlTrade(code=control_code, entry_ref=entry_ref,
                        exit_ref=exit_ref, qty=real.qty)


def _gross_mid_bps(trades: Sequence[ControlTrade]) -> Decimal | None:
    if not trades:
        return None
    notional = sum((t.entry_ref * t.qty for t in trades), Decimal("0"))
    if notional <= 0:
        return None
    gross = sum(((t.exit_ref - t.entry_ref) * t.qty for t in trades), Decimal("0"))
    return gross / notional * Decimal("10000")


@dataclass(frozen=True)
class ControlReport:
    status: str                      # "evaluated" | "not_evaluated"
    passed: bool | None              # not_evaluated のとき None (捏造しない)
    actual_gross_mid_bps: Decimal | None
    percentile95_bps: Decimal | None
    p_hat: Decimal | None
    iterations_requested: int
    iterations_valid: int
    distribution: tuple[Decimal, ...]          # 有効反復の Gross_Mid_bps (反復順)
    picks: tuple[tuple[ControlPick, ...], ...]  # 反復ごとの置換 (有効反復のみ)

    def to_dict(self) -> dict:
        def s(v):
            return None if v is None else str(v)
        return {
            "status": self.status,
            "passed": self.passed,
            "actual_gross_mid_bps": s(self.actual_gross_mid_bps),
            "percentile95_bps": s(self.percentile95_bps),
            "p_hat": s(self.p_hat),
            "iterations_requested": self.iterations_requested,
            "iterations_valid": self.iterations_valid,
        }


def run_control_test(days: Sequence[DayInput], real_trades: Sequence[ReplayTrade],
                     params: OrbParams, *, iterations: int = DEFAULT_ITERATIONS,
                     seed: int = 12345) -> ControlReport:
    """Stage2対照ゲートを実行する (固定シードで完全再現可能)。"""
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations <= 0:
        raise ValueError("iterations must be a positive int")
    if not real_trades:
        return ControlReport("not_evaluated", None, None, None, None,
                             iterations, 0, (), ())
    day_by_date = {}
    for d in days:
        if d.trading_date in day_by_date:
            raise ValueError(f"duplicate DayInput for {d.trading_date}")
        day_by_date[d.trading_date] = d
    # 実績 Gross_Mid_bps は stage_diagnostics と同一規約で算出する
    actual = compute_stage_diagnostics(real_trades).gross_mid_bps
    if actual is None:
        return ControlReport("not_evaluated", None, None, None, None,
                             iterations, 0, (), ())

    # 適格性は反復に依らない (τ 以前の情報だけで決まる) ため事前に固定する
    eligible_by_key: dict[tuple[str, str, str], tuple[str, ...]] = {}
    for t in real_trades:
        day = day_by_date.get(t.trading_date)
        if day is None:
            raise ValueError(f"no DayInput for trade date {t.trading_date}")
        key = (t.trading_date.isoformat(), t.entry_time.isoformat(), t.code)
        eligible_by_key[key] = eligible_replacements(day, t, params)

    rng = random.Random(seed)
    distribution: list[Decimal] = []
    all_picks: list[tuple[ControlPick, ...]] = []
    # 同時刻グループ (同日・同一τ) は非復元抽出の単位
    groups: dict[tuple[str, str], list[ReplayTrade]] = {}
    for t in real_trades:
        groups.setdefault((t.trading_date.isoformat(), t.entry_time.isoformat()), []).append(t)

    for _ in range(iterations):
        used_by_group: dict[tuple[str, str], set[str]] = {}
        control_trades: list[ControlTrade] = []
        picks: list[ControlPick] = []
        for t in real_trades:
            gkey = (t.trading_date.isoformat(), t.entry_time.isoformat())
            used = used_by_group.setdefault(gkey, set())
            key = (t.trading_date.isoformat(), t.entry_time.isoformat(), t.code)
            pool = [c for c in eligible_by_key[key] if c not in used]
            if not pool:
                continue
            choice = rng.choice(pool)
            used.add(choice)
            ct = simulate_control_trade(day_by_date[t.trading_date], t, choice, params)
            if ct is None:
                continue
            control_trades.append(ct)
            picks.append(ControlPick(t.trading_date.isoformat(),
                                     t.entry_time.isoformat(), t.code, choice))
        value = _gross_mid_bps(control_trades)
        if value is None:
            continue
        distribution.append(value)
        all_picks.append(tuple(picks))

    if not distribution:
        return ControlReport("not_evaluated", None, actual, None, None,
                             iterations, 0, (), ())
    ordered = sorted(distribution)
    # 95パーセンタイル (nearest-rank)
    rank = (95 * len(ordered) + 99) // 100  # ceil(0.95*n), 1-indexed
    p95 = ordered[min(rank, len(ordered)) - 1]
    ge = sum(1 for v in distribution if v >= actual)
    p_hat = Decimal(ge) / Decimal(len(distribution))
    passed = bool(actual > p95 and p_hat <= Decimal("0.05"))
    return ControlReport("evaluated", passed, actual, p95, p_hat,
                         iterations, len(distribution),
                         tuple(distribution), tuple(all_picks))
