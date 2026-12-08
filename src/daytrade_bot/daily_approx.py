"""Daily-bars ORB approximation — pipeline smoke test only.

This is NOT a strict ORB backtest. ORB requires intraday (minute) bars for the
opening range; daily bars cannot reproduce it (see VERIFY.md item 4).
Approximation used here:
  - "range" = previous trading day's daily high/low (proxy for opening range)
  - breakout: today's high and close both above previous day's high, and
    today's volume >= volume_multiplier x trailing volume_window-day average
  - entry reference = previous day high, exit reference = today's close
    (same-day round trip assumption; fill timing is not modelled)
  - stop reference = entry - previous range width * stop_fraction
    (recorded for reference; evaluate_trades does not simulate stop execution)
  - long only (CASH_ONLY). Downside breaks are never used for shorts.

Purpose: verify cache load -> signal generation -> backtester aggregation ->
result output flows end to end. The numbers carry no strategy-evaluation
meaning and must not be used for the G1 gate.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path

from .backtester import TradeInput, evaluate_trades


@dataclass(frozen=True)
class DailyApproxParams:
    volume_window: int = 15
    volume_multiplier: Decimal = Decimal("1.5")
    stop_fraction: Decimal = Decimal("0.5")


def check_no_same_day_reentry(trades: list[dict]) -> None:
    """C-1 assumption check: at most one trade per symbol per day.

    A cash buy->sell->buy round trip in the same symbol on the same day is
    rejected by the broker unless separate cash is available (Mitsubishi UFJ
    eSmart official trading rules, section 12). This bot forbids same-day
    re-entry by design, so trade lists violating it are an error here too.
    """
    seen: set[tuple[str, str]] = set()
    for t in trades:
        key = (t["code"], t["date"])
        if key in seen:
            raise ValueError(f"same-day re-entry violates C-1 assumption: {key}")
        seen.add(key)


def approx_trades_for_symbol(code: str, rows: list[dict],
                             params: DailyApproxParams = DailyApproxParams(),
                             qty: int = 100) -> list[dict]:
    """Build approximate trades from one symbol's J-Quants daily rows."""
    rows = sorted(rows, key=lambda r: r["Date"])
    trades: list[dict] = []
    for i in range(1, len(rows)):
        prev, cur = rows[i - 1], rows[i]
        if None in (prev.get("AdjH"), prev.get("AdjL"), cur.get("AdjH"), cur.get("AdjC"), cur.get("Vo")):
            continue
        prev_vols = [float(r["Vo"]) for r in rows[max(0, i - params.volume_window):i]
                     if r.get("Vo") is not None]
        if len(prev_vols) < params.volume_window:
            continue
        avg_vol = sum(prev_vols) / len(prev_vols)
        if avg_vol <= 0:
            continue
        breakout = (Decimal(str(cur["AdjH"])) > Decimal(str(prev["AdjH"]))
                    and Decimal(str(cur["AdjC"])) > Decimal(str(prev["AdjH"])))
        volume_ok = Decimal(str(cur["Vo"])) >= Decimal(str(avg_vol)) * params.volume_multiplier
        if not (breakout and volume_ok):
            continue
        entry_ref = Decimal(str(prev["AdjH"]))
        range_width = Decimal(str(prev["AdjH"])) - Decimal(str(prev["AdjL"]))
        trades.append({
            "code": code,
            "date": cur["Date"],
            "side": "buy",
            "qty": qty,
            "entry_ref": entry_ref,
            "exit_ref": Decimal(str(cur["AdjC"])),
            "stop_ref": entry_ref - range_width * params.stop_fraction,
        })
    check_no_same_day_reentry(trades)
    return trades


def load_cached_bars(cache_dir: Path, code5: str) -> list[dict]:
    path = cache_dir / f"{code5}.json"
    return json.loads(path.read_text(encoding="utf-8"))


def run_daily_approx(root: Path, qty: int = 100) -> dict:
    """Run the approximation over all cached universe symbols."""
    cache_dir = root / "data" / "cache" / "daily"
    universe = json.loads((root / "data" / "universe.json").read_text(encoding="utf-8"))
    params = DailyApproxParams()
    all_trades: list[dict] = []
    per_symbol: dict[str, int] = {}
    for item in universe["selected"]:
        code5 = item["code"]
        rows = load_cached_bars(cache_dir, code5)
        trades = approx_trades_for_symbol(code5, rows, params=params, qty=qty)
        per_symbol[code5] = len(trades)
        all_trades.extend(trades)
    all_trades.sort(key=lambda t: (t["date"], t["code"]))
    inputs = [TradeInput(side=t["side"], qty=t["qty"],
                         entry_ref=t["entry_ref"], exit_ref=t["exit_ref"])
              for t in all_trades]
    result = evaluate_trades(inputs)
    return {
        "kind": "daily approximation for pipeline smoke test only",
        "approximation_notice": (
            "ORBは分足前提の戦略であり、これは日足による近似検証である。"
            "レンジ=前日日足、エントリー=前日高値水準、エグジット=当日終値という代用定義で、"
            "寄付き後の値動き・約定タイミング・ストップ執行は再現していない。"
            "成績数値に戦略評価 (G1判定) の意味はない。"
        ),
        "params": {"volume_window": params.volume_window,
                   "volume_multiplier": str(params.volume_multiplier),
                   "stop_fraction": str(params.stop_fraction), "qty": qty},
        "symbols": len(per_symbol),
        "trades_total": result.n_trades,
        "trades_per_symbol": per_symbol,
        "gross_pnl_yen": str(result.gross_pnl),
        "total_cost_yen": str(result.total_cost),
        "net_pnl_yen": str(result.net_pnl),
        "profit_factor": (str(result.profit_factor) if result.profit_factor is not None else None),
        "max_drawdown_yen": str(result.max_drawdown),
        "c1_assumption": "no same-day re-entry in the same symbol (checked by check_no_same_day_reentry)",
    }
