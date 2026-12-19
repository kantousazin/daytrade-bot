"""V-2追補2 (luck_band + E0/E4ペア差分) の単体テスト。

各テストは「どの退行で赤になるか」をコメントに明記する。
"""
import sys
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade
from daytrade_bot.v2_luck_band import (
    compute_luck_band, compute_pair_diff, daily_bps_series,
)

JST = ZoneInfo("Asia/Tokyo")


def _trade(d: date, net, entry=1000, exit_=None, qty=100):
    if exit_ is None:
        exit_ = entry + int(Decimal(str(net)) / qty)
    return ReplayTrade(
        code="AAAA", trading_date=d, qty=qty,
        entry_time=datetime(d.year, d.month, d.day, 9, 20, tzinfo=JST),
        exit_time=datetime(d.year, d.month, d.day, 15, 20, tzinfo=JST),
        entry_ref=Decimal(str(entry)), exit_ref=Decimal(str(exit_)),
        entry_exec_price=Decimal(str(entry)), exit_exec_price=Decimal(str(exit_)),
        net_pnl=Decimal(str(net)),
        exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE,
    )


def _days(n, start=date(2025, 1, 6)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


class TestDailyBps(unittest.TestCase):
    def test_daily_aggregation_bps(self):
        # 退行検知: 日次集計の分母 (仲値想定元本) や符号がずれると赤
        d = date(2025, 1, 6)
        series = daily_bps_series([_trade(d, 500, exit_=1010), _trade(d, -300, exit_=990)])
        self.assertEqual(len(series), 1)
        # gross = (1000 + -1000)/200000*1e4 = 0, net = 200/200000*1e4 = 10
        self.assertEqual(series[0].gross_mid_bps, Decimal("0"))
        self.assertEqual(series[0].net_bps, Decimal("10"))

    def test_non_finite_raises(self):
        # 退行検知: NaN トレードが集計へ漏出すると赤
        d = date(2025, 1, 6)
        t = _trade(d, 0)
        bad = ReplayTrade(**{**t.__dict__, "net_pnl": Decimal("NaN")})
        with self.assertRaises(ValueError):
            daily_bps_series([bad])


class TestLuckBand(unittest.TestCase):
    def test_empty_not_evaluated(self):
        # 退行検知: 0件でバンド値を捏造すると赤
        rep = compute_luck_band([])
        self.assertEqual(rep.status, "not_evaluated")
        self.assertIsNone(rep.gross_band_95_bps)

    def test_strong_edge_exceeds_band(self):
        # 退行検知: 毎日ほぼ一定のプラス実績が検出力不足に倒れると赤
        trades = [_trade(d, 1000, exit_=1010) for d in _days(20)]
        rep = compute_luck_band(trades, iterations=500)
        self.assertEqual(rep.status, "evaluated")
        self.assertFalse(rep.gross_insufficient_power)
        self.assertGreater(rep.gross_actual_mean_bps, rep.gross_band_95_bps)

    def test_noise_flagged_insufficient_power(self):
        # 退行検知: 平均ゼロ前後のノイズ実績で警告が出ないと赤
        days = _days(20)
        trades = [_trade(d, 1000 if i % 2 == 0 else -1000,
                          exit_=1010 if i % 2 == 0 else 990)
                  for i, d in enumerate(days)]
        rep = compute_luck_band(trades, iterations=500)
        self.assertTrue(rep.gross_insufficient_power)

    def test_band_order_and_reproducibility(self):
        # 退行検知: 95/99 の順序逆転やシード固定の再現性喪失で赤
        trades = [_trade(d, 300, exit_=1003) for d in _days(15)]
        a = compute_luck_band(trades, iterations=500)
        b = compute_luck_band(trades, iterations=500)
        self.assertEqual(a, b)
        self.assertGreaterEqual(a.gross_band_99_bps, a.gross_band_95_bps)

    def test_invalid_iterations_raise(self):
        # 退行検知: iterations<=0 を受け入れると赤
        with self.assertRaises(ValueError):
            compute_luck_band([], iterations=0)


class TestPairDiff(unittest.TestCase):
    def test_single_day_crash_reversal(self):
        # 退行検知: 単一日の急落だけで作られた E0 優位が上位3日除外で
        # 逆転せず「実質差なし」にならないと赤 (完了条件の合成データ)
        days = _days(10)
        e0 = [_trade(d, 0) for d in days]
        e4 = [_trade(d, 100) for d in days]
        # E4 の1日だけ大負け -> 通算では E0 が大きく優位に見えるが、
        # 残り9日は毎日 E4 が 100 優位 (符号はそちらが本筋)
        e4[3] = _trade(days[3], -5000)
        rep = compute_pair_diff(e0, e4)
        self.assertGreater(rep.mean_diff_all, 0)
        self.assertLess(rep.mean_diff_ex_top3, 0)
        self.assertTrue(rep.reversal)
        self.assertFalse(rep.sign_maintained)
        self.assertEqual(rep.verdict, "no_material_difference_e4_preferred")

    def test_consistent_difference_maintained(self):
        # 退行検知: 毎日安定した差まで逆転扱いすると赤
        days = _days(10)
        e0 = [_trade(d, 200) for d in days]
        e4 = [_trade(d, 100) for d in days]
        rep = compute_pair_diff(e0, e4)
        self.assertEqual(rep.mean_diff_all, Decimal("100"))
        self.assertTrue(rep.sign_maintained)
        self.assertFalse(rep.reversal)
        self.assertEqual(rep.monthly_sign_agreement, Decimal("1"))
        self.assertEqual(rep.verdict, "difference_maintained")

    def test_union_of_days_missing_side_zero(self):
        # 退行検知: 片側にしかない営業日を落とすと平均差がずれ赤
        d1, d2 = date(2025, 1, 6), date(2025, 1, 7)
        rep = compute_pair_diff([_trade(d1, 300)], [_trade(d2, 100)])
        self.assertEqual(rep.days, 2)
        self.assertEqual(rep.mean_diff_all, Decimal("100"))

    def test_empty_not_evaluated(self):
        # 退行検知: 両側0件で差分を捏造すると赤
        rep = compute_pair_diff([], [])
        self.assertEqual(rep.status, "not_evaluated")
        self.assertIsNone(rep.mean_diff_all)


if __name__ == "__main__":
    unittest.main()
