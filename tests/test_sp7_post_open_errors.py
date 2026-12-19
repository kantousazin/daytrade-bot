"""SP-7: 実OOSランナーの開封後例外 (OosPostOpenError / OosDiagnosticError) のテスト。

裁定 (~/workspace/daytrade-bot-sp7-adjudication-20261217/response.md) 3.2 の
1〜9 を固定する。4つの実OOSランナー (open_and_run_oos / open_and_run_oos_full /
open_and_run_oos_full_with_sp3 / open_and_run_oos_full_with_diagnostics) が、
開封後の本体段階 (normal / cost2x / sensitivity) の Exception を開封記録と
完了済みの結果付きの OosPostOpenError で送出し、SP-3 単独経路の SP-3 例外を
OosDiagnosticError("sp3") で送出すること、開封前・開封そのもの・
BaseException は包まないこと、例外に明細を載せないことを確認する。
SP-9 (SP-7 独立再レビュー MINOR 1〜3) として、例外の pickle 往復・copy、
完了済み結果の型検証、AST 検査対象への run_historical_replay /
run_cost2x_layer の追加も固定する (末尾の 10 節)。

一時ディレクトリの金庫／試行台帳と合成データ／モックだけを使う (実データ・
実OOS開封・試行計上・外部接続なし、ダミー銘柄コードのみ)。テストファイル
同士で import しない慣習に合わせ、小道具は test_sp4_oos_runner.py から複写した。
各テストには「どの退行で赤になるか」を明記する (2026-11-11 ルール)。

手計算の期待値 (FakeReplay の合成トレード列):
  - 1トレード日あたり勝ち WINS=14 件・負け LOSSES=6 件、トレード日 TRADE_DAYS=8。
    往復数 = 8 × (14 + 6) = 160。
  - 通常コスト: 勝ち +1000・負け -1000 → 1日 14000 - 6000 = 8000、
    純益 = 8 × 8000 = 64000。
  - コスト2倍: 勝ち +800・負け -1000 → 1日 11200 - 6000 = 5200、
    純益 = 8 × 5200 = 41600。
"""
from __future__ import annotations

