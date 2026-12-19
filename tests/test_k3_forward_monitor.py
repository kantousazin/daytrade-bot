"""K-3 / MON-1 フォワード性能劣化モニターのテスト。

各テストは「どの退行で赤になるか」を docstring に明記する。
"""
import json
import math
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.k3_forward_monitor import (  # noqa: E402
    ForwardTrade,
    LockedBaseline,
    MonitorStatus,
    RecoveryRoute,
    evaluate_forward_performance,
    plan_degraded_recovery,
    record_forward_decay_retirement,
)
from daytrade_bot.p5_safety_priority import KillLevel, KillSwitch, OrderKind  # noqa: E402

DAY0 = date(2026, 1, 5)


def make_trades(values, days=10):
    """values を days 営業日に均等に割り付ける (稼働日数を明示的に作る)。"""
    trades = []
    per = math.ceil(len(values) / days)
    for i, v in enumerate(values):
        trades.append(ForwardTrade(day=DAY0 + timedelta(days=i // per), net_bps=v))
    return trades


class TestInsufficientSample(unittest.TestCase):
    def test_few_trades_never_degraded(self):
        # 退行検知: サンプル不足でも DEGRADED/ENTRY_HALT が発火すると赤
        ks = KillSwitch()
        trades = make_trades([-50.0] * 29, days=10)
        rep = evaluate_forward_performance(
            trades, LockedBaseline(20.0, 0.5), kill_switch=ks
        )
        self.assertIs(rep.status, MonitorStatus.INSUFFICIENT_SAMPLE)
        self.assertFalse(rep.entry_halt_engaged)
        self.assertIs(ks.level, KillLevel.NONE)
        self.assertIsNone(rep.mean_bps)

    def test_few_operating_days_never_degraded(self):
        # 退行検知: 稼働5営業日未満で判定すると赤
        trades = make_trades([-50.0] * 40, days=4)
        rep = evaluate_forward_performance(trades, LockedBaseline(20.0, 0.5))
        self.assertIs(rep.status, MonitorStatus.INSUFFICIENT_SAMPLE)
        self.assertEqual(rep.operating_days, 4)


class TestWarnAndDegraded(unittest.TestCase):
    def test_haircut_stays_warn(self):
        # 退行検知: PF>=1.15 の黒字ヘアカットが DEGRADED に化けると赤
        values = [60.0] * 30 + [-40.0] * 10  # mean 35, PF 4.5, t_base ~ -2.16
        rep = evaluate_forward_performance(
            make_trades(values), LockedBaseline(50.0, 0.6)
        )
        self.assertIs(rep.status, MonitorStatus.WARN)
        self.assertGreaterEqual(rep.profit_factor, 1.15)
        self.assertGreater(rep.mean_bps, 0)
        self.assertLess(rep.t_base, -2.0)
        self.assertFalse(rep.entry_halt_engaged)

    def test_expectancy_decay_fires_entry_halt_only(self):
        # 退行検知: 期待値劣化で ENTRY_HALT が発火しない/HARD_STOP 化すると赤
        ks = KillSwitch()
        values = [-12.0, -8.0] * 20
        rep = evaluate_forward_performance(
            make_trades(values), LockedBaseline(20.0, 0.5), kill_switch=ks
        )
        self.assertIs(rep.status, MonitorStatus.DEGRADED)
        self.assertIn("A", rep.channels)
        self.assertTrue(rep.entry_halt_engaged)
        self.assertIs(ks.level, KillLevel.ENTRY_HALT)
        # 決済優越: ENTRY_HALT 中も決済売りは通る
        self.assertTrue(ks.check(OrderKind.EXIT_SELL).allowed)
        self.assertFalse(ks.check(OrderKind.NEW_BUY).allowed)

    def test_win_rate_collapse_channel_b(self):
        # 退行検知: 勝率崩壊 (二項 p<0.01, PF<1.15) を見逃すと赤
        values = [150.0] * 5 + [-20.0] * 35  # mean +1.25, PF ~1.07, wins 5/40
        rep = evaluate_forward_performance(
            make_trades(values), LockedBaseline(5.0, 0.5)
        )
        self.assertIs(rep.status, MonitorStatus.DEGRADED)
        self.assertEqual(rep.channels, ("B",))
        self.assertLess(rep.binomial_p, 0.01)

    def test_healthy_window_is_ok(self):
        # 退行検知: 健全な実績を WARN/DEGRADED と誤判定すると赤
        values = [60.0] * 25 + [-40.0] * 15  # mean 22.5 vs mu0 20
        rep = evaluate_forward_performance(
            make_trades(values), LockedBaseline(20.0, 0.55)
        )
        self.assertIs(rep.status, MonitorStatus.OK)

    def test_rolling_window_uses_last_50(self):
        # 退行検知: 50件以上で累積全件評価に戻ると初期の悪い区間で赤
        values = [-100.0] * 10 + [30.0] * 50
        rep = evaluate_forward_performance(
            make_trades(values, days=12), LockedBaseline(20.0, 0.5)
        )
        self.assertEqual(rep.total_trades, 60)
        self.assertEqual(rep.window_trades, 50)
        self.assertIs(rep.status, MonitorStatus.OK)
        self.assertEqual(rep.mean_bps, 30.0)


class TestValidation(unittest.TestCase):
    def test_baseline_validation(self):
        # 退行検知: p0 の境界 (0/1) や非有限 mu0 を通すと赤
        with self.assertRaises(ValueError):
            LockedBaseline(20.0, 1.0)
        with self.assertRaises(ValueError):
            LockedBaseline(20.0, 0.0)
        with self.assertRaises(ValueError):
            LockedBaseline(math.nan, 0.5)

    def test_trade_validation(self):
        # 退行検知: NaN 実績が統計へ混入すると赤
        with self.assertRaises(ValueError):
            ForwardTrade(day=DAY0, net_bps=math.inf)

    def test_heat_passthrough_and_validation(self):
        # 退行検知: PH-4 二系統ヒートが監視ログへ併記されない/負値を通すと赤
        values = [60.0] * 25 + [-40.0] * 15
        rep = evaluate_forward_performance(
            make_trades(values),
            LockedBaseline(20.0, 0.55),
            open_heat_capital_yen=12000,
            open_heat_mtm_yen=9000,
        )
        d = rep.to_dict()
        self.assertEqual(d["open_heat_capital_yen"], 12000.0)
        self.assertEqual(d["open_heat_mtm_yen"], 9000.0)
        with self.assertRaises(ValueError):
            evaluate_forward_performance(
                make_trades(values),
                LockedBaseline(20.0, 0.55),
                open_heat_capital_yen=-1,
            )


class TestRecoveryRoutes(unittest.TestCase):
    def test_three_routes_only(self):
        # 退行検知: 未修正リセットや台帳なし Stage1 差戻しを許可すると赤
        plan = plan_degraded_recovery("system_bug")
        self.assertIs(plan.route, RecoveryRoute.GATE_RESET)
        self.assertTrue(plan.counter_reset_allowed)
        with self.assertRaises(ValueError):
            plan_degraded_recovery("rule_change", trial_ledger_recorded=False)
        plan = plan_degraded_recovery("rule_change", trial_ledger_recorded=True)
        self.assertIs(plan.route, RecoveryRoute.RETURN_TO_STAGE1)
        plan = plan_degraded_recovery("pure_decay")
        self.assertIs(plan.route, RecoveryRoute.RETIRE)
        self.assertEqual(plan.death_code, "FORWARD_DECAY")
        with self.assertRaises(ValueError):
            plan_degraded_recovery("none")
        with self.assertRaises(ValueError):
            plan_degraded_recovery("unmodified_reset")

    def test_retirement_recorded_to_graveyard(self):
        # 退行検知: 退役が FORWARD_DECAY で graveyard に残らないと赤
        values = [-12.0, -8.0] * 20
        rep = evaluate_forward_performance(
            make_trades(values), LockedBaseline(20.0, 0.5)
        )
        self.assertIs(rep.status, MonitorStatus.DEGRADED)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "strategy_graveyard.jsonl"
            rec = record_forward_decay_retirement(
                path,
                strategy_id="ORB-E0",
                dataset_digest="abc123",
                report=rep,
                recorded_at="2026-12-10T10:00:00+09:00",
            )
            lines = path.read_text(encoding="utf-8").strip().splitlines()
            self.assertEqual(len(lines), 1)
            saved = json.loads(lines[0])
            self.assertEqual(saved["death_code"], "FORWARD_DECAY")
            self.assertEqual(saved["strategy_id"], "ORB-E0")
            self.assertEqual(rec["dataset_digest"], "abc123")
            # DEGRADED でないレポートでは退役記録できない
            ok_rep = evaluate_forward_performance(
                make_trades([60.0] * 25 + [-40.0] * 15), LockedBaseline(20.0, 0.55)
            )
            with self.assertRaises(ValueError):
                record_forward_decay_retirement(
                    path,
                    strategy_id="ORB-E0",
                    dataset_digest="abc123",
                    report=ok_rep,
                    recorded_at="2026-12-10T10:00:00+09:00",
                )


if __name__ == "__main__":
    unittest.main()
