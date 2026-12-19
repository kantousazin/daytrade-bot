"""SP-19 N6: replay の NONORB 等価化 (終値確定ストップ／オフセット型
ストップ／同一銘柄の後続インテント) のテスト。合成データのみ。

各テストには「どの退行で赤になるか」を1行コメントで明記する。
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
from daytrade_bot.nonorb_cand3_driver import (  # noqa: E402
    cand3_intents_for_day, to_order_intent as cand3_to_order_intent)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, ExitReason, G1MathConfig, LockedSizingParams,
    run_historical_replay)
from daytrade_bot.session_momentum import (  # noqa: E402
    SessionMomentumParams, run_session_momentum_day)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402
from daytrade_bot.strategy_plugin import PluginOrderIntent  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 12, 1)
CODE = "11111"


def bar(hh, mm, o, h, l, c, v=10000, day=DAY):
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def day_input(bars, code=CODE, prev="1000"):
    return DayInput(trading_date=DAY, bars_by_code={code: bars},
                    prev_closes={code: Decimal(prev)})


def run(days, intents, **kw):
    kw.setdefault("math_cfg", G1MathConfig(capital_c2=Decimal("1000000"),
                                           loss_streak_k=6))
    kw.setdefault("locked", LockedSizingParams(
        r_trade=Decimal("2500"), alpha_stop_p75=Decimal("0.02"),
        p_max=Decimal("1250")))
    kw.setdefault("engine_cfg", EngineConfig(volume_participation_rate=None))
    return run_historical_replay(days, external_intents={DAY: intents}, **kw)


def intent(ts_hh, ts_mm, ref, stop, **kw):
    return PluginOrderIntent(
        symbol=CODE, ref_price=Decimal(str(ref)), stop_price=Decimal(str(stop)),
        ts=datetime.combine(DAY, time(ts_hh, ts_mm), tzinfo=JST), **kw)


class TestCloseConfirmStop(unittest.TestCase):
    def _bars(self, mid):
        return [bar(9, 15, 1020, 1022, 1018, 1020),
                bar(9, 16, 1020, 1024, 1018, 1022)] + mid + [
                bar(15, 20, 1030, 1031, 1029, 1030)]

    def test_low_touch_without_close_does_not_exit(self):
        # 退行: close_confirm でも安値タッチで同一バー決済すると CAND1/CAND3 登録とずれる
        bars = self._bars([bar(9, 17, 1022, 1023, 995, 1015),   # low<stop, close>stop
                           bar(9, 18, 1015, 1016, 1010, 1012)])
        it = intent(9, 15, 1020, 1000, stop_trigger="close_confirm")
        result = run([day_input(bars)], (it,))
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason,
                         ExitReason.FORCE_CLOSE_1520)

    def test_close_at_or_below_stop_exits_next_bar_open(self):
        # 退行: 終値確定を次バー open でなく同一バー stop 価格で決済すると約定価格が変わる
        bars = self._bars([bar(9, 17, 1022, 1023, 1005, 1012),
                           bar(9, 18, 998, 999, 990, 995),    # close<=stop で確定
                           bar(9, 19, 985, 990, 980, 988)])   # 次バー open=985 で決済
        it = intent(9, 15, 1020, 1000, stop_trigger="close_confirm")
        result = run([day_input(bars)], (it,))
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, ExitReason.STOP_LOSS_CLOSE_CONFIRM)
        self.assertEqual(trade.exit_time,
                         datetime.combine(DAY, time(9, 19), tzinfo=JST))
        self.assertEqual(trade.exit_ref, Decimal("985"))

    def test_stop_reason_survives_next_bar_after_1520(self):
        # 退行: 確定後の次バーが 15:20 以降だと強制決済理由に化けると session_momentum とずれる
        bars = [bar(9, 15, 1020, 1022, 1018, 1020),
                bar(9, 16, 1020, 1024, 1018, 1022),
                bar(15, 19, 1010, 1012, 995, 998),   # close<=stop で確定
                bar(15, 20, 990, 992, 988, 990)]     # 次バー open でストップ決済
        it = intent(9, 15, 1020, 1000, stop_trigger="close_confirm")
        result = run([day_input(bars)], (it,))
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, ExitReason.STOP_LOSS_CLOSE_CONFIRM)
        self.assertEqual(trade.exit_ref, Decimal("990"))

    def test_default_intrabar_unchanged(self):
        # 退行: 既定 intrabar_low の同一バー stop 価格決済が変わると既存候補の検証が無効になる
        bars = self._bars([bar(9, 17, 1022, 1023, 995, 1015)])
        it = intent(9, 15, 1020, 1000)
        result = run([day_input(bars)], (it,))
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(trade.exit_ref, Decimal("1000"))
        self.assertEqual(trade.exit_time,
                         datetime.combine(DAY, time(9, 17), tzinfo=JST))


class TestOffsetStop(unittest.TestCase):
    def test_stop_fixed_at_first_fill_open_minus_width(self):
        # 退行: 実ストップを推定 (ref-W) のまま使うと約定 open との差で決済水準がずれる
        bars = [bar(12, 30, 1030, 1040, 1029, 1038),   # シグナルバー
                bar(12, 31, 1039, 1042, 1036, 1040),   # 約定 open=1039 → stop=1023
                bar(12, 32, 1040, 1041, 1023, 1035),   # low=1023 (実stop) にタッチ
                bar(15, 20, 1045, 1046, 1044, 1045)]
        it = intent(12, 30, 1038, 1022, stop_width=Decimal("16"))
        result = run([day_input(bars)], (it,))
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(trade.exit_ref, Decimal("1023"))

    def test_partial_fill_does_not_refix_stop(self):
        # 退行: 部分約定の2回目約定 open でストップを再固定すると初回基準が壊れる
        bars = [bar(12, 30, 1030, 1040, 1029, 1038, v=2500),  # cap 250→200株
                bar(12, 31, 1039, 1042, 1036, 1040, v=100000),  # 1回目 open=1039
                bar(12, 32, 1050, 1052, 1048, 1051),            # 残り約定 open=1050
                bar(12, 33, 1051, 1052, 1030, 1045),  # low=1030: 実stop1023では不発、
                # 再固定 (1050-16=1034) なら発火する水準
                bar(15, 20, 1045, 1046, 1044, 1045)]
        it = intent(12, 30, 1038, 1022, stop_width=Decimal("16"))
        result = run([day_input(bars)], (it,),
                     locked=LockedSizingParams(
                         r_trade=Decimal("10000"),
                         alpha_stop_p75=Decimal("0.02"), p_max=Decimal("1250")),
                     engine_cfg=EngineConfig(
                         volume_participation_rate=Decimal("0.10")))
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].exit_reason,
                         ExitReason.FORCE_CLOSE_1520)


class TestSubsequentIntents(unittest.TestCase):
    def _bars(self):
        return [bar(9, 15, 1020, 1022, 1018, 1020),
                bar(9, 16, 1020, 1022, 1018, 1020),
                bar(9, 20, 1020, 1022, 1018, 1020),
                bar(9, 21, 1020, 1024, 1018, 1022),
                bar(9, 22, 1022, 1024, 1020, 1023),
                bar(15, 20, 1030, 1031, 1029, 1030)]

    def test_second_intent_fills_after_first_rejected(self):
        # 退行: 先頭インテントの棄却で同日同銘柄がロックされると約定時ロックの裁定とずれる
        first = intent(9, 15, 1020, 1019)    # 幅1 → CM-2 棄却
        second = intent(9, 20, 1020, 1000)   # 幅20 → 約定する
        result = run([day_input(self._bars())], (first, second))
        self.assertEqual(len(result.trades), 1)
        self.assertEqual(result.trades[0].entry_time,
                         datetime.combine(DAY, time(9, 21), tzinfo=JST))
        self.assertEqual(result.rejected_counts.get("min_stop_width_cm2"), 1)

    def test_filled_first_intent_blocks_second_via_c1(self):
        # 退行: 約定済み銘柄へ後続インテントが再エントリーすると C-1 違反になる
        first = intent(9, 15, 1020, 1000)
        second = intent(9, 20, 1020, 1000)
        bars = [bar(9, 15, 1020, 1022, 1018, 1020),
                bar(9, 16, 1020, 1024, 1018, 1022),
                bar(9, 17, 1022, 1023, 995, 1010),   # intrabar stop で決済
                bar(9, 20, 1020, 1022, 1018, 1020),
                bar(9, 21, 1020, 1024, 1018, 1022),
                bar(15, 20, 1030, 1031, 1029, 1030)]
        result = run([day_input(bars)], (first, second))
        self.assertEqual(len(result.trades), 1)

    def test_duplicate_symbol_ts_rejected_but_distinct_ts_ok(self):
        # 退行: (銘柄,ts) 重複を通すと同じシグナルの二重計上になる／異ts まで拒否すると後続が使えない
        a = intent(9, 15, 1020, 1000)
        with self.assertRaises(ValueError):
            run([day_input(self._bars())], (a, a))
        b = intent(9, 20, 1020, 1000)
        result = run([day_input(self._bars())], (a, b))
        self.assertEqual(len(result.trades), 1)  # a が約定し b は C-1 で止まる

    def test_invalid_trigger_and_width_fail_closed(self):
        # 退行: 不正な stop_trigger／stop_width 不整合を通すと未定義の決済規約が混入する
        with self.assertRaises(ValueError):
            intent(9, 15, 1020, 1000, stop_trigger="bogus")
        with self.assertRaises(ValueError):
            intent(9, 15, 1020, 1005, stop_width=Decimal("16"))  # ref-W=1004 ≠ 1005


class TestCand3Equivalence(unittest.TestCase):
    PARAMS = SessionMomentumParams.from_registry()
    C3DAY = date(2026, 3, 2)
    CODE3 = "72030"

    def _bars(self, tail):
        am = [bar(9, 0, 1000, 1005, 998, 1004, day=self.C3DAY),
              bar(10, 0, 1004, 1020, 1003, 1018, day=self.C3DAY),
              bar(11, 30, 1018, 1030, 1015, 1030, day=self.C3DAY)]
        sig = bar(12, 30, 1030, 1040, 1029, 1038, v=20000, day=self.C3DAY)
        return am + [sig] + tail

    def _run_replay(self, bars):
        day = DayInput(trading_date=self.C3DAY,
                       bars_by_code={self.CODE3: bars},
                       prev_closes={self.CODE3: Decimal("1000")})
        res = cand3_intents_for_day(day, self.PARAMS)
        self.assertEqual(len(res.intents), 1)
        it = cand3_to_order_intent(res.intents[0])
        self.assertEqual(it.stop_trigger, "close_confirm")
        self.assertEqual(it.stop_width, Decimal("16"))
        return run_historical_replay(
            [day], math_cfg=G1MathConfig(capital_c2=Decimal("1000000"),
                                         loss_streak_k=6),
            locked=LockedSizingParams(r_trade=Decimal("2500"),
                                      alpha_stop_p75=Decimal("0.02"),
                                      p_max=Decimal("1250")),
            engine_cfg=EngineConfig(volume_participation_rate=None),
            external_intents={self.C3DAY: (it,)})

    def test_stop_equivalence_with_session_momentum(self):
        # 退行: replay と自己シミュレータで時刻・生値・理由がずれると Stage1 参照と比べられない
        tail = [bar(12, 31, 1039, 1042, 1036, 1040, day=self.C3DAY),
                bar(12, 32, 1040, 1041, 1022, 1035, day=self.C3DAY),  # low<stop, close>stop
                bar(12, 33, 1035, 1036, 1015, 1020, day=self.C3DAY),  # close<=stop(1023)
                bar(12, 34, 1018, 1020, 1015, 1019, day=self.C3DAY),  # 次バー open 決済
                bar(15, 20, 1045, 1046, 1044, 1045, day=self.C3DAY)]
        bars = self._bars(tail)
        ref_trade, skips = run_session_momentum_day(
            self.CODE3, self.C3DAY, bars, self.PARAMS)
        self.assertIsNotNone(ref_trade, skips)
        result = self._run_replay(bars)
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.entry_time, ref_trade.entry_time)
        self.assertEqual(trade.entry_ref, ref_trade.entry_price)
        self.assertEqual(trade.exit_time, ref_trade.exit_time)
        self.assertEqual(trade.exit_ref, ref_trade.exit_price)
        self.assertEqual(trade.exit_reason.value, ref_trade.exit_reason)
        # net_pnl は CostModel 再計算と一致する (コストは replay 共通規約)
        cm = CostModel(CostConfig())
        entry_exec = cm.market_fill_price("buy", trade.entry_ref)
        exit_exec = cm.market_fill_price("sell", trade.exit_ref)
        expected = (exit_exec * trade.qty - entry_exec * trade.qty
                    - cm.commission(1) - cm.commission(1))
        self.assertEqual(trade.net_pnl, expected)

    def test_force_close_equivalence_with_session_momentum(self):
        # 退行: ストップ不成立時の強制決済 (15:20 open) の時刻・理由がずれると等価性が崩れる
        tail = [bar(12, 31, 1039, 1042, 1036, 1040, day=self.C3DAY),
                bar(15, 20, 1045, 1046, 1044, 1045, day=self.C3DAY)]
        bars = self._bars(tail)
        ref_trade, skips = run_session_momentum_day(
            self.CODE3, self.C3DAY, bars, self.PARAMS)
        self.assertIsNotNone(ref_trade, skips)
        result = self._run_replay(bars)
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_time, ref_trade.exit_time)
        self.assertEqual(trade.exit_ref, ref_trade.exit_price)
        self.assertEqual(trade.exit_reason.value, ref_trade.exit_reason)


if __name__ == "__main__":
    unittest.main()
