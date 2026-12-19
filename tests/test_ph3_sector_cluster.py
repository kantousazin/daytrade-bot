"""PH-3: 東証33業種クラスター上限と RVOL 順異業種フォールスルー割当のテスト。

各テスト冒頭のコメントが「どの退行で赤になるか」。
R_trade=2,500円 (資金50万円 × 0.5%)、Npos=2 → 同一業種件数上限 1・業種ヒート上限 1.0R。
業種コード: 7050=銀行業、3600=機械。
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
from daytrade_bot.portfolio_heat import HeatLeg, heat_limits  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams, RejectReason,
    run_historical_replay,
)
from daytrade_bot.risk_gate import AccountState, OrderIntent, RiskGate  # noqa: E402
from daytrade_bot.sector_cluster import (  # noqa: E402
    allows_sector_entry, allows_sector_entry_by_totals, cluster_limits, sector_key_for,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

D = Decimal
R = D("2500")
BANK = "7050"
MACHINE = "3600"
BL = Blacklist(codes=frozenset({"9984"}), source="test")
NOW = datetime(2026, 12, 7, 10, 0)


def _leg(risk_per_share="20", qty=100) -> HeatLeg:
    return HeatLeg(qty=qty, avg_price=D("1000"), stop_price=D("1000") - D(risk_per_share))


class TestClusterLimits(unittest.TestCase):
    def test_count_limit_boundaries(self):
        # 退行: 件数上限が max(1, floor(Npos/2)) でない (Npos=2 で 1、Npos=4 で 2、Npos=1 で 1、Npos=5 で 2) と赤
        for npos, expected in ((1, 1), (2, 1), (3, 1), (4, 2), (5, 2)):
            with self.subTest(npos=npos):
                self.assertEqual(cluster_limits(npos=npos, r_trade=R)[0], expected)

    def test_heat_limit_formula(self):
        # 退行: 業種ヒート上限が max(1.0R, 0.5 × H_max) でない、または H_max が heat_limits と食い違うと赤
        for npos in (1, 2, 3, 4, 10):
            with self.subTest(npos=npos):
                h_max = min(D(npos) * R, 2 * R)
                self.assertEqual(cluster_limits(npos=npos, r_trade=R)[1],
                                 max(R, D("0.5") * h_max))
                if npos >= 2:
                    h_max_ph1 = heat_limits(r_trade=R, npos=npos, capital=D("500000"),
                                            day_realized_pnl=D("0")).h_max
                    self.assertEqual(h_max, h_max_ph1)
        self.assertEqual(cluster_limits(npos=2, r_trade=R)[1], R)

    def test_invalid_arguments_fail_closed(self):
        # 退行: 不正引数 (Npos 非int/0/bool、R<=0・非有限・非Decimal) を黙って計算に通すと赤
        for kw in (dict(npos=0, r_trade=R), dict(npos=2.0, r_trade=R),
                   dict(npos=True, r_trade=R), dict(npos=2, r_trade=D("0")),
                   dict(npos=2, r_trade=D("-1")), dict(npos=2, r_trade=D("NaN")),
                   dict(npos=2, r_trade=D("Infinity")), dict(npos=2, r_trade=2500)):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                cluster_limits(**kw)


class TestAllowsSectorEntry(unittest.TestCase):
    def test_count_limit_blocks_same_sector(self):
        # 退行: 同業種に既存 1件 (Npos=2) があっても、ヒート余裕を理由に新規が通ると赤
        legs = {BANK: [_leg("1")]}            # ヒート 100円 ≪ R
        self.assertFalse(allows_sector_entry(sector=BANK, open_legs_by_sector=legs,
                                             new_risk=D("100"), npos=2, r_trade=R))
        self.assertTrue(allows_sector_entry(sector=MACHINE, open_legs_by_sector=legs,
                                            new_risk=D("100"), npos=2, r_trade=R))

    def test_count_limit_npos4_allows_second(self):
        # 退行: Npos=4 で同業種 2件目 (ヒート内) まで塞ぐ、または 3件目を通すと赤
        one = {BANK: [_leg("1")]}
        two = {BANK: [_leg("1"), _leg("1")]}
        self.assertTrue(allows_sector_entry(sector=BANK, open_legs_by_sector=one,
                                            new_risk=D("100"), npos=4, r_trade=R))
        self.assertFalse(allows_sector_entry(sector=BANK, open_legs_by_sector=two,
                                             new_risk=D("100"), npos=4, r_trade=R))

    def test_heat_limit_and_equality(self):
        # 退行: 業種ヒート + 新規リスク == 上限 を棄却する (境界が < に化ける) か、超過を通すと赤
        one = {BANK: [_leg("10")]}            # 1,000円
        self.assertTrue(allows_sector_entry(sector=BANK, open_legs_by_sector=one,
                                            new_risk=D("1500"), npos=4, r_trade=R))
        self.assertFalse(allows_sector_entry(sector=BANK, open_legs_by_sector=one,
                                             new_risk=D("1500.01"), npos=4, r_trade=R))
        self.assertTrue(allows_sector_entry(sector=BANK, open_legs_by_sector={},
                                            new_risk=R, npos=2, r_trade=R))
        self.assertFalse(allows_sector_entry(sector=BANK, open_legs_by_sector={},
                                             new_risk=R + D("0.01"), npos=2, r_trade=R))

    def test_explicit_counts_avoid_partial_fill_double_count(self):
        # 退行: 部分約定の建玉と未約定残 (同一銘柄2 leg) を 2件と数え、Npos=4 の2件目を誤って塞ぐと赤
        legs = {BANK: [_leg("2"), _leg("2")]}  # 同一銘柄の約定分+未約定残
        self.assertFalse(allows_sector_entry(sector=BANK, open_legs_by_sector=legs,
                                             new_risk=D("100"), npos=4, r_trade=R))
        self.assertTrue(allows_sector_entry(sector=BANK, open_legs_by_sector=legs,
                                            new_risk=D("100"), npos=4, r_trade=R,
                                            open_counts_by_sector={BANK: 1}))

    def test_invalid_new_risk_and_totals_fail_closed(self):
        # 退行: 新規リスクの NaN・負値や件数・ヒートの不正値を黙って判定に通すと赤
        for nr in (D("NaN"), D("-1"), D("Infinity"), 100):
            with self.subTest(new_risk=nr), self.assertRaises(ValueError):
                allows_sector_entry(sector=BANK, open_legs_by_sector={},
                                    new_risk=nr, npos=2, r_trade=R)
        for kw in (dict(open_count=-1, open_heat=D("0")), dict(open_count=True, open_heat=D("0")),
                   dict(open_count=0, open_heat=D("-1")), dict(open_count=0, open_heat=D("NaN"))):
            with self.subTest(kw=kw), self.assertRaises(ValueError):
                allows_sector_entry_by_totals(new_risk=D("1"), npos=2, r_trade=R, **kw)

    def test_unknown_codes_are_independent(self):
        # 退行: 業種不明の銘柄同士が単一 "UNKNOWN" クラスターに潰れ、互いの新規を塞ぐと赤
        smap = {"11111": None, "22222": ""}
        k1 = sector_key_for(smap, "11111")
        k2 = sector_key_for(smap, "22222")
        k3 = sector_key_for(smap, "33333")     # マップに無い
        self.assertEqual(len({k1, k2, k3}), 3)
        self.assertTrue(all(k.startswith("UNKNOWN:") for k in (k1, k2, k3)))
        legs = {k1: [_leg()]}
        self.assertTrue(allows_sector_entry(sector=k2, open_legs_by_sector=legs,
                                            new_risk=D("2000"), npos=2, r_trade=R))
        self.assertFalse(allows_sector_entry(sector=k1, open_legs_by_sector=legs,
                                             new_risk=D("2000"), npos=2, r_trade=R))


# ---------------------------------------------------------------- risk_gate

def _gate(**cfg) -> RiskGate:
    return RiskGate(RiskConfig(equity=D("500000"), **cfg), blacklist=BL)


def _buy(**kw) -> OrderIntent:
    # 新規リスク = 100 × (2000 − 1980) = 2,000 = 0.8R
    base = dict(symbol="8306", side="buy", qty=100, ref_price=D("2000"),
                stop_price=D("1980"), sector33=BANK)
    base.update(kw)
    return OrderIntent(**base)


def _state(**kw) -> AccountState:
    kw.setdefault("exited_today", frozenset())
    return AccountState(**kw)


def _bank_held() -> AccountState:
    # 銀行業 1件保有中 (ヒート 0.8R)、全体ヒートも同額
    return _state(open_heat_capital_yen=D("2000"),
                  open_sector_counts={BANK: 1}, open_sector_heat_yen={BANK: D("2000")})


class TestRiskGateSector(unittest.TestCase):
    def test_same_sector_rejected_other_sector_passes(self):
        # 退行: 銀行業 1件保有中に銀行業の新規買いが通る、または機械の新規買いまで塞ぐと赤
        g = _gate()
        same = g.check(_buy(symbol="8316"), _bank_held(), NOW)
        self.assertFalse(same.allowed)
        self.assertTrue(any(r.startswith("sector_cluster_limit_reached") for r in same.reasons),
                        same.reasons)
        other = g.check(_buy(symbol="6301", sector33=MACHINE), _bank_held(), NOW)
        self.assertTrue(other.allowed, other.reasons)

    def test_sector_heat_limit_via_gate(self):
        # 退行: 件数0でも業種ヒート + 新規リスク > 1.0R (Npos=2) を通すと赤
        st = _state(open_sector_counts={BANK: 0}, open_sector_heat_yen={BANK: D("501")})
        d = _gate().check(_buy(), st, NOW)
        self.assertFalse(d.allowed)
        self.assertTrue(any(r.startswith("sector_cluster_limit_reached") for r in d.reasons))
        st_eq = _state(open_sector_counts={BANK: 0}, open_sector_heat_yen={BANK: D("500")})
        self.assertTrue(_gate().check(_buy(), st_eq, NOW).allowed)

    def test_exit_sell_not_blocked(self):
        # 退行: 決済売りが業種クラスター超過や状態不正で塞がれ、逃げ道がなくなると赤
        g = _gate()
        exit_sell = _buy(side="sell", is_exit=True, stop_price=None)
        for st in (_state(open_sector_counts={BANK: 5}, open_sector_heat_yen={BANK: D("99999")}),
                   _state(open_sector_counts={BANK: -1}),
                   _state(open_sector_heat_yen={BANK: D("NaN")})):
            with self.subTest(st=st):
                d = g.check(exit_sell, st, NOW)
                self.assertTrue(d.allowed, d.reasons)

    def test_invalid_sector_state_fails_closed(self):
        # 退行: 負の件数・非int件数・非有限/負/非Decimalヒート・非Mapping 状態で新規買いが通ると赤
        g = _gate()
        for st in (_state(open_sector_counts={MACHINE: -1}),
                   _state(open_sector_counts={MACHINE: 1.0}),
                   _state(open_sector_counts={MACHINE: True}),
                   _state(open_sector_heat_yen={MACHINE: D("NaN")}),
                   _state(open_sector_heat_yen={MACHINE: D("-1")}),
                   _state(open_sector_heat_yen={MACHINE: 0.0}),
                   _state(open_sector_counts=None)):
            with self.subTest(st=st):
                d = g.check(_buy(), st, NOW)
                self.assertFalse(d.allowed)
                self.assertTrue(any(r.startswith("sector_cluster_limit_reached")
                                    for r in d.reasons), d.reasons)

    def test_missing_sector_is_unknown_per_symbol(self):
        # 退行: sector33=None の銘柄が他銘柄の UNKNOWN と同一クラスター扱いになる、
        #       または自銘柄の UNKNOWN キーで集計された状態を参照しないと赤
        g = _gate()
        st = _state(open_sector_counts={"UNKNOWN:6758": 1},
                    open_sector_heat_yen={"UNKNOWN:6758": D("2000")})
        self.assertTrue(g.check(_buy(symbol="7203", sector33=None), st, NOW).allowed)
        d = g.check(_buy(symbol="6758", sector33=None), st, NOW)
        self.assertFalse(d.allowed)
        self.assertTrue(any(r.startswith("sector_cluster_limit_reached") for r in d.reasons))

    def test_default_state_unchanged(self):
        # 退行: 追加フィールド既定値 (空マップ・sector33=None) で従来通る新規買いが塞がれると赤
        d = _gate().check(OrderIntent(symbol="7203", side="buy", qty=100, ref_price=D("2000"),
                                      stop_price=D("1975")), _state(), NOW)
        self.assertTrue(d.allowed, d.reasons)


# ---------------------------------------------------------------- replay 統合

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)


def _bar(day, hh, mm, o, h, l, c, v=100) -> MinuteBar:
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=D(str(o)), high=D(str(h)), low=D(str(l)), close=D(str(c)), volume=v)


def _range(day) -> list[MinuteBar]:
    # or_high=1010, or_low=990, stop=1000 (test_replay.py と同じ前提)
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=D("1000"), high=D("1010"),
                      low=D("990"), close=D("1000"), volume=100) for i in range(15)]


def _breaker(day, v) -> list[MinuteBar]:
    # 9:30 同時ブレイク (RVOL = v/100、新規リスク = 100 × (1020 − 1000) = 2,000 = 0.8R)
    # → 9:31 寄りで約定 → 15:20 強制決済
    return _range(day) + [_bar(day, 9, 30, 1015, 1025, 1012, 1020, v),
                          _bar(day, 9, 31, 1021, 1024, 1015, 1020),
                          _bar(day, 15, 20, 1022, 1024, 1020, 1022)]


# RVOL: 11111 (銀行業) 4.0 > 22222 (銀行業) 3.0 > 33333 (機械) 2.5
BARS = {"11111": _breaker(DAY1, 400), "22222": _breaker(DAY1, 300),
        "33333": _breaker(DAY1, 250)}
SECTORS = {"11111": BANK, "22222": BANK, "33333": MACHINE}


def _day(bars_by_code, sector_map=None) -> DayInput:
    kw = {} if sector_map is None else {"sector_map": sector_map}
    return DayInput(trading_date=DAY1, bars_by_code=bars_by_code,
                    prev_closes={c: D("1000") for c in bars_by_code}, **kw)


def _replay(days):
    # capital 100万 / R_trade 2,500 / Npos=2 → H_max=5,000、業種上限 1件・2,500円
    return run_historical_replay(
        days, math_cfg=G1MathConfig(capital_c2=D("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=R, alpha_stop_p75=D("0.02"), p_max=D("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None))


class TestReplaySectorCluster(unittest.TestCase):
    def test_reject_code_value(self):
        # 退行: 棄却コード文字列が仕様 (sector_cluster_limit_reached) から変わると赤
        self.assertEqual(RejectReason.SECTOR_CLUSTER_LIMIT_REACHED.value,
                         "sector_cluster_limit_reached")

    def test_same_bar_fallthrough_to_other_sector(self):
        # 退行: RVOL 2位の同業種 (銀行業) が通る、棄却で第2枠が閉じて 3位の機械が約定しない、
        #       または RVOL 降順・コード昇順の走査順が崩れて 1位以外の銀行が約定すると赤
        res = _replay([_day(BARS, SECTORS)])
        self.assertEqual(sorted(t.code for t in res.trades), ["11111", "33333"])
        self.assertEqual(res.rejected_counts.get("sector_cluster_limit_reached", 0), 1)
        self.assertEqual(res.rejected_counts.get("max_positions_reached", 0), 0)
        self.assertEqual(res.rejected_counts.get("portfolio_heat_limit_reached", 0), 0)

    def test_fallthrough_independent_of_code_order(self):
        # 退行: 割当がコード昇順に依存し RVOL 順でなくなる (銀行のコードを入れ替えても 1位が残らない) と赤
        bars = {"11111": _breaker(DAY1, 300), "22222": _breaker(DAY1, 400),
                "33333": _breaker(DAY1, 250)}
        res = _replay([_day(bars, SECTORS)])
        self.assertEqual(sorted(t.code for t in res.trades), ["22222", "33333"])

    def test_default_sector_map_keeps_legacy_behavior(self):
        # 退行: sector_map 未指定 (既定の空) でクラスター上限が効き、従来通る同業種相当 2銘柄の同時保有を塞ぐと赤
        bars = {"11111": BARS["11111"], "22222": BARS["22222"]}
        res = _replay([_day(bars)])
        self.assertEqual(sorted(t.code for t in res.trades), ["11111", "22222"])
        self.assertEqual(res.rejected_counts.get("sector_cluster_limit_reached", 0), 0)
        self.assertEqual(res.sector_cluster_reject_count, 0)
        self.assertEqual(res.sector_cluster_reject_ratio, D("0"))

    def test_unknown_sector_codes_do_not_cluster_in_replay(self):
        # 退行: replay で業種不明 (None) の 2銘柄が同一クラスター扱いになり片方が棄却されると赤
        bars = {"11111": BARS["11111"], "22222": BARS["22222"]}
        res = _replay([_day(bars, {"11111": None, "22222": None})])
        self.assertEqual(sorted(t.code for t in res.trades), ["11111", "22222"])

    def test_reject_count_and_ratio(self):
        # 退行: 棄却件数・比率 (分母はクラスター判定の評価件数 = 3) が ReplayResult に出ないと赤
        res = _replay([_day(BARS, SECTORS)])
        self.assertEqual(res.sector_cluster_reject_count, 1)
        self.assertEqual(res.sector_cluster_reject_ratio, D(1) / D(3))


if __name__ == "__main__":
    unittest.main()
