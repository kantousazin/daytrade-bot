"""HistoricalReplay (replay.py) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
前提: 価格帯 1000 円前後 (呼値=1円・その他区分), CostConfig 既定 (slippage 2tick)。
レンジ: 09:00-09:14 に H=1010/L=990/C=1000/V=100 → or_high=1010, or_low=990,
avg_volume=100 (壁時計15分で除算), stop = 1010 - 0.5*20 = 1000。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, lock_sizing_from_is, run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY1 = date(2026, 12, 1)
DAY2 = date(2026, 12, 2)
CODE = "11111"


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def range_bars(day: date, start_minute: int = 0) -> list[MinuteBar]:
    out = []
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    for i in range(start_minute, 15):
        ts = base + timedelta(minutes=i)
        out.append(MinuteBar(ts=ts, open=Decimal("1000"), high=Decimal("1010"),
                             low=Decimal("990"), close=Decimal("1000"), volume=100))
    return out


def breakout(day: date, hh: int = 9, mm: int = 15, close=1020, v: int = 200) -> MinuteBar:
    return bar(day, hh, mm, 1015, 1025, 1012, close, v)


def math_cfg(capital: str = "1000000") -> G1MathConfig:
    return G1MathConfig(capital_c2=Decimal(capital), loss_streak_k=6)


def locked(r_trade: str = "2500") -> LockedSizingParams:
    return LockedSizingParams(r_trade=Decimal(r_trade), alpha_stop_p75=Decimal("0.02"),
                              p_max=Decimal("1250"))


def run(days, **kw):
    kw.setdefault("math_cfg", math_cfg())
    kw.setdefault("locked", locked())
    # 既存テスト群は出来高キャップ導入前の小出来高 fixture で書かれているため
    # 既定はキャップ無効 (本番既定は 10%)。キャップ検証は TestVolumeCap が明示指定する
    kw.setdefault("engine_cfg", EngineConfig(volume_participation_rate=None))
    return run_historical_replay(days, **kw)


def day_input(day: date, bars_by_code, prev: Decimal = Decimal("1000")) -> DayInput:
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: prev for c in bars_by_code})


class TestReplayCore(unittest.TestCase):
    def test_signal_confirmed_at_close_never_fills_on_same_bar(self):
        # 退行: バーt終値ブレイクのシグナルが同一バー内で約定すると赤 (未来参照)
        bars = range_bars(DAY1) + [breakout(DAY1),
                                   bar(DAY1, 9, 16, 1030, 1035, 1028, 1032),
                                   bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.entry_time, datetime.combine(DAY1, time(9, 16), tzinfo=JST))
        self.assertEqual(t.entry_ref, Decimal("1030"))
        self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1520)

    def test_entry_bar_stop_hit_is_flagged(self):
        # 退行: エントリーバー内のストップを無効化したり曖昧フラグが落ちると赤
        bars = range_bars(DAY1) + [breakout(DAY1),
                                   bar(DAY1, 9, 16, 1021, 1024, 995, 1005)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(t.ambiguity, AmbiguityFlag.ENTRY_BAR_STOP_HIT)
        self.assertEqual(t.exit_ref, Decimal("1000"))  # stop_price 基準

    def test_stop_gap_down_uses_bar_open(self):
        # 退行: ギャップダウン時に stop_price で約定させて損失を過小評価すると赤
        bars = range_bars(DAY1) + [breakout(DAY1),
                                   bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                   bar(DAY1, 9, 20, 980, 985, 970, 975)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].exit_ref, Decimal("980"))

    def test_imp3_lunch_gap_through_stop_uses_1230_open_minus_slippage(self):
        # 退行: 12:30後場寄りでストップを貫通した玉をストップ価格1000で決済したり、
        # 始値980への不利スリッページ (2呼値) を落として損失を過小評価すると赤
        bars = range_bars(DAY1) + [breakout(DAY1),
                                   bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                   bar(DAY1, 11, 30, 1020, 1022, 1018, 1020),
                                   bar(DAY1, 12, 30, 980, 985, 970, 975)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_time, datetime.combine(DAY1, time(12, 30), tzinfo=JST))
        self.assertEqual(t.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(t.exit_ref, Decimal("980"))
        self.assertEqual(t.exit_exec_price, Decimal("978"))

    def test_missing_bars_defer_entry_and_expire_at_1518(self):
        # 退行: 欠落分に架空約定させるか 15:18 以降のバーで新規約定させると赤
        bars = range_bars(DAY1) + [breakout(DAY1, 15, 16),
                                   bar(DAY1, 15, 30, 1030, 1032, 1028, 1030)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(res.trades, ())
        self.assertGreaterEqual(res.rejected_counts.get("after_entry_cutoff_1518", 0), 1)

    def test_force_close_falls_back_to_1530_and_records_delayed(self):
        # 退行: 15:20 バー欠落で強制決済がスキップされ翌日へ持ち越すと赤
        bars = range_bars(DAY1) + [breakout(DAY1),
                                   bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                   bar(DAY1, 15, 30, 1050, 1052, 1048, 1050)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1530_FALLBACK)
        self.assertEqual(t.exit_ref, Decimal("1050"))
        self.assertEqual(res.eod_leak_days, ())
        self.assertIn("FORCED_EXIT_DELAYED", [e.kind for e in res.events])

    def test_short_breakout_produces_no_trade(self):
        # 退行: 下抜けで空売り (現物限定違反) のトレードが生成されると赤
        bars = range_bars(DAY1) + [bar(DAY1, 9, 15, 985, 990, 965, 970, 200),
                                   bar(DAY1, 9, 16, 970, 975, 960, 965),
                                   bar(DAY1, 15, 20, 960, 962, 958, 960)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(res.trades, ())

    def test_c1_blocks_same_day_reentry_but_resets_next_day(self):
        # 退行: 同日再エントリーを許す (差金決済違反) か翌日まで塞ぎ続けると赤
        def one_day(d):
            return (range_bars(d)
                    + [breakout(d), bar(d, 9, 16, 1021, 1024, 1015, 1020),
                       bar(d, 9, 20, 1005, 1008, 995, 1000),      # ストップで決済
                       bar(d, 9, 30, 1015, 1035, 1012, 1030, 300),  # 同日2回目のブレイク
                       bar(d, 9, 31, 1031, 1035, 1028, 1032),
                       bar(d, 15, 20, 1040, 1042, 1038, 1040)])
        res = run([day_input(DAY1, {CODE: one_day(DAY1)}),
                   day_input(DAY2, {CODE: one_day(DAY2)})])
        self.assertEqual(len(res.trades), 2)
        self.assertEqual({t.trading_date for t in res.trades}, {DAY1, DAY2})
        day1 = [t for t in res.trades if t.trading_date == DAY1]
        self.assertEqual(len(day1), 1)
        self.assertEqual(day1[0].exit_reason, ExitReason.STOP_LOSS)

    def test_proceeds_reusable_same_day_only_for_other_symbol(self):
        # 退行: 売却代金を同日の別銘柄買付に充当できない (または二重拘束する) と赤
        code_b = "22222"
        bars_a = (range_bars(DAY1)
                  + [breakout(DAY1), bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                     bar(DAY1, 9, 20, 1005, 1008, 995, 1000)])   # 09:20 ストップで決済
        # B は TOPIX500 区分 (呼値1円) の 4000 円帯銘柄とする。レンジ幅20円・
        # ストップ 4000 で1単元の想定損失は 2,400 円 <= R_trade に収まる。
        bars_b = ([bar(DAY1, 9, i, 4000, 4010, 3990, 4000) for i in range(15)]
                  + [bar(DAY1, 9, 30, 4015, 4025, 4012, 4020, 200),
                     bar(DAY1, 9, 31, 4021, 4024, 4015, 4020),
                     bar(DAY1, 15, 20, 4040, 4042, 4038, 4040)])
        # 資金50万円 (R_trade 2,500 = 0.5% で G1 連立と整合させ、PH-1 ヒートの
        # 日次上限 D_max=7,500 が現金再利用の検証を妨げないようにする):
        # A の1単元 (約10.2万円) を買うと残り約39.8万円では B の1単元
        # (約40.2万円) を買えない。A の売却代金 (約9.98万円) が同日中に現金へ
        # 戻って初めて B が買える。
        day = DayInput(trading_date=DAY1,
                       bars_by_code={CODE: bars_a, code_b: bars_b},
                       prev_closes={CODE: Decimal("1000"), code_b: Decimal("1000")},
                       topix500_codes=frozenset({code_b}))
        res = run([day],
                  math_cfg=math_cfg("500000"),
                  locked=LockedSizingParams(r_trade=Decimal("2500"),
                                            alpha_stop_p75=Decimal("0.02"),
                                            p_max=Decimal("1250")),
                  engine_cfg=EngineConfig(volume_participation_rate=None,
                                          apply_topix500_ticks=True))
        codes = {t.code for t in res.trades}
        self.assertIn(CODE, codes)
        self.assertIn(code_b, codes)

    def test_sizing_rejects_when_lot_loss_exceeds_r_trade(self):
        # 退行: 1単元の想定損失が R_trade 超過でも端株や上限無視で発注すると赤
        bars = range_bars(DAY1) + [breakout(DAY1),
                                   bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                   bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
        res = run([day_input(DAY1, {CODE: bars})], locked=locked("1000"))
        self.assertEqual(res.trades, ())
        self.assertGreaterEqual(res.rejected_counts.get("risk_over_r_trade", 0), 1)

    def test_subuniverse_uses_prev_close_not_same_day_price(self):
        # 退行: 当日価格で Pmax 判定し寄付き後に Pmax 以下へ落ちた銘柄へ入ると赤
        bars = range_bars(DAY1) + [breakout(DAY1),
                                   bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                   bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
        res = run([day_input(DAY1, {CODE: bars}, prev=Decimal("2000"))])
        self.assertEqual(res.trades, ())
        self.assertIn(DAY1, res.subuniverse_shortage_days)

    def test_cost_multiplier_2x_keeps_entries_changes_net(self):
        # 退行: コスト2倍でスリッページ倍化が損益へ反映されない (課金漏れ) と赤
        bars = range_bars(DAY1) + [breakout(DAY1),
                                   bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                   bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
        r1 = run([day_input(DAY1, {CODE: bars})], locked=locked("5000"))
        r2 = run([day_input(DAY1, {CODE: bars})], locked=locked("5000"),
                 cost_cfg=CostConfig(cost_multiplier=Decimal("2")))
        self.assertEqual(len(r1.trades), len(r2.trades))
        self.assertEqual(r1.trades[0].entry_time, r2.trades[0].entry_time)
        self.assertLess(r2.net_profit, r1.net_profit)

    def test_both_hit_stop_first_with_ambiguity_flag(self):
        # 退行: 同一バーでストップと利確が両方当たった際に利確を先に処理すると赤
        bars = range_bars(DAY1) + [breakout(DAY1),
                                   bar(DAY1, 9, 16, 1021, 1030, 1015, 1025),
                                   bar(DAY1, 9, 17, 1030, 1045, 990, 1000)]
        res = run([day_input(DAY1, {CODE: bars})],
                  engine_cfg=EngineConfig(take_profit_rr=Decimal("1"),
                                          volume_participation_rate=None))
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(t.ambiguity, AmbiguityFlag.BOTH_HIT_STOP_ASSUMED)

    def test_missing_open_bar_skips_day(self):
        # 退行 (RW-1 で仕様変更): 09:00 欠落日を対象外に戻す、または窓を t_open=09:01 起点の
        # [09:01, 09:16) でなく 09:00 起点/行数スライスで切って 09:15 の窓内バーで発火すると赤
        # 窓 [09:01, 09:16) = 09:01..09:14 + 09:15(H=1025) → or_high=1025, or_low=990,
        # avg_volume=(14*100+200)/15, stop=1025-0.5*35=1007.5。09:16 (C=1020) は不発火、
        # 09:17 (C=1030>1025) でシグナル確定し 09:18 の open で約定する
        bars = range_bars(DAY1, start_minute=1) + [breakout(DAY1),
                                                   bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                                                   bar(DAY1, 9, 17, 1026, 1032, 1024, 1030, 200),
                                                   bar(DAY1, 9, 18, 1031, 1034, 1029, 1032),
                                                   bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)]
        res = run([day_input(DAY1, {CODE: bars})], locked=locked("5000"))
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].entry_time,
                         datetime.combine(DAY1, time(9, 18), tzinfo=JST))


class TestLockSizing(unittest.TestCase):
    def test_lock_sizing_p75_and_pmax(self):
        # 退行: alpha_stop のパーセンタイルや Pmax の連立式がずれると赤
        locked_params = lock_sizing_from_is(
            [Decimal("0.01"), Decimal("0.02"), Decimal("0.03"), Decimal("0.04")],
            math_cfg())
        self.assertEqual(locked_params.alpha_stop_p75, Decimal("0.03"))
        self.assertEqual(locked_params.r_trade, Decimal("2500"))
        self.assertEqual(locked_params.p_max, Decimal("2500") / Decimal("3"))


def range_bars_v(day: date, v: int) -> list[MinuteBar]:
    out = []
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    for i in range(15):
        out.append(MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                             high=Decimal("1010"), low=Decimal("990"),
                             close=Decimal("1000"), volume=v))
    return out


def cap_cfg(rate: str = "0.10") -> EngineConfig:
    return EngineConfig(volume_participation_rate=Decimal(rate))


def cap_run(days, r_trade: str = "14400", capital: str = "1000000", **kw):
    kw.setdefault("engine_cfg", cap_cfg())
    return run(days, math_cfg=math_cfg(capital), locked=locked(r_trade), **kw)


class TestVolumeCap(unittest.TestCase):
    def test_cap_qty_floor_and_decimal_boundary(self):
        # 退行: 単元切り上げでG1上限を突破する, または float 丸めで1単元欠落すると赤
        from daytrade_bot.replay import _volume_cap_qty
        self.assertEqual(_volume_cap_qty(1999, Decimal("0.10")), 100)
        self.assertEqual(_volume_cap_qty(999, Decimal("0.10")), 0)
        self.assertEqual(_volume_cap_qty(2000, Decimal("0.15")), 300)
        self.assertEqual(_volume_cap_qty(0, Decimal("0.10")), 0)
        self.assertEqual(_volume_cap_qty(1000, Decimal("0.10")), 100)

    def test_cap_rate_validation(self):
        # 退行: 範囲外の参加率 (0 や 1超) を受け付けると赤
        with self.assertRaises(ValueError):
            EngineConfig(volume_participation_rate=Decimal("0"))
        with self.assertRaises(ValueError):
            EngineConfig(volume_participation_rate=Decimal("1.5"))

    def test_multi_bar_carryover_weighted_avg_and_entry_time(self):
        # 退行: 平均取得価格の単純平均化や entry_time の最終約定時刻への上書きで赤
        bars = range_bars_v(DAY1, 1000) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            bar(DAY1, 9, 17, 1031, 1040, 1025, 1035, 3000),
            bar(DAY1, 9, 18, 1041, 1050, 1035, 1045, 3000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.qty, 600)
        self.assertEqual(t.entry_time, datetime.combine(DAY1, time(9, 16), tzinfo=JST))
        expected_avg = (Decimal(300) * 1023 + Decimal(200) * 1033
                        + Decimal(100) * 1043) / Decimal(600)
        self.assertEqual(t.entry_exec_price, expected_avg)
        self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1520)

    def test_zero_volume_bar_updates_prev_and_carries_over(self):
        # 退行: 出来高0実在バーを欠落扱いして前々バー出来高を流用すると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 0),
            bar(DAY1, 9, 17, 1031, 1040, 1025, 1035, 4000),
            bar(DAY1, 9, 18, 1041, 1050, 1035, 1045, 4000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].qty, 600)
        kinds = [e.kind for e in res.events]
        self.assertIn("VOLUME_CAP_CARRYOVER", kinds)
        self.assertIn("ENTRY_PARTIAL_FILL", kinds)

    def test_causality_current_bar_volume_mutation_no_effect(self):
        # 退行: 約定バーの当バー出来高を先読みすると変異で約定結果が変わり赤 (未来参照)
        def build(v: int):
            return range_bars_v(DAY1, 100) + [
                bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 2000),
                bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, v),
                bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
            ]
        r_zero = cap_run([day_input(DAY1, {CODE: build(0)})], r_trade="4800")
        r_huge = cap_run([day_input(DAY1, {CODE: build(1000000)})], r_trade="4800")
        for r in (r_zero, r_huge):
            self.assertEqual(len(r.trades), 1)
            self.assertEqual(r.trades[0].qty, 200)
            self.assertEqual(r.trades[0].entry_exec_price, Decimal("1023"))

    def test_stop_exit_ignores_volume_cap(self):
        # 退行: エグジットへキャップを誤適用し損切りが遅延すると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 100),
            bar(DAY1, 9, 17, 1015, 1020, 990, 1000, 0),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})], r_trade="2400")
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.qty, 100)
        self.assertEqual(t.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(t.exit_time, datetime.combine(DAY1, time(9, 17), tzinfo=JST))

    def test_forced_exit_ignores_volume_cap(self):
        # 退行: 15:20強制決済へキャップを誤適用しオーバーナイト残が出ると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 0),
            bar(DAY1, 15, 20, 1040, 1042, 1038, 1040, 0),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})], r_trade="2400")
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].exit_reason, ExitReason.FORCE_CLOSE_1520)
        self.assertEqual(res.eod_leak_days, ())

    def test_gap_down_during_carryover_no_topup_partial_unfilled(self):
        # 退行: ストップ割れ寄りで繰り越し追撃買いをすると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 100),
            bar(DAY1, 9, 17, 970, 975, 965, 970, 5000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.qty, 300)
        self.assertEqual(t.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(t.exit_ref, Decimal("970"))
        self.assertEqual(res.rejected_counts.get("volume_cap_partial_unfilled"), 1)

    def test_intrabar_stop_after_carryover_fill_cancels_rest(self):
        # 退行: 当バー場中ストップ後に残 pending を放置すると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            bar(DAY1, 9, 17, 1002, 1010, 975, 990, 2000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.qty, 500)
        self.assertEqual(t.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(t.exit_ref, Decimal("1000"))
        self.assertEqual(res.rejected_counts.get("volume_cap_partial_unfilled"), 1)

    def test_cutoff_1518_unfilled_zero_fill(self):
        # 退行: キャップ0続きで1株も約定しない注文が15:18で失効記録されないと赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 500),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 0),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(res.trades, ())
        self.assertEqual(res.rejected_counts.get("volume_cap_unfilled"), 1)

    def test_cutoff_1518_partial_then_forced_exit(self):
        # 退行: 15:18で既成立ポジションまで消す, または残取消の記録が欠けると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 100),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].qty, 300)
        self.assertEqual(res.trades[0].exit_reason, ExitReason.FORCE_CLOSE_1520)
        self.assertEqual(res.rejected_counts.get("volume_cap_partial_unfilled"), 1)

    def test_insufficient_cash_on_carryover_discards_remainder_only(self):
        # 退行: 繰り越しスライスの現金チェック漏れで現金マイナス化すると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            bar(DAY1, 9, 17, 5000, 5010, 4990, 5000, 2000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})], capital="800000")
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].qty, 300)
        self.assertEqual(res.rejected_counts.get("insufficient_cash"), 1)

    def test_cap_disabled_fills_full_qty_in_one_bar(self):
        # 退行: キャップ無効化 (None) で旧挙動の全量一括約定に戻らないと赤
        bars = range_bars_v(DAY1, 1000) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = run([day_input(DAY1, {CODE: bars})], locked=locked("14400"))
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.qty, 600)
        self.assertEqual(t.entry_exec_price, Decimal("1023"))
        self.assertEqual(t.entry_time, datetime.combine(DAY1, time(9, 16), tzinfo=JST))

    def test_day_boundary_prev_volume_not_leaked(self):
        # 退行: 前日15:30大引け出来高が翌朝のキャップ参照へ漏れると赤
        day1 = range_bars_v(DAY1, 100) + [bar(DAY1, 15, 30, 1000, 1005, 995, 1000, 500000)]
        day2 = range_bars_v(DAY2, 100) + [
            bar(DAY2, 9, 15, 1015, 1025, 1012, 1020, 500),
            bar(DAY2, 9, 16, 1021, 1030, 1015, 1025, 3000),
            bar(DAY2, 9, 17, 1031, 1040, 1025, 1035, 3000),
            bar(DAY2, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: day1}), day_input(DAY2, {CODE: day2})],
                      r_trade="2400")
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].trading_date, DAY2)
        self.assertEqual(res.trades[0].entry_time,
                         datetime.combine(DAY2, time(9, 17), tzinfo=JST))


class TestVolumeCapReviewFixes(unittest.TestCase):
    """agy一次レビュー (volcap-review) の MAJOR 3件 + MINOR への対応テスト。"""

    def test_cash_limited_first_fill_discards_remainder_immediately(self):
        # 退行: キャップ未発動の初回注文で現金不足の切り下げ残を繰り越すと
        # ENTRY_PARTIAL_FILL のまま残が滞留し、後段でサイレント消滅/誤分類すると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 1000000),
            bar(DAY1, 9, 16, 2000, 2010, 1990, 2000, 1000000),
            bar(DAY1, 15, 20, 2000, 2010, 1990, 2000, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})], capital="400000")
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.qty, 100)
        self.assertEqual(t.entry_time, datetime.combine(DAY1, time(9, 16), tzinfo=JST))
        self.assertEqual(res.rejected_counts.get("insufficient_cash"), 1)
        kinds = [e.kind for e in res.events]
        self.assertNotIn("ENTRY_PARTIAL_FILL", kinds)
        self.assertNotIn("after_entry_cutoff_1518", res.rejected_counts)
        self.assertNotIn("volume_cap_unfilled", res.rejected_counts)
        self.assertNotIn("volume_cap_partial_unfilled", res.rejected_counts)

    def test_unfilled_order_below_stop_at_open_is_cancelled(self):
        # 退行: 未約定注文がストップ割れの始値で新規約定し即ストップ決済の往復損失になると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 1000000),
            bar(DAY1, 9, 16, 970, 975, 960, 970, 1000000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(res.trades, ())
        self.assertEqual(res.rejected_counts.get("stop_already_breached"), 1)

    def test_duplicate_bar_ts_raises(self):
        # 退行: 同一tsの重複バーを辞書上書きで吸収すると当バー出来高が前バー参照へ混入 (未来参照) し赤
        dup = bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 999999)
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000), dup,
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
        ]
        with self.assertRaises(ValueError):
            cap_run([day_input(DAY1, {CODE: bars})])

    def test_off_date_bars_are_ignored(self):
        # 退行: 前日バーが混入するとレンジ算出の日付がずれ全シグナルが消える/出来高が漏れると赤
        base = range_bars_v(DAY1, 1000) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        prev_day = date(2026, 11, 30)
        polluted = [bar(prev_day, 9, 5, 99999, 99999, 99999, 99999, 999999)] + base
        r_base = cap_run([day_input(DAY1, {CODE: base})])
        r_polluted = cap_run([day_input(DAY1, {CODE: polluted})])
        self.assertEqual(len(r_base.trades), 1)
        self.assertEqual(r_polluted.trades, r_base.trades)
        self.assertEqual(r_polluted.net_profit, r_base.net_profit)

    def test_net_pnl_exact_with_nonterminating_weighted_average(self):
        # 退行: 加重平均取得価格の Decimal 除算丸めで net_pnl と現金変動が微小乖離すると赤
        bars = range_bars_v(DAY1, 1000) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            bar(DAY1, 9, 17, 1031, 1040, 1025, 1035, 3000),
            bar(DAY1, 9, 18, 1041, 1050, 1035, 1045, 3000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        # 取得原価 300*1023+200*1033+100*1043=617,800 / 売却 600*1048=628,800 / 手数料0
        self.assertEqual(res.trades[0].net_pnl, Decimal("11000"))
        self.assertEqual(res.net_profit, Decimal("11000"))


class TestVolcapFixReview2(unittest.TestCase):
    """agy一次レビュー (volcap-fix-review) の MAJOR-1 + MINOR-1/2/4 への対応テスト。"""

    def test_carryover_then_zero_cash_fill_emits_cancelled_unfilled(self):
        # 退行: 部分約定後の次バーで現金不足0株取消になった際 CANCELLED_UNFILLED が欠落すると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            bar(DAY1, 9, 17, 5000, 5010, 4990, 5000, 2000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})], capital="800000")
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].qty, 300)
        self.assertEqual(res.rejected_counts.get("insufficient_cash"), 1)
        self.assertIn("CANCELLED_UNFILLED", [e.kind for e in res.events])

    def test_first_bar_capped_and_zero_cash_fill_emits_cancelled_unfilled(self):
        # 退行: 初回バーでキャップ発動かつ現金不足0株取消の経路でイベントが欠落すると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 20000, 20010, 19990, 20000, 2000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(res.trades, ())
        self.assertEqual(res.rejected_counts.get("insufficient_cash"), 1)
        self.assertIn("CANCELLED_UNFILLED", [e.kind for e in res.events])

    def test_naive_ts_bar_raises(self):
        # 退行: tzなしバーがサイレントに全バー無視されシグナルが消えると赤
        naive = MinuteBar(
            ts=datetime.combine(DAY1, time(9, 0)),
            open=Decimal("1000"), high=Decimal("1010"), low=Decimal("990"),
            close=Decimal("1000"), volume=100)
        with self.assertRaises(ValueError):
            cap_run([day_input(DAY1, {CODE: [naive]})])

    def test_nonpositive_open_or_negative_volume_raises(self):
        # 退行: open<=0 バーで ZeroDivision/誤分類, volume<0 が素通りすると赤
        bad_open = MinuteBar(
            ts=datetime.combine(DAY1, time(9, 0), tzinfo=JST),
            open=Decimal("0"), high=Decimal("1010"), low=Decimal("990"),
            close=Decimal("1000"), volume=100)
        with self.assertRaises(ValueError):
            cap_run([day_input(DAY1, {CODE: [bad_open]})])
        bad_vol = MinuteBar(
            ts=datetime.combine(DAY1, time(9, 0), tzinfo=JST),
            open=Decimal("1000"), high=Decimal("1010"), low=Decimal("990"),
            close=Decimal("1000"), volume=-1)
        with self.assertRaises(ValueError):
            cap_run([day_input(DAY1, {CODE: [bad_vol]})])

    def test_all_bars_filtered_code_still_counts_preopen_ucap1(self):
        # 退行: UCAP-1に反し当日0バー銘柄を寄付き前母数から落とすと赤
        # CODE2 は前日バーのみでも d-1 適格なら枠と母数を消費する
        code2 = "22222"
        prev_day = date(2026, 11, 30)
        bars2 = [bar(prev_day, 9, 0, 1000, 1010, 990, 1000, 100)]
        bars1 = range_bars_v(DAY1, 1000) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        inp = DayInput(trading_date=DAY1, bars_by_code={CODE: bars1, code2: bars2},
                       prev_closes={CODE: Decimal("1000"), code2: Decimal("1000")})
        cfg_math = G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6,
                                min_subuniverse_size=2)
        res = run([inp], engine_cfg=cap_cfg(), math_cfg=cfg_math, locked=locked("14400"))
        self.assertEqual(res.subuniverse_shortage_days, ())
        self.assertTrue(all(t.code == CODE for t in res.trades))

    def test_topup_skipped_when_open_above_tp(self):
        # 退行: 利確水準超え始値で買い増しした直後に同バー利確され往復コスト損が発生すると赤
        cfg = EngineConfig(volume_participation_rate=Decimal("0.10"),
                           take_profit_rr=Decimal("1"))
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            # tp = entry_ref(1020) + 1*(1020-1000) = 1040。始値1050は tp 超え
            bar(DAY1, 9, 17, 1050, 1060, 1045, 1055, 3000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = run([day_input(DAY1, {CODE: bars})], engine_cfg=cfg,
                  math_cfg=math_cfg(), locked=locked("14400"))
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        # 買い増しされず初回約定分 (300株) のまま利確決済される
        self.assertEqual(t.qty, 300)
        self.assertEqual(t.exit_reason, ExitReason.TAKE_PROFIT)


class TestVolcapFix2Review(unittest.TestCase):
    """agy一次レビュー (volcap-fix2-review) の MINOR-1/2/3 への対応テスト。"""

    def test_step3_stop_close_cancels_pending_remainder(self):
        # 退行: ステップ3のストップ決済で pending 残注文が残留し次バーで新規約定すると赤
        bars = range_bars_v(DAY1, 100) + [
            bar(DAY1, 9, 15, 1015, 1025, 1012, 1020, 3000),
            bar(DAY1, 9, 16, 1021, 1030, 1015, 1025, 2000),
            # 始値がストップ (1000) 以下: ステップ2は買い増しをスキップしステップ3で決済
            bar(DAY1, 9, 17, 990, 995, 980, 985, 3000),
            # 残注文が残っていればここで新規エントリーしてしまうバー
            bar(DAY1, 9, 18, 1030, 1040, 1025, 1035, 3000),
            bar(DAY1, 15, 20, 1050, 1052, 1048, 1050, 1000),
        ]
        res = cap_run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.qty, 300)
        self.assertEqual(t.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(t.exit_ref, Decimal("990"))
        self.assertEqual(res.rejected_counts.get("volume_cap_partial_unfilled"), 1)
        self.assertIn("CANCELLED_UNFILLED", [e.kind for e in res.events])

    def test_invalid_ohlc_bars_raise(self):
        # 退行: high/low/close の非正値・不整合・非有限値が通過し異常価格で決済されると赤
        base = dict(ts=datetime.combine(DAY1, time(9, 0), tzinfo=JST),
                    open=Decimal("1000"), high=Decimal("1010"), low=Decimal("990"),
                    close=Decimal("1000"), volume=100)
        cases = [
            dict(high=Decimal("980")),                    # high < low
            dict(close=Decimal("0")),                     # close <= 0
            dict(low=Decimal("-5")),                      # low <= 0
            dict(high=Decimal("Infinity")),               # 非有限値
            dict(open=Decimal("NaN")),                    # 非有限値 (NaN)
            dict(high=Decimal("1005"), close=Decimal("1020")),  # close > high
        ]
        for override in cases:
            with self.subTest(override=override):
                with self.assertRaises(ValueError):
                    cap_run([day_input(DAY1, {CODE: [MinuteBar(**{**base, **override})]})])

    def test_tz_without_utcoffset_raises(self):
        # 退行: utcoffset が None を返す tzinfo を aware と誤認して素通りすると赤
        from datetime import tzinfo as _tzinfo

        class NoOffset(_tzinfo):
            def utcoffset(self, dt):
                return None

            def dst(self, dt):
                return None

        bad = MinuteBar(
            ts=datetime.combine(DAY1, time(9, 0), tzinfo=NoOffset()),
            open=Decimal("1000"), high=Decimal("1010"), low=Decimal("990"),
            close=Decimal("1000"), volume=100)
        with self.assertRaises(ValueError):
            cap_run([day_input(DAY1, {CODE: [bad]})])

    def test_utc_bars_normalized_to_jst_same_result(self):
        # 退行: UTC 表記のバー混在で JST 正規化されず約定時刻・結果がずれると赤
        from datetime import timezone

        def utc_bar(hh, mm, o, h, l, c, v=100):
            return MinuteBar(
                ts=datetime.combine(DAY1, time(hh, mm), tzinfo=timezone.utc),
                open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
                close=Decimal(str(c)), volume=v)

        # 00:00-00:14 UTC = 09:00-09:14 JST のレンジ、00:15 UTC ブレイク、06:20 UTC = 15:20 JST
        bars = [utc_bar(0, i, 1000, 1010, 990, 1000) for i in range(15)]
        bars += [utc_bar(0, 15, 1015, 1025, 1012, 1020, 200),
                 utc_bar(0, 16, 1030, 1035, 1028, 1032),
                 utc_bar(6, 20, 1040, 1042, 1038, 1040)]
        res = run([day_input(DAY1, {CODE: bars})])
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.entry_time, datetime.combine(DAY1, time(9, 16), tzinfo=JST))
        self.assertEqual(t.entry_time.tzinfo, JST)
        self.assertEqual(t.exit_reason, ExitReason.FORCE_CLOSE_1520)


class TestEv1Guards(unittest.TestCase):
    """EV-1: CA日除外・ストップ高約定抑止・ストップ安張り付き翌日繰越決済。
    prev_close=1000 (day_input 既定) のとき price_limit_guard のテーブルで
    upper_limit=1300・lower_limit=700。既定 apply_ev1_guards=False では
    run() 既定の挙動から変化しないことを別途回帰確認する。
    """

    def test_corporate_action_day_skips_entry_then_next_day_enters(self):
        # 退行: CA当日 (adj_factor!=1) に新規エントリーしてしまう、または
        # 翌日 (factor=1) まで誤って抑止が続くと赤
        def one_day(d):
            return (range_bars(d) + [breakout(d), bar(d, 9, 16, 1021, 1024, 1015, 1020),
                                     bar(d, 15, 20, 1040, 1042, 1038, 1040)])
        day1 = DayInput(trading_date=DAY1, bars_by_code={CODE: one_day(DAY1)},
                        prev_closes={CODE: Decimal("1000")},
                        adj_factors={CODE: Decimal("0.5")})
        day2 = DayInput(trading_date=DAY2, bars_by_code={CODE: one_day(DAY2)},
                        prev_closes={CODE: Decimal("1000")})
        res = run([day1, day2], engine_cfg=EngineConfig(
            volume_participation_rate=None, apply_ev1_guards=True))
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].trading_date, DAY2)
        self.assertGreaterEqual(res.rejected_counts.get("corporate_action_day_skip", 0), 1)

    def test_limit_down_locked_bars_carry_over_to_next_day(self):
        # 退行: ストップ安張り付きバーしかない日に当日決済してしまう、または
        # 翌日へ持ち越されず OVERNIGHT_ANOMALY のまま終わると赤
        bars_day1 = (range_bars(DAY1)
                    + [breakout(DAY1), bar(DAY1, 9, 16, 1021, 1024, 1015, 1020),
                       bar(DAY1, 9, 20, 700, 700, 700, 700)])
        bars_day2 = [bar(DAY2, 9, 0, 1005, 1008, 1002, 1005)]
        res = run([day_input(DAY1, {CODE: bars_day1}), day_input(DAY2, {CODE: bars_day2})],
                  engine_cfg=EngineConfig(volume_participation_rate=None,
                                          apply_ev1_guards=True))
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE)
        self.assertEqual(t.exit_time, datetime.combine(DAY2, time(9, 0), tzinfo=JST))
        self.assertEqual(t.exit_ref, Decimal("1005"))
        self.assertEqual(res.limit_down_carryover_count, 1)
        self.assertEqual(res.eod_leak_days, ())

    def test_missing_bars_after_force_close_carry_over_to_next_day(self):
        # 退行: 強制決済時刻以降に実在バーが無い日に OVERNIGHT_ANOMALY のまま終わり、
        # 翌営業日へ繰越決済されないと赤
        bars_day1 = (range_bars(DAY1)
                    + [breakout(DAY1), bar(DAY1, 9, 16, 1021, 1024, 1015, 1020)])
        bars_day2 = [bar(DAY2, 9, 0, 1005, 1008, 1002, 1005)]
        res = run([day_input(DAY1, {CODE: bars_day1}), day_input(DAY2, {CODE: bars_day2})],
                  engine_cfg=EngineConfig(volume_participation_rate=None,
                                          apply_ev1_guards=True))
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.exit_reason, ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE)
        self.assertEqual(res.limit_down_carryover_count, 1)
        self.assertEqual(res.eod_leak_days, ())

    def test_overnight_anomaly_unchanged_when_ev1_guards_disabled(self):
        # 退行: apply_ev1_guards=False でも新しい日跨ぎ持ち越し機構が発火し、
        # 旧既定挙動 (当日即時の異常隔離・翌日への引き継ぎなし) と食い違うと赤
        bars_day1 = (range_bars(DAY1)
                    + [breakout(DAY1), bar(DAY1, 9, 16, 1021, 1024, 1015, 1020)])
        bars_day2 = [bar(DAY2, 9, 0, 1005, 1008, 1002, 1005)]
        res = run([day_input(DAY1, {CODE: bars_day1}), day_input(DAY2, {CODE: bars_day2})])
        self.assertEqual(res.trades, ())
        self.assertEqual(res.eod_leak_days, (DAY1,))
        self.assertIn("OVERNIGHT_ANOMALY", [e.kind for e in res.events])
        self.assertEqual(res.limit_down_carryover_count, 0)

    def test_limit_up_locked_open_defers_fill_to_next_normal_bar(self):
        # 退行: 次バー open が値幅上限(1300)と等しいバーで約定してしまう、または
        # 以後の通常バーへ繰り越さず永久に取消してしまうと赤
        bars = (range_bars(DAY1)
               + [breakout(DAY1),
                  bar(DAY1, 9, 16, 1300, 1305, 1295, 1300),
                  bar(DAY1, 9, 17, 1035, 1040, 1030, 1035),
                  bar(DAY1, 15, 20, 1040, 1042, 1038, 1040)])
        res = run([day_input(DAY1, {CODE: bars})],
                  engine_cfg=EngineConfig(volume_participation_rate=None,
                                          apply_ev1_guards=True))
        self.assertEqual(len(res.trades), 1)
        t = res.trades[0]
        self.assertEqual(t.entry_time, datetime.combine(DAY1, time(9, 17), tzinfo=JST))


if __name__ == "__main__":
    unittest.main()
