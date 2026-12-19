"""SC-2: ティック数・呼値量子化ノイズ診断のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
呼値 (その他の銘柄): <=1000→1, <=3000→1, <=5000→5。TOPIX500: <=1000→0.1。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.sc2_tick_diagnostics import (  # noqa: E402
    TickObservation, detail_of, tick_diagnostics_report,
)

D = Decimal
DAY = date(2025, 6, 2)


def obs(entry="1000", stop="990", or_width="10", pnl="100", **kw):
    return TickObservation(trading_date=kw.pop("day", DAY), code=kw.pop("code", "72030"),
                           entry_price=D(entry), stop_price=D(stop),
                           or_width=D(or_width), net_pnl=D(pnl), **kw)


class DetailTests(unittest.TestCase):
    def test_hand_calc_basic(self):
        # 退行: ティック数=幅/tick の定義や 6+ バケット境界が崩れると赤
        d = detail_of(obs())
        self.assertEqual(d.tick, D("1"))
        self.assertEqual(d.stop_width, D("10"))
        self.assertEqual(d.stop_ticks_exact, D("10"))
        self.assertEqual(d.stop_bucket, "6+")
        self.assertEqual(d.stop_rounding_error_rate, D("0"))

    def test_fractional_ticks_floor_and_rounding(self):
        # 退行: floor でなく round/ceil でバケットを決める、丸め誤差率=小数部でなくなると赤
        d = detail_of(obs(stop="997.5"))  # 幅2.5 → exact2.5, floor2
        self.assertEqual(d.stop_ticks_exact, D("2.5"))
        self.assertEqual(d.stop_bucket, "1-2")
        self.assertEqual(d.stop_rounding_error_rate, D("0.5"))
        d2 = detail_of(obs(entry="4000", stop="3987"))  # tick5, 幅13 → 2.6
        self.assertEqual(d2.tick, D("5"))
        self.assertEqual(d2.stop_bucket, "1-2")
        self.assertEqual(d2.stop_rounding_error_rate, D("0.6"))

    def test_bucket_boundaries(self):
        # 退行: 3-5 / 6+ の境界 (5→3-5, 6→6+) がずれると赤
        self.assertEqual(detail_of(obs(stop="995")).stop_bucket, "3-5")   # 5 ticks
        self.assertEqual(detail_of(obs(stop="994")).stop_bucket, "6+")   # 6 ticks
        self.assertEqual(detail_of(obs(stop="999")).stop_bucket, "1-2")  # 1 tick
        self.assertEqual(detail_of(obs(stop="997")).stop_bucket, "3-5")  # 3 ticks

    def test_reversed_and_zero_width_are_le_zero_not_rejected(self):
        # 退行: stop>=entry を例外で落として逆転異常が集計から消えると赤
        r = tick_diagnostics_report([obs(stop="1010"), obs(stop="1000"), obs()])
        by = {b.bucket: b for b in r.stop_distribution}
        self.assertEqual(by["<=0"].count, 2)
        self.assertEqual(by["6+"].count, 1)
        self.assertIsNone(detail_of(obs(stop="1010")).stop_rounding_error_rate)

    def test_topix500_tick_applied(self):
        # 退行: is_topix500 を tick_size へ伝播せず その他銘柄の tick で割ると赤
        d = detail_of(obs(stop="999.7", is_topix500=True))  # tick0.1, 幅0.3 → 3 ticks
        self.assertEqual(d.tick, D("0.1"))
        self.assertEqual(d.stop_ticks_exact, D("3"))
        self.assertEqual(d.stop_bucket, "3-5")

    def test_future_regime_date_fail_closed(self):
        # 退行: 2027-03-01 以後の未登録呼値制度を旧表で黙って評価すると赤
        with self.assertRaises(ValueError):
            detail_of(obs(day=date(2027, 3, 1)))

    def test_or_width_distribution_independent(self):
        # 退行: OR幅の分布をストップ幅の分布と混同/流用すると赤
        d = detail_of(obs(or_width="3"))
        self.assertEqual(d.or_bucket, "3-5")
        self.assertEqual(detail_of(obs(or_width="0")).or_bucket, "<=0")
        self.assertIsNone(detail_of(obs(or_width="0")).or_rounding_error_rate)


class ReportTests(unittest.TestCase):
    def test_distribution_shares_and_pnl_contribution(self):
        # 退行: 構成比 (件数/総数) や純損益寄与 (バケット合計/全体) の分母が崩れると赤
        r = tick_diagnostics_report([
            obs(stop="990", pnl="300"),   # 6+
            obs(stop="998", pnl="100"),   # 1-2
            obs(stop="998", pnl="-100"),  # 1-2
            obs(stop="1005", pnl="-300"),  # <=0
        ])
        self.assertEqual(r.status, "evaluated")
        self.assertEqual(r.total_count, 4)
        self.assertEqual(r.total_net_pnl, D("0"))
        by = {b.bucket: b for b in r.stop_distribution}
        self.assertEqual(by["6+"].share, D("0.25"))
        self.assertEqual(by["1-2"].share, D("0.5"))
        self.assertEqual(by["1-2"].net_pnl, D("0"))
        self.assertEqual(by["<=0"].net_pnl, D("-300"))
        # 全体純益0では寄与率を捏造しない
        self.assertIsNone(by["6+"].net_pnl_share)

    def test_pnl_share_when_total_nonzero(self):
        # 退行: 純損益寄与率の符号/分母 (全体純益) が崩れると赤
        r = tick_diagnostics_report([obs(stop="990", pnl="150"), obs(stop="998", pnl="50")])
        by = {b.bucket: b for b in r.stop_distribution}
        self.assertEqual(by["6+"].net_pnl_share, D("0.75"))
        self.assertEqual(by["1-2"].net_pnl_share, D("0.25"))

    def test_ambiguous_ratio_in_same_report(self):
        # 退行: 曖昧比率が別集計になり分母 (全トレード) がずれると赤
        r = tick_diagnostics_report([obs(is_ambiguous=True), obs(), obs(), obs()])
        self.assertEqual(r.ambiguous_count, 1)
        self.assertEqual(r.ambiguous_ratio, D("0.25"))

    def test_mean_rounding_error_excludes_nonpositive(self):
        # 退行: 幅<=0 (誤差率None) を 0 として平均に混ぜると赤
        r = tick_diagnostics_report([obs(stop="997.5"), obs(stop="1010")])
        self.assertEqual(r.mean_stop_rounding_error_rate, D("0.5"))

    def test_empty_report_not_evaluated(self):
        # 退行: 0件で比率0や分布を捏造すると赤
        r = tick_diagnostics_report([])
        self.assertEqual(r.status, "not_evaluated")
        self.assertIsNone(r.ambiguous_ratio)
        self.assertIsNone(r.mean_stop_rounding_error_rate)
        self.assertTrue(all(b.count == 0 and b.share is None for b in r.stop_distribution))


class ValidationTests(unittest.TestCase):
    def test_invalid_inputs_rejected(self):
        # 退行: float/NaN/非正価格/datetime/空コードを黙って受けると赤
        with self.assertRaises(TypeError):
            TickObservation(trading_date=DAY, code="72030", entry_price=1000.0,  # type: ignore[arg-type]
                            stop_price=D("990"), or_width=D("10"), net_pnl=D("0"))
        with self.assertRaises(ValueError):
            obs(entry="NaN")
        with self.assertRaises(ValueError):
            obs(entry="0")
        with self.assertRaises(ValueError):
            obs(stop="0")
        with self.assertRaises(TypeError):
            obs(day=datetime(2025, 6, 2))
        with self.assertRaises(ValueError):
            obs(code="")

    def test_no_feedback_into_execution_modules(self):
        # 退行: 診断モジュールが replay/risk_gate/paper/strategy へ接続されると赤
        # (SC-2 完了条件: 執行ロジックへのフィードバックが存在しないこと)
        src = (Path(__file__).resolve().parents[1] / "src" / "daytrade_bot"
               / "sc2_tick_diagnostics.py").read_text(encoding="utf-8")
        for forbidden in ("from .replay", "from .risk_gate", "from .paper",
                          "from .strategy_orb", "from .broker_kabu",
                          "import replay", "run_historical_replay"):
            self.assertNotIn(forbidden, src)


if __name__ == "__main__":
    unittest.main()
