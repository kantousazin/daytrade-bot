"""V-2追補2: 日次中心化 luck_band + E0/E4ペア差分ロバストネス診断。

診断専用モジュール。G1合否には一切接続しない (PLAN V-2追補2)。
役割分担: DSR=多重試行補正、V-1=構造的エッジ対照、
luck_band=単一候補の検出力診断。

luck_band:
  営業日単位の集計損益 (Gross_Mid_bps・ネット損益bps) を平均0へ中心化し、
  営業日を復元抽出 (既定10,000回・シード固定で再現可能) した平均の分布から
  95%/99% 上限を出す。実績平均が 95% バンド以下なら「検出力不足警告」
  (insufficient_power=True) を出す。営業日0件では値を捏造せず
  not_evaluated を返す。

E0/E4ペア差分:
  Δt = PnL_E0,t - PnL_E4,t (営業日単位の net_pnl 合計、片側にしかない日は
  0 として和集合で揃える)。|Δt| 上位3営業日を除外した平均差の符号が
  全期間平均差と逆転 (または0化) した場合は reversal=True とし、
  OOS開封枠の配分時は「実質差なし (E4優先タイブレーク)」と機械判定する
  (verdict="no_material_difference_e4_preferred")。月別符号一致率は、
  月次 Δ 平均の符号が全期間平均差の符号と一致する月の割合。
"""

from __future__ import annotations

import random
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Mapping, Sequence

from .replay import ReplayTrade

DEFAULT_ITERATIONS = 10_000
DEFAULT_SEED = 20261209


def _q(x: float) -> Decimal:
    return Decimal(str(round(x, 6)))


@dataclass(frozen=True)
class DailyBps:
    trading_date: date
    gross_mid_bps: Decimal
    net_bps: Decimal
    net_pnl: Decimal


def daily_bps_series(trades: Sequence[ReplayTrade]) -> tuple[DailyBps, ...]:
    """トレード列を営業日単位に集計し bps 化する (分母は仲値想定元本で統一)。"""
    by_day: dict[date, list[ReplayTrade]] = {}
    for t in trades:
        for v in (t.entry_ref, t.exit_ref, t.net_pnl):
            if not isinstance(v, Decimal) or not v.is_finite():
                raise ValueError("trade values must be finite Decimal")
        by_day.setdefault(t.trading_date, []).append(t)
    out = []
    for d in sorted(by_day):
        ts = by_day[d]
        notional = sum(t.entry_ref * t.qty for t in ts)
        if notional <= 0:
            raise ValueError(f"non-positive notional on {d}")
        gross = sum((t.exit_ref - t.entry_ref) * t.qty for t in ts)
        net = sum(t.net_pnl for t in ts)
        scale = Decimal("10000")
        out.append(DailyBps(d, gross / notional * scale, net / notional * scale, net))
    return tuple(out)


@dataclass(frozen=True)
class LuckBand:
    status: str  # "evaluated" / "not_evaluated"
    days: int
    iterations: int
    gross_actual_mean_bps: Decimal | None
    net_actual_mean_bps: Decimal | None
    gross_band_95_bps: Decimal | None
    gross_band_99_bps: Decimal | None
    net_band_95_bps: Decimal | None
    net_band_99_bps: Decimal | None
    gross_insufficient_power: bool | None
    net_insufficient_power: bool | None

    def to_dict(self) -> dict:
        def s(v):
            return None if v is None else str(v)
        return {
            "status": self.status, "days": self.days,
            "iterations": self.iterations,
            "gross_actual_mean_bps": s(self.gross_actual_mean_bps),
            "net_actual_mean_bps": s(self.net_actual_mean_bps),
            "gross_band_95_bps": s(self.gross_band_95_bps),
            "gross_band_99_bps": s(self.gross_band_99_bps),
            "net_band_95_bps": s(self.net_band_95_bps),
            "net_band_99_bps": s(self.net_band_99_bps),
            "gross_insufficient_power": self.gross_insufficient_power,
            "net_insufficient_power": self.net_insufficient_power,
        }


def _band(values: list[float], iterations: int, seed: int) -> tuple[float, float, float]:
    """中心化した日次値の復元抽出平均の (95%上限, 99%上限, 実績平均)。"""
    n = len(values)
    mean = sum(values) / n
    centered = [v - mean for v in values]
    rng = random.Random(seed)
    means = []
    for _ in range(iterations):
        means.append(sum(centered[rng.randrange(n)] for _ in range(n)) / n)
    means.sort()

    def pct(p: float) -> float:
        import math
        rank = max(1, math.ceil(p * len(means)))
        return means[rank - 1]

    return pct(0.95), pct(0.99), mean


