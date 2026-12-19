"""V-1 Stage2対照ゲートの単体テスト。

各テストは「どの退行で赤になるか」を docstring/コメントに明記する。
"""
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import AmbiguityFlag, DayInput, ExitReason, ReplayTrade
from daytrade_bot.strategy_orb import MinuteBar, OrbParams
from daytrade_bot.trial_ledger import TrialLedger
from daytrade_bot.v1_control import (
    eligible_replacements, run_control_test, simulate_control_trade,
)

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 1, 5)
PARAMS = OrbParams(range_minutes=15, volume_multiplier=Decimal("1.5"),
                   stop_fraction=Decimal("0.5"))


def _ts(hh, mm):
    return datetime(DAY.year, DAY.month, DAY.day, hh, mm, tzinfo=JST)


def _bar(hh, mm, o, h, l, c, v=1000):
    return MinuteBar(ts=_ts(hh, mm), open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def flat_range_bars():
    # 09:00-09:14 の15本: OR high=1010 / low=990 / width=20
    return [_bar(9, m, 1000, 1010, 990, 1000) for m in range(15)]


def make_bars(entry_open=1000, exit_open=1000, pre_close=1000, mid_low=995,
              extra_after=None):
    bars = flat_range_bars()
    bars += [_bar(9, 15 + i, 1000, 1005, 995, pre_close) for i in range(4)]  # 09:15-09:18
    bars.append(_bar(9, 19, 1000, 1005, 995, 1000))
    bars.append(_bar(9, 20, entry_open, entry_open + 5, mid_low, entry_open))  # τバー
    if extra_after:
        bars += extra_after
    bars.append(_bar(15, 20, exit_open, exit_open + 5, exit_open - 5, exit_open))
    return bars


def trade(code="AAAA", entry_ref=1000, exit_ref=1000, qty=100):
    return ReplayTrade(
        code=code, trading_date=DAY, qty=qty,
        entry_time=_ts(9, 20), exit_time=_ts(15, 20),
        entry_ref=Decimal(str(entry_ref)), exit_ref=Decimal(str(exit_ref)),
        entry_exec_price=Decimal(str(entry_ref)), exit_exec_price=Decimal(str(exit_ref)),
        net_pnl=Decimal("0"), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


def day_input(bars_by_code):
    return DayInput(trading_date=DAY, bars_by_code=bars_by_code,
                    prev_closes={c: Decimal("1000") for c in bars_by_code})


class TestEligibility(unittest.TestCase):
    def test_pre_tau_breakout_excluded_post_tau_breakout_eligible(self):
        # 退行検知: τ以前のブレイク判定にτ以後のバーが混入すると (先読み) 赤になる
        broke_pre = make_bars(pre_close=1020)  # 09:15-09:18 close 1020 > OR high 1010
        broke_post = make_bars(extra_after=[_bar(9, 30, 1000, 1030, 995, 1020)])
        flat = make_bars()
        day = day_input({"AAAA": make_bars(), "BBBB": broke_pre,
                         "CCCC": broke_post, "DDDD": flat})
        elig = eligible_replacements(day, trade(), PARAMS)
        self.assertNotIn("BBBB", elig)
        self.assertIn("CCCC", elig)
        self.assertIn("DDDD", elig)
        self.assertNotIn("AAAA", elig)  # 自分自身は置換先にしない

    def test_post_tau_mutation_does_not_change_eligibility(self):
        # 退行検知: 適格性がτ以後データに依存すると (未来参照) 赤になる
        base = make_bars()
        mutated = make_bars(extra_after=[_bar(10, 0, 5000, 6000, 4000, 5500)])
        e1 = eligible_replacements(day_input({"AAAA": make_bars(), "BBBB": base}), trade(), PARAMS)
        e2 = eligible_replacements(day_input({"AAAA": make_bars(), "BBBB": mutated}), trade(), PARAMS)
        self.assertEqual(e1, e2)

    def test_missing_tau_bar_or_range_ineligible(self):
        # 退行検知: τバー欠落やOR不成立の銘柄を候補にすると赤になる
        no_tau = [b for b in make_bars() if b.ts != _ts(9, 20)]
        short = flat_range_bars()[:10] + [_bar(9, 20, 1000, 1005, 995, 1000),
                                          _bar(15, 20, 1000, 1005, 995, 1000)]
        day = day_input({"AAAA": make_bars(), "BBBB": no_tau, "CCCC": short})
        self.assertEqual(eligible_replacements(day, trade(), PARAMS), ())


class TestSimulation(unittest.TestCase):
    def test_stop_exit_uses_entry_based_stop(self):
        # 退行検知: 置換先ストップがエントリー価格基準でなくなると赤になる
        # entry 1000, OR width 20, stop_fraction .5 -> stop 990。10:00 bar low 980 -> exit 990
        bars = make_bars(extra_after=[_bar(10, 0, 995, 1000, 980, 985)])
        ct = simulate_control_trade(day_input({"BBBB": bars}), trade(), "BBBB", PARAMS)
        self.assertEqual(ct.exit_ref, Decimal("990"))
        self.assertEqual(ct.qty, 100)

    def test_gap_stop_exits_at_open(self):
        # 退行検知: 寄りでストップを割った場合にストップ価格で約定させると赤になる
        bars = make_bars(extra_after=[_bar(10, 0, 980, 985, 970, 975)])
        ct = simulate_control_trade(day_input({"BBBB": bars}), trade(), "BBBB", PARAMS)
        self.assertEqual(ct.exit_ref, Decimal("980"))


class TestGate(unittest.TestCase):
    def test_fake_orb_in_pure_drift_is_rejected(self):
        # 退行検知: ドリフトのみの合成データで偽ORBが合格すると赤になる (V-1の中核)
        codes = ["AAAA", "BBBB", "CCCC", "DDDD", "EEEE", "FFFF"]
        bars = {c: make_bars(entry_open=1000, exit_open=1010) for c in codes}
        rep = run_control_test([day_input(bars)], [trade(exit_ref=1010)],
                               PARAMS, iterations=100, seed=7)
        self.assertEqual(rep.status, "evaluated")
        self.assertFalse(rep.passed)
        self.assertEqual(rep.p_hat, Decimal("1"))

    def test_real_edge_passes(self):
        # 退行検知: 実績が対照を大きく上回るのに不合格になると赤になる
        codes = ["AAAA", "BBBB", "CCCC", "DDDD", "EEEE", "FFFF"]
        bars = {c: make_bars(entry_open=1000, exit_open=1000) for c in codes}
        rep = run_control_test([day_input(bars)], [trade(exit_ref=1050)],
                               PARAMS, iterations=100, seed=7)
        self.assertTrue(rep.passed)
        self.assertEqual(rep.p_hat, Decimal("0"))

    def test_fixed_seed_reproducible(self):
        # 退行検知: 固定シードで分布・置換が再現しなくなると赤になる
        codes = ["AAAA", "BBBB", "CCCC", "DDDD"]
        bars = {c: make_bars(entry_open=1000, exit_open=1005) for c in codes}
        r1 = run_control_test([day_input(bars)], [trade(exit_ref=1003)], PARAMS, iterations=50, seed=42)
        r2 = run_control_test([day_input(bars)], [trade(exit_ref=1003)], PARAMS, iterations=50, seed=42)
        self.assertEqual(r1.distribution, r2.distribution)
        self.assertEqual(r1.picks, r2.picks)

    def test_simultaneous_fires_sample_without_replacement(self):
        # 退行検知: 同時刻複数発火で置換先が重複すると赤になる
        bars = {"AAAA": make_bars(), "AAAB": make_bars(),
                "BBBB": make_bars(), "CCCC": make_bars()}
        trades = [trade(code="AAAA"), trade(code="AAAB")]
        rep = run_control_test([day_input(bars)], trades, PARAMS, iterations=30, seed=3)
        self.assertEqual(rep.iterations_valid, 30)
        for picks in rep.picks:
            chosen = [p.control_code for p in picks]
            self.assertEqual(len(chosen), len(set(chosen)))

    def test_no_eligible_is_not_evaluated(self):
        # 退行検知: 対照が作れない場合に合否を捏造すると赤になる
        rep = run_control_test([day_input({"AAAA": make_bars()})], [trade()],
                               PARAMS, iterations=10, seed=1)
        self.assertEqual(rep.status, "not_evaluated")
        self.assertIsNone(rep.passed)


class TestDsrNonCounting(unittest.TestCase):
    def test_control_repeats_never_counted_in_dsr(self):
        # 退行検知: 対照反復がDSR試行回数へ混入すると赤になる
        with tempfile.TemporaryDirectory() as td:
            ledger = TrialLedger(Path(td) / "trial_ledger.jsonl")
            for _ in range(5):
                rec = ledger.record("control_repeat", dataset_digest="a" * 64, aux_dataset_digest="b" * 64, rolls_digest="c" * 64,
                                    evaluator_hash="e1", rule_spec_hash="r1",
                                    strategy_family="ORB", stage=2)
                self.assertFalse(rec["counted"])
            self.assertEqual(ledger.summary("a" * 64)["n_is"], 0)


if __name__ == "__main__":
    unittest.main()
