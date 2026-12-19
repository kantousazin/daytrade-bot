"""PLM-3 診断と残余値幅ガード不変性の単体テスト。"""
import sys
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.plm3_price_limit_diagnostics import (
    PriceLimitFlags, build_plm3_report,
)
from daytrade_bot.price_limit_guard import evaluate_entry
from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade

JST = ZoneInfo("Asia/Tokyo")


def _weekdays(start, end):
    out, current = [], start
    while current <= end:
        if current.weekday() < 5:
            out.append(current)
        current += timedelta(days=1)
    return out


CAL = _weekdays(date(2026, 3, 2), date(2026, 4, 30))


def _trade(day, code, pnl):
    return ReplayTrade(
        code=code, trading_date=day, qty=100,
        entry_time=datetime(day.year, day.month, day.day, 9, 20, tzinfo=JST),
        exit_time=datetime(day.year, day.month, day.day, 15, 20, tzinfo=JST),
        entry_ref=Decimal("1000"), exit_ref=Decimal("1000") + Decimal(pnl) / 100,
        entry_exec_price=Decimal("1000"),
        exit_exec_price=Decimal("1000") + Decimal(pnl) / 100,
        net_pnl=Decimal(pnl), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE,
    )


class TestPlm3(unittest.TestCase):
    def test_rows_counts_and_pnl(self):
        # 退行検知: UL/LL両方を片側へ寄せる、配当近似日を取り違える、
        # 診断キーを落とす、のいずれかで赤
        trades = [
            _trade(date(2026, 3, 31), "11110", 1000),
            _trade(date(2026, 4, 1), "22220", -500),
            _trade(date(2026, 3, 10), "33330", 2000),
            _trade(date(2026, 3, 11), "44440", -1000),
        ]
        flags = {
            (t.code, t.trading_date): f for t, f in zip(trades, [
                PriceLimitFlags(1, 0), PriceLimitFlags(0, 1),
                PriceLimitFlags(1, 1), PriceLimitFlags(0, 0),
            ])
        }
        report = build_plm3_report(trades, CAL, flags)
        dividend = {r.layer: r.diagnostics for r in report.dividend_rows}
        self.assertEqual(dividend["dividend_ex_window"].round_trips, 2)
        self.assertEqual(dividend["dividend_ex_window"].net_profit, Decimal("500"))
        self.assertEqual(dividend["dividend_normal"].net_profit, Decimal("1000"))
        rows = {r.layer: r.diagnostics for r in report.price_limit_flag_rows}
        self.assertEqual(
            {k: v.net_profit for k, v in rows.items()},
            {"ul_only": Decimal("1000"), "ll_only": Decimal("-500"),
             "ul_and_ll": Decimal("2000"), "no_ul_ll": Decimal("-1000")},
        )
        self.assertIn("price_limit_flag_rows", report.to_dict())

    def test_missing_or_invalid_flags_fail_closed(self):
        # 退行検知: 欠損を no_ul_ll に倒す、bool/2をフラグとして受ける、で赤
        trade = _trade(date(2026, 3, 10), "11110", 100)
        with self.assertRaises(ValueError):
            build_plm3_report([trade], CAL, {})
        for args in ((True, 0), (2, 0), (0, -1), ("1", 0)):
            with self.assertRaises(ValueError):
                PriceLimitFlags(*args)
        with self.assertRaises(ValueError):
            build_plm3_report([], CAL, {("11110", date(2026, 3, 10)): (0, 0)})

    def test_empty_report_keeps_all_keys(self):
        # 退行検知: トレード0件で層キーが消える/ゼロ除算する、で赤
        report = build_plm3_report([], CAL, {})
        self.assertEqual(len(report.dividend_rows), 2)
        self.assertEqual(len(report.price_limit_flag_rows), 4)
        self.assertTrue(all(r.trade_share == 0 for r in report.price_limit_flag_rows))

    def test_guard_boundary_unchanged(self):
        # 退行検知: コメント修正に紛れて1R境界や標準上限が変わる、で赤
        allowed = evaluate_entry(Decimal("1000"), Decimal("1200"), Decimal("1100"))
        rejected = evaluate_entry(Decimal("1000"), Decimal("1201"), Decimal("1100"))
        self.assertEqual(allowed.upper_limit, Decimal("1300"))
        self.assertTrue(allowed.allowed)
        self.assertFalse(rejected.allowed)


if __name__ == "__main__":
    unittest.main()
