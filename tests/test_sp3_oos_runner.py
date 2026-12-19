"""SP-3 実OOSランナー呼び出し経路 (open_and_run_oos_full_with_sp3) のテスト。

一時ファイルと合成データ／モックだけを使う (実データ・実OOS開封・外部接続
なし)。SP-3 は診断専用のまま合否に接続しないことも確認する。
各テストには「どの退行で赤になるか」を明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
import inspect
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import sp3_stationary_bootstrap as sp3  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.g1_runner import (  # noqa: E402
    LAYER_OOS, OosVault, evaluate_g1, open_and_run_oos_full,
    open_and_run_oos_full_with_sp3, sensitivity_variants, split_layers,
)
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, ExitReason, G1MathConfig, LockedSizingParams,
    ReplayResult, ReplayTrade,
)
from daytrade_bot.sp3_stationary_bootstrap import (  # noqa: E402
    DEFAULT_ITERATIONS, DEFAULT_SEED, MEAN_BLOCK_LENGTH,
    StationaryBootstrapReport,
)
from daytrade_bot.sp4_control_excess import Sp4Diagnostic  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot.v1_control import (  # noqa: E402
    DEFAULT_ITERATIONS as V1_DEFAULT_ITERATIONS,
)
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal(1000000)
D, AUX, ROLLS = "a" * 64, "b" * 64, "c" * 64
DIGESTS = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS)
RUN_KW = dict(
    math_cfg=G1MathConfig(capital_c2=CAP, loss_streak_k=6),
    locked=LockedSizingParams(r_trade=Decimal(2500),
                              alpha_stop_p75=Decimal("0.02"),
                              p_max=Decimal(1250)))
OPEN_KW = dict(evaluator_hash="e", rule_spec_hash="r",
               aux_dataset_digest=AUX, rolls_digest=ROLLS)
TRADE_DAYS = 8          # OOS 窓のうちトレードのある営業日数 (残りはノートレード日)
WINS, LOSSES = 14, 6    # 1営業日あたりの勝ち／負け件数


# ---------------------------------------------------------------- 合成データ

def _weekdays(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def oos_window() -> tuple[date, ...]:
    """呼び出し側の想定どおり split_layers の Locked OOS 窓を作る (19暦月)。"""
    all_days = _weekdays(date(2025, 1, 1), date(2026, 7, 31))
    window = split_layers(all_days)[LAYER_OOS]
    assert len(window) > TRADE_DAYS
    return window


def stub_day(d: date) -> DayInput:
    # リプレイはモックするため中身は使わない
    return DayInput(trading_date=d, bars_by_code={}, prev_closes={})


def flat_day(d: date) -> DayInput:
    # test_ein5_trial_identity.flat_day と同じ作り (実リプレイでトレード0件)
    base = datetime.combine(d, time(9, 0), tzinfo=JST)
    bars = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal(1000),
                      high=Decimal(1010), low=Decimal(990),
                      close=Decimal(1000), volume=100) for i in range(15)]
    return DayInput(trading_date=d, bars_by_code={"11111": bars},
                    prev_closes={"11111": Decimal(1000)})


def _trade(d: date, net: int, code: str, entry=1000, qty=100) -> ReplayTrade:
    exit_ = entry + net // qty
    return ReplayTrade(
        code=code, trading_date=d, qty=qty,
        entry_time=datetime(d.year, d.month, d.day, 9, 20, tzinfo=JST),
        exit_time=datetime(d.year, d.month, d.day, 15, 20, tzinfo=JST),
        entry_ref=Decimal(entry), exit_ref=Decimal(exit_),
        entry_exec_price=Decimal(entry), exit_exec_price=Decimal(exit_),
        net_pnl=Decimal(net), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


def make_trades(window, win_net: int) -> tuple[ReplayTrade, ...]:
    out = []
    for i, d in enumerate(window[:TRADE_DAYS]):
        code = f"{1000 + i}"
        out.extend(_trade(d, win_net, code) for _ in range(WINS))
        out.extend(_trade(d, -1000, code) for _ in range(LOSSES))
    return tuple(out)


def make_result(trades) -> ReplayResult:
    """compute_metrics のエンジン集計照合を通る ReplayResult を作る。"""
    trades = tuple(trades)
    net = sum((t.net_pnl for t in trades), Decimal(0))
    gp = sum((t.net_pnl for t in trades if t.net_pnl > 0), Decimal(0))
    gl = -sum((t.net_pnl for t in trades if t.net_pnl < 0), Decimal(0))
    pf = gp / gl if gl > 0 else (Decimal("Infinity") if gp > 0 else None)
    equity = peak = dd = Decimal(0)
    for t in trades:
        equity += t.net_pnl
        peak = max(peak, equity)
        dd = max(dd, peak - equity)
    return ReplayResult(
        trades=trades, rejected_counts={}, events=(),
        subuniverse_shortage_days=(), eod_leak_days=(),
        ambiguous_ratio=Decimal(0), net_profit=net, profit_factor=pf,
        max_drawdown=dd)


class FakeReplay:
    """run_historical_replay のモック。呼び出し (orb_params, cost倍率) を数える。

    通常コストとコスト2倍で別のトレード列を返し、通常コストの初回結果を
    normal_result として保持する (SP-3 が同じ結果から作られたかの照合用)。
    """

    def __init__(self, window):
        self.calls: list[tuple[OrbParams, Decimal]] = []
        self.days_args = []
        self.normal_trades = make_trades(window, 1000)
        self.cost2x_trades = make_trades(window, 800)
        self.normal_result = None

    def __call__(self, days, *, orb_params, cost_cfg, math_cfg, locked, **kw):
        self.calls.append((orb_params, cost_cfg.cost_multiplier))
        self.days_args.append(days)
        if cost_cfg.cost_multiplier == Decimal(2):
            return make_result(self.cost2x_trades)
        res = make_result(self.normal_trades)
        if self.normal_result is None:
            self.normal_result = res
        return res


def _seed_sp12_candidate(ledger, **kw):
    # SP-12/SP-13 L1: OOS受入可能なISは 1 -> 1.5(detail付き) -> 2(validation_ok単独＋gate_codes=[stage2_gate_ok])
    ledger.record("candidate_eval", stage=1, outcome="completed", **kw)
    ledger.record("candidate_eval", stage=1.5, outcome="completed",
                  futility_detail={"passed": True}, **kw)
    rec = ledger.record(
        "candidate_eval", stage=2, outcome="completed",
        stage2_detail={"validation_codes": ["validation_ok"],
                       "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1",
                       "sharpe_observations": 20,
                       "gate_codes": ["stage2_gate_ok"]}, **kw)
    # SP-15 L1: OOS受入(e) のため正規の集合ゲート行も書く (迂回口なし)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from sp15_gate_helper import gate_after_seed
    gate_after_seed(ledger, kw)
    return rec


def accepted_ledger(b: Path) -> TrialLedger:
    # test_ein5_trial_identity と同じ受入 (同じ試行キーの Stage 2 completed IS)。SP-12正規形
    ledger = TrialLedger(b / "trial.jsonl")
    _seed_sp12_candidate(ledger, evaluator_hash="e", rule_spec_hash="r",
                         strategy_family="orb", **DIGESTS)
    return ledger


def vault_rows(vault: OosVault) -> int:
    if not vault.ledger_path.exists():
        return 0
    return len([x for x in vault.ledger_path.read_text(
        encoding="utf-8").splitlines() if x.strip()])


# ---------------------------------------------------------------- テスト

class TestPreOpenValidation(unittest.TestCase):
    """不正入力は開封前に ValueError、金庫・試行台帳に開封記録を残さない。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        b = Path(self.tmp.name)
        self.ledger = accepted_ledger(b)
        self.vault = OosVault(b / "oos.jsonl")
        self.window = oos_window()

    def tearDown(self):
        self.tmp.cleanup()

    def assert_rejected_before_open(self, days, expected, pattern, **over):
        fake = FakeReplay(self.window)
        kw = dict(RUN_KW, **OPEN_KW)
        kw.update(over)
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=fake):
            with self.assertRaisesRegex(ValueError, pattern):
                open_and_run_oos_full_with_sp3(
                    self.vault, D, "orb", days, trial_ledger=self.ledger,
                    expected_oos_days=expected, **kw)
        self.assertEqual(fake.calls, [])
        self.assertEqual(vault_rows(self.vault), 0)
        self.assertEqual(self.vault.open_count(D), 0)
        self.assertEqual(self.ledger.oos_open_counts(D), 0)

    def test_window_mismatch_rejected_before_open(self):
        # 退行: 営業日列と確定済みOOS窓の欠落・余分・順序違い・days 側重複を
        # 見逃して開封する、または開封後に検出して金庫／試行台帳に記録が
        # 残ると赤
        w = list(self.window)
        days = [stub_day(d) for d in w]
        extra_day = w[-1] + timedelta(days=7)
        swapped = days[:]
        swapped[0], swapped[1] = swapped[1], swapped[0]
        cases = (
            ("missing", days[:3] + days[4:], w, "missing="),
            ("missing_last", days[:-1], w, "missing="),
            ("extra", days + [stub_day(extra_day)], w, "extra="),
            ("order", swapped, w, "order differs"),
            ("reversed", days[::-1], w, "order differs"),
            ("days_duplicate", days + [days[-1]], w,
             "duplicate trading_date"),
        )
        for name, ds, exp, detail in cases:
            with self.subTest(case=name):
                self.assert_rejected_before_open(
                    ds, exp,
                    "days trading_date sequence does not match "
                    f"expected_oos_days.*{detail}")

    def test_invalid_expected_rejected_before_open(self):
        # 退行: expected_oos_days の重複・datetime・非昇順・空・None を受理する
        # (days を同じ並びにしても通る) か、開封後に検出すると赤
        w = list(self.window)
        d0, d1, d2 = w[0], w[1], w[2]
        dt = datetime.combine(d1, time(0, 0))
        cases = (
            ("duplicate", [stub_day(d0), stub_day(d1), stub_day(d1)],
             [d0, d1, d1], "must not contain duplicates"),
            ("datetime", [stub_day(d0), stub_day(d1)], [d0, dt],
             r"must contain date \(not datetime\)"),
            ("datetime_both", [DayInput(trading_date=dt, bars_by_code={},
                                        prev_closes={})], [dt],
             r"must contain date \(not datetime\)"),
            ("descending", [stub_day(d2), stub_day(d1), stub_day(d0)],
             [d2, d1, d0], "must be strictly ascending"),
            ("non_date", [stub_day(d0)], [d0.isoformat()],
             r"must contain date \(not datetime\)"),
            ("string", [stub_day(d0)], "2026-07-01",
             "must be a sequence of date"),
            ("empty", [stub_day(d0)], [], "expected_oos_days must not be empty"),
            ("none", [stub_day(d0)], None, "expected_oos_days is required"),
        )
        for name, ds, exp, pattern in cases:
            with self.subTest(case=name):
                self.assert_rejected_before_open(ds, exp, pattern)

    def test_empty_days_and_cost2x_rejected_before_open(self):
        # 退行: days 空、または cost_multiplier!=1 (cost2x 生成失敗) を
        # 開封後に検出して開封枠を消費すると赤
        w = list(self.window)
        self.assert_rejected_before_open([], w, "days must not be empty")
        self.assert_rejected_before_open(
            [stub_day(d) for d in w], w, "cost_multiplier must be 1",
            cost_cfg=CostConfig(cost_multiplier=Decimal(2)))

    def test_expected_oos_days_is_required_keyword_without_default(self):
        # 退行: expected_oos_days に既定値が付く／位置引数化される、または
        # open_and_run_oos_full と他の引数がずれる、SP-3 規律定数
        # (iterations／seed／mean_block_length) を公開すると赤
        sig = inspect.signature(open_and_run_oos_full_with_sp3)
        p = sig.parameters["expected_oos_days"]
        self.assertIs(p.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(p.default, inspect.Parameter.empty)
        base = inspect.signature(open_and_run_oos_full).parameters
        mine = {k: v for k, v in sig.parameters.items()
                if k != "expected_oos_days"}
        self.assertEqual(list(mine), list(base))
        for k, v in base.items():
            self.assertEqual((mine[k].kind, mine[k].default), (v.kind, v.default), k)
        for name in ("iterations", "seed", "mean_block_length"):
            self.assertNotIn(name, sig.parameters)
        with self.assertRaises(TypeError):
            open_and_run_oos_full_with_sp3(
                self.vault, D, "orb", [stub_day(self.window[0])],
                trial_ledger=self.ledger, **RUN_KW, **OPEN_KW)
        self.assertEqual(vault_rows(self.vault), 0)
        self.assertEqual(self.ledger.oos_open_counts(D), 0)


class TestMatchedRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        b = Path(self.tmp.name)
        self.ledger = accepted_ledger(b)
        self.vault = OosVault(b / "oos.jsonl")
        self.window = oos_window()
        self.days = [stub_day(d) for d in self.window]

    def tearDown(self):
        self.tmp.cleanup()

    def run_mocked(self):
        fake = FakeReplay(self.window)
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=fake), \
                mock.patch.object(g1_runner, "compute_stationary_bootstrap",
                                  wraps=sp3.compute_stationary_bootstrap) as spy:
            out = open_and_run_oos_full_with_sp3(
                self.vault, D, "orb", self.days, trial_ledger=self.ledger,
                expected_oos_days=list(self.window), **RUN_KW, **OPEN_KW)
        return fake, spy, out

    def test_single_open_and_sp3_from_normal_result_with_defaults(self):
        # 退行: 開封が0回／2回以上になる、SP-3 がノートレード日を落とす・
        # 通常結果以外 (コスト2倍等) のトレードや別の営業日列から作られる、
        # 規律定数以外 (iterations 等の上書き) で呼ばれる、トレードありで
        # evaluated にならないと赤
        fake, spy, out = self.run_mocked()
        self.assertEqual(len(out), 5)
        record, metrics, metrics2x, sens, sb = out
        self.assertEqual(vault_rows(self.vault), 1)
        self.assertEqual(self.vault.open_count(D), 1)
        self.assertEqual(self.ledger.oos_open_counts(D), 1)
        self.assertEqual(record["open_index_total"], 1)

        self.assertIsInstance(sb, StationaryBootstrapReport)
        self.assertEqual(sb.status, "evaluated")
        self.assertEqual(sb.days, len(self.window))
        self.assertEqual(sb.no_trade_days, len(self.window) - TRADE_DAYS)
        self.assertGreater(sb.no_trade_days, 0)
        self.assertEqual(sb.trade_count, len(fake.normal_trades))
        self.assertEqual(sb.trade_count, metrics.round_trips)
        self.assertEqual((sb.iterations, sb.seed, sb.mean_block_length),
                         (DEFAULT_ITERATIONS, DEFAULT_SEED, MEAN_BLOCK_LENGTH))

        spy.assert_called_once()
        args, kwargs = spy.call_args
        self.assertEqual(kwargs, {})
        self.assertEqual(len(args), 3)
        self.assertEqual(tuple(args[0]), tuple(self.window))
        self.assertIs(args[1], fake.normal_result.trades)
        self.assertEqual(args[2], CAP)
        # 通常とコスト2倍の指標が別物 (取り違えていない)
        self.assertNotEqual(metrics.net_profit, metrics2x.net_profit)

    def test_replay_call_count_and_order_no_sp3_rerun(self):
        # 退行: SP-3 用に通常リプレイを再実行する、コスト2倍／感度の回数・
        # 順序が既存 full 経路から変わる、窓と違う days を渡すと赤
        fake, _spy, (_r, _m, _m2, sens, _sb) = self.run_mocked()
        base = OrbParams()
        variants = sensitivity_variants(base)
        self.assertEqual(len(fake.calls), 1 + 1 + len(variants))
        self.assertEqual(fake.calls[0], (base, Decimal(1)))
        self.assertEqual(fake.calls[1], (base, Decimal(2)))
        self.assertEqual(fake.calls[2:], [(p, Decimal(1)) for p in variants])
        self.assertEqual([p for p, _ in sens], variants)
        for days_arg in fake.days_args:
            self.assertEqual([d.trading_date for d in days_arg],
                             list(self.window))

    def test_runner_output_attaches_to_evaluate_g1_without_changing_pass(self):
        # 退行: ランナー戻り値 (開封記録・指標・SP-3) がそのまま evaluate_g1 へ
        # 通らない (件数不一致・規律定数不一致等で拒否される)、または SP-3
        # 添付で passed／has_unevaluated／gate 項目が変わると赤
        _fake, _spy, (record, metrics, metrics2x, sens, sb) = self.run_mocked()
        kw = dict(capital_c2=CAP, oos=metrics, oos_cost2x=metrics2x,
                  sensitivity=sens, sensitivity_base=OrbParams(),
                  oos_open_record=record, evaluator_hash="e",
                  rule_spec_hash="r", candidate_id=None, **DIGESTS)
        plain = evaluate_g1(**kw)
        rep = evaluate_g1(**kw, stationary_bootstrap=sb)
        # 合成ケースは全 gate 合格 (比較が「両方不合格で一致」にならない形)
        self.assertTrue(plain.passed)
        self.assertEqual(rep.passed, plain.passed)
        self.assertEqual(rep.has_unevaluated, plain.has_unevaluated)
        self.assertEqual(rep.checks, plain.checks)
        self.assertIs(rep.stationary_bootstrap, sb)
        self.assertTrue(plain.has_unevaluated_diagnostics)
        # SP-4 配線後: SP-4 未添付なら True のまま、SP-4 evaluated も揃えば False
        self.assertTrue(rep.has_unevaluated_diagnostics)
        sp4 = Sp4Diagnostic(
            role="diagnostic_only", status="evaluated",
            actual_gross_mid_bps=Decimal("10"), control_mean_bps=Decimal("3"),
            control_median_bps=Decimal("3"), excess_vs_mean_bps=Decimal("7"),
            excess_vs_median_bps=Decimal("7"), percentile95_bps=Decimal("8"),
            p_hat=Decimal("0.01"), iterations_requested=V1_DEFAULT_ITERATIONS,
            iterations_valid=V1_DEFAULT_ITERATIONS,
            effective_round_trips=metrics.round_trips, required_round_trips=150,
            max_positions=2, max_concurrent_positions=1, notes=())
        rep_all = evaluate_g1(**kw, stationary_bootstrap=sb,
                              sp4_control_excess=sp4)
        self.assertFalse(rep_all.has_unevaluated_diagnostics)
        self.assertEqual(rep.to_dict()["stationary_bootstrap"], sb.to_dict())

    def test_real_replay_no_trades_gives_not_evaluated(self):
        # 退行: モックなしの実リプレイ経路 (合成フラット日・トレード0件) で
        # 5要素が返らない、SP-3 が全営業日をノートレード日として数えない、
        # または開封が1回でないと赤
        window = (date(2026, 7, 15), date(2026, 7, 16))
        out = open_and_run_oos_full_with_sp3(
            self.vault, D, "orb", [flat_day(d) for d in window],
            trial_ledger=self.ledger, expected_oos_days=window,
            **RUN_KW, **OPEN_KW)
        record, metrics, _m2, sens, sb = out
        self.assertEqual(metrics.round_trips, 0)
        self.assertEqual(sb.status, "not_evaluated")
        self.assertEqual((sb.days, sb.no_trade_days, sb.trade_count), (2, 2, 0))
        self.assertEqual(len(sens), len(sensitivity_variants(OrbParams())))
        self.assertEqual(vault_rows(self.vault), 1)
        self.assertEqual(self.ledger.oos_open_counts(D), 1)
        self.assertEqual(record["kind"], "oos_unseal")


class TestComputeCallScope(unittest.TestCase):
    def test_sp3_compute_called_only_from_runner_with_three_positional_args(self):
        # 退行: evaluate_g1／G1Report 等の検証経路が SP-3 を計算し始める、
        # 2つの実OOSランナー (SP-3 版と SP-4 併記の diagnostics 版) と
        # 合格候補の全期間事後診断 (SP-4残件裁定2) 以外の関数からも呼ばれる、
        # または規律定数 (iterations／seed／mean_block_length) をキーワード等で
        # 渡すと赤
        tree = ast.parse((ROOT / "src" / "daytrade_bot" / "g1_runner.py")
                         .read_text(encoding="utf-8"))
        callers = []
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Name)
                        and node.func.id == "compute_stationary_bootstrap"):
                    callers.append(fn.name)
                    self.assertEqual(len(node.args), 3)
                    self.assertEqual(node.keywords, [])
        self.assertEqual(callers, ["open_and_run_oos_full_with_sp3",
                                   "open_and_run_oos_full_with_diagnostics",
                                   "run_full_span_posthoc_diagnostic"])


if __name__ == "__main__":
    unittest.main()