import ast
import contextlib
import copy
import dataclasses
import inspect
import itertools
import json
import pickle
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import sp3_stationary_bootstrap as sp3  # noqa: E402
from daytrade_bot import sp4_control_excess as sp4  # noqa: E402
from daytrade_bot.g1_runner import (  # noqa: E402
    LAYER_OOS, OosDiagnosticError, OosOpenLimitExceeded, OosPostOpenError,
    OosVault, compute_metrics, open_and_run_oos, open_and_run_oos_full,
    open_and_run_oos_full_with_diagnostics, open_and_run_oos_full_with_sp3,
    sensitivity_variants, split_layers,
)
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DailySubuniverseDiagnostic, DayInput, ExitReason,
    G1MathConfig, LockedSizingParams, ReplayResult, ReplayTrade,
)
from daytrade_bot.sp3_stationary_bootstrap import (  # noqa: E402
    StationaryBootstrapReport,
)
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402
from daytrade_bot.subuniverse_selector import SubuniverseSelection  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402
from daytrade_bot.v1_control import (  # noqa: E402
    DEFAULT_ITERATIONS as V1_DEFAULT_ITERATIONS, ControlPick, ControlReport,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal(1000000)
NPOS = 3                # diagnostics 版の開封前検証 (>= sp4.MIN_MAX_POSITIONS) を通す値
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

# 手計算の期待値 (モジュール docstring 参照)
EXPECTED_ROUND_TRIPS = 160
EXPECTED_NORMAL_NET = Decimal(64000)
EXPECTED_COST2X_NET = Decimal(41600)

MAIN_ATTRS = {"stage", "record", "metrics", "metrics2x", "sensitivity"}
ROUTES = ("oos", "full", "sp3", "diag")
# 経路ごとの本体失敗点。感度は1つ目の variant と最後の variant の両方。
FAIL_POINTS = {
    "oos": ("normal",),
    "full": ("normal", "cost2x", "sens_first", "sens_last"),
    "sp3": ("normal", "cost2x", "sens_first", "sens_last"),
    "diag": ("normal", "cost2x", "sens_first", "sens_last"),
}
STAGE_OF = {"normal": "normal", "cost2x": "cost2x",
            "sens_first": "sensitivity", "sens_last": "sensitivity"}
LEGACY_DIAG_MESSAGE = (
    "OOS diagnostic stage {stage!r} failed: OOS は開封済みで、"
    "本体結果 (record / metrics / metrics2x / sensitivity) を"
    "この例外に保持している (診断は未計算; 元の例外は __cause__)")


# ---------------------------------------------------------------- 合成データ (test_sp4_oos_runner から複写)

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
    normal_result として保持する。events には呼び出し順を共有リストで記録する。
    結果には synth_diagnostics で合成した subuniverse_diagnostics を載せる
    (UCAP-2: V-1 の selections_by_date の出所。テストフィクスチャ専用)。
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


class FakeControl:
    """V-1 母集合ラッパー run_control_test_within_mother のモック。

    evaluated の ControlReport (分布・picks 明細付き) を返す。ラッパーと同じく
    selections_by_date キーワードを受ける (位置引数3つ＋キーワードを記録する)。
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
    # test_sp4_oos_runner と同じ受入 (同じ試行キーの Stage 2 completed IS)。SP-12正規形
    ledger = TrialLedger(b / "trial.jsonl")
    _seed_sp12_candidate(ledger, evaluator_hash="e", rule_spec_hash="r",
                         strategy_family="orb", **DIGESTS)
    return ledger


def vault_rows(vault: OosVault) -> int:
    if not vault.ledger_path.exists():
        return 0
    return len([x for x in vault.ledger_path.read_text(
        encoding="utf-8").splitlines() if x.strip()])


def walk(obj):
    """値を再帰的に辿る (tuple/list/dict/dataclass)。"""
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


# ---------------------------------------------------------------- SP-7 用の小道具

def last_vault_row(vault: OosVault) -> dict:
    lines = [x for x in vault.ledger_path.read_text(
        encoding="utf-8").splitlines() if x.strip()]
    return json.loads(lines[-1])


class FailingReplay(FakeReplay):
    """コスト倍率と呼び出し順を見て、指定した本体段階で boom を送出する FakeReplay。

    fail_at:
      - "normal": 1回目の通常コスト呼び出し
      - "cost2x": コスト2倍の呼び出し
      - "sens_first": 2回目の通常コスト呼び出し (= 感度の1つ目、orb_params が
        variants[0] であることも要求)
      - "sens_last": 1+len(variants) 回目の通常コスト呼び出し (= 感度の最後、
        orb_params が variants[-1] であることも要求)
    条件が合わなければ失敗しない (その場合テスト側の「送出されること」で赤)。
    失敗した呼び出しも calls に数え、events には ("replay_fail", 倍率) を残す。
    """

    def __init__(self, window, events, fail_at, boom, variants):
        super().__init__(window, events)
        self.fail_at = fail_at
        self.boom = boom
        self.variants = variants
        self.n_cost1 = 0

    def _should_fail(self, orb_params, mult) -> bool:
        if self.fail_at == "normal":
            return mult == Decimal(1) and self.n_cost1 == 1
        if self.fail_at == "cost2x":
            return mult == Decimal(2)
        if self.fail_at == "sens_first":
            return (mult == Decimal(1) and self.n_cost1 == 2
                    and orb_params == self.variants[0])
        if self.fail_at == "sens_last":
            return (mult == Decimal(1) and self.n_cost1 == 1 + len(self.variants)
                    and orb_params == self.variants[-1])
        return False

    def __call__(self, days, *, orb_params, cost_cfg, math_cfg, locked, **kw):
        mult = cost_cfg.cost_multiplier
        if mult == Decimal(1):
            self.n_cost1 += 1
        if self._should_fail(orb_params, mult):
            self.calls.append((orb_params, mult))
            self.events.append(("replay_fail", mult))
            raise self.boom
        return super().__call__(days, orb_params=orb_params, cost_cfg=cost_cfg,
                                math_cfg=math_cfg, locked=locked, **kw)


class MismatchReplay(FakeReplay):
    """エンジン集計の net_profit を +1 ずらした ReplayResult を返す FakeReplay。

    トレード列の合計は 64000 のまま、result.net_profit だけ 64001 になるため、
    本物の compute_metrics が "net_profit mismatch" の ValueError を出す。
    """

    def __call__(self, days, **kw):
        res = super().__call__(days, **kw)
        return dataclasses.replace(res, net_profit=res.net_profit + Decimal(1))


def invoke(route: str, vault, ledger, days, window):
    kw = dict(RUN_KW, **OPEN_KW)
    if route == "oos":
        return open_and_run_oos(vault, D, "orb", days, trial_ledger=ledger, **kw)
    if route == "full":
        return open_and_run_oos_full(vault, D, "orb", days, trial_ledger=ledger,
                                     **kw)
    if route == "sp3":
        return open_and_run_oos_full_with_sp3(
            vault, D, "orb", days, trial_ledger=ledger,
            expected_oos_days=list(window), **kw)
    if route == "diag":
        return open_and_run_oos_full_with_diagnostics(
            vault, D, "orb", days, trial_ledger=ledger,
            expected_oos_days=list(window), **kw)
    raise AssertionError(f"unknown route {route}")


class _RunnerCase(unittest.TestCase):
    def setUp(self):
        self.window = oos_window()
        self.days = [stub_day(d) for d in self.window]
        self.base = OrbParams()
        self.variants = sensitivity_variants(self.base)
        self.n_main = 1 + 1 + len(self.variants)
        # 本体のリプレイ呼び出し順 (通常1 → 2倍1 → 感度 variants)
        self.main_seq = ([(self.base, Decimal(1)), (self.base, Decimal(2))]
                         + [(p, Decimal(1)) for p in self.variants])
        # 失敗した1回を含む呼び出し回数 (完了分 + 1)
        self.expected_calls = {"normal": 1, "cost2x": 2, "sens_first": 3,
                               "sens_last": 2 + len(self.variants)}

    def _env(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        b = Path(tmp.name)
        return OosVault(b / "oos.jsonl"), accepted_ledger(b)

    def run_route(self, route, replay, *, days=None, env=None, sp3_side=None,
                  v1_side=None, sp4_side=None, ledger_record_side=None):
        """route を実行し (送出例外, 戻り値, 呼ばれた診断ガード, vault, ledger)。

        診断3関数は既定で「呼ばれたら記録して AssertionError」のガードにする。
        """
        vault, ledger = env if env is not None else self._env()
        guard_calls: list[str] = []

        def guard(name):
            def side(*_a, **_k):
                guard_calls.append(name)
                raise AssertionError(f"{name} must not be called")
            return side

        patches = [
            mock.patch.object(g1_runner, "run_historical_replay",
                              side_effect=replay),
            mock.patch.object(g1_runner, "compute_stationary_bootstrap",
                              side_effect=sp3_side or guard("sp3")),
            mock.patch.object(g1_runner, "run_control_test_within_mother",
                              side_effect=v1_side or guard("v1")),
            mock.patch.object(g1_runner, "compute_sp4_diagnostic",
                              side_effect=sp4_side or guard("sp4")),
        ]
        if ledger_record_side is not None:
            patches.append(mock.patch.object(ledger, "record",
                                             side_effect=ledger_record_side))
        raised = out = None
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            try:
                out = invoke(route, vault, ledger,
                             self.days if days is None else days, self.window)
            except BaseException as e:  # noqa: BLE001 (KeyboardInterrupt も検査対象)
                raised = e
        return raised, out, guard_calls, vault, ledger

    def run_main_failure(self, route, fail_at, boom):
        fake = FailingReplay(self.window, [], fail_at, boom, self.variants)
        raised, out, guard_calls, vault, ledger = self.run_route(route, fake)
        return raised, out, fake, guard_calls, vault, ledger

    def run_diag_stage_failure(self, route, stage, boom):
        """診断段階 stage で boom を送出させる (先行段は本物の SP-3 / FakeControl / 本物の SP-4)。"""
        events = []
        fake = FakeReplay(self.window, events)
        control = FakeControl(events)

        def sp3_side(*a, **k):
            if stage == "sp3":
                raise boom
            return sp3.compute_stationary_bootstrap(*a, **k)

        def v1_side(*a, **k):
            if stage == "v1_control":
                raise boom
            return control(*a, **k)

        def sp4_side(*a, **k):
            if stage == "sp4":
                raise boom
            return sp4.compute_sp4_diagnostic(*a, **k)

        raised, _out, _g, vault, _l = self.run_route(
            route, fake, sp3_side=sp3_side, v1_side=v1_side, sp4_side=sp4_side)
        return raised, fake, control, vault

    def expected_main_metrics(self, fake):
        m = compute_metrics(make_result(fake.normal_trades), CAP)
        m2 = compute_metrics(make_result(fake.cost2x_trades), CAP)
        # 手計算の値と一致することを先に固定する (期待値自体の取り違え防止)
        self.assertEqual(m.round_trips, EXPECTED_ROUND_TRIPS)
        self.assertEqual(m.net_profit, EXPECTED_NORMAL_NET)
        self.assertEqual(m2.round_trips, EXPECTED_ROUND_TRIPS)
        self.assertEqual(m2.net_profit, EXPECTED_COST2X_NET)
        return m, m2

    def all_main_cases(self):
        for route in ROUTES:
            for fail_at in FAIL_POINTS[route]:
                yield route, fail_at


# ---------------------------------------------------------------- 1. 本体段階の失敗

class TestMainStageFailure(_RunnerCase):
    def test_main_stage_failure_is_post_open_error_with_completed_results(self):
        # 退行: 4経路のどれかで本体段階 (normal／cost2x／感度の1つ目・最後) の例外が素通しされる、OosDiagnosticError で包まれる、stage／__cause__ が違う、開封が1件でない、record が金庫の最終行と違う、完了済みの指標が欠ける・取り違える、未完了 (失敗段階と後段、最後の variant 失敗時の感度途中結果を含む) に値が入る、失敗後にリプレイや診断が続行・再実行されると赤
        for route, fail_at in self.all_main_cases():
            with self.subTest(route=route, fail_at=fail_at):
                boom = RuntimeError(f"synthetic {fail_at} failure")
                err, out, fake, guard_calls, vault, ledger = \
                    self.run_main_failure(route, fail_at, boom)
                self.assertIsNone(out)
                self.assertIsNotNone(err, "post-open main failure must raise")
                self.assertIs(type(err), OosPostOpenError)
                self.assertNotIsInstance(err, OosDiagnosticError)
                self.assertEqual(err.stage, STAGE_OF[fail_at])
                self.assertIs(err.__cause__, boom)
                # 開封は1回だけ記録され、record は金庫の最終行そのもの
                self.assertEqual(vault_rows(vault), 1)
                self.assertEqual(vault.open_count(D), 1)
                self.assertEqual(ledger.oos_open_counts(D), 1)
                self.assertEqual(err.record, last_vault_row(vault))
                self.assertEqual(err.record["open_index_total"], 1)
                # 完了済みの指標と未完了の None
                m, m2 = self.expected_main_metrics(fake)
                stage = STAGE_OF[fail_at]
                if stage == "normal":
                    self.assertIsNone(err.metrics)
                else:
                    self.assertEqual(err.metrics, m)
                if stage == "sensitivity":
                    self.assertEqual(err.metrics2x, m2)
                else:
                    self.assertIsNone(err.metrics2x)
                self.assertIsNone(err.sensitivity)
                # リプレイは「完了分 + 失敗した1回」で止まり、順序も本体どおり
                n = self.expected_calls[fail_at]
                self.assertEqual(len(fake.calls), n)
                self.assertEqual(fake.calls, self.main_seq[:n])
                self.assertEqual(fake.events[-1][0], "replay_fail")
                self.assertEqual(
                    [e for e in fake.events if e[0] == "replay_fail"],
                    [fake.events[-1]])
                # 診断は1度も呼ばれない
                self.assertEqual(guard_calls, [])

    def test_aggregation_mismatch_is_wrapped_as_normal(self):
        # 退行: compute_metrics の集計照合で出る本物の ValueError (net_profit 食い違い) が、開封後に素の ValueError として伝わり開封記録が失われる、stage が "normal" でない、__cause__ が照合の ValueError でない、または照合失敗後にリプレイ・診断が続行されると赤
        for route in ROUTES:
            with self.subTest(route=route):
                fake = MismatchReplay(self.window, [])
                err, out, guard_calls, vault, ledger = self.run_route(route, fake)
                self.assertIsNone(out)
                self.assertIs(type(err), OosPostOpenError)
                self.assertEqual(err.stage, "normal")
                self.assertIs(type(err.__cause__), ValueError)
                self.assertIn("net_profit mismatch", str(err.__cause__))
                self.assertIsNone(err.metrics)
                self.assertIsNone(err.metrics2x)
                self.assertIsNone(err.sensitivity)
                self.assertEqual(err.record, last_vault_row(vault))
                self.assertEqual(len(fake.calls), 1)
                self.assertEqual(vault_rows(vault), 1)
                self.assertEqual(ledger.oos_open_counts(D), 1)
                self.assertEqual(guard_calls, [])


# ---------------------------------------------------------------- 3・4. SP-3 単独経路

class TestSp3Route(_RunnerCase):
    def test_sp3_failure_is_diagnostic_error_with_all_main_results(self):
        # 退行: SP-3 単独経路で SP-3 の例外が素通しされて開封記録と本体結果が失われる (MINOR-A 再発)、OosDiagnosticError("sp3") でない、4結果のどれかが欠ける・取り違える、または SP-3 用に通常リプレイを再実行すると赤
        events = []
        fake = FakeReplay(self.window, events)
        boom = ValueError("synthetic sp3 failure")
        sp3_args = []

        def sp3_side(*a, **k):
            sp3_args.append((a, k))
            events.append(("sp3",))
            raise boom

        err, out, guard_calls, vault, ledger = self.run_route(
            "sp3", fake, sp3_side=sp3_side)
        self.assertIsNone(out)
        self.assertIs(type(err), OosDiagnosticError)
        self.assertIsInstance(err, OosPostOpenError)
        self.assertEqual(err.stage, "sp3")
        self.assertIs(err.__cause__, boom)
        self.assertIn("本体結果", str(err))
        m, m2 = self.expected_main_metrics(fake)
        self.assertEqual(err.record, last_vault_row(vault))
        self.assertEqual(err.metrics, m)
        self.assertEqual(err.metrics2x, m2)
        # 感度は全 variant 分 (各 variant も通常トレード列を返すので指標は m)
        self.assertEqual([p for p, _ in err.sensitivity], self.variants)
        self.assertEqual([x for _, x in err.sensitivity], [m] * len(self.variants))
        # リプレイは本体分だけ (1+1+len(variants))、SP-3 は最後に1回
        self.assertEqual(len(fake.calls), 1 + 1 + len(self.variants))
        self.assertEqual(fake.calls, self.main_seq)
        self.assertEqual(events[-1], ("sp3",))
        self.assertEqual(len(sp3_args), 1)
        args, kwargs = sp3_args[0]
        self.assertEqual(kwargs, {})
        self.assertEqual(tuple(args[0]), tuple(self.window))
        self.assertIs(args[1], fake.normal_result.trades)
        self.assertEqual(args[2], CAP)
        self.assertEqual(vault_rows(vault), 1)
        self.assertEqual(ledger.oos_open_counts(D), 1)
        self.assertEqual(guard_calls, [])

    def test_sp3_runs_after_all_replays_and_returns_five(self):
        # 退行: SP-3 単独経路で SP-3 が本体 (通常・コスト2倍・感度) の途中で呼ばれる (旧順序へ戻る)、SP-3 が2回以上／0回呼ばれる、または成功時の戻り値が5要素 (record, metrics, metrics2x, sens, SP-3) でなくなると赤
        events = []
        fake = FakeReplay(self.window, events)

        def sp3_side(*a, **k):
            events.append(("sp3",))
            return sp3.compute_stationary_bootstrap(*a, **k)

        err, out, guard_calls, vault, _l = self.run_route(
            "sp3", fake, sp3_side=sp3_side)
        self.assertIsNone(err)
        self.assertEqual(len(out), 5)
        record, metrics, metrics2x, sens, sb = out
        expected_events = ([("replay", Decimal(1)), ("replay", Decimal(2))]
                           + [("replay", Decimal(1))] * len(self.variants)
                           + [("sp3",)])
        self.assertEqual(events, expected_events)
        self.assertEqual(record, last_vault_row(vault))
        self.assertEqual(metrics.net_profit, EXPECTED_NORMAL_NET)
        self.assertEqual(metrics2x.net_profit, EXPECTED_COST2X_NET)
        self.assertEqual([p for p, _ in sens], self.variants)
        self.assertIsInstance(sb, StationaryBootstrapReport)
        self.assertEqual(sb.trade_count, EXPECTED_ROUND_TRIPS)
        self.assertEqual(guard_calls, [])


# ---------------------------------------------------------------- 5. 明細を載せない

class TestNoDetailOnException(_RunnerCase):
    NUMERIC_FIELDS = ("net_profit", "max_drawdown", "profit_factor",
                      "trimmed_net_profit", "net_excluding_top3_days",
                      "round_trips")

    def assert_no_detail(self, err, fake, control=None):
        self.assertEqual(set(vars(err)), MAIN_ATTRS)
        for obj in walk([getattr(err, n) for n in sorted(MAIN_ATTRS)]):
            self.assertNotIsInstance(
                obj, (ReplayTrade, ReplayResult, ControlReport, ControlPick))
            self.assertIsNot(obj, fake.normal_trades)
            self.assertIsNot(obj, fake.cost2x_trades)
            if control is not None and control.report is not None:
                self.assertIsNot(obj, control.report.distribution)
                self.assertIsNot(obj, control.report.picks)
        self.assertEqual(err.args, (str(err),))
        msg = str(err)
        # 64000 は通常コストの純益 (手計算)。どの段階でも文言に出ない
        self.assertNotIn(str(EXPECTED_NORMAL_NET), msg)
        self.assertNotIn(str(EXPECTED_COST2X_NET), msg)
        checked = 0
        held = [err.metrics, err.metrics2x] + [
            x for _, x in (err.sensitivity or [])]
        for m in held:
            if m is None:
                continue
            for name in self.NUMERIC_FIELDS:
                v = getattr(m, name)
                if v is not None:
                    self.assertNotIn(str(v), msg, name)
                    checked += 1
        return checked

    def test_exception_attributes_args_and_message_carry_no_detail(self):
        # 退行: 開封後例外 (全経路の本体段階・SP-3 単独経路の SP-3・diagnostics 版の診断3段階) の属性が5つ以外に増える、ReplayTrade／ReplayResult／ControlReport／ControlPick・トレード列・分布・picks が属性のどこかに載る、args が文言1つでない、または文言に指標の数値が出ると赤
        for route, fail_at in self.all_main_cases():
            with self.subTest(route=route, fail_at=fail_at):
                err, _o, fake, _g, _v, _l = self.run_main_failure(
                    route, fail_at, RuntimeError("synthetic"))
                self.assertIsInstance(err, OosPostOpenError)
                checked = self.assert_no_detail(err, fake)
                if STAGE_OF[fail_at] != "normal":
                    self.assertGreater(checked, 0)  # 数値検査が空振りしない
        for route, stage in (("sp3", "sp3"), ("diag", "sp3"),
                             ("diag", "v1_control"), ("diag", "sp4")):
            with self.subTest(route=route, stage=stage):
                err, fake, control, _v = self.run_diag_stage_failure(
                    route, stage, ValueError(f"synthetic {stage}"))
                self.assertIsInstance(err, OosDiagnosticError)
                self.assertEqual(err.stage, stage)
                if stage == "sp4":
                    self.assertIsNotNone(control.report)  # V-1 実行済みでの検査
                checked = self.assert_no_detail(err, fake, control)
                self.assertGreater(checked, 0)


# ---------------------------------------------------------------- 6. BaseException は包まない

class TestBaseExceptionNotWrapped(_RunnerCase):
    def test_keyboard_interrupt_propagates_unwrapped(self):
        # 退行: 本体段階 (全経路) や SP-3 単独経路の SP-3 で起きた KeyboardInterrupt を OosPostOpenError に包む・握りつぶす (except BaseException／素の except 化)、または中断後に処理が続くと赤
        for route, fail_at in self.all_main_cases():
            with self.subTest(route=route, fail_at=fail_at):
                boom = KeyboardInterrupt()
                err, _o, fake, guard_calls, vault, _l = self.run_main_failure(
                    route, fail_at, boom)
                self.assertIs(err, boom)
                self.assertNotIsInstance(err, OosPostOpenError)
                self.assertIsNone(err.__cause__)
                self.assertEqual(vault_rows(vault), 1)
                self.assertEqual(len(fake.calls), self.expected_calls[fail_at])
                self.assertEqual(guard_calls, [])
        with self.subTest(route="sp3", stage="sp3"):
            boom = KeyboardInterrupt()
            err, fake, _c, vault = self.run_diag_stage_failure("sp3", "sp3", boom)
            self.assertIs(err, boom)
            self.assertNotIsInstance(err, OosPostOpenError)
            self.assertIsNone(err.__cause__)
            self.assertEqual(vault_rows(vault), 1)
            self.assertEqual(len(fake.calls), self.n_main)


# ---------------------------------------------------------------- 7. 開封前と開封そのものは包まない

class TestPreOpenAndOpenNotWrapped(_RunnerCase):
    def test_empty_days_is_plain_value_error_without_open(self):
        # 退行: 開封前の検証 (days 空) が OosPostOpenError 等に包まれる、開封後に検出される (金庫・試行台帳に記録が残る)、またはリプレイが走ると赤
        for route in ROUTES:
            with self.subTest(route=route):
                fake = FakeReplay(self.window, [])
                err, _o, guard_calls, vault, ledger = self.run_route(
                    route, fake, days=[])
                self.assertIs(type(err), ValueError)
                self.assertIn("days must not be empty", str(err))
                self.assertEqual(vault_rows(vault), 0)
                self.assertEqual(ledger.oos_open_counts(D), 0)
                self.assertEqual(fake.calls, [])
                self.assertEqual(guard_calls, [])

    def test_open_limit_propagates_unwrapped(self):
        # 退行: 開封上限 (試行台帳側で同一系統2回到達) の OosOpenLimitExceeded が OosPostOpenError に包まれる、金庫に書かれる、またはリプレイが走ると赤
        self.assertFalse(issubclass(OosOpenLimitExceeded, OosPostOpenError))
        for route in ROUTES:
            with self.subTest(route=route):
                vault, ledger = self._env()
                for _ in range(2):
                    # accepted_ledger のSP-12正規形ISへ開封だけを重ねる
                    ledger.record("oos_unseal", evaluator_hash="e",
                                  rule_spec_hash="r", strategy_family="orb",
                                  stage=3, **DIGESTS)
                self.assertEqual(ledger.oos_open_counts(D, "orb"), 2)
                fake = FakeReplay(self.window, [])
                err, _o, guard_calls, _v, _l = self.run_route(
                    route, fake, env=(vault, ledger))
                self.assertIs(type(err), OosOpenLimitExceeded)
                self.assertNotIsInstance(err, OosPostOpenError)
                self.assertEqual(fake.calls, [])
                self.assertEqual(vault_rows(vault), 0)
                self.assertEqual(ledger.oos_open_counts(D), 2)
                self.assertEqual(guard_calls, [])

    def test_trial_ledger_oserror_propagates_unwrapped(self):
        # 退行: _open_oos_record 内 (金庫記録後の試行台帳追記) の OSError が OosPostOpenError に包まれる (record が無いのに開封後例外を装う)、別の例外に変わる、またはリプレイが走ると赤
        for route in ROUTES:
            with self.subTest(route=route):
                boom = OSError("synthetic trial ledger I/O failure")
                fake = FakeReplay(self.window, [])
                err, _o, guard_calls, vault, ledger = self.run_route(
                    route, fake, ledger_record_side=boom)
                self.assertIs(err, boom)
                self.assertNotIsInstance(err, OosPostOpenError)
                self.assertEqual(fake.calls, [])
                self.assertEqual(guard_calls, [])
                # 金庫だけ1件多い片側記録 (手順書 (a)) のまま、コードは何も直さない
                self.assertEqual(vault_rows(vault), 1)
                self.assertEqual(ledger.oos_open_counts(D), 0)


# ---------------------------------------------------------------- 8. クラスの契約

class TestExceptionClassContract(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        window = oos_window()
        cls.M = compute_metrics(make_result(make_trades(window, 1000)), CAP)
        cls.M2 = compute_metrics(make_result(make_trades(window, 800)), CAP)
        cls.S = [(OrbParams(), cls.M)]
        cls.REC = {"kind": "oos_unseal", "open_index_total": 1}

    # 裁定 2.2 の表 (True=完了)
    TABLE = {
        "normal": (False, False, False),
        "cost2x": (True, False, False),
        "sensitivity": (True, True, False),
        "sp3": (True, True, True),
        "v1_control": (True, True, True),
        "sp4": (True, True, True),
    }

    def kwargs_for(self, mask):
        vals = (self.M, self.M2, self.S)
        return dict(record=self.REC,
                    **{n: (v if done else None) for n, v, done in zip(
                        ("metrics", "metrics2x", "sensitivity"), vals, mask)})

    def test_hierarchy(self):
        # 退行: OosDiagnosticError が OosPostOpenError の派生でなくなる (診断失敗を基底で受けられない)、または基底が RuntimeError でなくなると赤
        self.assertTrue(issubclass(OosDiagnosticError, OosPostOpenError))
        self.assertTrue(issubclass(OosPostOpenError, RuntimeError))
        self.assertTrue(issubclass(OosDiagnosticError, RuntimeError))

    def test_stage_and_none_pattern_validation(self):
        # 退行: 範囲外の stage、または裁定表と矛盾する None の並び (例: "cost2x" で metrics2x に値あり、"sensitivity" で途中結果あり) を受理する、record 無しを受理する、正しい組合せを拒否すると赤
        for stage, mask in itertools.product(
                self.TABLE, itertools.product((True, False), repeat=3)):
            with self.subTest(stage=stage, mask=mask):
                kw = self.kwargs_for(mask)
                if mask == self.TABLE[stage]:
                    err = OosPostOpenError(stage, **kw)
                    self.assertEqual(err.stage, stage)
                    self.assertIs(err.record, self.REC)
                    self.assertIs(err.metrics, kw["metrics"])
                    self.assertIs(err.metrics2x, kw["metrics2x"])
                    self.assertIs(err.sensitivity, kw["sensitivity"])
                    self.assertEqual(err.args, (str(err),))
                    msg = str(err)
                    self.assertIn(repr(stage), msg)
                    self.assertIn("開封済み", msg)
                    self.assertIn("None", msg)
                    self.assertIn("__cause__", msg)
                else:
                    with self.assertRaises(ValueError):
                        OosPostOpenError(stage, **kw)
        none_kw = dict(record=self.REC, metrics=None, metrics2x=None,
                       sensitivity=None)
        for bad in ("bogus", "", "Normal", " normal", "cost_2x", None, 0,
                    b"normal", ["normal"]):
            with self.subTest(bad_stage=bad):
                with self.assertRaises(ValueError):
                    OosPostOpenError(bad, **none_kw)
        for bad_record in (None, "rec", [("kind", "oos_unseal")]):
            with self.subTest(bad_record=bad_record):
                with self.assertRaises(ValueError):
                    OosPostOpenError("normal", record=bad_record, metrics=None,
                                     metrics2x=None, sensitivity=None)

    def test_diagnostic_error_rejects_main_stage_and_keeps_message(self):
        # 退行: OosDiagnosticError が本体の stage・範囲外の stage・None の結果を受理する、または既存の文言 (「開封済み」「本体結果」を含む) が変わると赤
        full = self.kwargs_for((True, True, True))
        for stage in ("normal", "cost2x", "sensitivity", "bogus", None):
            with self.subTest(stage=stage):
                with self.assertRaises(ValueError):
                    OosDiagnosticError(stage, **full)
        for mask in itertools.product((True, False), repeat=3):
            if mask == (True, True, True):
                continue
            with self.subTest(mask=mask):
                with self.assertRaises(ValueError):
                    OosDiagnosticError("sp3", **self.kwargs_for(mask))
        for stage in ("sp3", "v1_control", "sp4"):
            with self.subTest(stage=stage):
                err = OosDiagnosticError(stage, **full)
                self.assertEqual(str(err), LEGACY_DIAG_MESSAGE.format(stage=stage))
                self.assertEqual(err.args, (str(err),))
                self.assertEqual(set(vars(err)), MAIN_ATTRS)

    def test_keyword_only_without_defaults(self):
        # 退行: record／metrics／metrics2x／sensitivity に既定値が付く・位置引数化される (未完了の None を黙って補える)、stage がキーワード専用になる (既存の OosDiagnosticError("sp3", ...) が壊れる) と赤
        for cls in (OosPostOpenError, OosDiagnosticError):
            with self.subTest(cls=cls.__name__):
                params = inspect.signature(cls.__init__).parameters
                self.assertEqual(list(params), ["self", "stage", "record",
                                                "metrics", "metrics2x",
                                                "sensitivity"])
                self.assertIs(params["stage"].kind,
                              inspect.Parameter.POSITIONAL_OR_KEYWORD)
                self.assertIs(params["stage"].default, inspect.Parameter.empty)
                for name in ("record", "metrics", "metrics2x", "sensitivity"):
                    self.assertIs(params[name].kind,
                                  inspect.Parameter.KEYWORD_ONLY, name)
                    self.assertIs(params[name].default,
                                  inspect.Parameter.empty, name)
        with self.assertRaises(TypeError):
            OosPostOpenError("normal", record=self.REC, metrics=None,
                             metrics2x=None)
        with self.assertRaises(TypeError):
            OosPostOpenError("normal", self.REC, None, None, None)

    def test_validation_uses_no_assert(self):
        # 退行: 例外クラスの検証を assert で書く (python -O で検証が消える) と赤
        tree = ast.parse((ROOT / "src" / "daytrade_bot" / "g1_runner.py")
                         .read_text(encoding="utf-8"))
        targets = {"OosPostOpenError", "OosDiagnosticError",
                   "_check_post_open_fields"}
        found = set()
        for node in tree.body:
            if isinstance(node, (ast.ClassDef, ast.FunctionDef)) \
                    and node.name in targets:
                found.add(node.name)
                self.assertFalse(
                    any(isinstance(n, ast.Assert) for n in ast.walk(node)),
                    node.name)
        self.assertEqual(found, targets)


# ---------------------------------------------------------------- 9. AST による構造の固定

RUNNERS = ("open_and_run_oos", "open_and_run_oos_full",
           "open_and_run_oos_full_with_sp3",
           "open_and_run_oos_full_with_diagnostics")
# SP-9 (SP-7 再レビュー MINOR-3): リプレイの直接呼び出し run_historical_replay と
# コスト2倍ヘルパー run_cost2x_layer も対象に含める。現行4ランナーは開封後に
# これらを直接呼ばないため EXPECTED_WRAPPED は変わらない (呼べば包まれている
# ことと EXPECTED_WRAPPED の更新を要求され、包み忘れは赤になる)。
# UCAP-2: V-1 は母集合ラッパー run_control_test_within_mother 経由になり、
# その selections_by_date を作る _v1_selections_from_diagnostics も V-1 段階
# (OosDiagnosticError("v1_control")) で包まれていることを要求する。
# run_control_test は検査対象に残す (ランナーが直接呼べば seen に現れ、
# EXPECTED_WRAPPED との不一致で赤になる)。
WRAPPED_CALLS = {"run_layer", "_run_layer_result", "compute_metrics",
                 "run_sensitivity", "compute_stationary_bootstrap",
                 "run_control_test", "run_control_test_within_mother",
                 "_v1_selections_from_diagnostics", "compute_sp4_diagnostic",
                 "run_historical_replay", "run_cost2x_layer"}
_SP3_SET = {"_run_layer_result", "compute_metrics", "run_layer",
            "run_sensitivity", "compute_stationary_bootstrap"}
EXPECTED_WRAPPED = {
    "open_and_run_oos": {"run_layer"},
    "open_and_run_oos_full": {"run_layer", "run_sensitivity"},
    "open_and_run_oos_full_with_sp3": _SP3_SET,
    "open_and_run_oos_full_with_diagnostics":
        _SP3_SET | {"_v1_selections_from_diagnostics",
                    "run_control_test_within_mother",
                    "compute_sp4_diagnostic"},
}
EXPECTED_STAGE_SEQ = {
    "open_and_run_oos": ["normal"],
    "open_and_run_oos_full": ["normal", "cost2x", "sensitivity"],
    "open_and_run_oos_full_with_sp3": ["normal", "cost2x", "sensitivity", "sp3"],
    "open_and_run_oos_full_with_diagnostics":
        ["normal", "cost2x", "sensitivity", "sp3", "v1_control", "sp4"],
}
ERROR_CLASSES = {"OosPostOpenError", "OosDiagnosticError"}


def _call_name(node):
    if not isinstance(node, ast.Call):
        return None
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return f.attr
    return None


def _wrapping_raise(handler: ast.ExceptHandler):
    """handler 内の「raise <OosPostOpenError|OosDiagnosticError>(...) from <handler名>」を返す。"""
    for n in ast.walk(handler):
        if (isinstance(n, ast.Raise) and _call_name(n.exc) in ERROR_CLASSES
                and isinstance(n.cause, ast.Name)
                and handler.name is not None and n.cause.id == handler.name):
            return n
    return None


def _post_open_call_wrapping(fn, open_idx):
    """fn.body[open_idx+1:] にある WRAPPED_CALLS の呼び出しごとに (名前, 行, 包まれているか)。

    「包まれている」= 呼び出しを本体に含む最も内側の try が、
    except Exception 節で OosPostOpenError／OosDiagnosticError を
    from <例外名> 付きで raise していること。
    """
    parent = {}
    for node in ast.walk(fn):
        for child in ast.iter_child_nodes(node):
            parent[child] = node
    out = []
    for s in fn.body[open_idx + 1:]:
        for call in ast.walk(s):
            cname = _call_name(call)
            if cname not in WRAPPED_CALLS:
                continue
            child, node, wrapped = call, parent[call], False
            while node is not fn:
                if isinstance(node, ast.Try) and child in node.body:
                    handlers = [
                        h for h in node.handlers
                        if isinstance(h.type, ast.Name)
                        and h.type.id == "Exception"
                        and _wrapping_raise(h) is not None]
                    wrapped = bool(handlers)
                    break
                child, node = node, parent[node]
            out.append((cname, call.lineno, wrapped))
    return out


class TestRunnerWrapStructure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tree = ast.parse((ROOT / "src" / "daytrade_bot" / "g1_runner.py")
                             .read_text(encoding="utf-8"))
        cls.funcs = {n.name: n for n in cls.tree.body
                     if isinstance(n, ast.FunctionDef)}

    def test_open_callers_are_exactly_four_runners(self):
        # 退行: _open_oos_record を呼ぶ関数が4ランナー以外に増える・減る (5つ目の開封経路が包み忘れの検査対象外になる) と赤
        callers, total = set(), 0
        for n in ast.walk(self.tree):
            if _call_name(n) == "_open_oos_record":
                total += 1
        for fn in ast.walk(self.tree):
            if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if any(_call_name(n) == "_open_oos_record"
                       for n in ast.walk(fn)):
                    callers.add(fn.name)
        self.assertEqual(callers, set(RUNNERS))
        self.assertEqual(total, len(RUNNERS))

    def test_post_open_calls_are_wrapped_and_open_is_not(self):
        # 退行: 開封後の本体・診断の呼び出し (run_layer／_run_layer_result／compute_metrics／run_sensitivity／run_historical_replay／run_cost2x_layer／SP-3／V-1／SP-4) のどれかが except Exception 付き try の外にある、その節が OosPostOpenError／OosDiagnosticError を from 付きで raise しない、_open_oos_record や開封前検証が try に入る、except BaseException／素の except が使われる、または stage の並び (SP-3 単独経路で SP-3 が本体の後) が崩れると赤
        for name in RUNNERS:
            with self.subTest(runner=name):
                fn = self.funcs[name]
                # 開封呼び出しは関数直下の1文で、try の外
                open_idx = [i for i, s in enumerate(fn.body)
                            if any(_call_name(n) == "_open_oos_record"
                                   for n in ast.walk(s))]
                self.assertEqual(len(open_idx), 1)
                i = open_idx[0]
                self.assertNotIsInstance(fn.body[i], ast.Try)
                for s in fn.body[:i + 1]:
                    self.assertFalse(
                        any(isinstance(n, (ast.Try, ast.ExceptHandler))
                            for n in ast.walk(s)),
                        "pre-open / open must not be wrapped")
                # 全ての except 節は except Exception (BaseException・素の except 不可)
                for n in ast.walk(fn):
                    if isinstance(n, ast.ExceptHandler):
                        self.assertIsInstance(n.type, ast.Name)
                        self.assertEqual(n.type.id, "Exception")
                # 開封後の対象呼び出しは全て包まれている
                seen = set()
                for cname, lineno, wrapped in _post_open_call_wrapping(fn, i):
                    seen.add(cname)
                    self.assertTrue(
                        wrapped, f"{name}: {cname} (line {lineno}) "
                                 "is not wrapped")
                self.assertEqual(seen, EXPECTED_WRAPPED[name])
                # raise される stage の並びと型
                raises = sorted(
                    (n for n in ast.walk(fn) if isinstance(n, ast.Raise)
                     and _call_name(n.exc) in ERROR_CLASSES),
                    key=lambda n: n.lineno)
                stages, kinds = [], []
                for r in raises:
                    self.assertIsNotNone(r.cause)
                    arg0 = r.exc.args[0]
                    self.assertIsInstance(arg0, ast.Constant)
                    stages.append(arg0.value)
                    kinds.append(_call_name(r.exc))
                self.assertEqual(stages, EXPECTED_STAGE_SEQ[name])
                for st, kind in zip(stages, kinds):
                    self.assertEqual(
                        kind, "OosDiagnosticError"
                        if st in ("sp3", "v1_control", "sp4")
                        else "OosPostOpenError", st)


# ---------------------------------------------------------------- 10. SP-9 (SP-7 再レビュー MINOR 1〜3)

# 5本目の経路を想定した合成関数: 開封後に run_historical_replay を try の外で
# 直接呼び、run_cost2x_layer を包んだ呼び出しと包まない呼び出しの両方で持つ。
_SYNTH_RUNNER = '''
def fifth_route(vault, days):
    record = _open_oos_record(vault)
    try:
        metrics = run_layer(days)
    except Exception as exc:
        raise OosPostOpenError("normal", record=record, metrics=None,
                               metrics2x=None, sensitivity=None) from exc
    res = run_historical_replay(days)
    try:
        m2 = run_cost2x_layer(days)
    except Exception as exc:
        raise OosPostOpenError("cost2x", record=record, metrics=metrics,
                               metrics2x=None, sensitivity=None) from exc
    m3 = run_cost2x_layer(days)
    return res, m2, m3
'''


class TestSp9WrappedCallsCoverage(unittest.TestCase):
    def test_replay_and_cost2x_helpers_are_in_wrapped_calls(self):
        # 退行: WRAPPED_CALLS から run_historical_replay／run_cost2x_layer が外れる、またはそれらが g1_runner の名前から消える・改名されて検査が空振りすると赤
        self.assertLessEqual({"run_historical_replay", "run_cost2x_layer"},
                             WRAPPED_CALLS)
        for n in ("run_historical_replay", "run_cost2x_layer"):
            self.assertTrue(callable(getattr(g1_runner, n, None)), n)

    def test_unwrapped_direct_replay_after_open_is_detected(self):
        # 退行: 開封後に try の外で run_historical_replay／run_cost2x_layer を直接呼ぶ書き方 (5本目の経路を含む) を AST 検査が包み忘れとして検出しない、または包まれた呼び出しを包み忘れと誤判定すると赤
        fn = ast.parse(_SYNTH_RUNNER).body[0]
        self.assertEqual(_call_name(fn.body[0].value), "_open_oos_record")
        got = [(n, w) for n, _line, w in _post_open_call_wrapping(fn, 0)]
        self.assertEqual(got, [("run_layer", True),
                               ("run_historical_replay", False),
                               ("run_cost2x_layer", True),
                               ("run_cost2x_layer", False)])


class _Sp9ErrorCase(unittest.TestCase):
    TABLE = TestExceptionClassContract.TABLE
    SECRET = "SECRET-64000-REPR"

    @classmethod
    def setUpClass(cls):
        window = oos_window()
        cls.M = compute_metrics(make_result(make_trades(window, 1000)), CAP)
        cls.M2 = compute_metrics(make_result(make_trades(window, 800)), CAP)
        cls.S = [(p, cls.M) for p in sensitivity_variants(OrbParams())]
        cls.REC = {"kind": "oos_unseal", "open_index_total": 1}

    def kwargs_for_stage(self, stage, **override):
        vals = (self.M, self.M2, self.S)
        kw = dict(record=dict(self.REC),
                  **{n: (v if done else None) for n, v, done in zip(
                      ("metrics", "metrics2x", "sensitivity"), vals,
                      self.TABLE[stage])})
        kw.update(override)
        return kw

    def make(self, cls, stage):
        return cls(stage, **self.kwargs_for_stage(stage))

    def cases(self):
        for stage in self.TABLE:
            yield OosPostOpenError, stage
        for stage in g1_runner.OOS_DIAGNOSTIC_STAGES:
            yield OosDiagnosticError, stage

    def assert_restored(self, back, err):
        self.assertIs(type(back), type(err))
        self.assertIsNot(back, err)
        self.assertEqual(back.stage, err.stage)
        self.assertEqual(back.record, err.record)
        self.assertEqual(back.metrics, err.metrics)
        self.assertEqual(back.metrics2x, err.metrics2x)
        self.assertEqual(back.sensitivity, err.sensitivity)
        for name in ("metrics", "metrics2x", "sensitivity"):
            self.assertEqual(getattr(back, name) is None,
                             getattr(err, name) is None, name)
        if err.metrics is not None:
            self.assertIsInstance(back.metrics, g1_runner.LayerMetrics)
        self.assertEqual(str(back), str(err))
        self.assertEqual(back.args, (str(back),))
        self.assertEqual(set(vars(back)), MAIN_ATTRS)
        msg = str(back)
        self.assertNotIn(str(EXPECTED_NORMAL_NET), msg)
        self.assertNotIn(str(EXPECTED_COST2X_NET), msg)
        if type(err) is OosDiagnosticError:
            self.assertEqual(msg, LEGACY_DIAG_MESSAGE.format(stage=err.stage))


class TestSp9PickleAndCopy(_Sp9ErrorCase):
    def test_pickle_round_trip_keeps_type_attributes_and_message(self):
        # 退行: OosPostOpenError (途中段階 normal／cost2x／sensitivity を含む全段階) または OosDiagnosticError の pickle 往復が TypeError で失敗する (別プロセスから record と完了済み結果を回収できない)、型が基底へ落ちる、属性5つ・文言のどれかが変わる、または文言に指標の数値が出ると赤
        for cls, stage in self.cases():
            for proto in range(2, pickle.HIGHEST_PROTOCOL + 1):
                with self.subTest(cls=cls.__name__, stage=stage, proto=proto):
                    err = self.make(cls, stage)
                    back = pickle.loads(pickle.dumps(err, protocol=proto))
                    self.assert_restored(back, err)

    def test_pickle_of_raised_error_with_cause(self):
        # 退行: 実際に raise ... from で送出され __cause__／__traceback__ を持つ開封後例外の pickle 往復が失敗する、または復元後の型・stage・完了済み結果が変わると赤
        for cls, stage in (("base", "cost2x"), ("base", "sensitivity"),
                           ("diag", "v1_control")):
            klass = OosPostOpenError if cls == "base" else OosDiagnosticError
            with self.subTest(cls=klass.__name__, stage=stage):
                try:
                    try:
                        raise RuntimeError("synthetic")
                    except RuntimeError as exc:
                        raise klass(stage, **self.kwargs_for_stage(stage)) \
                            from exc
                except OosPostOpenError as e:
                    err = e
                self.assertIsNotNone(err.__cause__)
                back = pickle.loads(pickle.dumps(err))
                self.assert_restored(back, err)

    def test_copy_and_deepcopy(self):
        # 退行: copy.copy／copy.deepcopy が TypeError で失敗する、型・stage・完了済み結果・文言が変わる、または浅いコピーが record／結果を別物に作り替えると赤
        for cls, stage in self.cases():
            with self.subTest(cls=cls.__name__, stage=stage):
                err = self.make(cls, stage)
                shallow = copy.copy(err)
                self.assert_restored(shallow, err)
                self.assertIs(shallow.record, err.record)
                self.assertIs(shallow.metrics, err.metrics)
                self.assertIs(shallow.sensitivity, err.sensitivity)
                deep = copy.deepcopy(err)
                self.assert_restored(deep, err)
                self.assertIsNot(deep.record, err.record)

    def test_restore_path_runs_validation(self):
        # 退行: 復元関数が __init__ の検証 (stage・None の並び・型・診断サブクラスの stage 制限) を迂回して不正な例外を作れる、または OosPostOpenError 系以外のクラスを生成できると赤
        err = self.make(OosDiagnosticError, "sp3")
        fn, args = err.__reduce__()
        self.assertIs(fn, g1_runner._rebuild_post_open_error)
        self.assertEqual(args, (OosDiagnosticError, "sp3", err.record, self.M,
                                self.M2, self.S))
        rec = dict(self.REC)
        bad_args = {
            "diag_main_stage": (OosDiagnosticError, "normal", rec, None, None, None),
            "bad_stage": (OosPostOpenError, "bogus", rec, None, None, None),
            "none_pattern": (OosPostOpenError, "cost2x", rec, None, None, None),
            "metrics_type": (OosPostOpenError, "cost2x", rec, self.SECRET, None, None),
            "empty_sens": (OosPostOpenError, "sp3", rec, self.M, self.M2, []),
            "record_type": (OosPostOpenError, "normal", None, None, None, None),
            "foreign_class": (ValueError, "normal", rec, None, None, None),
            "not_a_class": ("OosPostOpenError", "normal", rec, None, None, None),
        }
        for label, a in bad_args.items():
            with self.subTest(case=label):
                with self.assertRaises(ValueError) as cm:
                    fn(*a)
                self.assertNotIn(self.SECRET, str(cm.exception))
        ok = fn(OosPostOpenError, "normal", rec, None, None, None)
        self.assertIs(type(ok), OosPostOpenError)
        self.assertEqual(ok.stage, "normal")


class TestSp9FieldTypes(_Sp9ErrorCase):
    TYPED = (
        (OosPostOpenError, "cost2x"), (OosPostOpenError, "sensitivity"),
        (OosPostOpenError, "sp3"), (OosDiagnosticError, "sp3"),
        (OosDiagnosticError, "v1_control"), (OosDiagnosticError, "sp4"),
    )

    def test_completed_metrics_must_be_layer_metrics(self):
        # 退行: 完了済みの metrics／metrics2x に LayerMetrics 以外 (文字列・dict・Decimal・0・空リスト) を受理する、または拒否文言に値の repr (指標の数値) が出ると赤
        bad_values = {
            "str": self.SECRET,
            "dict": {"net_profit": self.SECRET},
            "asdict": dataclasses.asdict(self.M),
            "decimal": Decimal(64000),
            "zero": 0,
            "empty_list": [],
        }
        for cls, stage in self.TYPED:
            for idx, field in enumerate(("metrics", "metrics2x")):
                if not self.TABLE[stage][idx]:
                    continue
                for label, bad in bad_values.items():
                    with self.subTest(cls=cls.__name__, stage=stage,
                                      field=field, bad=label):
                        kw = self.kwargs_for_stage(stage, **{field: bad})
                        with self.assertRaises(ValueError) as cm:
                            cls(stage, **kw)
                        msg = str(cm.exception)
                        self.assertIn(field, msg)
                        self.assertNotIn(self.SECRET, msg)
                        self.assertNotIn("64000", msg)

    def test_completed_sensitivity_must_be_nonempty_list_of_pairs(self):
        # 退行: 完了済みの sensitivity に list 以外 (tuple・dict・文字列)・空 list・要素不正 (list 要素・3要素／1要素 tuple・順序の入れ替え・LayerMetrics／OrbParams 以外・None 混入) を受理する、または拒否文言に値の repr が出ると赤
        p = OrbParams()
        bad_sens = {
            "tuple": tuple(self.S),
            "dict": {p: self.M},
            "str": self.SECRET,
            "empty": [],
            "list_item": [[p, self.M]],
            "three": [(p, self.M, self.SECRET)],
            "one": [(p,)],
            "swapped": [(self.M, p)],
            "bad_metrics": [(p, self.SECRET)],
            "bad_params": [(self.SECRET, self.M)],
            "bare_metrics": [self.M],
            "none_mixed": self.S + [(p, None)],
        }
        for cls, stage in self.TYPED:
            if not self.TABLE[stage][2]:
                continue
            for label, bad in bad_sens.items():
                with self.subTest(cls=cls.__name__, stage=stage, bad=label):
                    kw = self.kwargs_for_stage(stage, sensitivity=bad)
                    with self.assertRaises(ValueError) as cm:
                        cls(stage, **kw)
                    msg = str(cm.exception)
                    self.assertIn("sensitivity", msg)
                    self.assertNotIn(self.SECRET, msg)

    def test_valid_types_are_accepted(self):
        # 退行: 正当な LayerMetrics と実際の感度の形 (sensitivity_variants 全件・1件・別の base の全件) を型検証が拒否すると赤
        other = sensitivity_variants(
            OrbParams(range_minutes=1, volume_multiplier=Decimal("0.01"),
                      stop_fraction=Decimal("1")))
        for sens in (self.S, [(OrbParams(), self.M)],
                     [(q, self.M2) for q in other]):
            for cls, stage in self.TYPED:
                if not self.TABLE[stage][2]:
                    continue
                with self.subTest(cls=cls.__name__, stage=stage, n=len(sens)):
                    err = cls(stage, **self.kwargs_for_stage(
                        stage, sensitivity=sens))
                    self.assertIs(err.sensitivity, sens)
        for stage in ("cost2x", "sensitivity"):
            with self.subTest(stage=stage):
                err = self.make(OosPostOpenError, stage)
                self.assertIs(err.metrics, self.M)

    def test_sensitivity_variants_never_empty_and_contain_base(self):
        # 退行: sensitivity_variants が空を返しうる、または中心 base を含まなくなる (完了済み感度の非空要求が正当な run_sensitivity の結果を拒否しうる) と赤
        bases = (
            OrbParams(),
            OrbParams(range_minutes=1),
            OrbParams(range_minutes=2, volume_multiplier=Decimal("0.01"),
                      stop_fraction=Decimal("1")),
            OrbParams(range_minutes=240, volume_multiplier=Decimal("10"),
                      stop_fraction=Decimal("0.01")),
        )
        for base in bases:
            with self.subTest(base=base):
                variants = sensitivity_variants(base)
                self.assertGreater(len(variants), 0)
                self.assertIn(base, variants)


if __name__ == "__main__":
    unittest.main()
