"""PH-1: 明示ポートフォリオヒートと日次残余リスク予算ゲートのテスト。

各テスト冒頭のコメントが「どの退行で赤になるか」。
R_trade=2,500円 (資金50万円 × 0.5%)、D_max=min(1.5%資金, 3R) を基本前提とする。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import Blacklist  # noqa: E402
from daytrade_bot.config import RiskConfig  # noqa: E402
from daytrade_bot.portfolio_heat import (  # noqa: E402
    HeatLeg, allows_new_buy, heat_limits, leg_risk, open_heat_capital_yen,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams, RejectReason,
    run_historical_replay,
)
from daytrade_bot.risk_gate import AccountState, OrderIntent, RiskGate  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

D = Decimal
R = D("2500")
BL = Blacklist(codes=frozenset({"9984"}), source="test")
NOW = datetime(2026, 12, 7, 10, 0)


def _gate(**cfg) -> RiskGate:
    return RiskGate(RiskConfig(equity=D("500000"), **cfg), blacklist=BL)


def _buy(**kw) -> OrderIntent:
    # 新規リスク = 100 × (2000 − 1975) = 2,500 = 1.0 × R_trade
    base = dict(symbol="7203", side="buy", qty=100,
                ref_price=D("2000"), stop_price=D("1975"))
    base.update(kw)
    return OrderIntent(**base)


def _state(**kw) -> AccountState:
    kw.setdefault("exited_today", frozenset())
    return AccountState(**kw)


class TestHeatLimits(unittest.TestCase):
    def test_h_max_npos2_and_npos5(self):
        # 退行: H_max の 2R キャップが外れる (Npos=5 で 5R になる) か Npos×R が使われないと赤
        self.assertEqual(heat_limits(r_trade=R, npos=2, capital=D("500000"),
                                     day_realized_pnl=D("0")).h_max, 2 * R)
        self.assertEqual(heat_limits(r_trade=R, npos=5, capital=D("500000"),
                                     day_realized_pnl=D("0")).h_max, 2 * R)

    def test_d_max_is_min_of_capital_rate_and_3r(self):
        # 退行: D_max が 1.5%資金 と 3R の小さい方にならないと赤
        self.assertEqual(heat_limits(r_trade=R, npos=2, capital=D("400000"),
                                     day_realized_pnl=D("0")).d_max, D("6000"))  # 1.5% 側
        self.assertEqual(heat_limits(r_trade=R, npos=2, capital=D("1000000"),
                                     day_realized_pnl=D("0")).d_max, 3 * R)       # 3R 側

    def test_realized_loss_shrinks_h_eff(self):
        # 退行: 当日確定損 −1.5R で H_eff が 1.5R に縮まないと赤
        lim = heat_limits(r_trade=R, npos=2, capital=D("500000"),
                          day_realized_pnl=D("-1.5") * R)
        self.assertEqual(lim.h_eff, D("1.5") * R)

    def test_realized_loss_beyond_d_max_floors_at_zero(self):
        # 退行: 損失が D_max を超えた日に H_eff が負になる (max(0, ·) が落ちる) と赤
        lim = heat_limits(r_trade=R, npos=2, capital=D("500000"),
                          day_realized_pnl=D("-10000"))
        self.assertEqual(lim.h_eff, D("0"))

    def test_realized_profit_does_not_expand_h_eff(self):
        # 退行: 当日実現益で残余予算が拡大する (損失0扱いでない) と赤
        base = heat_limits(r_trade=R, npos=2, capital=D("500000"), day_realized_pnl=D("0"))
        won = heat_limits(r_trade=R, npos=2, capital=D("500000"), day_realized_pnl=D("9000"))
        self.assertEqual(won.h_eff, base.h_eff)
        self.assertEqual(won.h_eff, 2 * R)

    def test_invalid_arguments_fail_closed(self):
        # 退行: 不正引数 (R<=0・Npos<2・資金<=0・非有限) を黙って計算に通すと赤
        ok = dict(r_trade=R, npos=2, capital=D("500000"), day_realized_pnl=D("0"))
        for bad in (dict(r_trade=D("0")), dict(npos=1), dict(capital=D("-1")),
                    dict(day_realized_pnl=D("NaN")), dict(r_trade=D("Infinity"))):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                heat_limits(**{**ok, **bad})

    def test_equality_passes(self):
        # 退行: open_heat + 新規リスク == H_eff を棄却する (境界が < に化ける) と赤
        self.assertTrue(allows_new_buy(open_heat=R, new_risk=R, h_eff=2 * R))
        self.assertFalse(allows_new_buy(open_heat=R, new_risk=R + D("0.01"), h_eff=2 * R))


class TestHeatLeg(unittest.TestCase):
    def test_spec_scenario_first_passes_second_rejected(self):
        # 退行: 確定損 −1.5R の日に 1件目 (1.0R) が通らない、または約定後の2件目 (1.0R) が通ると赤
        h_eff = heat_limits(r_trade=R, npos=2, capital=D("500000"),
                            day_realized_pnl=D("-1.5") * R).h_eff
        self.assertTrue(allows_new_buy(open_heat=open_heat_capital_yen([]),
                                       new_risk=R, h_eff=h_eff))
        filled = HeatLeg(qty=100, avg_price=D("2000"), stop_price=D("1975"))
        self.assertEqual(open_heat_capital_yen([filled]), R)
        self.assertFalse(allows_new_buy(open_heat=open_heat_capital_yen([filled]),
                                        new_risk=R, h_eff=h_eff))

    def test_adverse_fill_reduces_remaining_budget(self):
        # 退行: 上振れ約定 (平均約定単価 > 想定) でヒートが再計算されず残余枠が減らないと赤
        h_eff = heat_limits(r_trade=R, npos=2, capital=D("500000"),
                            day_realized_pnl=D("0")).h_eff        # 5,000
        planned = HeatLeg(qty=100, avg_price=D("2000"), stop_price=D("1975"))  # 2,500
        actual = HeatLeg(qty=100, avg_price=D("2010"), stop_price=D("1975"))   # 3,500
        self.assertGreater(leg_risk(actual), leg_risk(planned))
        new_risk = D("2000")
        self.assertTrue(allows_new_buy(open_heat=open_heat_capital_yen([planned]),
                                       new_risk=new_risk, h_eff=h_eff))
        self.assertFalse(allows_new_buy(open_heat=open_heat_capital_yen([actual]),
                                        new_risk=new_risk, h_eff=h_eff))

    def test_partial_fill_and_reserved_remainder_are_summed(self):
        # 退行: 部分約定後の約定分 (実単価) と未約定残 (予約参照価格) の片方が合計から漏れると赤
        filled = HeatLeg(qty=100, avg_price=D("2004"), stop_price=D("1975"))   # 2,900
        remainder = HeatLeg(qty=100, avg_price=D("2000"), stop_price=D("1975"))  # 2,500
        self.assertEqual(open_heat_capital_yen([filled, remainder]), D("5400"))

    def test_stop_raised_to_breakeven_zeroes_heat(self):
        # 退行: ストップを建値まで切り上げても当該建玉のヒートが0にならないと赤
        leg = HeatLeg(qty=100, avg_price=D("2003"), stop_price=D("1975"))
        raised = leg.with_stop(D("1990"))
        self.assertEqual(leg_risk(raised), D("1300"))
        self.assertEqual(leg_risk(raised.with_stop(leg.avg_price)), D("0"))
        # 建値超えのストップでもヒートは負にならない
        self.assertEqual(leg_risk(leg.with_stop(D("2010"))), D("0"))

    def test_stop_lowering_is_prohibited(self):
        # 退行: ストップの切り下げが許される (恒常禁止が外れる) と赤
        leg = HeatLeg(qty=100, avg_price=D("2000"), stop_price=D("1975"))
        with self.assertRaises(ValueError):
            leg.with_stop(D("1974"))

    def test_leg_validation(self):
        # 退行: qty<=0 や非有限価格の建玉がヒート計算に紛れ込むと赤
        for kw in (dict(qty=0), dict(qty=-100), dict(avg_price=D("NaN")),
                   dict(stop_price=D("Infinity"))):
            base = dict(qty=100, avg_price=D("2000"), stop_price=D("1975"))
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                HeatLeg(**{**base, **kw})


class TestRiskGateHeat(unittest.TestCase):
    def test_spec_scenario_via_risk_gate(self):
        # 退行: risk_gate が確定損 −1.5R で H_eff を縮めない (2件目が通る) か1件目まで塞ぐと赤
        g = _gate()
        realized = D("-1.5") * R
        first = g.check(_buy(), _state(day_realized_pnl=realized), NOW)
        self.assertTrue(first.allowed, first.reasons)
        second = g.check(_buy(symbol="6758"),
                         _state(day_realized_pnl=realized, open_heat_capital_yen=R), NOW)
        self.assertFalse(second.allowed)
        self.assertTrue(any(r.startswith("portfolio_heat_limit_reached") for r in second.reasons),
                        second.reasons)

    def test_default_state_does_not_block_full_r_trade(self):
        # 退行: 既定状態 (ヒート0・確定損益0) で per-trade 上限ちょうどの新規までヒートで弾くと赤
        d = _gate().check(_buy(), _state(), NOW)
        self.assertTrue(d.allowed, d.reasons)

    def test_realized_profit_does_not_expand_gate(self):
        # 退行: 実現益でヒート上限が 2R を超えて拡大すると赤 (open 1.5R + 新規 1.0R > 2R)
        d = _gate().check(_buy(), _state(day_realized_pnl=D("50000"),
                                         open_heat_capital_yen=D("1.5") * R), NOW)
        self.assertFalse(d.allowed)
        self.assertTrue(any("portfolio_heat_limit_reached" in r for r in d.reasons))

    def test_exit_sell_not_blocked_by_heat(self):
        # 退行: 決済売りがヒート超過 (や状態不正) で塞がれ、逃げ道がなくなると赤
        g = _gate()
        exit_sell = _buy(side="sell", is_exit=True, stop_price=None)
        for st in (_state(open_heat_capital_yen=D("999999"), day_realized_pnl=D("-7000")),
                   _state(open_heat_capital_yen=D("NaN"))):
            d = g.check(exit_sell, st, NOW)
            self.assertTrue(d.allowed, d.reasons)

    def test_invalid_open_heat_fails_closed(self):
        # 退行: open_heat の NaN・負値・非Decimal や確定損益の非有限値で新規買いが通ると赤
        g = _gate()
        for st in (_state(open_heat_capital_yen=D("NaN")),
                   _state(open_heat_capital_yen=D("-1")),
                   _state(open_heat_capital_yen=D("Infinity")),
                   _state(open_heat_capital_yen=0.0),
                   _state(day_realized_pnl=D("-Infinity")),
                   _state(day_realized_pnl=D("NaN"))):
            with self.subTest(st=st):
                d = g.check(_buy(), st, NOW)
                self.assertFalse(d.allowed)
                self.assertTrue(any("portfolio_heat_limit_reached" in r for r in d.reasons))

    def test_npos_config_validation(self):
        # 退行: Npos の不正値 (0・負) が RiskConfig を素通りすると赤
        self.assertEqual(RiskConfig().max_positions_npos, 2)
        for bad in (0, -1):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                RiskConfig(max_positions_npos=bad)


# ---------------------------------------------------------------- replay 合成シナリオ

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
DAY2 = date(2026, 12, 2)


def _bar(day, hh, mm, o, h, l, c, v=100) -> MinuteBar:
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=D(str(o)), high=D(str(h)), low=D(str(l)), close=D(str(c)), volume=v)


def _range(day) -> list[MinuteBar]:
    # or_high=1010, or_low=990, stop=1000 (test_replay.py と同じ前提)
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=D("1000"), high=D("1010"),
                      low=D("990"), close=D("1000"), volume=100) for i in range(15)]


def _loser(day) -> list[MinuteBar]:
    # 9:15 ブレイク → 9:16 寄りで約定 → 9:20 ギャップダウン 985 でストップ決済 (約 −4,000円 ≒ −1.6R)
    return _range(day) + [_bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),
                          _bar(day, 9, 16, 1021, 1024, 1015, 1020),
                          _bar(day, 9, 20, 985, 988, 980, 985)]


def _late_breaker(day, v) -> list[MinuteBar]:
    # 9:30 ブレイク (新規リスク = 100 × (1020 − 1000) = 2,000 = 0.8R) → 15:20 強制決済
    return _range(day) + [_bar(day, 9, 30, 1015, 1025, 1012, 1020, v),
                          _bar(day, 9, 31, 1021, 1024, 1015, 1020),
                          _bar(day, 15, 20, 1022, 1024, 1020, 1022)]


def _day(day, bars_by_code) -> DayInput:
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: D("1000") for c in bars_by_code})


def _replay(days):
    # capital 100万 / R_trade 2,500 → H_max=5,000, D_max=min(15,000, 7,500)=7,500
    return run_historical_replay(
        days, math_cfg=G1MathConfig(capital_c2=D("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=R, alpha_stop_p75=D("0.02"), p_max=D("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None))


class TestReplayHeat(unittest.TestCase):
    def test_reject_code_value(self):
        # 退行: 棄却コード文字列が仕様 (portfolio_heat_limit_reached) から変わると赤
        self.assertEqual(RejectReason.PORTFOLIO_HEAT_LIMIT_REACHED.value,
                         "portfolio_heat_limit_reached")

    def test_control_without_realized_loss_accepts_both(self):
        # 退行: 確定損のない日に Npos 以内の 2件 (計 1.6R ≦ H_max 2R) までヒートで棄却すると赤
        res = _replay([_day(DAY1, {"22222": _late_breaker(DAY1, 300),
                                   "33333": _late_breaker(DAY1, 250)})])
        self.assertEqual(sorted(t.code for t in res.trades), ["22222", "33333"])
        self.assertEqual(res.rejected_counts.get("portfolio_heat_limit_reached", 0), 0)

    def test_realized_loss_shrinks_budget_and_resets_next_day(self):
        # 退行: replay が当日確定損を蓄積せず H_eff を縮めない (3件目が通る)、
        #       ヒート棄却を記録しない、または翌日に確定損をリセットしないと赤
        day1 = {"11111": _loser(DAY1), "22222": _late_breaker(DAY1, 300),
                "33333": _late_breaker(DAY1, 250)}
        day2 = {"22222": _late_breaker(DAY2, 300), "33333": _late_breaker(DAY2, 250)}
        res = _replay([_day(DAY1, day1), _day(DAY2, day2)])
        d1 = [t for t in res.trades if t.trading_date == DAY1]
        d2 = [t for t in res.trades if t.trading_date == DAY2]
        loser = next(t for t in d1 if t.code == "11111")
        # 前提確認: 確定損は (H_max − 2件分) 超、かつ D_max − 1件分 以下 (=1件目は通る範囲)
        self.assertGreater(-loser.net_pnl, D("3500"))
        self.assertLessEqual(-loser.net_pnl, D("5500"))
        # 1件目 (RVOL 上位 22222) は通過、2件目 (33333) はヒートで棄却 (Npos は未到達)
        # PH-4: この棄却は静的 H_max 内で日次残余予算が binding なため専用コードで記録される
        self.assertEqual(sorted(t.code for t in d1), ["11111", "22222"])
        self.assertGreaterEqual(res.rejected_counts.get("daily_risk_budget_insufficient", 0), 1)
        self.assertEqual(res.rejected_counts.get("max_positions_reached", 0), 0)
        # 翌日は確定損がリセットされ 2件とも通る
        self.assertEqual(sorted(t.code for t in d2), ["22222", "33333"])


if __name__ == "__main__":
    unittest.main()
