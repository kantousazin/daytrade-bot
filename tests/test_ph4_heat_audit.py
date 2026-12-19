"""PH-4: 二系統ヒート分離記録と集中棄却監査ログのテスト。

各テスト冒頭のコメントが「どの退行で赤になるか」。
資本100万・R_trade=2,500 → H_max=5,000、D_max=7,500 (PH-1 フィクスチャと同一前提)。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.heat_audit import (  # noqa: E402
    MtmLeg, concentration_reject_summary, count_sector_duplicates,
    leg_risk_mtm, open_heat_mtm_yen,
)
from daytrade_bot.portfolio_heat import heat_limits  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams, RejectReason,
    heat_reject_reason, run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

D = Decimal
R = D("2500")
JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)


class TestMtmHeat(unittest.TestCase):
    def test_mtm_risk_uses_current_price(self):
        # 退行: 時価ヒートが約定単価基準に化け、含み益の吐き出し幅を捉えられないと赤
        leg = MtmLeg(qty=100, current_price=D("1050"), stop_price=D("1000"))
        self.assertEqual(leg_risk_mtm(leg), D("5000"))
        below = MtmLeg(qty=100, current_price=D("990"), stop_price=D("1000"))
        self.assertEqual(leg_risk_mtm(below), D("0"))
        self.assertEqual(open_heat_mtm_yen([leg, below]), D("5000"))

    def test_mtm_leg_validation(self):
        # 退行: qty<=0・NaN・非有限の現在値が時価ヒート計算へ紛れ込むと赤
        for kw in (dict(qty=0), dict(qty=-100), dict(qty=True),
                   dict(current_price=D("NaN")), dict(current_price=D("Infinity")),
                   dict(current_price=D("0")), dict(stop_price=D("-1"))):
            base = dict(qty=100, current_price=D("1000"), stop_price=D("980"))
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                MtmLeg(**{**base, **kw})


class TestAuditHelpers(unittest.TestCase):
    def test_count_sector_duplicates(self):
        # 退行: 同一既知業種の重複を見逃す、または UNKNOWN 独立キーを重複と誤認すると赤
        self.assertEqual(count_sector_duplicates(["7050", "7050", "7050"]), 2)
        self.assertEqual(count_sector_duplicates(["7050", "3600"]), 0)
        self.assertEqual(count_sector_duplicates(
            ["UNKNOWN:11111", "UNKNOWN:22222"]), 0)
        self.assertEqual(count_sector_duplicates([]), 0)

    def test_concentration_summary_fills_three_codes(self):
        # 退行: 集中棄却集計に3コードが常時揃わない、または無関係コードが混入すると赤
        s = concentration_reject_summary({"sector_cluster_limit_reached": 3,
                                          "insufficient_cash": 9})
        self.assertEqual(s, {"portfolio_heat_limit_reached": 0,
                             "daily_risk_budget_insufficient": 0,
                             "sector_cluster_limit_reached": 3})

    def test_reject_code_value_and_classification(self):
        # 退行: daily_risk_budget_insufficient の文字列が変わる、または主因分類
        #       (H_max 内＋日次予算 binding → daily / H_max 超過 → portfolio) が崩れると赤
        self.assertEqual(RejectReason.DAILY_RISK_BUDGET_INSUFFICIENT.value,
                         "daily_risk_budget_insufficient")
        daily = heat_limits(r_trade=R, npos=2, capital=D("1000000"),
                            day_realized_pnl=D("-4000"))   # H_eff=3,500 < H_max=5,000
        self.assertEqual(heat_reject_reason(D("2000"), D("2000"), daily),
                         RejectReason.DAILY_RISK_BUDGET_INSUFFICIENT)
        static = heat_limits(r_trade=R, npos=2, capital=D("1000000"),
                             day_realized_pnl=D("0"))      # H_eff=H_max=5,000
        self.assertEqual(heat_reject_reason(D("4000"), D("2000"), static),
                         RejectReason.PORTFOLIO_HEAT_LIMIT_REACHED)


def _bar(day, hh, mm, o, h, l, c, v=100) -> MinuteBar:
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=D(str(o)), high=D(str(h)), low=D(str(l)), close=D(str(c)),
                     volume=v)


def _range(day) -> list[MinuteBar]:
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=D("1000"), high=D("1010"),
                      low=D("990"), close=D("1000"), volume=100) for i in range(15)]


def _loser(day) -> list[MinuteBar]:
    return _range(day) + [_bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),
                          _bar(day, 9, 16, 1021, 1024, 1015, 1020),
                          _bar(day, 9, 20, 985, 988, 980, 985)]


def _late_breaker(day, v) -> list[MinuteBar]:
    return _range(day) + [_bar(day, 9, 30, 1015, 1025, 1012, 1020, v),
                          _bar(day, 9, 31, 1021, 1024, 1015, 1020),
                          _bar(day, 15, 20, 1022, 1024, 1020, 1022)]


def _replay(days):
    return run_historical_replay(
        days, math_cfg=G1MathConfig(capital_c2=D("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=R, alpha_stop_p75=D("0.02"), p_max=D("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None))


def _day(day, bars_by_code, sector_map=None) -> DayInput:
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: D("1000") for c in bars_by_code},
                    sector_map=sector_map or {})


class TestReplayHeatAudit(unittest.TestCase):
    def test_audit_records_emitted_with_two_heat_systems(self):
        # 退行: ヒート判定時に二系統ヒートの監査記録が出ない、または集計キーが欠けると赤
        res = _replay([_day(DAY1, {"22222": _late_breaker(DAY1, 300),
                                   "33333": _late_breaker(DAY1, 250)})])
        self.assertEqual(sorted(t.code for t in res.trades), ["22222", "33333"])
        self.assertTrue(res.heat_audit_records)
        for rec in res.heat_audit_records:
            self.assertTrue(rec.open_heat_capital_yen.is_finite())
            self.assertTrue(rec.open_heat_mtm_yen.is_finite())
            self.assertGreaterEqual(rec.open_heat_mtm_yen, D("0"))
        # 2件目の判定時点では1件目の pending が両系統に計上されている
        self.assertTrue(any(r.open_heat_capital_yen > 0 for r in res.heat_audit_records))
        self.assertTrue(any(r.open_heat_mtm_yen > 0 for r in res.heat_audit_records))
        self.assertEqual(set(res.concentration_reject_counts),
                         {"portfolio_heat_limit_reached",
                          "daily_risk_budget_insufficient",
                          "sector_cluster_limit_reached"})
        self.assertEqual(res.sector_duplicate_holding_count, 0)

    def test_daily_budget_rejection_is_aggregated(self):
        # 退行: 日次予算 binding の棄却が daily コードで記録・集計されないと赤
        res = _replay([_day(DAY1, {"11111": _loser(DAY1),
                                   "22222": _late_breaker(DAY1, 300),
                                   "33333": _late_breaker(DAY1, 250)})])
        self.assertGreaterEqual(
            res.rejected_counts.get("daily_risk_budget_insufficient", 0), 1)
        self.assertEqual(
            res.concentration_reject_counts["daily_risk_budget_insufficient"],
            res.rejected_counts["daily_risk_budget_insufficient"])

    def test_sector_duplicate_invariant_holds_under_cluster_gate(self):
        # 退行: 同業種2銘柄が同時保有され重複監査が0でなくなる (PH-3 不変条件の破れ) と赤
        res = _replay([_day(DAY1, {"22222": _late_breaker(DAY1, 300),
                                   "33333": _late_breaker(DAY1, 250)},
                            sector_map={"22222": "7050", "33333": "7050"})])
        self.assertEqual(res.sector_duplicate_holding_count, 0)
        self.assertGreaterEqual(
            res.concentration_reject_counts["sector_cluster_limit_reached"], 1)
        self.assertTrue(all(r.sector_duplicate_count == 0
                            for r in res.heat_audit_records))


if __name__ == "__main__":
    unittest.main()
