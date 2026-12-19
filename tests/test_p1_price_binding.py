"""P-1: 名目価格フィルタの生値バインド強制 + データ切断再計算検査。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import copy
import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.pit_universe import build_roll, truncate_window_rows  # noqa: E402
from daytrade_bot.price_series import (  # noqa: E402
    AdjustedPrice, RawPrice, pmax_allows, require_raw_price,
    tick_size_for, turnover_value, unit_share_capital,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")


class TestRawBinding(unittest.TestCase):
    def test_adjusted_price_rejected_by_all_nominal_decisions(self):
        # 退行: 調整済み価格が Pmax/単元資金/呼値/売買代金へ素通りすると赤
        adj = AdjustedPrice(Decimal("500"))
        with self.assertRaises(TypeError):
            pmax_allows(adj, Decimal("1000"))
        with self.assertRaises(TypeError):
            unit_share_capital(adj)
        with self.assertRaises(TypeError):
            tick_size_for(adj)
        with self.assertRaises(TypeError):
            turnover_value(adj, 1000)
        with self.assertRaises(TypeError):
            require_raw_price(adj)

    def test_plain_number_rejected(self):
        # 退行: 型なしの素の数値が名目価格判定へ混入すると赤
        with self.assertRaises(TypeError):
            pmax_allows(Decimal("500"), Decimal("1000"))  # type: ignore[arg-type]
        with self.assertRaises(TypeError):
            require_raw_price(500)  # type: ignore[arg-type]

    def test_raw_price_decisions_and_boundary(self):
        # 退行: Pmax 境界 (close == pmax) を不許可にしたり計算がずれると赤
        raw = RawPrice(Decimal("1000"))
        self.assertTrue(pmax_allows(raw, Decimal("1000")))
        self.assertFalse(pmax_allows(raw, Decimal("999")))
        self.assertEqual(unit_share_capital(raw), Decimal("100000"))
        self.assertEqual(turnover_value(raw, 300), Decimal("300000"))
        self.assertEqual(tick_size_for(raw), Decimal("1"))

    def test_invalid_price_values_rejected(self):
        # 退行: 0/負/NaN の価格が価格型に格納できると赤
        for bad in ("0", "-1", "NaN", "Infinity"):
            with self.assertRaises(ValueError):
                RawPrice(Decimal(bad))
            with self.assertRaises(ValueError):
                AdjustedPrice(Decimal(bad))


# --- pit_universe フィクスチャ (分割銘柄を含む) ---------------------------

ASOFS = ["2025-06-26", "2025-06-27", "2025-06-30", "2025-07-01"]


def _master(code, dt):
    return {"Date": dt, "Code": code, "CoName": "X", "Mkt": "0111",
            "ProdCat": "011", "ScaleCat": "TOPIX Mid400"}


def _full_window():
    """11110 は 2025-06-30 に 2:1 分割 (生値 2000->1000、AdjC は連続 1000)。
    22220 は分割なし。Va は生値ベースで与える。"""
    window = {}
    for d in ASOFS:
        split_done = d >= "2025-06-30"
        raw1 = 1000.0 if split_done else 2000.0
        window[d] = [
            {"Date": d, "Code": "11110", "Va": 9e9, "C": raw1, "Vo": 1000,
             "AdjC": 1000.0},
            {"Date": d, "Code": "22220", "Va": 1e9, "C": 800.0, "Vo": 1000,
             "AdjC": 800.0},
        ]
    return window


def _roll(asof, window):
    masters = [_master("11110", asof), _master("22220", asof)]
    return build_roll(masters, window, asof=asof, top_n=100,
                      liquidity_days=2, warmup_days=2, warmup_lookback_days=2,
                      pmax=1500.0)


class TestPitCutRecalculation(unittest.TestCase):
    def test_cut_recalculation_matches_at_all_cut_points(self):
        # 退行: asof 以後のデータがロール結果へ漏れると切断再計算と不一致で赤
        full = _full_window()
        for asof in ASOFS[2:]:
            cut = truncate_window_rows(full, asof)
            self.assertEqual(_roll(asof, cut), _roll(asof, copy.deepcopy(cut)))

    def test_post_asof_poisoning_does_not_change_roll(self):
        # 退行: 切断前の毒入り未来行 (異常な価格/Va) が結果を変えると赤
        full = _full_window()
        asof = "2025-06-30"
        baseline = _roll(asof, truncate_window_rows(full, asof))
        poisoned = copy.deepcopy(full)
        for d in poisoned:
            if d > asof:
                for row in poisoned[d]:
                    row["C"] = 1.0
                    row["Va"] = 9e15
        self.assertEqual(_roll(asof, truncate_window_rows(poisoned, asof)), baseline)

    def test_future_window_rejected_fail_closed(self):
        # 退行: asof 以後の窓を黙って受け入れると未来参照が戻り赤
        with self.assertRaises(ValueError):
            _roll("2025-06-30", _full_window())

    def test_adjc_mutation_does_not_change_roll(self):
        # 退行: AdjC が選定/Pmax 判定へ混入すると変異で結果が変わり赤
        asof = "2025-07-01"
        cut = truncate_window_rows(_full_window(), asof)
        baseline = _roll(asof, cut)
        mutated = copy.deepcopy(cut)
        for rows in mutated.values():
            for row in rows:
                row["AdjC"] = row["AdjC"] * 7  # 調整済み系列だけ改変
        self.assertEqual(_roll(asof, mutated), baseline)

    def test_pmax_uses_raw_price_across_split(self):
        # 退行: 分割後の Pmax 判定に AdjC (連続値) を使うと判定がずれ赤。
        # 生値 1000 (分割後) は pmax=1500 以下で入る。AdjC も 1000 のため、
        # 分割前 asof=2025-06-27 (生値2000>1500 で除外) との対比で生値判定を固定する
        pre = _roll("2025-06-27", truncate_window_rows(_full_window(), "2025-06-27"))
        self.assertNotIn("1111", pre["subuniverse_pmax"])
        post = _roll("2025-06-30", truncate_window_rows(_full_window(), "2025-06-30"))
        self.assertIn("1111", post["subuniverse_pmax"])


# --- replay 切断再計算 ------------------------------------------------------

CODE = "11111"
DAYS = [date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)]


def _bar(day, hh, mm, o, h, l, c, v=100):
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def _day(day):
    bars = []
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    for i in range(15):
        ts = base + timedelta(minutes=i)
        bars.append(MinuteBar(ts=ts, open=Decimal("1000"), high=Decimal("1010"),
                              low=Decimal("990"), close=Decimal("1000"), volume=100))
    bars.append(_bar(day, 9, 15, 1015, 1025, 1012, 1020, 200))
    bars.append(_bar(day, 9, 16, 1030, 1035, 1028, 1032))
    bars.append(_bar(day, 15, 20, 1040, 1042, 1038, 1040))
    return DayInput(trading_date=day, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")})


def _run(days):
    return run_historical_replay(
        days,
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None))


class TestReplayCutRecalculation(unittest.TestCase):
    def test_prefix_runs_match_full_run(self):
        # 退行: 後日のデータが前日のトレード/イベントを変えると切断再計算で赤
        days = [_day(d) for d in DAYS]
        full = _run(days)
        self.assertEqual(len(full.trades), 3)
        for k in (1, 2, 3):
            prefix = _run(days[:k])
            kept = set(DAYS[:k])
            self.assertEqual(list(prefix.trades),
                             [t for t in full.trades if t.trading_date in kept])
            self.assertEqual(list(prefix.events),
                             [e for e in full.events if e.trading_date in kept])


if __name__ == "__main__":
    unittest.main()
