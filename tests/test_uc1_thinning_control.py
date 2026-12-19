"""UC-1 間引き対照 (uc1_thinning_control) の回帰テスト。"""

from __future__ import annotations

import random
import sys
import unittest
from datetime import datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade  # noqa: E402
from daytrade_bot.uc1_thinning_control import (  # noqa: E402
    DEFAULT_ITERATIONS,
    DEFAULT_SEED,
    compute_metrics,
    evaluate_candidate_percentile,
    run_thinning_control,
)

_BASE = datetime(2026, 1, 5, 9, 0)


def _trade(i: int, pnl: str | Decimal, *, price: str = "1000", qty: int = 100,
           duration: timedelta = timedelta(minutes=10),
           entry: datetime | None = None, code: str | None = None) -> ReplayTrade:
    entry_time = entry if entry is not None else _BASE + timedelta(hours=i)
    p = Decimal(price)
    return ReplayTrade(
        code=code if code is not None else f"{1000 + i}",
        trading_date=entry_time.date(),
        qty=qty,
        entry_time=entry_time,
        exit_time=entry_time + duration,
        entry_ref=p,
        exit_ref=p,
        entry_exec_price=p,
        exit_exec_price=p,
        net_pnl=Decimal(pnl),
        exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE,
    )


def _baseline(n: int = 30) -> list[ReplayTrade]:
    return [_trade(i, Decimal((i * 37) % 23 - 11) * 100,
                   qty=100 * (1 + i % 3)) for i in range(n)]


