"""SP-4 実OOSランナー呼び出し経路 (open_and_run_oos_full_with_diagnostics) のテスト。

一時ファイルの金庫／試行台帳と合成データ／モックだけを使う (実データ・
実OOS開封・試行計上・外部接続なし、ダミー銘柄コードのみ)。SP-3 / SP-4 は
診断専用のまま合否に接続しないこと、V-1 の ControlReport (分布・picks 明細)
が戻り値へ漏れないことも確認する。
各テストには「どの退行で赤になるか」を明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
import dataclasses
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
from daytrade_bot import sp4_control_excess as sp4  # noqa: E402
from daytrade_bot import ucap2_v1_control  # noqa: E402
from daytrade_bot import v1_control  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.g1_runner import (  # noqa: E402
    LAYER_OOS, OosVault, evaluate_g1, open_and_run_oos_full_with_diagnostics,
    open_and_run_oos_full_with_sp3, sensitivity_variants, split_layers,
)
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DailySubuniverseDiagnostic, DayInput, ExitReason,
    G1MathConfig, LockedSizingParams, ReplayResult, ReplayTrade,
)
from daytrade_bot.sp3_stationary_bootstrap import (  # noqa: E402
    StationaryBootstrapReport,
)
from daytrade_bot.sp4_control_excess import Sp4Diagnostic  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot.subuniverse_selector import SubuniverseSelection  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402
from daytrade_bot.v1_control import (  # noqa: E402
    DEFAULT_ITERATIONS as V1_DEFAULT_ITERATIONS, ControlPick, ControlReport,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal(1000000)
NPOS = 3                # 既定値 2 (= sp4.MIN_MAX_POSITIONS) と区別できる値
D, AUX, ROLLS = "a" * 64, "b" * 64, "c" * 64
DIGESTS = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS)
LOCKED = LockedSizingParams(r_trade=Decimal(2500),
                            alpha_stop_p75=Decimal("0.02"),
                            p_max=Decimal(1250))
RUN_KW = dict(
    math_cfg=G1MathConfig(capital_c2=CAP, loss_streak_k=6,
                          max_positions_npos=NPOS),
    locked=LOCKED)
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
    # リプレイはモックするため中身は使わない (V-1 実行時は置換候補0件)
    return DayInput(trading_date=d, bars_by_code={}, prev_closes={})


def flat_day(d: date) -> DayInput:
    # test_sp3_oos_runner.flat_day と同じ作り (実リプレイでトレード0件)。
    # UCAP-2: 実リプレイの selection は V-1 母集合ラッパーが銘柄コード形式
    # [0-9A-Z]{4}0 を検証するため、コードを "11110" にする
    base = datetime.combine(d, time(9, 0), tzinfo=JST)
    bars = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal(1000),
                      high=Decimal(1010), low=Decimal(990),
                      close=Decimal(1000), volume=100) for i in range(15)]
    return DayInput(trading_date=d, bars_by_code={"11110": bars},
                    prev_closes={"11110": Decimal(1000)})


def _trade(d: date, k: int, net: int, code: str, entry=1000, qty=100) -> ReplayTrade:
    # 同日内で重ならない時刻 (k 番目: 9:20+10k 分〜+5分) にして
    # SP-4 の同時保有監査 (max_positions) を通す
    exit_ = entry + net // qty
    start = datetime(d.year, d.month, d.day, 9, 20, tzinfo=JST) + timedelta(minutes=10 * k)
    return ReplayTrade(
        code=code, trading_date=d, qty=qty,
        entry_time=start, exit_time=start + timedelta(minutes=5),
        entry_ref=Decimal(entry), exit_ref=Decimal(exit_),
        entry_exec_price=Decimal(entry), exit_exec_price=Decimal(exit_),
        net_pnl=Decimal(net), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE)


def make_trades(window, win_net: int) -> tuple[ReplayTrade, ...]:
    out = []
    for i, d in enumerate(window[:TRADE_DAYS]):
        # UCAP-2 母集合の銘柄コード形式 [0-9A-Z]{4}0 に合わせる (T0010 系)
        code = f"T{i + 1:03d}0"
        nets = [win_net] * WINS + [-1000] * LOSSES
        out.extend(_trade(d, k, net, code) for k, net in enumerate(nets))
    return tuple(out)


def synth_diagnostics(days, trades) -> tuple[DailySubuniverseDiagnostic, ...]:
    """テストフィクスチャ専用: 結果トレードから日別の UCAP-1 診断を合成する。

    実 replay と同じく、その日の結果トレードの銘柄がその日の
    selection.new_codes に入る形にする (stub_day は空のため day の内容からは
    作れない)。トレードの無い日は空の selection。本番コードではこの合成を
    行わない (selection は実リプレイの subuniverse_diagnostics だけが出所)。
    """
    by_date: dict[date, list[str]] = {}
    for t in trades:
        codes = by_date.setdefault(t.trading_date, [])
        if t.code not in codes:
            codes.append(t.code)
    out = []
    for day in days:
        codes = tuple(by_date.get(day.trading_date, ()))
        sel = SubuniverseSelection(
            close_only=(), new_codes=codes, eligible_before_cap=codes,
            capped_out=(), pmax_missing_close=(), pmax_excluded=())
        out.append(DailySubuniverseDiagnostic(
            trading_date=day.trading_date, selection=sel,
            zero_bar_registered=codes))
    return tuple(out)


def make_result(trades, diagnostics=()) -> ReplayResult:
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
        max_drawdown=dd, subuniverse_diagnostics=tuple(diagnostics))


class FakeReplay:
    """run_historical_replay のモック。呼び出し (orb_params, cost倍率) を数える。

    通常コストとコスト2倍で別のトレード列を返し、通常コストの初回結果を
    normal_result として保持する (診断が同じ結果から作られたかの照合用)。
    events には呼び出し順を共有リストで記録する。結果には synth_diagnostics
    で合成した subuniverse_diagnostics を載せる (UCAP-2: V-1 の
    selections_by_date の出所。テストフィクスチャ専用)。
    """

    def __init__(self, window, events):
        self.calls: list[tuple[OrbParams, Decimal]] = []
        self.days_args = []
        self.events = events
        self.normal_trades = make_trades(window, 1000)
        self.cost2x_trades = make_trades(window, 800)
        self.normal_result = None

    def __call__(self, days, *, orb_params, cost_cfg, math_cfg, locked, **kw):
        self.calls.append((orb_params, cost_cfg.cost_multiplier))
        self.days_args.append(days)
        self.events.append(("replay", cost_cfg.cost_multiplier))
        if cost_cfg.cost_multiplier == Decimal(2):
            return make_result(self.cost2x_trades,
                               synth_diagnostics(days, self.cost2x_trades))
        res = make_result(self.normal_trades,
                          synth_diagnostics(days, self.normal_trades))
        if self.normal_result is None:
            self.normal_result = res
        return res


def _same_instant_trade(d: date, k: int, code: str, net: int = -1000,
                        qty: int = 100) -> ReplayTrade:
    # replay のエントリー足ストップ (ENTRY_BAR_STOP_HIT) と同形の同刻決済往復
    # (exit_time == entry_time。k 番目のスロット 9:20+10k 分の時刻に置く)
    at = datetime(d.year, d.month, d.day, 9, 20, tzinfo=JST) + timedelta(minutes=10 * k)
    exit_ = 1000 + net // qty
    return ReplayTrade(
        code=code, trading_date=d, qty=qty, entry_time=at, exit_time=at,
        entry_ref=Decimal(1000), exit_ref=Decimal(exit_),
        entry_exec_price=Decimal(1000), exit_exec_price=Decimal(exit_),
        net_pnl=Decimal(net), exit_reason=ExitReason.STOP_LOSS,
        ambiguity=AmbiguityFlag.ENTRY_BAR_STOP_HIT)


class FakeReplaySameInstant(FakeReplay):
    """通常コストの結果に同刻決済トレードを含む FakeReplay。

    各トレード日に2件: 当日最初の通常玉と同じ時刻 (9:20) に入って同刻決済
    する玉と、当日最後の通常玉の後 (k=WINS+LOSSES) の同刻決済玉。時刻順に
    並べた通常リプレイ結果として返す。
    """

    def __init__(self, window, events):
        super().__init__(window, events)
        out = []
        for i, d in enumerate(window[:TRADE_DAYS]):
            out.append(_same_instant_trade(d, 0, f"U{i + 1:03d}0"))
            out.extend(t for t in self.normal_trades if t.trading_date == d)
            out.append(_same_instant_trade(d, WINS + LOSSES, f"V{i + 1:03d}0"))
        self.same_instant_count = 2 * TRADE_DAYS
        self.normal_trades = tuple(out)


class FakeControl:
    """V-1 母集合ラッパー run_control_test_within_mother のモック。

    引数を記録し evaluated の ControlReport を返す。ラッパーと同じく
    selections_by_date キーワードを受ける (位置引数3つ＋キーワードを記録)。
    分布・picks 明細を持つ (戻り値への漏洩検査用)。数値は SP-4 の
    算術整合 (平均・中央値) が手計算できる形にする。
    """

    def __init__(self, events):
        self.calls = []
        self.events = events
        self.report = None

    def __call__(self, days, real_trades, params, *, selections_by_date):
        self.calls.append(((days, real_trades, params),
                           {"selections_by_date": selections_by_date}))
        self.events.append(("v1",))
        dist = tuple(Decimal(i % 5) for i in range(V1_DEFAULT_ITERATIONS))
        picks = tuple((ControlPick("2026-07-01", "09:20", "T0010", "T0020"),)
                      for _ in range(V1_DEFAULT_ITERATIONS))
        self.report = ControlReport(
            status="evaluated", passed=True, actual_gross_mid_bps=Decimal("10"),
            percentile95_bps=Decimal("4"), p_hat=Decimal("0"),
            iterations_requested=V1_DEFAULT_ITERATIONS,
            iterations_valid=V1_DEFAULT_ITERATIONS,
            distribution=dist, picks=picks)
        return self.report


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
    # test_sp3_oos_runner と同じ受入 (同じ試行キーの Stage 2 completed IS)。SP-12正規形
    ledger = TrialLedger(b / "trial.jsonl")
    _seed_sp12_candidate(ledger, evaluator_hash="e", rule_spec_hash="r",
                         strategy_family="orb", **DIGESTS)
    return ledger


def vault_rows(vault: OosVault) -> int:
    if not vault.ledger_path.exists():
        return 0
    return len([x for x in vault.ledger_path.read_text(
        encoding="utf-8").splitlines() if x.strip()])


def broken_math_cfg(**over) -> G1MathConfig:
    """G1MathConfig の検証を迂回して壊した設定を作る (開封前拒否の確認用)。"""
    cfg = G1MathConfig(capital_c2=CAP, loss_streak_k=6)
    for k, v in over.items():
        object.__setattr__(cfg, k, v)
    return cfg


def walk(obj):
    """戻り値を再帰的に辿る (tuple/list/dict/dataclass)。"""
    yield obj
    if isinstance(obj, (tuple, list)):
        for x in obj:
            yield from walk(x)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk(k)
            yield from walk(v)
    elif dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        for f in dataclasses.fields(obj):
            yield from walk(getattr(obj, f.name))


def _no_call(*_a, **_k):
    raise AssertionError("must not be called before open / on rejected input")


# ---------------------------------------------------------------- テスト

class TestPreOpenValidation(unittest.TestCase):
    """不正入力は開封前に ValueError、金庫・試行台帳に開封記録を残さない。"""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        b = Path(self.tmp.name)
        self.ledger = accepted_ledger(b)
        self.vault = OosVault(b / "oos.jsonl")
        self.window = oos_window()
        self.days = [stub_day(d) for d in self.window]

    def tearDown(self):
        self.tmp.cleanup()

    def assert_rejected_before_open(self, days, expected, pattern, **over):
        fake = FakeReplay(self.window, [])
        kw = dict(RUN_KW, **OPEN_KW)
        kw.update(over)
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=fake), \
                mock.patch.object(g1_runner, "run_control_test_within_mother",
                                  side_effect=_no_call), \
                mock.patch.object(g1_runner, "compute_sp4_diagnostic",
                                  side_effect=_no_call), \
                mock.patch.object(g1_runner, "compute_stationary_bootstrap",
                                  side_effect=_no_call):
            with self.assertRaisesRegex(ValueError, pattern):
                open_and_run_oos_full_with_diagnostics(
                    self.vault, D, "orb", days, trial_ledger=self.ledger,
                    expected_oos_days=expected, **kw)
        self.assertEqual(fake.calls, [])
        self.assertEqual(vault_rows(self.vault), 0)
        self.assertEqual(self.vault.open_count(D), 0)
        self.assertEqual(self.ledger.oos_open_counts(D), 0)

    def test_window_mismatch_rejected_before_open(self):
        # 退行: diagnostics 版が営業日列と確定済みOOS窓の欠落・余分・順序違い・重複・不正窓を見逃す、または開封後に検出して金庫／試行台帳に記録が残ると赤
        w = list(self.window)
        swapped = self.days[:]
        swapped[0], swapped[1] = swapped[1], swapped[0]
        mismatch = "days trading_date sequence does not match expected_oos_days"
        cases = (
            ("missing", self.days[:-1], w, mismatch + ".*missing="),
            ("extra", self.days + [stub_day(w[-1] + timedelta(days=7))], w,
             mismatch + ".*extra="),
            ("order", swapped, w, mismatch + ".*order differs"),
            ("days_duplicate", self.days + [self.days[-1]], w,
             mismatch + ".*duplicate trading_date"),
            ("expected_none", self.days, None, "expected_oos_days is required"),
            ("expected_empty", self.days, [], "expected_oos_days must not be empty"),
            ("expected_descending", self.days[::-1], w[::-1],
             "must be strictly ascending"),
        )
        for name, ds, exp, pattern in cases:
            with self.subTest(case=name):
                self.assert_rejected_before_open(ds, exp, pattern)

    def test_empty_days_capital_and_cost2x_rejected_before_open(self):
        # 退行: days 空・capital_c2 非 Decimal・cost_multiplier!=1 (SP-3 版と同一の開封前検証) を diagnostics 版が開封後に検出・受理すると赤
        w = list(self.window)
        self.assert_rejected_before_open([], w, "days must not be empty")
        self.assert_rejected_before_open(
            self.days, w, "capital_c2 must be a finite positive Decimal",
            math_cfg=broken_math_cfg(capital_c2=1000000.0))
        self.assert_rejected_before_open(
            self.days, w, "cost_multiplier must be 1",
            cost_cfg=CostConfig(cost_multiplier=Decimal(2)))

    def test_invalid_max_positions_npos_rejected_before_open(self):
        # 退行: max_positions_npos が bool／int 以外／MIN_MAX_POSITIONS 未満でも開封してしまう (開封後に SP-4 で落ちて開封枠だけ消費する) と赤
        w = list(self.window)
        pattern = (r"math_cfg\.max_positions_npos must be an int >= "
                   f"{sp4.MIN_MAX_POSITIONS}")
        # G1MathConfig の検証を素通りする値 (2.0 / Decimal(2) は「< 2」に掛からない)
        ctor_cases = (
            ("float", G1MathConfig(capital_c2=CAP, loss_streak_k=6,
                                   max_positions_npos=2.0)),
            ("decimal", G1MathConfig(capital_c2=CAP, loss_streak_k=6,
                                     max_positions_npos=Decimal(2))),
        )
        # G1MathConfig が弾く値は object.__setattr__ で壊して渡す
        broken_cases = tuple(
            (name, broken_math_cfg(max_positions_npos=v))
            for name, v in (("bool_true", True), ("bool_false", False),
                            ("one", 1), ("zero", 0), ("negative", -3),
                            ("none", None), ("string", "2")))
        for name, cfg in ctor_cases + broken_cases:
            with self.subTest(case=name):
                self.assert_rejected_before_open(self.days, w, pattern,
                                                 math_cfg=cfg)

    def test_signature_matches_sp3_runner_exactly(self):
        # 退行: 引数が open_and_run_oos_full_with_sp3 とずれる (expected_oos_days に既定値が付く等)、または V-1／SP-3 の iterations／seed 等を引数で公開すると赤
        mine = inspect.signature(open_and_run_oos_full_with_diagnostics).parameters
        base = inspect.signature(open_and_run_oos_full_with_sp3).parameters
        self.assertEqual(list(mine), list(base))
        for k, v in base.items():
            self.assertEqual((mine[k].kind, mine[k].default),
                             (v.kind, v.default), k)
        p = mine["expected_oos_days"]
        self.assertIs(p.kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(p.default, inspect.Parameter.empty)
        for name in ("iterations", "seed", "mean_block_length", "max_positions",
                     "control", "v1_iterations", "v1_seed"):
            self.assertNotIn(name, mine)
        with self.assertRaises(TypeError):
            open_and_run_oos_full_with_diagnostics(
                self.vault, D, "orb", self.days[:1],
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
        events = []
        fake = FakeReplay(self.window, events)
        control = FakeControl(events)
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=fake), \
                mock.patch.object(g1_runner, "run_control_test_within_mother",
                                  side_effect=control), \
                mock.patch.object(g1_runner, "compute_stationary_bootstrap",
                                  wraps=sp3.compute_stationary_bootstrap) as sb_spy, \
                mock.patch.object(g1_runner, "compute_sp4_diagnostic",
                                  wraps=sp4.compute_sp4_diagnostic) as sp4_spy:
            out = open_and_run_oos_full_with_diagnostics(
                self.vault, D, "orb", self.days, trial_ledger=self.ledger,
                expected_oos_days=list(self.window), **RUN_KW, **OPEN_KW)
        return events, fake, control, sb_spy, sp4_spy, out

    def test_single_open_single_normal_replay_and_call_order(self):
        # 退行: 開封が0回／2回以上、診断用に通常リプレイを再実行する、コスト2倍／感度の回数・順序が既存 full 経路から変わる、V-1 が本体 (通常・コスト2倍・感度) 完了後に1回でないと赤 (MINOR-3 で順序変更)
        events, fake, control, _sb, _sp4, out = self.run_mocked()
        self.assertEqual(len(out), 6)
        record = out[0]
        self.assertEqual(vault_rows(self.vault), 1)
        self.assertEqual(self.vault.open_count(D), 1)
        self.assertEqual(self.ledger.oos_open_counts(D), 1)
        self.assertEqual(record["open_index_total"], 1)
        base = OrbParams()
        variants = sensitivity_variants(base)
        self.assertEqual(len(fake.calls), 1 + 1 + len(variants))
        self.assertEqual(fake.calls[0], (base, Decimal(1)))
        self.assertEqual(fake.calls[1], (base, Decimal(2)))
        self.assertEqual(fake.calls[2:], [(p, Decimal(1)) for p in variants])
        self.assertEqual([p for p, _ in out[3]], variants)
        # SP-4 レビュー MINOR-3: 本体 (通常→コスト2倍→感度) を全て終えてから V-1
        n_main = 1 + 1 + len(variants)
        self.assertEqual(events[:2], [("replay", Decimal(1)),
                                      ("replay", Decimal(2))])
        self.assertEqual(events[n_main:], [("v1",)])
        self.assertEqual(events.count(("v1",)), 1)
        for days_arg in fake.days_args:
            self.assertEqual([d.trading_date for d in days_arg],
                             list(self.window))

    def test_diagnostics_come_from_normal_result_trades(self):
        # 退行: SP-3／V-1／SP-4 が通常結果以外 (コスト2倍等) の trades から作られる、V-1 ラッパーへ selections_by_date 以外 (iterations／seed 等) を渡す、SP-4 の max_positions が math_cfg.max_positions_npos でない、SP-4 が当該 V-1 結果以外から作られると赤
        _e, fake, control, sb_spy, sp4_spy, out = self.run_mocked()
        _record, metrics, metrics2x, _sens, sb, diag = out
        normal_trades = fake.normal_result.trades

        sb_spy.assert_called_once()
        sb_args, sb_kwargs = sb_spy.call_args
        self.assertEqual(sb_kwargs, {})
        self.assertEqual(tuple(sb_args[0]), tuple(self.window))
        self.assertIs(sb_args[1], normal_trades)
        self.assertEqual(sb_args[2], CAP)
        self.assertIsInstance(sb, StationaryBootstrapReport)
        self.assertEqual(sb.trade_count, len(normal_trades))

        self.assertEqual(len(control.calls), 1)
        v1_args, v1_kwargs = control.calls[0]
        # iterations / seed は既定値のまま (キーワードは selections_by_date だけ)
        self.assertEqual(list(v1_kwargs), ["selections_by_date"])
        self.assertEqual(len(v1_args), 3)
        self.assertIs(v1_args[0], self.days)
        self.assertIs(v1_args[1], normal_trades)
        self.assertEqual(v1_args[2], OrbParams())

        sp4_spy.assert_called_once()
        sp4_args, sp4_kwargs = sp4_spy.call_args
        self.assertEqual(len(sp4_args), 2)
        self.assertIs(sp4_args[0], control.report)
        self.assertIs(sp4_args[1], normal_trades)
        self.assertEqual(sp4_kwargs,
                         {"max_positions": RUN_KW["math_cfg"].max_positions_npos})

        self.assertIsInstance(diag, Sp4Diagnostic)
        self.assertEqual(diag.status, "evaluated")
        self.assertEqual(diag.max_positions, NPOS)
        self.assertEqual(diag.max_concurrent_positions, 1)
        self.assertEqual(diag.effective_round_trips, len(normal_trades))
        self.assertEqual(diag.effective_round_trips, metrics.round_trips)
        self.assertEqual(diag.iterations_requested, V1_DEFAULT_ITERATIONS)
        # 分布 0,1,2,3,4 の繰り返し → 平均2・中央値2、actual=10
        self.assertEqual(diag.control_mean_bps, Decimal(2))
        self.assertEqual(diag.control_median_bps, Decimal(2))
        self.assertEqual(diag.excess_vs_mean_bps, Decimal(8))
        self.assertNotEqual(metrics.net_profit, metrics2x.net_profit)

    def test_return_value_excludes_control_report_distribution_and_picks(self):
        # 退行: 戻り値 (どの要素・どの階層でも) に V-1 の ControlReport・分布・picks 明細が含まれる、または SP-4 結果型／to_dict に分布・picks・passed が載ると赤
        _e, _fake, control, _sb, _sp4, out = self.run_mocked()
        rep = control.report
        for obj in walk(out):
            self.assertNotIsInstance(obj, (ControlReport, ControlPick))
            self.assertIsNot(obj, rep.distribution)
            self.assertIsNot(obj, rep.picks)
        diag = out[5]
        names = {f.name for f in dataclasses.fields(diag)}
        for bad in ("distribution", "picks", "passed", "control"):
            self.assertNotIn(bad, names)
            self.assertNotIn(bad, diag.to_dict())

    def test_runner_output_attaches_to_evaluate_g1_without_changing_pass(self):
        # 退行: ランナー戻り値 (開封記録・指標・SP-3・SP-4) がそのまま evaluate_g1 へ通らない、または両診断の添付で passed／has_unevaluated／gate 項目が変わると赤
        _e, _fake, _c, _sb, _sp4, out = self.run_mocked()
        record, metrics, metrics2x, sens, sb, diag = out
        kw = dict(capital_c2=CAP, oos=metrics, oos_cost2x=metrics2x,
                  sensitivity=sens, sensitivity_base=OrbParams(),
                  oos_open_record=record, evaluator_hash="e",
                  rule_spec_hash="r", candidate_id=None, **DIGESTS)
        plain = evaluate_g1(**kw)
        rep = evaluate_g1(**kw, stationary_bootstrap=sb, sp4_control_excess=diag)
        # 合成ケースは全 gate 合格 (比較が「両方不合格で一致」にならない形)
        self.assertTrue(plain.passed)
        self.assertEqual(rep.passed, plain.passed)
        self.assertEqual(rep.has_unevaluated, plain.has_unevaluated)
        self.assertEqual(rep.checks, plain.checks)
        self.assertIs(rep.stationary_bootstrap, sb)
        self.assertIs(rep.sp4_control_excess, diag)
        self.assertTrue(plain.has_unevaluated_diagnostics)
        self.assertFalse(rep.has_unevaluated_diagnostics)
        d = rep.to_dict()
        self.assertEqual(d["sp4_control_excess"], diag.to_dict())
        self.assertEqual(d["stationary_bootstrap"], sb.to_dict())

    def test_same_instant_exit_trades_complete_and_are_counted(self):
        # 退行: 同刻決済 (exit==entry、replay のエントリー足ストップ等) を含む通常リプレイ結果で、開封後に SP-4 が ValueError を出して開封枠だけ消費する、または SP-4 の往復数から同刻分が落ちる／同時保有に寄与すると赤 (SP-4 計算はモックしない)
        events = []
        fake = FakeReplaySameInstant(self.window, events)
        control = FakeControl(events)
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=fake), \
                mock.patch.object(g1_runner, "run_control_test_within_mother",
                                  side_effect=control), \
                mock.patch.object(g1_runner, "compute_sp4_diagnostic",
                                  wraps=sp4.compute_sp4_diagnostic) as sp4_spy:
            out = open_and_run_oos_full_with_diagnostics(
                self.vault, D, "orb", self.days, trial_ledger=self.ledger,
                expected_oos_days=list(self.window), **RUN_KW, **OPEN_KW)
        self.assertEqual(len(out), 6)
        record, metrics, metrics2x, sens, sb, diag = out
        normal_trades = fake.normal_result.trades
        same = [t for t in normal_trades if t.exit_time == t.entry_time]
        self.assertEqual(len(same), fake.same_instant_count)
        self.assertGreater(len(same), 0)

        sp4_spy.assert_called_once()
        self.assertIs(sp4_spy.call_args.args[1], normal_trades)
        self.assertIsInstance(diag, Sp4Diagnostic)
        self.assertEqual(diag.status, "evaluated")
        self.assertEqual(diag.effective_round_trips, len(normal_trades))
        self.assertEqual(diag.effective_round_trips,
                         TRADE_DAYS * (WINS + LOSSES) + fake.same_instant_count)
        self.assertEqual(diag.effective_round_trips, metrics.round_trips)
        # 同刻決済は半開区間で寄与0 (9:20 の通常玉と同刻に入っても 1 のまま)
        self.assertEqual(diag.max_concurrent_positions, 1)
        self.assertEqual(diag.max_positions, NPOS)
        self.assertEqual(vault_rows(self.vault), 1)
        self.assertEqual(self.ledger.oos_open_counts(D), 1)

        # そのまま evaluate_g1 へ添付でき、合否は変わらない
        kw = dict(capital_c2=CAP, oos=metrics, oos_cost2x=metrics2x,
                  sensitivity=sens, sensitivity_base=OrbParams(),
                  oos_open_record=record, evaluator_hash="e",
                  rule_spec_hash="r", candidate_id=None, **DIGESTS)
        plain = evaluate_g1(**kw)
        rep = evaluate_g1(**kw, stationary_bootstrap=sb, sp4_control_excess=diag)
        self.assertIs(rep.sp4_control_excess, diag)
        self.assertEqual(rep.passed, plain.passed)
        self.assertEqual(rep.checks, plain.checks)

    def test_real_v1_without_replacements_gives_sp4_not_evaluated(self):
        # 退行: 実 V-1 (UCAP-2 母集合ラッパー＋内側の run_control_test、モックなし・置換候補0件で not_evaluated) を通したとき例外になる、SP-4 が数値を捏造する、ラッパー／内側の V-1 へ iterations／seed を渡す、ラッパーを経由せず内側を直接呼ぶと赤
        events = []
        fake = FakeReplay(self.window, events)
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=fake), \
                mock.patch.object(
                    g1_runner, "run_control_test_within_mother",
                    wraps=ucap2_v1_control.run_control_test_within_mother
                ) as wrapper_spy, \
                mock.patch.object(ucap2_v1_control, "run_control_test",
                                  wraps=v1_control.run_control_test) as v1_spy:
            out = open_and_run_oos_full_with_diagnostics(
                self.vault, D, "orb", self.days, trial_ledger=self.ledger,
                expected_oos_days=list(self.window), **RUN_KW, **OPEN_KW)
        wrapper_spy.assert_called_once()
        self.assertEqual(list(wrapper_spy.call_args.kwargs),
                         ["selections_by_date"])
        self.assertEqual(len(wrapper_spy.call_args.args), 3)
        v1_spy.assert_called_once()
        self.assertEqual(v1_spy.call_args.kwargs, {})
        self.assertEqual(len(v1_spy.call_args.args), 3)
        diag = out[5]
        self.assertEqual(diag.status, "not_evaluated")
        self.assertEqual(diag.iterations_valid, 0)
        self.assertEqual(diag.iterations_requested, V1_DEFAULT_ITERATIONS)
        for name in ("control_mean_bps", "control_median_bps",
                     "excess_vs_mean_bps", "excess_vs_median_bps",
                     "percentile95_bps", "p_hat"):
            self.assertIsNone(getattr(diag, name), name)
        self.assertEqual(diag.effective_round_trips, len(fake.normal_trades))
        self.assertEqual(vault_rows(self.vault), 1)

    def test_real_replay_no_trades_gives_sp4_not_evaluated(self):
        # 退行: モックなしの実リプレイ／実 V-1／実 SP-3／実 SP-4 経路 (合成フラット日・トレード0件) で例外になる、6要素が返らない、SP-4 が not_evaluated にならず数値を捏造する、または開封が1回でないと赤
        window = (date(2026, 7, 15), date(2026, 7, 16))
        out = open_and_run_oos_full_with_diagnostics(
            self.vault, D, "orb", [flat_day(d) for d in window],
            trial_ledger=self.ledger, expected_oos_days=window,
            **RUN_KW, **OPEN_KW)
        self.assertEqual(len(out), 6)
        record, metrics, _m2, sens, sb, diag = out
        self.assertEqual(metrics.round_trips, 0)
        self.assertEqual(sb.status, "not_evaluated")
        self.assertIsInstance(diag, Sp4Diagnostic)
        self.assertEqual(diag.status, "not_evaluated")
        self.assertEqual(diag.role, sp4.ROLE)
        self.assertEqual((diag.effective_round_trips,
                          diag.max_concurrent_positions,
                          diag.iterations_valid), (0, 0, 0))
        self.assertEqual(diag.max_positions, NPOS)
        self.assertIsNone(diag.actual_gross_mid_bps)
        for name in ("control_mean_bps", "control_median_bps",
                     "excess_vs_mean_bps", "excess_vs_median_bps",
                     "percentile95_bps", "p_hat"):
            self.assertIsNone(getattr(diag, name), name)
        self.assertEqual(len(sens), len(sensitivity_variants(OrbParams())))
        self.assertEqual(vault_rows(self.vault), 1)
        self.assertEqual(self.ledger.oos_open_counts(D), 1)
        self.assertEqual(record["kind"], "oos_unseal")


MAIN_ATTRS = {"stage", "record", "metrics", "metrics2x", "sensitivity"}


class TestDiagnosticFailure(unittest.TestCase):
    """SP-4 レビュー MINOR-3: 開封後の診断例外は本体結果付き OosDiagnosticError。

    一時ディレクトリの金庫／試行台帳と FakeReplay / FakeControl / 例外を
    起こすモックだけを使う (実データ・実OOS開封なし)。
    """

    def setUp(self):
        self.window = oos_window()
        self.days = [stub_day(d) for d in self.window]
        self.variants = sensitivity_variants(OrbParams())
        self.n_main = 1 + 1 + len(self.variants)

    def _env(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b = Path(tmp.name)
        return OosVault(b / "oos.jsonl"), accepted_ledger(b)

    def run_failing(self, stage: str, boom: BaseException):
        """stage の診断で boom を送出させて実行し、(送出例外, events, fake, vault, ledger)。"""
        vault, ledger = self._env()
        events = []
        fake = FakeReplay(self.window, events)
        control = FakeControl(events)

        def sp3_side(*a, **k):
            events.append(("sp3",))
            if stage == "sp3":
                raise boom
            return sp3.compute_stationary_bootstrap(*a, **k)

        def v1_side(*a, **k):
            if stage == "v1_control":
                events.append(("v1",))
                raise boom
            return control(*a, **k)

        def sp4_side(*a, **k):
            events.append(("sp4",))
            if stage == "sp4":
                raise boom
            return sp4.compute_sp4_diagnostic(*a, **k)

        raised = None
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=fake), \
                mock.patch.object(g1_runner, "compute_stationary_bootstrap",
                                  side_effect=sp3_side), \
                mock.patch.object(g1_runner, "run_control_test_within_mother",
                                  side_effect=v1_side), \
                mock.patch.object(g1_runner, "compute_sp4_diagnostic",
                                  side_effect=sp4_side):
            try:
                open_and_run_oos_full_with_diagnostics(
                    vault, D, "orb", self.days, trial_ledger=ledger,
                    expected_oos_days=list(self.window), **RUN_KW, **OPEN_KW)
            except BaseException as e:  # noqa: BLE001 (KeyboardInterrupt も検査対象)
                raised = e
        self.assertIsNotNone(raised, "diagnostic failure must raise")
        return raised, events, fake, control, vault, ledger

    def assert_wrapped_with_main_results(self, stage: str, expected_diag_events):
        boom = ValueError(f"synthetic {stage} failure")
        err, events, fake, _control, vault, ledger = self.run_failing(stage, boom)
        self.assertIsInstance(err, g1_runner.OosDiagnosticError)
        self.assertIsInstance(err, RuntimeError)
        self.assertEqual(err.stage, stage)
        self.assertIs(err.__cause__, boom)
        msg = str(err)
        self.assertIn(repr(stage), msg)
        self.assertIn("開封済み", msg)
        self.assertIn("本体結果", msg)
        # 本体4結果を保持 (通常／コスト2倍／感度の完走分)
        self.assertEqual(err.record["kind"], "oos_unseal")
        self.assertEqual(err.record["open_index_total"], 1)
        self.assertEqual(err.metrics,
                         g1_runner.compute_metrics(fake.normal_result, CAP))
        self.assertEqual(err.metrics.round_trips, len(fake.normal_trades))
        self.assertEqual(err.metrics2x,
                         g1_runner.compute_metrics(make_result(fake.cost2x_trades), CAP))
        self.assertNotEqual(err.metrics.net_profit, err.metrics2x.net_profit)
        self.assertEqual([p for p, _ in err.sensitivity], self.variants)
        # 開封1件・本体リプレイは完走分だけ (通常1 + コスト2倍1 + 感度)
        self.assertEqual(vault_rows(vault), 1)
        self.assertEqual(vault.open_count(D), 1)
        self.assertEqual(ledger.oos_open_counts(D), 1)
        self.assertEqual(len(fake.calls), self.n_main)
        self.assertTrue(all(e[0] == "replay" for e in events[:self.n_main]))
        # 失敗段階で止まり、後段の診断は呼ばれない
        self.assertEqual(events[self.n_main:], expected_diag_events)
        return err

    def test_sp3_failure_raises_diagnostic_error_with_main_results(self):
        # 退行: SP-3 の例外が素通しされて本体結果が失われる、not_evaluated に包んで捏造する、stage／__cause__ が違う、開封が1件でない、通常リプレイを再実行する、または SP-3 失敗後に V-1／SP-4 を続行すると赤
        self.assert_wrapped_with_main_results("sp3", [("sp3",)])

    def test_v1_failure_raises_diagnostic_error_with_main_results(self):
        # 退行: V-1 の例外が素通しされて本体結果が失われる、stage が "v1_control" でない、__cause__ が元例外でない、開封が1件でない、または V-1 失敗後に SP-4 を続行すると赤
        self.assert_wrapped_with_main_results("v1_control", [("sp3",), ("v1",)])

    def test_sp4_failure_raises_diagnostic_error_with_main_results(self):
        # 退行: SP-4 の例外 (例: 同時保有超過の ValueError) が素通しされて本体結果が失われる、stage が "sp4" でない、__cause__ が元例外でない、または開封が1件でない／本体リプレイ回数が完走分でないと赤
        self.assert_wrapped_with_main_results("sp4", [("sp3",), ("v1",), ("sp4",)])

    def test_sp4_failure_exception_excludes_control_report_and_trades(self):
        # 退行: OosDiagnosticError の属性に V-1 の ControlReport・分布・picks・トレード明細 (ReplayTrade／ReplayResult) が載る、または規定外の属性が増えると赤
        err, _e, fake, control, _v, _l = self.run_failing(
            "sp4", ValueError("synthetic sp4 failure"))
        self.assertIsInstance(err, g1_runner.OosDiagnosticError)
        self.assertEqual(set(vars(err)), MAIN_ATTRS)
        rep = control.report
        self.assertIsNotNone(rep)          # V-1 は実行済み (漏洩しうる状態での検査)
        for obj in walk([getattr(err, n) for n in sorted(MAIN_ATTRS)]):
            self.assertNotIsInstance(
                obj, (ControlReport, ControlPick, ReplayTrade, ReplayResult))
            self.assertIsNot(obj, rep.distribution)
            self.assertIsNot(obj, rep.picks)
            self.assertIsNot(obj, fake.normal_trades)
        self.assertEqual(err.args, (str(err),))

    def test_main_body_failure_is_wrapped_as_post_open_error(self):
        # 退行 (SP-7 で仕様変更): 本体 (コスト2倍リプレイ) の例外が素通しされて開封記録と通常結果が失われる、OosDiagnosticError に包まれる、stage が "cost2x" でない、__cause__ が元例外でない、未完了の metrics2x／sensitivity に値が入る、または本体失敗後に診断が呼ばれると赤
        vault, ledger = self._env()
        events = []
        fake = FakeReplay(self.window, events)
        boom = RuntimeError("synthetic main-body failure")

        def replay_side(days, *, orb_params, cost_cfg, math_cfg, locked, **kw):
            if cost_cfg.cost_multiplier == Decimal(2):
                raise boom
            return fake(days, orb_params=orb_params, cost_cfg=cost_cfg,
                        math_cfg=math_cfg, locked=locked, **kw)

        diag_calls = []

        def diag_side(name):
            def side(*_a, **_k):
                diag_calls.append(name)
                raise AssertionError(f"{name} must not be called")
            return side

        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=replay_side), \
                mock.patch.object(g1_runner, "compute_stationary_bootstrap",
                                  side_effect=diag_side("sp3")), \
                mock.patch.object(g1_runner, "run_control_test_within_mother",
                                  side_effect=diag_side("v1")), \
                mock.patch.object(g1_runner, "compute_sp4_diagnostic",
                                  side_effect=diag_side("sp4")):
            with self.assertRaises(g1_runner.OosPostOpenError) as cm:
                open_and_run_oos_full_with_diagnostics(
                    vault, D, "orb", self.days, trial_ledger=ledger,
                    expected_oos_days=list(self.window), **RUN_KW, **OPEN_KW)
        err = cm.exception
        self.assertNotIsInstance(err, g1_runner.OosDiagnosticError)
        self.assertEqual(err.stage, "cost2x")
        self.assertIs(err.__cause__, boom)
        self.assertEqual(err.record["open_index_total"], 1)
        self.assertEqual(err.metrics,
                         g1_runner.compute_metrics(fake.normal_result, CAP))
        self.assertIsNone(err.metrics2x)
        self.assertIsNone(err.sensitivity)
        self.assertEqual(diag_calls, [])
        self.assertEqual(len(fake.calls), 1)      # 通常1回のみ完了 (2倍は fake に届く前に失敗)
        self.assertEqual(vault_rows(vault), 1)

    def test_keyboard_interrupt_in_diagnostics_is_not_wrapped(self):
        # 退行: 診断中の KeyboardInterrupt (BaseException) を OosDiagnosticError に包む／握りつぶす (except BaseException 化) と赤
        for stage, diag_events in (("sp3", [("sp3",)]),
                                   ("v1_control", [("sp3",), ("v1",)]),
                                   ("sp4", [("sp3",), ("v1",), ("sp4",)])):
            with self.subTest(stage=stage):
                boom = KeyboardInterrupt()
                err, events, _f, _c, vault, _l = self.run_failing(stage, boom)
                self.assertIs(err, boom)
                self.assertNotIsInstance(err, g1_runner.OosDiagnosticError)
                self.assertIsNone(err.__cause__)
                self.assertEqual(events[self.n_main:], diag_events)
                self.assertEqual(vault_rows(vault), 1)


class _DiagMutatingReplay(FakeReplay):
    """通常コスト (倍率1) の結果の subuniverse_diagnostics だけを mutate で壊す。

    mutate は診断のリストを受け取り、壊したリスト (または None) を返す。
    トレード列・集計値は FakeReplay のままなので本体 (通常・コスト2倍・感度)
    は完走し、V-1 段階でだけ不整合が露見する (テストフィクスチャ専用)。
    """

    def __init__(self, window, events, mutate):
        super().__init__(window, events)
        self.mutate = mutate

    def __call__(self, days, **kw):
        res = super().__call__(days, **kw)
        if kw["cost_cfg"].cost_multiplier != Decimal(1):
            return res
        bad = self.mutate(list(res.subuniverse_diagnostics))
        return dataclasses.replace(
            res, subuniverse_diagnostics=None if bad is None else tuple(bad))


class TestV1MotherSelections(unittest.TestCase):
    """UCAP-2: 本ランナーの V-1 は母集合ラッパー経由で、selections_by_date は
    通常結果の subuniverse_diagnostics だけから作る (合成データ・モックのみ)。
    """

    def setUp(self):
        self.window = oos_window()
        self.days = [stub_day(d) for d in self.window]
        self.n_main = 1 + 1 + len(sensitivity_variants(OrbParams()))

    def _env(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b = Path(tmp.name)
        return OosVault(b / "oos.jsonl"), accepted_ledger(b)

    def test_bad_diagnostics_fail_v1_stage_without_calling_control(self):
        # 退行: 通常結果の diagnostics の空・None・日付欠落・余分・重複・selection 型違いを黙って通す、ランナー側で selection を再計算して補う、検証前に V-1 ラッパー／内側 run_control_test を呼ぶ、検証を開封前へ移す (開封されず本体も走らない)、失敗を OosDiagnosticError("v1_control") 以外 (素通し・別 stage) で上げる、本体結果を失う、SP-4 を続行する、または例外文言に日付・銘柄コードを出すと赤
        extra_date = self.window[-1] + timedelta(days=7)
        cases = {
            "empty": lambda ds: [],
            "none": lambda ds: None,
            "missing_one": lambda ds: ds[:-1],
            "extra_date": lambda ds: ds + [dataclasses.replace(
                ds[0], trading_date=extra_date)],
            "duplicate": lambda ds: ds + [ds[0]],
            "shifted": lambda ds: [dataclasses.replace(
                ds[0], trading_date=extra_date)] + ds[1:],
            "not_selection": lambda ds: [dataclasses.replace(
                ds[0], selection=tuple(ds[0].selection.new_codes))] + ds[1:],
        }
        for name, mutate in cases.items():
            with self.subTest(case=name):
                vault, ledger = self._env()
                events = []
                fake = _DiagMutatingReplay(self.window, events, mutate)
                sp4_calls = []

                def sp4_guard(*_a, **_k):
                    sp4_calls.append(1)
                    raise AssertionError("sp4 must not be called")

                with mock.patch.object(g1_runner, "run_historical_replay",
                                       side_effect=fake), \
                        mock.patch.object(
                            g1_runner, "run_control_test_within_mother",
                            wraps=ucap2_v1_control.run_control_test_within_mother
                        ) as wrapper_spy, \
                        mock.patch.object(
                            ucap2_v1_control, "run_control_test",
                            wraps=v1_control.run_control_test) as inner_spy, \
                        mock.patch.object(g1_runner, "compute_sp4_diagnostic",
                                          side_effect=sp4_guard):
                    with self.assertRaises(g1_runner.OosDiagnosticError) as cm:
                        open_and_run_oos_full_with_diagnostics(
                            vault, D, "orb", self.days, trial_ledger=ledger,
                            expected_oos_days=list(self.window),
                            **RUN_KW, **OPEN_KW)
                err = cm.exception
                self.assertEqual(err.stage, "v1_control")
                self.assertIsInstance(err.__cause__, ValueError)
                self.assertEqual(wrapper_spy.call_count, 0)
                self.assertEqual(inner_spy.call_count, 0)
                self.assertEqual(sp4_calls, [])
                # 開封後・本体完走後の診断段階の失敗 (開封前検証ではない)
                self.assertEqual(vault_rows(vault), 1)
                self.assertEqual(ledger.oos_open_counts(D), 1)
                self.assertEqual(len(fake.calls), self.n_main)
                self.assertEqual(err.metrics.round_trips,
                                 len(fake.normal_trades))
                self.assertIsNotNone(err.metrics2x)
                self.assertIsNotNone(err.sensitivity)
                # 文言に日付・銘柄コードを出さない (sp13 と同じ方針)
                msg = str(err.__cause__)
                for d in list(self.window) + [extra_date]:
                    self.assertNotIn(d.isoformat(), msg)
                self.assertNotIn("T0010", msg)

    def test_selections_passed_are_normal_result_diagnostics_selections(self):
        # 退行: selections_by_date を通常結果の subuniverse_diagnostics 以外 (ランナー側での再計算・コスト2倍／感度リプレイの結果等) から作る、日付キーが days と過不足なく一致しない、またはラッパーへ渡す days／trades が通常結果と違うと赤
        vault, ledger = self._env()
        events = []
        fake = FakeReplay(self.window, events)
        control = FakeControl(events)
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=fake), \
                mock.patch.object(g1_runner, "run_control_test_within_mother",
                                  side_effect=control):
            open_and_run_oos_full_with_diagnostics(
                vault, D, "orb", self.days, trial_ledger=ledger,
                expected_oos_days=list(self.window), **RUN_KW, **OPEN_KW)
        self.assertEqual(len(control.calls), 1)
        (days_arg, trades_arg, _params), kwargs = control.calls[0]
        self.assertIs(days_arg, self.days)
        self.assertIs(trades_arg, fake.normal_result.trades)
        got = kwargs["selections_by_date"]
        diags = fake.normal_result.subuniverse_diagnostics
        self.assertEqual(len(diags), len(self.window))
        self.assertEqual(sorted(got), list(self.window))
        for diag in diags:
            # 再計算した等値オブジェクトではなく、通常結果の診断の selection そのもの
            self.assertIs(got[diag.trading_date], diag.selection)
        # フィクスチャの前提確認: その日のトレード銘柄がその日の母集合に入る
        for t in fake.normal_result.trades:
            self.assertIn(t.code, got[t.trading_date].new_codes)


class TestCallScope(unittest.TestCase):
    def _calls(self, name: str):
        """src 全体で name の呼び出しを (ファイル, 囲む関数) と Call ノードで集める。"""
        total, found = 0, []
        for path in sorted((ROOT / "src" / "daytrade_bot").rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"))

            def is_target(node):
                if not isinstance(node, ast.Call):
                    return False
                f = node.func
                return ((isinstance(f, ast.Name) and f.id == name)
                        or (isinstance(f, ast.Attribute) and f.attr == name))

            total += sum(1 for n in ast.walk(tree) if is_target(n))
            for fn in ast.walk(tree):
                if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                    for node in ast.iter_child_nodes(fn):
                        for sub in ast.walk(node):
                            if is_target(sub):
                                found.append((path.name, fn.name, sub))
        return total, found

    def test_v1_and_sp4_compute_called_only_from_diagnostics_runner(self):
        # 退行: run_control_test が UCAP-2 母集合ラッパー以外 (本ランナー・evaluate_g1・G1Report・SP-13 の Stage 2 ゲートからの直接呼び出し・他モジュール・モジュール直下) から呼ばれる、ラッパーの呼び出し元が本ランナーと SP-13 ゲート以外に増える／本ランナーから消える／2回以上になる、ラッパーへ selections_by_date 以外 (iterations／seed 等) を渡す、compute_sp4_diagnostic が本ランナー以外から呼ばれる、SP-4 の max_positions を位置引数等で渡すと赤
        runner = ("g1_runner.py", "open_and_run_oos_full_with_diagnostics")
        # UCAP-2: 母集合ラッパーは既定 iterations/seed のまま3位置引数で1回だけ
        # run_control_test を呼ぶ。本ランナーと SP-13 L2 の Stage 2 通過ゲート
        # (evaluate_stage2_gates) は V-1 をこのラッパー経由でだけ、
        # selections_by_date 付きで各1回呼ぶ (sp13 側の経由化の詳細は
        # test_sp13_stage2_gate で固定する)
        ucap2 = ("ucap2_v1_control.py", "run_control_test_within_mother")
        sp13 = ("sp13_stage2_gate.py", "evaluate_stage2_gates")
        for name, nargs, kws, callers in (
                ("run_control_test", 3, [], {ucap2}),
                ("run_control_test_within_mother", 3, ["selections_by_date"],
                 {runner, sp13}),
                ("compute_sp4_diagnostic", 2, ["max_positions"], {runner})):
            with self.subTest(name=name):
                total, found = self._calls(name)
                self.assertEqual(total, len(callers))
                # 入れ子関数があれば外側・内側の両方に数えられるため集合で比較
                self.assertEqual({(f, fn) for f, fn, _ in found}, callers)
                for _, _, node in found:
                    self.assertEqual(len(node.args), nargs)
                    self.assertEqual([k.arg for k in node.keywords], kws)

    def test_g1_runner_has_no_direct_run_control_test_reference(self):
        # 退行: g1_runner が v1_control.run_control_test を import／参照する (母集合ラッパーを迂回できる状態に戻る)、ラッパーが ucap2_v1_control の実物でない、または本ランナー内のラッパー呼び出しが selections_by_date 付き3位置引数の1回でなくなると赤
        tree = ast.parse((ROOT / "src" / "daytrade_bot" / "g1_runner.py")
                         .read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.alias):
                self.assertNotEqual(node.name, "run_control_test")
            elif isinstance(node, ast.Name):
                self.assertNotEqual(node.id, "run_control_test")
            elif isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "run_control_test")
        self.assertFalse(hasattr(g1_runner, "run_control_test"))
        self.assertIs(g1_runner.run_control_test_within_mother,
                      ucap2_v1_control.run_control_test_within_mother)
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef)
                  and n.name == "open_and_run_oos_full_with_diagnostics")
        calls = [n for n in ast.walk(fn) if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Name)
                 and n.func.id == "run_control_test_within_mother"]
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0].args), 3)
        self.assertEqual([k.arg for k in calls[0].keywords],
                         ["selections_by_date"])


if __name__ == "__main__":
    unittest.main()