def compute_luck_band(trades: Sequence[ReplayTrade],
                      iterations: int = DEFAULT_ITERATIONS,
                      seed: int = DEFAULT_SEED) -> LuckBand:
    if isinstance(iterations, bool) or not isinstance(iterations, int) or iterations <= 0:
        raise ValueError("iterations must be a positive int")
    daily = daily_bps_series(trades)
    if not daily:
        return LuckBand("not_evaluated", 0, iterations, None, None, None, None,
                        None, None, None, None)
    g95, g99, gmean = _band([float(d.gross_mid_bps) for d in daily], iterations, seed)
    n95, n99, nmean = _band([float(d.net_bps) for d in daily], iterations, seed + 1)
    return LuckBand(
        status="evaluated", days=len(daily), iterations=iterations,
        gross_actual_mean_bps=_q(gmean), net_actual_mean_bps=_q(nmean),
        gross_band_95_bps=_q(g95), gross_band_99_bps=_q(g99),
        net_band_95_bps=_q(n95), net_band_99_bps=_q(n99),
        gross_insufficient_power=bool(gmean <= g95),
        net_insufficient_power=bool(nmean <= n95),
    )


@dataclass(frozen=True)
class PairDiffReport:
    status: str
    days: int
    mean_diff_all: Decimal | None
    mean_diff_ex_top3: Decimal | None
    sign_maintained: bool | None
    reversal: bool | None
    monthly_sign_agreement: Decimal | None  # 0..1、全体符号が0なら None
    verdict: str  # no_material_difference_e4_preferred / difference_maintained / not_evaluated

    def to_dict(self) -> dict:
        def s(v):
            return None if v is None else str(v)
        return {
            "status": self.status, "days": self.days,
            "mean_diff_all": s(self.mean_diff_all),
            "mean_diff_ex_top3": s(self.mean_diff_ex_top3),
            "sign_maintained": self.sign_maintained,
            "reversal": self.reversal,
            "monthly_sign_agreement": s(self.monthly_sign_agreement),
            "verdict": self.verdict,
        }


def _sign(v: Decimal) -> int:
    return 1 if v > 0 else (-1 if v < 0 else 0)


def _daily_net(trades: Sequence[ReplayTrade]) -> dict[date, Decimal]:
    out: dict[date, Decimal] = {}
    for t in trades:
        if not isinstance(t.net_pnl, Decimal) or not t.net_pnl.is_finite():
            raise ValueError("net_pnl must be a finite Decimal")
        out[t.trading_date] = out.get(t.trading_date, Decimal("0")) + t.net_pnl
    return out


def compute_pair_diff(trades_e0: Sequence[ReplayTrade],
                      trades_e4: Sequence[ReplayTrade]) -> PairDiffReport:
    d0, d4 = _daily_net(trades_e0), _daily_net(trades_e4)
    days = sorted(set(d0) | set(d4))
    if not days:
        return PairDiffReport("not_evaluated", 0, None, None, None, None, None,
                              "not_evaluated")
    diffs = {d: d0.get(d, Decimal("0")) - d4.get(d, Decimal("0")) for d in days}
    mean_all = sum(diffs.values()) / Decimal(len(days))
    # |Δt| 上位3営業日を除外 (同値は日付昇順で決定論的に落とす)
    drop = set(sorted(days, key=lambda d: (-abs(diffs[d]), d))[:3])
    rest = [diffs[d] for d in days if d not in drop]
    mean_ex = (sum(rest) / Decimal(len(rest))) if rest else Decimal("0")
    s_all, s_ex = _sign(mean_all), _sign(mean_ex)
    sign_maintained = bool(s_all != 0 and s_ex == s_all)
    reversal = bool(s_all != 0 and s_ex != s_all)
    monthly: dict[tuple[int, int], list[Decimal]] = {}
    for d in days:
        monthly.setdefault((d.year, d.month), []).append(diffs[d])
    if s_all == 0 or not monthly:
        agreement = None
    else:
        agree = sum(1 for vs in monthly.values()
                    if _sign(sum(vs) / Decimal(len(vs))) == s_all)
        agreement = Decimal(agree) / Decimal(len(monthly))
    verdict = ("no_material_difference_e4_preferred" if reversal
               else "difference_maintained")
    return PairDiffReport("evaluated", len(days), mean_all, mean_ex,
                          sign_maintained, reversal, agreement, verdict)
