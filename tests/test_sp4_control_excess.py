"""SP-4 非接続診断 (sp4_control_excess.py) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
入力はすべて合成 (ダミー銘柄コード "T0001" 等)。実データは読まない。
"""
from __future__ import annotations

import dataclasses
import sys
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade  # noqa: E402
from daytrade_bot.sp4_control_excess import (  # noqa: E402
    REQUIRED_ROUND_TRIPS,
    Sp4Diagnostic,
    compute_sp4_diagnostic,
)
from daytrade_bot.v1_control import DEFAULT_ITERATIONS, ControlReport  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
BASE = datetime(2030, 1, 7, 9, 0, tzinfo=JST)


def D(s: str) -> Decimal:
    return Decimal(s)


def trade(code: str, start_min: int, end_min: int) -> ReplayTrade:
    entry = BASE + timedelta(minutes=start_min)
    exit_ = BASE + timedelta(minutes=end_min)
    return ReplayTrade(
        code=code, trading_date=entry.date(), qty=100,
        entry_time=entry, exit_time=exit_,
        entry_ref=D("1000"), exit_ref=D("1001"),
        entry_exec_price=D("1000"), exit_exec_price=D("1001"),
        net_pnl=D("100"), exit_reason=ExitReason.STOP_LOSS,
        ambiguity=AmbiguityFlag.NONE)


def evaluated(dist, actual="10", requested=DEFAULT_ITERATIONS, valid=None,
              p95="8", p_hat="0.01") -> ControlReport:
    dist_t = tuple(D(x) if isinstance(x, str) else x for x in dist)
    return ControlReport(
        status="evaluated", passed=True,
        actual_gross_mid_bps=None if actual is None else D(actual),
        percentile95_bps=None if p95 is None else D(p95),
        p_hat=None if p_hat is None else D(p_hat),
        iterations_requested=requested,
        iterations_valid=len(dist_t) if valid is None else valid,
        distribution=dist_t, picks=())


def not_evaluated(actual=None) -> ControlReport:
    return ControlReport("not_evaluated", None, actual, None, None,
                         DEFAULT_ITERATIONS, 0, (), ())


SEQ_TRADES = (trade("T0001", 0, 10), trade("T0002", 10, 20))