class TestThinningControl(unittest.TestCase):

    def test_defaults(self) -> None:
        # 回帰: 既定の反復回数・seed が仕様値 (1000 / 12345) から変わっていないこと
        self.assertEqual(DEFAULT_ITERATIONS, 1000)
        self.assertEqual(DEFAULT_SEED, 12345)

    def test_whole_trade_thinning_keeps_qty(self) -> None:
        # 回帰: 間引きはトレード丸ごと抽出で、qty を縮小・0株化しないこと
        base = _baseline(30)
        report = run_thinning_control(base, 10, iterations=20, seed=1)
        self.assertEqual(len(report.sampled_indices), 20)
        base_qty = {i: t.qty for i, t in enumerate(base)}
        for idx, m in zip(report.sampled_indices, report.distributions):
            self.assertEqual(len(idx), 10)
            self.assertEqual(len(set(idx)), 10)  # 非復元
            self.assertEqual(list(idx), sorted(idx))
            self.assertEqual(m.round_trips, 10)
            for i in idx:
                self.assertGreater(base_qty[i], 0)
                self.assertEqual(base_qty[i] % 100, 0)
            expected_capital = sum((base[i].entry_exec_price * base[i].qty for i in idx),
                                   Decimal("0"))
            self.assertEqual(m.total_capital_deployed, expected_capital)

    def test_same_seed_reproducible(self) -> None:
        # 回帰: 同じ seed なら抽出添字とパーセンタイルが完全一致すること (再現性)
        base = _baseline(30)
        a = run_thinning_control(base, 12, iterations=20, seed=777)
        b = run_thinning_control(base, 12, iterations=20, seed=777)
        self.assertEqual(a.sampled_indices, b.sampled_indices)
        self.assertEqual(a.to_dict(), b.to_dict())
        self.assertEqual(a.net_profit_p50, b.net_profit_p50)

    def test_target_at_or_above_base_raises(self) -> None:
        # 回帰: target >= n_base は間引きにならないため fail-closed で拒否すること
        base = _baseline(10)
        with self.assertRaises(ValueError):
            run_thinning_control(base, 10, iterations=5)
        with self.assertRaises(ValueError):
            run_thinning_control(base, 11, iterations=5)

    def test_target_zero_raises(self) -> None:
        # 回帰: target 0 (空標本) を拒否すること
        with self.assertRaises(ValueError):
            run_thinning_control(_baseline(10), 0, iterations=5)

    def test_empty_baseline_raises(self) -> None:
        # 回帰: 空ベースラインを拒否すること
        with self.assertRaises(ValueError):
            run_thinning_control([], 1, iterations=5)

    def test_bool_target_raises(self) -> None:
        # 回帰: bool は int の派生だが target として受け付けないこと
        with self.assertRaises(ValueError):
            run_thinning_control(_baseline(10), True, iterations=5)

    def test_invalid_iterations_and_seed_raise(self) -> None:
        # 回帰: iterations 0 / bool seed / 非 bool の is_oos を拒否すること
        base = _baseline(10)
        with self.assertRaises(ValueError):
            run_thinning_control(base, 3, iterations=0)
        with self.assertRaises(ValueError):
            run_thinning_control(base, 3, iterations=5, seed=True)
        with self.assertRaises(ValueError):
            run_thinning_control(base, 3, iterations=5, is_oos=1)  # type: ignore[arg-type]

    def test_max_drawdown_hand_computed(self) -> None:
        # 回帰: 決済時刻順の累積損益 100,50,-30,170,140 → 最大DD 130 (ピーク100→谷-30)
        pnls = ["100", "-50", "-80", "200", "-30"]
        trades = [_trade(i, p) for i, p in enumerate(pnls)]
        # 入力順を崩しても決済時刻順で評価されること
        m = compute_metrics(list(reversed(trades)))
        self.assertEqual(m.round_trips, 5)
        self.assertEqual(m.net_profit, Decimal("140"))
        self.assertEqual(m.max_drawdown, Decimal("130"))
        self.assertEqual(m.pnl_dd_ratio, Decimal("140") / Decimal("130"))

    def test_drawdown_from_zero_start(self) -> None:
        # 回帰: 初手から負けた場合も開始時点0を起点にDDを数えること
        m = compute_metrics([_trade(0, "-50"), _trade(1, "20")])
        self.assertEqual(m.max_drawdown, Decimal("50"))

    def test_pnl_dd_ratio_none_when_no_drawdown(self) -> None:
        # 回帰: DD=0 のとき比率を捏造せず None にすること
        m = compute_metrics([_trade(0, "100"), _trade(1, "0"), _trade(2, "50")])
        self.assertEqual(m.max_drawdown, Decimal("0"))
        self.assertIsNone(m.pnl_dd_ratio)
        self.assertIsNone(m.to_dict()["pnl_dd_ratio"])

    def test_capital_and_time_weighted_exposure(self) -> None:
        # 回帰: 投下資金=Σ約定価格×qty、時間加重=Σ約定価格×qty×保有分 (秒/60) の手計算一致
        a = _trade(0, "10", price="1000", qty=100, duration=timedelta(minutes=30))
        b = _trade(1, "-5", price="500", qty=200, duration=timedelta(seconds=90))
        m = compute_metrics([a, b])
        self.assertEqual(m.total_capital_deployed, Decimal("200000"))
        self.assertEqual(m.time_weighted_exposure_yen_minutes, Decimal("3150000"))
        d = m.to_dict()
        self.assertEqual(Decimal(d["total_capital_deployed"]), Decimal("200000"))
        self.assertIsInstance(d["net_profit"], str)

    def test_invalid_trades_raise(self) -> None:
        # 回帰: qty 0・bool qty・決済<建玉・非有限 Decimal・空集合を拒否すること
        with self.assertRaises(ValueError):
            compute_metrics([_trade(0, "1", qty=0)])
        with self.assertRaises(ValueError):
            compute_metrics([_trade(0, "1", qty=True)])  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            compute_metrics([_trade(0, "1", duration=timedelta(minutes=-1))])
        with self.assertRaises(ValueError):
            compute_metrics([_trade(0, Decimal("NaN"))])
        with self.assertRaises(ValueError):
            compute_metrics([_trade(0, Decimal("Infinity"))])
        with self.assertRaises(ValueError):
            compute_metrics([])

    def test_invalid_trade_in_baseline_raises_at_run(self) -> None:
        # 回帰: ベースラインに不正トレードが混ざれば run 時点で拒否すること
        base = _baseline(10) + [_trade(99, "1", qty=0)]
        with self.assertRaises(ValueError):
            run_thinning_control(base, 3, iterations=5)

    def test_zero_baseline_exposure_raises(self) -> None:
        # 回帰: ベースライン時間加重エクスポージャー0では比率を作れないため拒否すること
        base = [_trade(i, "10", duration=timedelta(0)) for i in range(5)]
        with self.assertRaises(ValueError):
            run_thinning_control(base, 2, iterations=5)

    def test_non_oos_to_dict_includes_samples(self) -> None:
        # 回帰: IS モードでは反復ごとの標本が iterations 件出力されること
        report = run_thinning_control(_baseline(30), 10, iterations=20, seed=3)
        d = report.to_dict()
        self.assertIn("samples", d)
        self.assertEqual(len(d["samples"]), 20)
        self.assertEqual(len(report.distributions), 20)
        self.assertEqual(report.iterations_requested, 20)
        self.assertEqual(report.iterations_valid, 20)
        self.assertFalse(d["is_oos"])
        pct = report.percentile_of(report.net_profit_p50)
        self.assertIsNotNone(pct)
        self.assertGreaterEqual(pct, Decimal("50"))

    def test_oos_outputs_aggregates_only(self) -> None:
        # 回帰: OOS では標本・添字を保持も出力もせず、集計値だけ返すこと (fail-closed)
        base = _baseline(30)
        oos = run_thinning_control(base, 10, iterations=20, seed=5, is_oos=True)
        ins = run_thinning_control(base, 10, iterations=20, seed=5, is_oos=False)
        self.assertEqual(oos.distributions, ())
        self.assertEqual(oos.sampled_indices, ())
        d = oos.to_dict()
        self.assertNotIn("samples", d)
        self.assertNotIn("sampled_indices", d)
        self.assertTrue(d["is_oos"])
        for key in ("net_profit_p5", "net_profit_p50", "net_profit_p95",
                    "max_drawdown_p50", "max_drawdown_p95", "exposure_ratio_p50"):
            self.assertIn(key, d)
            self.assertIsInstance(d[key], str)
        # パーセンタイルは IS モードと同一 (同 seed)
        self.assertEqual(oos.net_profit_p50, ins.net_profit_p50)
        self.assertEqual(oos.max_drawdown_p95, ins.max_drawdown_p95)
        self.assertEqual(oos.exposure_ratio_p50, ins.exposure_ratio_p50)
        self.assertEqual(oos.iterations_valid, 20)
        self.assertIsNone(oos.percentile_of(Decimal("0")))

    def test_percentiles_nearest_rank(self) -> None:
        # 回帰: パーセンタイルが nearest-rank (ceil(q/100*n) 番目) で取られていること
        report = run_thinning_control(_baseline(30), 10, iterations=20, seed=9)
        nets = sorted(m.net_profit for m in report.distributions)
        self.assertEqual(report.net_profit_p5, nets[0])     # ceil(1.0)=1
        self.assertEqual(report.net_profit_p50, nets[9])    # ceil(10)=10
        self.assertEqual(report.net_profit_p95, nets[18])   # ceil(19)=19
        dds = sorted(m.max_drawdown for m in report.distributions)
        self.assertEqual(report.max_drawdown_p95, dds[18])

    def test_dummy_convergence_random_subset_near_median(self) -> None:
        # 回帰: ベースラインの無作為部分集合を候補にすると、対照分布の中央帯 (5〜95) に入ること
        # 同額ペアから片方ずつ選ぶため候補純損益は総額のちょうど半分=分布の期待値になる
        trades: list[ReplayTrade] = []
        for k in range(100):
            pnl = Decimal(((k * 37) % 101) - 50) * 100
            trades.append(_trade(2 * k, pnl, qty=100 * (1 + k % 4)))
            trades.append(_trade(2 * k + 1, pnl, qty=100 * (1 + k % 4)))
        rng = random.Random(2024)  # 対照側 seed とは別系統
        candidate = [trades[2 * k + rng.randint(0, 1)] for k in range(100)]
        self.assertEqual(len(candidate), 100)
        report = run_thinning_control(trades, 100, iterations=1000, seed=DEFAULT_SEED)
        cand = compute_metrics(candidate)
        pct = report.percentile_of(cand.net_profit)
        self.assertIsNotNone(pct)
        self.assertGreater(pct, Decimal("5"))
        self.assertLess(pct, Decimal("95"))

    def test_evaluate_candidate_percentile(self) -> None:
        # 回帰: 候補評価が純損益パーセンタイルと時間加重エクスポージャー比を文字列で返すこと
        base = _baseline(30)
        candidate = base[:10]
        out = evaluate_candidate_percentile(candidate, base, iterations=20, seed=11)
        self.assertIn("net_profit_percentile", out)
        pct = Decimal(out["net_profit_percentile"])
        self.assertGreaterEqual(pct, Decimal("0"))
        self.assertLessEqual(pct, Decimal("100"))
        expected_ratio = (compute_metrics(candidate).time_weighted_exposure_yen_minutes
                          / compute_metrics(base).time_weighted_exposure_yen_minutes)
        self.assertEqual(Decimal(out["exposure_ratio"]), expected_ratio)
        self.assertEqual(out["candidate"]["round_trips"], 10)

    def test_evaluate_candidate_rejects_bad_sizes(self) -> None:
        # 回帰: 空候補・ベースライン以上の件数の候補を拒否すること
        base = _baseline(10)
        with self.assertRaises(ValueError):
            evaluate_candidate_percentile([], base, iterations=5)
        with self.assertRaises(ValueError):
            evaluate_candidate_percentile(base, base, iterations=5)


if __name__ == "__main__":
    unittest.main()
