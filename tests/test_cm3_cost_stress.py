"""CM-3 (M3ストレスモデル＋Stage2安定性ゲート／ミニマックス選抜) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.backtester import CostModel  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.cost_stress import (  # noqa: E402
    M3TradeMeta, compute_m3_breakdown, evaluate_cost_stability,
    evaluate_candidate_costs, m3_leg_cost, m3_tail_surcharge,
    m3_time_surcharge, reprice_trade, time_band_label,
)
from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)


def trade(entry_ref: str = "1000", exit_ref: str = "1030", *,
          entry_t: time = time(10, 0), exit_t: time = time(15, 20),
          reason: ExitReason = ExitReason.FORCE_CLOSE_1520) -> ReplayTrade:
    return ReplayTrade(
        code="11111", trading_date=DAY1, qty=100,
        entry_time=datetime.combine(DAY1, entry_t, tzinfo=JST),
        exit_time=datetime.combine(DAY1, exit_t, tzinfo=JST),
        entry_ref=Decimal(entry_ref), exit_ref=Decimal(exit_ref),
        entry_exec_price=Decimal(entry_ref), exit_exec_price=Decimal(exit_ref),
        net_pnl=Decimal("0"), exit_reason=reason, ambiguity=AmbiguityFlag.NONE)


def meta(range_bps: str = "10", topix: bool = False) -> M3TradeMeta:
    return M3TradeMeta(signal_bar_range_bps=Decimal(range_bps), is_topix500=topix)


class TestTimeBand(unittest.TestCase):
    def test_band_boundaries_start_inclusive_end_exclusive(self):
        # 退行: 帯境界 (09:15/11:30/15:30) の扱いがずれると赤
        self.assertEqual(time_band_label(time(9, 0)), "band:0915_open")
        self.assertEqual(time_band_label(time(9, 14)), "band:0915_open")
        self.assertIsNone(time_band_label(time(9, 15)))
        self.assertEqual(time_band_label(time(11, 15)), "band:1130_morning_close")
        self.assertIsNone(time_band_label(time(11, 30)))
        self.assertEqual(time_band_label(time(15, 15)), "band:1530_close")
        self.assertIsNone(time_band_label(time(15, 30)))
        self.assertIsNone(time_band_label(time(10, 0)))

    def test_time_surcharge_is_2p5bps_inside_band_only(self):
        # 退行: 時刻加算が帯外にも付く／率が変わると赤
        self.assertEqual(m3_time_surcharge(Decimal("1000"), time(9, 5)), Decimal("0.25"))
        self.assertEqual(m3_time_surcharge(Decimal("1000"), time(10, 0)), Decimal("0"))


class TestTailSurcharge(unittest.TestCase):
    def test_tail_is_max_2tick_or_5bps(self):
        # 退行: 裾加算が max(2tick, 5bps) でなくなると赤 (1000円・その他: tick=1円→2円 > 0.5円)
        self.assertEqual(m3_tail_surcharge(Decimal("1000")), Decimal("2"))
        # TOPIX500 の 1000円は tick=0.1円→0.2円 < 0.5円 なのでフロアが支配
        self.assertEqual(m3_tail_surcharge(Decimal("1000"), is_topix500=True), Decimal("0.5"))


class TestReprice(unittest.TestCase):
    def test_m1_reprice_matches_cost_model(self):
        # 退行: M1 再価格付けが CostModel.one_way_cost と乖離すると赤
        t = trade()
        r = reprice_trade(t, meta(), "M1")
        cm = CostModel()
        expected_net = ((Decimal("1030") - cm.one_way_cost(Decimal("1030")))
                        - (Decimal("1000") + cm.one_way_cost(Decimal("1000")))) * 100
        self.assertEqual(r.net_pnl, expected_net)

    def test_m2_doubles_m1_costs(self):
        # 退行: M2 が M1×2 でなくなると赤
        t = trade()
        m1 = reprice_trade(t, meta(), "M1")
        m2 = reprice_trade(t, meta(), "M2")
        gross = (t.exit_ref - t.entry_ref) * t.qty
        self.assertEqual(gross - m2.net_pnl, (gross - m1.net_pnl) * 2)

    def test_m3_adds_band_and_tail_surcharges(self):
        # 退行: M3 が帯内エントリー／急伸／ストップ決済に加算しなくなると赤
        base = CostModel()
        leg = m3_leg_cost(base, Decimal("1000"), at=time(9, 5), tail=True)
        self.assertEqual(leg, base.one_way_cost(Decimal("1000")) + Decimal("0.25") + Decimal("2"))
        calm = trade(entry_t=time(10, 0), exit_t=time(13, 0))
        surge = trade(entry_t=time(9, 5), exit_t=time(13, 0), reason=ExitReason.STOP_LOSS)
        m1_net = reprice_trade(calm, meta(), "M1").net_pnl
        m3_calm = reprice_trade(calm, meta(), "M3").net_pnl
        m3_surge = reprice_trade(surge, meta("60"), "M3").net_pnl
        self.assertEqual(m3_calm, m1_net)  # 帯外・非急伸・非ストップは M1 と一致
        self.assertLess(m3_surge, m1_net)  # 帯+裾で厳しくなる

    def test_m3_base_with_multiplier_rejected(self):
        # 退行: multiplier!=1 のモデルを M3 ベースに使えると二重計上になり赤
        bad = CostModel(CostConfig(cost_multiplier=Decimal("2")))
        with self.assertRaises(ValueError):
            m3_leg_cost(bad, Decimal("1000"), at=time(10, 0), tail=False)


class TestGateAndSelection(unittest.TestCase):
    def _winner(self):
        # 大きく勝つトレード群 (M3 でも PF>=1.10・期待値>0)
        return ([trade("1000", "1100"), trade("1000", "1090"), trade("1000", "1010")],
                [meta(), meta(), meta()])

    def _loser(self):
        # M1 では辛うじて勝つが M3 ストレスで期待値が消えるトレード群
        return ([trade("1000", "1004"), trade("1000", "1003")], [meta(), meta()])

    def test_m3_gate_passes_strong_and_rejects_weak(self):
        # 退行: M3 ゲートが弱い候補を通す／強い候補を落とすと赤
        strong = evaluate_candidate_costs("strong", *self._winner())
        weak = evaluate_candidate_costs("weak", *self._loser())
        self.assertTrue(strong.passes_m3_gate)
        self.assertFalse(weak.passes_m3_gate)

    def test_minimax_selection_picks_gate_passed_max_min_pf(self):
        # 退行: 選抜が minimax でなく M1 PF 最大になると赤
        report = evaluate_cost_stability({"weak": self._loser(), "strong": self._winner()})
        self.assertEqual(report.selected_key, "strong")
        strong = [c for c in report.candidates if c.key == "strong"][0]
        self.assertEqual(strong.minimax_pf,
                         min(strong.models[m].profit_factor for m in ("M1", "M2", "M3")))

    def test_empty_candidate_is_not_evaluated_not_fabricated(self):
        # 退行: 0件候補に PF/期待値を捏造してゲートを通すと赤
        ev = evaluate_candidate_costs("empty", [], [])
        self.assertFalse(ev.passes_m3_gate)
        self.assertIsNone(ev.models["M3"].profit_factor)
        self.assertIsNone(ev.models["M3"].expectancy)

    def test_meta_length_mismatch_rejected(self):
        # 退行: trades と metas の長さ不一致を黙って切り捨てると赤
        with self.assertRaises(ValueError):
            evaluate_candidate_costs("x", [trade()], [])


class TestBreakdown(unittest.TestCase):
    def test_breakdown_has_band_range_and_exit_groups(self):
        # 退行: 内訳の時刻帯別／値幅分位別／決済種別別の行が欠けると赤
        trades = [trade(entry_t=time(9, 5)), trade(entry_t=time(13, 0)),
                  trade(entry_t=time(13, 0), reason=ExitReason.STOP_LOSS)]
        rows = compute_m3_breakdown(trades, [meta("10"), meta("30"), meta("80")])
        groups = {r.group for r in rows}
        self.assertIn("all", groups)
        self.assertIn("band:0915_open", groups)
        self.assertIn("band:other", groups)
        self.assertIn("range:Q4", groups)
        self.assertIn("exit:stop_loss", groups)
        all_row = [r for r in rows if r.group == "all"][0]
        self.assertEqual(all_row.diagnostics.round_trips, 3)


if __name__ == "__main__":
    unittest.main()