class ExcessTest(unittest.TestCase):
    def test_odd_distribution_hand_computed(self):
        # 退行: 平均/中央値/超過の算出式 (奇数件の中央値選択) が崩れると赤
        r = compute_sp4_diagnostic(evaluated(["1", "5", "3"]), SEQ_TRADES, max_positions=2)
        self.assertEqual(r.status, "evaluated")
        self.assertEqual(r.control_mean_bps, D("3"))
        self.assertEqual(r.control_median_bps, D("3"))
        self.assertEqual(r.excess_vs_mean_bps, D("7"))
        self.assertEqual(r.excess_vs_median_bps, D("7"))
        self.assertEqual(r.percentile95_bps, D("8"))
        self.assertEqual(r.p_hat, D("0.01"))
        self.assertEqual((r.iterations_requested, r.iterations_valid), (1000, 3))

    def test_even_distribution_median_is_mid_average(self):
        # 退行: 偶数件の中央値が中央2値平均でなくなる、または平均と取り違えると赤
        r = compute_sp4_diagnostic(evaluated(["9", "1", "4", "2"]), SEQ_TRADES,
                                   max_positions=2)
        self.assertEqual(r.control_mean_bps, D("4"))
        self.assertEqual(r.control_median_bps, D("3"))
        self.assertEqual(r.excess_vs_mean_bps, D("6"))
        self.assertEqual(r.excess_vs_median_bps, D("7"))

    def test_negative_excess_kept_as_is(self):
        # 退行: 超過を絶対値化・0クリップすると赤
        r = compute_sp4_diagnostic(evaluated(["20", "30"], actual="-5"), (),
                                   max_positions=2)
        self.assertEqual(r.excess_vs_mean_bps, D("-30"))
        self.assertEqual(r.excess_vs_median_bps, D("-30"))

    def test_not_evaluated_yields_none_but_audits_trades(self):
        # 退行: not_evaluated で超過系を捏造する、または往復数監査を省くと赤
        r = compute_sp4_diagnostic(not_evaluated(), SEQ_TRADES, max_positions=2)
        self.assertEqual(r.status, "not_evaluated")
        for name in ("control_mean_bps", "control_median_bps", "excess_vs_mean_bps",
                     "excess_vs_median_bps", "percentile95_bps", "p_hat"):
            self.assertIsNone(getattr(r, name), name)
        self.assertEqual(r.effective_round_trips, 2)
        self.assertEqual(r.max_concurrent_positions, 1)

    def test_not_evaluated_with_distribution_rejected(self):
        # 退行: not_evaluated なのに分布を持つ矛盾報告を素通しすると赤
        bad = ControlReport("not_evaluated", None, None, None, None,
                            DEFAULT_ITERATIONS, 1, (D("1"),), ())
        with self.assertRaisesRegex(ValueError, "not_evaluated control must have empty"):
            compute_sp4_diagnostic(bad, (), max_positions=2)

    def test_m_mismatch_rejected(self):
        # 退行: M=1,000 規律 (DEFAULT_ITERATIONS) 以外の evaluated 報告を受理すると赤
        with self.assertRaisesRegex(ValueError, "must use M=1000"):
            compute_sp4_diagnostic(evaluated(["1"], requested=999), (), max_positions=2)
        with self.assertRaisesRegex(ValueError, "iterations_requested must be int"):
            compute_sp4_diagnostic(evaluated(["1"], requested=True), (), max_positions=2)

    def test_distribution_inconsistency_rejected(self):
        # 退行: 分布長/有効反復数の不一致・空分布・非有限・float混入・欠落を素通しすると赤
        cases = [
            (evaluated(["1", "2"], valid=3), "distribution length 2 != iterations_valid 3"),
            (evaluated([], valid=0), "empty distribution"),
            (evaluated(["1", "NaN"]), r"distribution\[1\] must be finite"),
            (evaluated(["1", "Infinity"]), r"distribution\[1\] must be finite"),
            (evaluated(["1", 2.0]), r"distribution\[1\] must be Decimal"),
            (evaluated(["1"], actual=None), "missing actual_gross_mid_bps"),
            (evaluated(["1"], p95=None), "missing percentile95_bps"),
            (evaluated(["1"], p_hat=None), "missing p_hat"),
        ]
        for report, msg in cases:
            with self.subTest(msg=msg):
                with self.assertRaisesRegex(ValueError, msg):
                    compute_sp4_diagnostic(report, (), max_positions=2)

    def test_unknown_status_and_non_report_rejected(self):
        # 退行: 未知 status や ControlReport 以外を受理すると赤
        bad = dataclasses.replace(evaluated(["1"]), status="passed")
        with self.assertRaisesRegex(ValueError, "unknown control.status"):
            compute_sp4_diagnostic(bad, (), max_positions=2)
        with self.assertRaisesRegex(ValueError, "must be v1_control.ControlReport"):
            compute_sp4_diagnostic({"status": "evaluated"}, (), max_positions=2)


