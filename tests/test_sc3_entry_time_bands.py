"""SC-3: エントリー時刻帯別層別診断のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.sc3_entry_time_bands import (  # noqa: E402
    EntryTimeObservation, band_of, entry_time_band_report,
)

D = Decimal


def at(h, m):
    return datetime(2025, 6, 2, h, m)


def obs(h=9, m=15, gross="100", net="80", **kw):
    return EntryTimeObservation(code=kw.pop("code", "72030"), entry_time=at(h, m),
                                exit_ref=D(kw.pop("exit_ref", "1000")),
                                gross_pnl=D(gross), net_pnl=D(net), **kw)


class BandTests(unittest.TestCase):
    def test_band_boundaries(self):
        # 退行: 帯境界 (9:29/9:30, 11:20含む, 15:20含む) がずれると赤
        self.assertEqual(band_of(at(9, 0)), "09:00-09:29")
        self.assertEqual(band_of(at(9, 29)), "09:00-09:29")
        self.assertEqual(band_of(at(9, 30)), "09:30-09:59")
        self.assertEqual(band_of(at(10, 59)), "10:00-10:59")
        self.assertEqual(band_of(at(11, 0)), "11:00-11:20")
        self.assertEqual(band_of(at(11, 20)), "11:00-11:20")
        self.assertEqual(band_of(at(12, 30)), "12:30-13:59")
        self.assertEqual(band_of(at(13, 59)), "12:30-13:59")
        self.assertEqual(band_of(at(14, 0)), "14:00-15:20")
        self.assertEqual(band_of(at(15, 20)), "14:00-15:20")

    def test_outside_bands_visible(self):
        # 退行: 帯外 (昼休み・11:21・15:21) を黙って捨てると赤
        self.assertEqual(band_of(at(11, 21)), "outside")
        self.assertEqual(band_of(at(12, 0)), "outside")
        self.assertEqual(band_of(at(15, 21)), "outside")
        r = entry_time_band_report([obs(h=12, m=0)])
        self.assertEqual(r.outside.count, 1)
        self.assertEqual(r.total_count, 1)


class ReportTests(unittest.TestCase):
    def test_stop_rate_and_overshoot_mean_over_stop_trades_only(self):
        # 退行: オーバーシュート平均の分母が全件数になり希釈されると赤
        r = entry_time_band_report([
            obs(is_stop_exit=True, stop_price=D("990"), exit_ref="980", gross="-200", net="-220"),
            obs(is_stop_exit=True, stop_price=D("990"), exit_ref="990", gross="-100", net="-120"),
            obs(gross="500", net="460"),
            obs(h=10, m=5, gross="50", net="40"),
        ])
        by = {b.band: b for b in r.bands}
        b = by["09:00-09:29"]
        self.assertEqual(b.count, 3)
        self.assertEqual(b.stop_exit_count, 2)
        self.assertEqual(b.stop_rate, D(2) / D(3))
        # overshoot: (990-980)=10 と 0 の平均=5 (ストップ2件が分母)
        self.assertEqual(b.mean_overshoot_width, D("5"))
        self.assertEqual(b.gross_pnl, D("200"))
        self.assertEqual(b.net_pnl, D("120"))
        self.assertIsNone(by["10:00-10:59"].mean_overshoot_width)
        self.assertEqual(by["10:00-10:59"].stop_rate, D("0"))

    def test_overshoot_never_negative_on_gap_up_exit(self):
        # 退行: exit_ref>stop のストップ決済で負のオーバーシュートが混ざると赤
        o = obs(is_stop_exit=True, stop_price=D("990"), exit_ref="995")
        self.assertEqual(o.overshoot_width, D("0"))

    def test_ambiguous_ratio_per_band(self):
        # 退行: 曖昧比率の分母が全体になり帯別比率がずれると赤
        r = entry_time_band_report([obs(is_ambiguous=True), obs(), obs(h=14, m=30, is_ambiguous=True)])
        by = {b.band: b for b in r.bands}
        self.assertEqual(by["09:00-09:29"].ambiguous_ratio, D("0.5"))
        self.assertEqual(by["14:00-15:20"].ambiguous_ratio, D("1"))

    def test_all_bands_always_present_and_totals_match(self):
        # 退行: 0件帯の行が欠落する、または合計が帯別合計と一致しなくなると赤
        r = entry_time_band_report([obs(), obs(h=15, m=0, gross="-50", net="-60")])
        self.assertEqual(len(r.bands), 6)
        self.assertEqual(r.total_gross_pnl, D("50"))
        self.assertEqual(r.total_net_pnl, D("20"))
        self.assertEqual(sum(b.count for b in r.bands) + r.outside.count, 2)
        empty = [b for b in r.bands if b.count == 0]
        self.assertTrue(all(b.stop_rate is None and b.share is not None for b in empty))

    def test_empty_report_not_evaluated(self):
        # 退行: 0件で比率0を捏造すると赤
        r = entry_time_band_report([])
        self.assertEqual(r.status, "not_evaluated")
        self.assertTrue(all(b.count == 0 and b.share is None for b in r.bands))
        self.assertIsNone(r.outside.stop_rate)


class ValidationTests(unittest.TestCase):
    def test_stop_exit_requires_stop_price(self):
        # 退行: stop_price 無しのストップ決済を黙って受けオーバーシュートが消えると赤
        with self.assertRaises(ValueError):
            obs(is_stop_exit=True)

    def test_invalid_inputs_rejected(self):
        # 退行: float/NaN/非正 exit_ref/空コードを黙って受けると赤
        with self.assertRaises(TypeError):
            EntryTimeObservation(code="72030", entry_time=at(9, 15), exit_ref=1000.0,
                                 gross_pnl=D("0"), net_pnl=D("0"))
        with self.assertRaises(ValueError):
            obs(exit_ref="NaN")
        with self.assertRaises(ValueError):
            obs(exit_ref="0")
        with self.assertRaises(ValueError):
            obs(code="")

    def test_no_feedback_into_execution_modules(self):
        # 退行: 診断モジュールが replay/risk_gate/paper/strategy へ接続されると赤
        # (SC-3 完了条件: 戦略パラメータ・執行ルールへのフィードバックなし)
        src = (Path(__file__).resolve().parents[1] / "src" / "daytrade_bot"
               / "sc3_entry_time_bands.py").read_text(encoding="utf-8")
        for forbidden in ("from .replay", "from .risk_gate", "from .paper",
                          "from .strategy_orb", "from .broker_kabu",
                          "import replay", "run_historical_replay"):
            self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()