class ConcurrencyTest(unittest.TestCase):
    def test_overlap_two(self):
        # 退行: 重なる2往復の同時保有を2と数えないと赤
        ts = (trade("T0001", 0, 30), trade("T0002", 10, 40), trade("T0003", 40, 50))
        r = compute_sp4_diagnostic(not_evaluated(), ts, max_positions=2)
        self.assertEqual(r.max_concurrent_positions, 2)
        self.assertEqual(r.effective_round_trips, 3)

    def test_same_instant_swap_counts_one(self):
        # 退行: 半開区間 [entry, exit) でなく閉区間で数え、同刻入替を2と数えると赤
        ts = (trade("T0002", 10, 20), trade("T0001", 0, 10))
        r = compute_sp4_diagnostic(not_evaluated(), ts, max_positions=2)
        self.assertEqual(r.max_concurrent_positions, 1)

    def test_exceeding_max_positions_rejected(self):
        # 退行: 同時保有上限を超えたトレード列を有効往復数として計上すると赤
        ts = (trade("T0001", 0, 30), trade("T0002", 5, 30), trade("T0003", 10, 30))
        with self.assertRaisesRegex(ValueError, "concurrent positions 3 exceed max_positions 2"):
            compute_sp4_diagnostic(not_evaluated(), ts, max_positions=2)
        r = compute_sp4_diagnostic(not_evaluated(), ts, max_positions=3)
        self.assertEqual(r.max_concurrent_positions, 3)

    def test_exit_before_entry_rejected(self):
        # 退行: exit<entry の壊れた往復を受理すると赤 (同刻決済は別テストで受理を固定)
        for end in (-1, -30):
            with self.subTest(end=end):
                with self.assertRaisesRegex(ValueError, "exit_time < entry_time"):
                    compute_sp4_diagnostic(not_evaluated(), (trade("T0001", 0, end),),
                                           max_positions=2)

    def test_same_instant_exit_accepted_and_counted_alone(self):
        # 退行: 同刻決済 (exit==entry、replay のエントリー足ストップ等) を拒否する／往復数から外す／同時保有1と数えると赤
        for status_report in (not_evaluated(), evaluated(["1", "3"])):
            with self.subTest(status=status_report.status):
                r = compute_sp4_diagnostic(status_report, (trade("T0001", 0, 0),),
                                           max_positions=2)
                self.assertEqual(r.effective_round_trips, 1)
                self.assertEqual(r.max_concurrent_positions, 0)

    def test_same_instant_exit_adds_no_concurrency_with_open_position(self):
        # 退行: 長さ0区間を半開区間の寄与0で扱わず、通常玉と重なる同刻決済で同時保有が増える (上限2で3と数え誤拒否等) と赤
        cases = (
            # 通常玉の保有中に同刻決済
            ((trade("T0001", 0, 30), trade("T0002", 10, 10)), 1, 2),
            # 通常玉と同じ時刻に入って同刻決済
            ((trade("T0001", 0, 30), trade("T0002", 0, 0)), 1, 2),
            # 通常玉の決済時刻と同じ時刻の同刻決済
            ((trade("T0001", 0, 30), trade("T0002", 30, 30)), 1, 2),
            # 2玉で上限2に張り付いた状態の同刻決済 (上限超過で拒否されない)
            ((trade("T0001", 0, 30), trade("T0002", 5, 30), trade("T0003", 10, 10)),
             2, 3),
        )
        for ts, peak, n in cases:
            with self.subTest(codes=[(t.entry_time.minute, t.exit_time.minute) for t in ts]):
                r = compute_sp4_diagnostic(not_evaluated(), ts, max_positions=2)
                self.assertEqual(r.max_concurrent_positions, peak)
                self.assertEqual(r.effective_round_trips, n)

    def test_notes_state_same_instant_underestimation_limit(self):
        # 退行: 同刻決済の同時保有過小評価 (甘い側) の限界を NOTES / モジュール docstring から落とすと赤
        from daytrade_bot import sp4_control_excess as mod
        r = compute_sp4_diagnostic(not_evaluated(), (trade("T0001", 0, 0),),
                                   max_positions=2)
        joined = "\n".join(r.notes)
        for needle in ("同刻決済", "寄与0", "過小評価", "甘い側"):
            self.assertIn(needle, joined)
            self.assertIn(needle, mod.__doc__)
        self.assertNotIn("exit_time <= entry_time", mod.__doc__)

    def test_invalid_max_positions_rejected(self):
        # 退行: bool / 2未満 / 非int の max_positions を受理すると赤
        for bad in (True, 1, 0, -2, 2.0, "2", None):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "max_positions must be int >= 2"):
                    compute_sp4_diagnostic(not_evaluated(), (), max_positions=bad)

    def test_non_trade_rejected(self):
        # 退行: ReplayTrade 以外の要素を件数に数えると赤
        with self.assertRaisesRegex(ValueError, r"trades\[0\] is not ReplayTrade"):
            compute_sp4_diagnostic(not_evaluated(), ({"code": "T0001"},), max_positions=2)

    def test_generator_input_consumed_once(self):
        # 退行: Iterable を複数回走査してジェネレータで件数・同時保有が欠けると赤
        gen = (t for t in (trade("T0001", 0, 30), trade("T0002", 10, 40)))
        r = compute_sp4_diagnostic(evaluated(["1", "3"]), gen, max_positions=2)
        self.assertEqual(r.effective_round_trips, 2)
        self.assertEqual(r.max_concurrent_positions, 2)


class RoundTripCountTest(unittest.TestCase):
    def _seq(self, n: int):
        return tuple(trade(f"T{i:04d}", i * 10, i * 10 + 10) for i in range(n))

    def test_150_and_149_reported_as_counts_only(self):
        # 退行: 150件/149件の件数・定数併記が崩れる、または判定フラグを足すと赤
        self.assertEqual(REQUIRED_ROUND_TRIPS, 150)
        for n in (150, 149):
            with self.subTest(n=n):
                r = compute_sp4_diagnostic(evaluated(["1"]), self._seq(n), max_positions=2)
                self.assertEqual(r.effective_round_trips, n)
                self.assertEqual(r.required_round_trips, 150)
                self.assertEqual(r.max_concurrent_positions, 1)
                d = r.to_dict()
                self.assertEqual(d["effective_round_trips"], n)
                self.assertNotIn("meets_150", d)


class NonConnectionTest(unittest.TestCase):
    FORBIDDEN = ("passed", "pass", "meets_150", "verdict", "gate", "accepted")

    def test_no_verdict_fields_and_role(self):
        # 退行: 結果型に合否フィールドを足す、または role を変えると赤
        names = {f.name for f in dataclasses.fields(Sp4Diagnostic)}
        for bad in self.FORBIDDEN:
            self.assertNotIn(bad, names)
        r = compute_sp4_diagnostic(evaluated(["1", "3"]), SEQ_TRADES, max_positions=2)
        self.assertEqual(r.role, "diagnostic_only")
        d = r.to_dict()
        for bad in self.FORBIDDEN:
            self.assertNotIn(bad, d)
        # 入力 ControlReport.passed=True でも結果へ持ち越さない
        self.assertEqual([k for k, v in d.items() if isinstance(v, bool)], [])

    def test_to_dict_decimal_as_string(self):
        # 退行: to_dict で Decimal を float/Decimal のまま出すと赤
        r = compute_sp4_diagnostic(evaluated(["9", "1", "4", "2"]), (), max_positions=2)
        d = r.to_dict()
        self.assertEqual(d["control_median_bps"], "3")
        self.assertEqual(d["excess_vs_mean_bps"], "6")
        self.assertEqual(d["p_hat"], "0.01")
        self.assertEqual(d["status"], "evaluated")
        for v in d.values():
            self.assertNotIsInstance(v, (float, Decimal))
        self.assertIsNone(
            compute_sp4_diagnostic(not_evaluated(), (), max_positions=2)
            .to_dict()["excess_vs_mean_bps"])

    def test_result_is_frozen(self):
        # 退行: 結果 dataclass の frozen を外すと赤
        r = compute_sp4_diagnostic(not_evaluated(), (), max_positions=2)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            r.status = "evaluated"  # type: ignore[misc]

    def test_no_other_src_module_imports_sp4(self):
        # 退行: g1_runner.py (診断併記) 以外の src が本モジュールを import/参照 (合否経路へ接続) すると赤
        src = Path(__file__).resolve().parents[1] / "src" / "daytrade_bot"
        offenders = [p.name for p in sorted(src.rglob("*.py"))
                     if p.name not in ("sp4_control_excess.py", "g1_runner.py")
                     and "sp4_control_excess" in p.read_text(encoding="utf-8")]
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
