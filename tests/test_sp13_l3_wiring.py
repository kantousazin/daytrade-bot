"""SP-13 L3: Stage 2 通過ゲートの配線と K-1 記録単位 (+0 行) のテスト。

正本: PLAN.md SP-13 節 (2026-12-17 18:33 K-1 記録単位確定) と裁定全文
daytrade-bot-sp13-k1-20261217/response.md §5 のテスト11項目。

合成値・一時台帳のみを使う (data/・実データ・台帳実物は読まない)。重い
リプレイは回さない: run_futility_from_days / evaluate_stage2_gates /
run_stage2 は差し替え、record_futility_judgement・record_stage2_gate_runs・
record_stage2_result・台帳は実物を通す (sp11 の照合・Sharpe 計算・4キー
detail・台帳の fold／OOS 受入照合まで実際に通る)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
import contextlib
import inspect
import itertools
import json
import sys
import tempfile
import types
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = ROOT / "src" / "daytrade_bot"
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import sp10_stage2_gate as sp10  # noqa: E402
from daytrade_bot import sp11_stage2_record as sp11  # noqa: E402
from daytrade_bot import trial_ledger  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.g1_runner import LayerMetrics, Stage2Report  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, ReplayResult, ReplayTrade,
)
from daytrade_bot.sp11_stage2_record import (  # noqa: E402
    STAGE2_SHARPE_BASIS, outcome_from_stage2_detail, record_stage2_gate_runs,
    record_stage2_result,
)
from daytrade_bot.sp13_stage2_gate import Stage2GateResult  # noqa: E402
from daytrade_bot.sp6_futility import (  # noqa: E402
    DECISION_CONTINUE_TO_STAGE2, DECISION_REJECT, judge_futility,
    record_futility_judgement,
)
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402
from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE2_GATE_FAILURE_CODES, STAGE_1,
    STAGE_2, STAGE_FUTILITY, TrialLedger,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
OTHER = "e" * 64
ATTRS = dict(strategy_family="orb", candidate_id="CAND1-E0", exit_variant="E0")
OK = "stage2_gate_ok"
SENS_F, V1_F, V1_NE, M3_F, M3_NE = STAGE2_GATE_FAILURE_CODES
GATE_OK = Stage2GateResult((OK,))

# ledger.record が書く行のキー完全集合 (+0 行の欄を漏れなく照合する)
RECORD_KEYS = frozenset({
    "seq", "kind", "requested_run_kind", "counted", "adopted_as_center",
    "dataset_digest", "aux_dataset_digest", "rolls_digest", "evaluator_hash",
    "rule_spec_hash", "strategy_family", "candidate_id", "exit_variant",
    "stage", "outcome", "is_sharpe", "return_series", "futility_detail",
    "stage2_detail", "config_snapshot", "stage2_set_gate", "recorded_at",
})
# +0 行が中心試行と一致すべき欄 (試行キー・digest 三つ組・属性)
CENTER_FIELDS = ("dataset_digest", "aux_dataset_digest", "rolls_digest",
                 "evaluator_hash", "rule_spec_hash", "strategy_family",
                 "candidate_id", "exit_variant")
# +0 行で None であるべき数値・detail 欄
NONE_FIELDS = ("outcome", "is_sharpe", "return_series", "futility_detail",
               "stage2_detail", "config_snapshot", "stage2_set_gate")
SUMMARY_KEYS = ("n_is", "n_f", "var_sr_is", "k_oos")

_SEQ = itertools.count()


def _monthly(n, y=2025, m=1):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        d = date(y + dy, mm + 1, 1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


DATES = _monthly(20)          # 1暦月1営業日 x 20: Train 12 / Validation 6 / OOS 2
TRAIN = DATES[:12]


def _trade(d, net, entry=1000, qty=100):
    k = next(_SEQ)
    t0 = datetime(d.year, d.month, d.day, 9, 0, tzinfo=JST) + timedelta(microseconds=k)
    net = Decimal(str(net))
    exit_ = Decimal(str(entry)) + Decimal(int(net / qty))
    return ReplayTrade(
        code="AAAA", trading_date=d, qty=qty,
        entry_time=t0, exit_time=t0 + timedelta(hours=6),
        entry_ref=Decimal(str(entry)), exit_ref=exit_,
        entry_exec_price=Decimal(str(entry)), exit_exec_price=exit_,
        net_pnl=net, exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE,
    )


# 日ごとに損益を変える (IS-Train 系列の標準偏差を 0 にしない) 継続ケース
TRAIN_TRADES = [_trade(d, 100 + 10 * k) for k, d in enumerate(TRAIN)
                for _ in range(20)]
COST2X_TRADES = [_trade(d, 1) for d in TRAIN for _ in range(20)]


def _lm(net="100", pf="1.5", amb="0.1"):
    return LayerMetrics(
        round_trips=3, net_profit=Decimal(net),
        profit_factor=None if pf is None else Decimal(pf),
        max_drawdown=Decimal("0"), win_rate=None,
        ambiguous_ratio=Decimal(amb), trimmed_net_profit=Decimal("0"),
        top_symbol_contribution=None, net_excluding_top3_days=Decimal("0"))


def _report(vm, codes):
    trades = tuple(TRAIN_TRADES)
    return Stage2Report(
        train_result=ReplayResult(
            trades=trades, rejected_counts={}, events=(),
            subuniverse_shortage_days=(), eod_leak_days=(),
            ambiguous_ratio=Decimal("0"),
            net_profit=sum((t.net_pnl for t in trades), Decimal("0")),
            profit_factor=None, max_drawdown=Decimal("0")),
        train_metrics=_lm(), validation_metrics=vm, validation_codes=codes)


REPORT_OK = _report(_lm(), ("validation_ok",))
REPORT_VAL_REJ = _report(_lm(net="0"), ("validation_net_nonpositive",))

REAL_GATE_RUNS = sp11.record_stage2_gate_runs
REAL_RECORD = sp11.record_stage2_result


class _Harness:
    """sp10 の差し替え一式。呼び出し順と transaction 保持状態を log に控える。"""

    def __init__(self, led, judgements, gate_effects=(), stage2_effects=()):
        self.led = led
        self.judgements = list(judgements)
        self.gate_effects = list(gate_effects)
        self.stage2_effects = list(stage2_effects)
        self.log = []
        self.gate_calls = []
        self.gate_returned = []
        self.stage2_calls = []
        self.on_gates = None
        self.on_stage2 = None

    def _mark(self, name):
        self.log.append((name, self.led._held_transaction_file()))

    def futility(self, days, **kw):
        self._mark("futility")
        return self.judgements.pop(0)

    def gates(self, days, **kw):
        self._mark("gates")
        self.gate_calls.append((days, kw))
        if self.on_gates:
            self.on_gates()
        effect = self.gate_effects.pop(0) if self.gate_effects else GATE_OK
        if isinstance(effect, BaseException):
            raise effect
        self.gate_returned.append(effect)
        return effect

    def gate_runs(self, *a, **kw):
        self._mark("gate_runs")
        return REAL_GATE_RUNS(*a, **kw)

    def stage2(self, days, **kw):
        self._mark("stage2")
        self.stage2_calls.append((days, kw))
        if self.on_stage2:
            self.on_stage2()
        effect = self.stage2_effects.pop(0) if self.stage2_effects else REPORT_OK
        if isinstance(effect, BaseException):
            raise effect
        return effect

    def record(self, *a, **kw):
        self._mark("record")
        return REAL_RECORD(*a, **kw)

    def names(self):
        return [n for n, _ in self.log]

    def held(self, name):
        return [h for n, h in self.log if n == name]


class L3Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.EH = sp10.compute_stage2_evaluator_hash()
        cls.J = judge_futility(TRAIN, TRAIN_TRADES, COST2X_TRADES, CAP)
        cls.JR = judge_futility(TRAIN, [], [], CAP)
        assert cls.J.decision == DECISION_CONTINUE_TO_STAGE2
        assert cls.JR.decision == DECISION_REJECT
        assert len(set(cls.J.return_series)) > 1

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.new_ledger("trial_ledger.jsonl")
        self.days = [DayInput(trading_date=d, bars_by_code={}, prev_closes={})
                     for d in DATES]
        self.orb = OrbParams(range_minutes=20)
        self.cost = CostConfig(slippage_ticks=3)
        self.math = G1MathConfig(capital_c2=CAP, loss_streak_k=6,
                                 min_subuniverse_size=1)
        self.locked = LockedSizingParams(r_trade=Decimal("2500"),
                                         alpha_stop_p75=Decimal("0.02"),
                                         p_max=Decimal("1250"))
        self.engine = EngineConfig(volume_participation_rate=None)

    def tearDown(self):
        self._td.cleanup()

    def new_ledger(self, name):
        self.path = Path(self._td.name) / name
        self.led = TrialLedger(self.path)

    def text(self):
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""

    def rows(self):
        return [json.loads(x) for x in self.text().splitlines()]

    def key(self, rule="r1", **over):
        k = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
                 evaluator_hash=self.EH, rule_spec_hash=rule, **ATTRS)
        k.update(over)
        return k

    def call(self, h, rule="r1", **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS, expected_evaluator_hash=self.EH,
                  rule_spec_hash=rule, orb_params=self.orb, cost_cfg=self.cost,
                  math_cfg=self.math, locked=self.locked,
                  engine_cfg=self.engine, **ATTRS)
        kw.update(over)
        with contextlib.ExitStack() as stack:
            for name, fn in (("run_futility_from_days", h.futility),
                             ("evaluate_stage2_gates", h.gates),
                             ("record_stage2_gate_runs", h.gate_runs),
                             ("run_stage2", h.stage2),
                             ("record_stage2_result", h.record)):
                stack.enter_context(mock.patch.object(sp10, name, fn))
            return sp10.run_stage2_with_futility_gate(self.days, **kw)

    def summary4(self):
        s = self.led.summary(D)
        return {k: s[k] for k in SUMMARY_KEYS}

    def assert_zero_row(self, row, kind, center):
        self.assertEqual(set(row), RECORD_KEYS)
        self.assertEqual((row["kind"], row["requested_run_kind"]), (kind, kind))
        self.assertIs(row["counted"], False)
        self.assertIs(row["adopted_as_center"], False)
        self.assertIs(type(row["stage"]), int)
        self.assertEqual(row["stage"], STAGE_2)
        for f in CENTER_FIELDS:
            self.assertEqual(row[f], center[f], f)
        for f in NONE_FIELDS:
            self.assertIsNone(row[f], f)


# ---------------------------------------------------------------- 1. 追記行

class TestContinuePathRows(L3Case):
    def test_continue_appends_exactly_four_rows_in_order(self):
        # 退行: 追記行数が4でない (+0 行の欠落・変種別/反復別の複数行・M3 や IS全域リプレイの専用行)、順序 futility→stress→control→stage2 が崩れる、+0 行が計上される・stage が 2.0／他段階・試行キー/digest/属性 (strategy_family 含む) が中心と違う・数値や detail を持つ・欄が増減すると赤
        h = _Harness(self.led, [self.J])
        res = self.call(h)
        rows = self.rows()
        self.assertEqual(len(rows), 4)
        self.assertEqual([r["seq"] for r in rows], [1, 2, 3, 4])
        self.assertEqual(
            [(r["requested_run_kind"], r["stage"]) for r in rows],
            [("candidate_eval", STAGE_FUTILITY), ("stress_sensitivity", STAGE_2),
             ("control_repeat", STAGE_2), ("candidate_eval", STAGE_2)])
        futility, stress, control, stage2 = rows
        center = self.key()
        for f in CENTER_FIELDS:
            self.assertEqual(futility[f], center[f], f)
            self.assertEqual(stage2[f], center[f], f)
        self.assert_zero_row(stress, "stress_sensitivity", center)
        self.assert_zero_row(control, "control_repeat", center)
        self.assertEqual(stage2["outcome"], OUTCOME_COMPLETED)
        self.assertEqual(stage2["stage2_detail"]["gate_codes"], [OK])
        self.assertEqual(res.stage2_record, stage2)


# ---------------------------------------------------------------- record_stage2_gate_runs 単体

class TestGateRunsHelper(L3Case):
    def futility(self, rule="r1", j=None, **over):
        return record_futility_judgement(self.led, j or self.J,
                                         **self.key(rule, **over))

    def test_returns_two_rows_matching_ledger(self):
        # 退行: 戻り値が追記行と違う・stress と control の順序が逆・行数が2でないと赤
        self.futility()
        before = self.rows()
        out = record_stage2_gate_runs(self.led, GATE_OK, **self.key())
        after = self.rows()
        self.assertEqual(after[:len(before)], before)
        self.assertEqual(list(out), after[len(before):])
        self.assertEqual([r["kind"] for r in out],
                         ["stress_sensitivity", "control_repeat"])
        for r, kind in zip(out, ("stress_sensitivity", "control_repeat")):
            self.assert_zero_row(r, kind, self.key())

    def test_zero_rows_do_not_change_summary(self):
        # 退行: +0 行が N_IS・n_f・Var[SR_IS]・K_OOS (その他集計欄を含む) を動かす、または is_sharpe を持って Sharpe 標本に入ると赤
        self.led.record("candidate_eval", stage=STAGE_1, outcome=OUTCOME_COMPLETED,
                        is_sharpe="0.5", **self.key())
        self.led.record("candidate_eval", stage=STAGE_1, outcome=OUTCOME_COMPLETED,
                        is_sharpe="1.5", **self.key("r_bg", candidate_id="CAND2-E0"))
        self.futility()
        before = self.led.summary(D)
        self.assertNotEqual(before["var_sr_is"], "0")
        record_stage2_gate_runs(self.led, GATE_OK, **self.key())
        record_stage2_gate_runs(self.led, GATE_OK, **self.key())
        after = self.led.summary(D)
        for k in SUMMARY_KEYS:
            self.assertEqual(after[k], before[k], k)
        self.assertEqual(after, before)

    def test_refuses_attribute_mismatch_including_family(self):
        # 退行: 台帳が束縛しない strategy_family を含め、中心と違う属性 (None による省略を含む) で +0 行を書くと赤 (司令塔是正)
        self.futility()
        before = self.text()
        for over in (dict(strategy_family="vwap"), dict(candidate_id="CAND9"),
                     dict(candidate_id=None), dict(exit_variant="E9"),
                     dict(exit_variant=None)):
            with self.subTest(over), self.assertRaises(ValueError):
                record_stage2_gate_runs(self.led, GATE_OK, **self.key(**over))
            self.assertEqual(self.text(), before)

    def test_refuses_trial_not_at_continued_futility_or_digest_mismatch(self):
        # 退行: 試行なし・Stage 1 止まり・1.5 棄却・Stage 2 記録済み・digest 違いの試行へ +0 行を書くと赤
        self.futility("r_ok")
        self.led.record("candidate_eval", stage=STAGE_1, outcome=OUTCOME_COMPLETED,
                        **self.key("r_s1"))
        self.futility("r_rej", j=self.JR)
        self.futility("r_s2")
        record_stage2_result(self.led, REPORT_OK, self.days, capital_c2=CAP,
                             gate_result=GATE_OK, **self.key("r_s2"))
        before = self.text()
        cases = {
            "no_trial": self.key("r_absent"),
            "stage1_only": self.key("r_s1"),
            "futility_rejected": self.key("r_rej"),
            "stage2_recorded": self.key("r_s2"),
            "aux_digest": self.key("r_ok", aux_dataset_digest=OTHER),
            "rolls_digest": self.key("r_ok", rolls_digest=OTHER),
        }
        for name, k in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                record_stage2_gate_runs(self.led, GATE_OK, **k)
            self.assertEqual(self.text(), before)

    def test_requires_stage2_gate_result_type(self):
        # 退行: Stage2GateResult 以外 (None・tuple・dict・同形の名前空間・欄を改竄した結果) を受けて +0 行を書く (計算前に呼べる形になる) と赤
        self.futility()
        before = self.text()
        tampered = Stage2GateResult((OK,))
        object.__setattr__(tampered, "gate_codes", (OK, SENS_F))
        listed = Stage2GateResult((OK,))
        object.__setattr__(listed, "gate_codes", [OK])
        for name, bad in {"none": None, "tuple": (OK,),
                          "dict": {"gate_codes": (OK,)},
                          "namespace": types.SimpleNamespace(gate_codes=(OK,)),
                          "tampered": tampered, "list_codes": listed}.items():
            with self.subTest(name), self.assertRaises(ValueError):
                record_stage2_gate_runs(self.led, bad, **self.key())
            self.assertEqual(self.text(), before)


# ---------------------------------------------------------------- 3. outcome と OOS 受入

class TestOutcomeAndAdmission(L3Case):
    def test_gate_and_validation_decide_outcome_and_oos_admission(self):
        # 退行: ゲート不合格・V-1/M3 評価不能・Validation 不合格のどれかで completed になる、全合格で rejected になる、gate_codes が写らない、completed の行が OOS 受入照合を通らない／rejected が通ると赤
        cases = {
            "all_ok": ((OK,), REPORT_OK, OUTCOME_COMPLETED),
            "sensitivity_failed": ((SENS_F,), REPORT_OK, OUTCOME_REJECTED),
            "v1_failed": ((V1_F,), REPORT_OK, OUTCOME_REJECTED),
            "v1_not_evaluated": ((V1_NE,), REPORT_OK, OUTCOME_REJECTED),
            "m3_failed": ((M3_F,), REPORT_OK, OUTCOME_REJECTED),
            "m3_not_evaluated": ((M3_NE,), REPORT_OK, OUTCOME_REJECTED),
            "all_failed": ((SENS_F, V1_F, M3_NE), REPORT_OK, OUTCOME_REJECTED),
            "validation_rejected": ((OK,), REPORT_VAL_REJ, OUTCOME_REJECTED),
        }
        for name, (codes, report, want) in cases.items():
            with self.subTest(name):
                self.new_ledger(f"{name}.jsonl")
                h = _Harness(self.led, [self.J],
                             gate_effects=[Stage2GateResult(codes)],
                             stage2_effects=[report])
                res = self.call(h)
                row = res.stage2_record
                self.assertEqual(row["outcome"], want)
                detail = row["stage2_detail"]
                self.assertEqual(set(detail), {"validation_codes", "sharpe_basis",
                                               "sharpe_observations", "gate_codes"})
                self.assertEqual(detail["gate_codes"], list(codes))
                self.assertEqual(detail["validation_codes"],
                                 list(report.validation_codes))
                if want == OUTCOME_COMPLETED:
                    # SP-15 L1: 受入(e) の正規集合ゲート行
                    sys.path.insert(0, str(Path(__file__).resolve().parent))
                    from sp15_gate_helper import write_set_gate
                    write_set_gate(self.led, dataset_digest=D,
                                   evaluator_hash=self.EH,
                                   aux_dataset_digest=AUX,
                                   rolls_digest=ROLLS, selected=["r1"])
                    self.led.check_oos_unseal_digests(**self.key())
                else:
                    with self.assertRaises(ValueError):
                        self.led.check_oos_unseal_digests(**self.key())

    def test_outcome_from_detail_four_keys_matches_ledger(self):
        # 退行: 4キー detail の outcome が validation_ok かつ stage2_gate_ok 以外で completed になる、台帳の _check_stage2_outcome と食い違う、不正な gate_codes を通すと赤
        base = {"validation_codes": ["validation_ok"],
                "sharpe_basis": STAGE2_SHARPE_BASIS, "sharpe_observations": 12}
        cases = [
            (["validation_ok"], [OK], OUTCOME_COMPLETED),
            (["validation_ok"], [SENS_F], OUTCOME_REJECTED),
            (["validation_ok"], [V1_NE, M3_F], OUTCOME_REJECTED),
            (["validation_net_nonpositive"], [OK], OUTCOME_REJECTED),
            (["validation_net_nonpositive"], [SENS_F], OUTCOME_REJECTED),
        ]
        for vcodes, gcodes, want in cases:
            with self.subTest(vcodes=vcodes, gcodes=gcodes):
                d = dict(base, validation_codes=vcodes, gate_codes=gcodes)
                got = outcome_from_stage2_detail(d)
                self.assertEqual(got, want)
                trial_ledger._check_stage2_outcome(d, got)
                other = (OUTCOME_REJECTED if got == OUTCOME_COMPLETED
                         else OUTCOME_COMPLETED)
                with self.assertRaises(ValueError):
                    trial_ledger._check_stage2_outcome(d, other)
        for bad in ([OK, SENS_F], [M3_F, SENS_F], [], ("stage2_gate_ok",),
                    ["unknown"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                outcome_from_stage2_detail(dict(base, gate_codes=bad))


# ---------------------------------------------------------------- 4-6. 棄却・例外

class TestStopsAndExceptions(L3Case):
    def kinds(self):
        return [r["requested_run_kind"] for r in self.rows()]

    def test_futility_reject_skips_gates_and_zero_rows(self):
        # 退行: futility 棄却でも通過ゲートを計算する、+0 行・Stage 2 行を書く、Stage 2 を呼ぶと赤
        h = _Harness(self.led, [self.JR])
        res = self.call(h)
        self.assertEqual(h.names(), ["futility"])
        self.assertEqual(h.gate_calls, [])
        self.assertIsNone(res.stage2_record)
        self.assertEqual(self.kinds(), ["candidate_eval"])
        self.assertEqual(self.rows()[0]["outcome"], OUTCOME_REJECTED)

    def test_gate_exception_propagates_unwrapped_without_rows(self):
        # 退行: ゲート計算の例外を握りつぶす・別例外に包む・不合格扱いにして記録する、+0 行・Stage 2 実行・Stage 2 行のどれかが残る、ロックが残ると赤
        for exc in (RuntimeError("boom"), ValueError("bad input")):
            with self.subTest(type(exc).__name__):
                self.new_ledger(f"gate_exc_{type(exc).__name__}.jsonl")
                h = _Harness(self.led, [self.J], gate_effects=[exc])
                with self.assertRaises(type(exc)) as cm:
                    self.call(h)
                self.assertIs(cm.exception, exc)
                self.assertEqual(h.names(), ["futility", "gates"])
                self.assertEqual(h.stage2_calls, [])
                self.assertEqual(self.kinds(), ["candidate_eval"])
                self.assertEqual(self.rows()[0]["stage"], STAGE_FUTILITY)
                self.assertIsNone(self.led._held_transaction_file())

    def test_zero_row_write_failure_stops_before_stage2(self):
        # 退行: +0 行の書き込み失敗 (1本目・2本目とも) を握りつぶして Stage 2 を実行・記録する、別例外に包むと赤 (2本目失敗時に1本目が残るのは受容した限界)
        for fail_kind, kept in (("stress_sensitivity", ["candidate_eval"]),
                                ("control_repeat",
                                 ["candidate_eval", "stress_sensitivity"])):
            with self.subTest(fail_kind):
                self.new_ledger(f"zero_fail_{fail_kind}.jsonl")
                boom = OSError("disk")
                real = self.led.record

                def failing(run_kind, *a, _k=fail_kind, _b=boom, _r=real, **kw):
                    if run_kind == _k:
                        raise _b
                    return _r(run_kind, *a, **kw)

                h = _Harness(self.led, [self.J])
                with mock.patch.object(self.led, "record", side_effect=failing):
                    with self.assertRaises(OSError) as cm:
                        self.call(h)
                self.assertIs(cm.exception, boom)
                self.assertEqual(h.names(), ["futility", "gates", "gate_runs"])
                self.assertEqual(h.stage2_calls, [])
                self.assertEqual(self.kinds(), kept)


# ---------------------------------------------------------------- 7. 再開

class TestResume(L3Case):
    def test_resume_reappends_futility_and_zero_rows_then_stops(self):
        # 退行: run_stage2 例外後の再開で futility 重複・+0 行2本が再追記されない／計上される／集計 (N_IS・n_f・Var[SR_IS]・K_OOS) が +0 行で動く、Stage 2 行が0件・2件になる、記録後の3回目でゲート計算や追記が起きると赤
        self.led.record("candidate_eval", stage=STAGE_1, outcome=OUTCOME_COMPLETED,
                        is_sharpe="0.5", **self.key())
        self.led.record("candidate_eval", stage=STAGE_1, outcome=OUTCOME_COMPLETED,
                        is_sharpe="1.5", **self.key("r_bg", candidate_id="CAND2-E0"))
        h = _Harness(self.led, [self.J, self.J, self.J],
                     stage2_effects=[RuntimeError("boom"), REPORT_OK])
        at_gates, at_stage2 = [], []
        h.on_gates = lambda: at_gates.append(self.led.summary(D))
        h.on_stage2 = lambda: at_stage2.append(self.led.summary(D))

        n0 = len(self.rows())
        with self.assertRaises(RuntimeError):
            self.call(h)
        run1 = self.rows()[n0:]
        self.assertEqual([r["requested_run_kind"] for r in run1],
                         ["candidate_eval", "stress_sensitivity", "control_repeat"])
        after_run1 = self.led.summary(D)
        self.assertNotEqual(after_run1["var_sr_is"], "0")

        n1 = len(self.rows())
        res = self.call(h)
        run2 = self.rows()[n1:]
        self.assertEqual([r["requested_run_kind"] for r in run2],
                         ["candidate_eval", "stress_sensitivity", "control_repeat",
                          "candidate_eval"])
        self.assertEqual([r["stage"] for r in run2],
                         [STAGE_FUTILITY, STAGE_2, STAGE_2, STAGE_2])
        self.assertTrue(all(r["counted"] is False for r in run1 + run2))
        self.assertEqual(res.stage2_record, run2[-1])
        stage2_rows = [r for r in self.rows()
                       if r["kind"] == "candidate_eval" and r["stage"] == STAGE_2]
        self.assertEqual(len(stage2_rows), 1)
        # +0 行の追記前 (ゲート計算時) と追記後 (区間内の Stage 2 時) で集計不変
        self.assertEqual(len(at_gates), 2)
        self.assertEqual(len(at_stage2), 2)
        for before, after in zip(at_gates, at_stage2):
            self.assertEqual(after, before)
        self.assertEqual(after_run1, at_stage2[0])
        final = self.led.summary(D)
        for k in ("n_is", "n_f", "k_oos"):
            self.assertEqual(final[k], after_run1[k], k)

        text = self.text()
        n_log = len(h.log)
        with self.assertRaises(ValueError):
            self.call(h)
        self.assertEqual(self.text(), text)
        self.assertEqual(len(h.log), n_log)
        self.assertEqual(len(h.gate_calls), 2)


# ---------------------------------------------------------------- 8. transaction 区間

class TestTransactionPlacement(L3Case):
    def test_gates_and_zero_rows_outside_stage2_inside_transaction(self):
        # 退行: ゲート計算や +0 行を transaction 区間内へ入れる、run_stage2／Stage 2 記録を区間外で呼ぶ・別区間に分ける、順序 futility→gates→+0 行→stage2→記録 が崩れる、ゲートへ別の days・引数オブジェクトを渡す、区間後もロックが残ると赤
        held_by_kind = []
        real = self.led.record

        def spy(run_kind, *a, **kw):
            held_by_kind.append((run_kind, self.led._held_transaction_file()))
            return real(run_kind, *a, **kw)

        h = _Harness(self.led, [self.J])
        with mock.patch.object(self.led, "record", side_effect=spy):
            self.call(h)
        self.assertEqual(h.names(),
                         ["futility", "gates", "gate_runs", "stage2", "record"])
        self.assertEqual(h.held("gates"), [None])
        self.assertEqual(h.held("gate_runs"), [None])
        (stage2_held,) = h.held("stage2")
        self.assertIsNotNone(stage2_held)
        self.assertEqual(h.held("record"), [stage2_held])
        held = dict(held_by_kind[1:3])
        self.assertEqual([k for k, _ in held_by_kind],
                         ["candidate_eval", "stress_sensitivity",
                          "control_repeat", "candidate_eval"])
        self.assertIsNone(held["stress_sensitivity"])
        self.assertIsNone(held["control_repeat"])
        self.assertIs(held_by_kind[3][1], stage2_held)
        self.assertIsNone(self.led._held_transaction_file())
        (gdays, gkw), = h.gate_calls
        (sdays, skw), = h.stage2_calls
        self.assertIs(gdays, self.days)
        self.assertIs(sdays, self.days)
        self.assertEqual(set(gkw), {"orb_params", "cost_cfg", "math_cfg",
                                    "locked", "engine_cfg"})
        for k in gkw:
            self.assertIs(gkw[k], skw[k], k)


# ---------------------------------------------------------------- 9. AST 境界

def _src_trees():
    for p in sorted(SRC_PKG.glob("*.py")):
        yield p.name, ast.parse(p.read_text(encoding="utf-8"))


def _calls_by_function(tree, name):
    """name の呼び出しを (囲むトップレベル関数名 or None) の list で返す。"""
    def is_call(n):
        if not isinstance(n, ast.Call):
            return False
        f = n.func
        return ((isinstance(f, ast.Name) and f.id == name)
                or (isinstance(f, ast.Attribute) and f.attr == name))

    total = [n for n in ast.walk(tree) if is_call(n)]
    out = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            out += [node.name for n in ast.walk(node) if is_call(n)]
    out += [None] * (len(total) - len(out))
    return out


_KIND_NAMES = {"KIND_STRESS_SENSITIVITY", "KIND_CONTROL_REPEAT"}
_KIND_VALUES = {"stress_sensitivity", "control_repeat"}


def _is_kind_ref(n) -> bool:
    return ((isinstance(n, ast.Name) and n.id in _KIND_NAMES)
            or (isinstance(n, ast.Attribute) and n.attr in _KIND_NAMES)
            or (isinstance(n, ast.Constant) and n.value in _KIND_VALUES))


class TestAstBoundaries(unittest.TestCase):
    def test_only_sp10_calls_gate_evaluation_and_gate_run_records(self):
        # 退行: sp10 入口以外 (他モジュール・sp10 の別関数・モジュール直下) から evaluate_stage2_gates／record_stage2_gate_runs を呼ぶ、または2回呼ぶと赤
        for name in ("evaluate_stage2_gates", "record_stage2_gate_runs"):
            found = {}
            for fname, tree in _src_trees():
                calls = _calls_by_function(tree, name)
                if calls:
                    found[fname] = calls
            with self.subTest(name):
                self.assertEqual(
                    found, {"sp10_stage2_gate.py": ["run_stage2_with_futility_gate"]})

    def test_stress_and_control_records_only_in_sp11_helper(self):
        # 退行: sp11 の record_stage2_gate_runs と SP-15 L3 ランナーの +0 行ヘルパー以外 (他モジュール・同モジュールの他関数・モジュール直下) が stress_sensitivity／control_repeat を参照・記録する、SP-15 ランナーが control_repeat を参照する、record 呼び出しの回数が変わると赤
        # SP-15 L3 追随: 集合ゲートの再リプレイは資格候補ごとに
        # stress_sensitivity の +0 行1本を sp15_set_runner._record_center_zero_row
        # だけで書く (PLAN SP-15 20:10 裁定②)。
        helpers = {"sp11_stage2_record.py": "record_stage2_gate_runs",
                   "sp15_set_runner.py": "_record_center_zero_row"}
        refs = {}
        for fname, tree in _src_trees():
            if fname == "trial_ledger.py":   # 定義元 (計上区分の決定点)
                continue
            n = sum(1 for x in ast.walk(tree) if _is_kind_ref(x))
            n += sum(1 for x in ast.walk(tree)
                     if isinstance(x, ast.alias) and x.name in _KIND_NAMES)
            if n:
                refs[fname] = n
        self.assertEqual(set(refs), set(helpers))
        for fname, helper in helpers.items():
            with self.subTest(fname):
                tree = ast.parse((SRC_PKG / fname).read_text(encoding="utf-8"))
                total = sum(1 for x in ast.walk(tree) if _is_kind_ref(x))
                by_fn = {}
                for node in tree.body:
                    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        k = sum(1 for x in ast.walk(node) if _is_kind_ref(x))
                        if k:
                            by_fn[node.name] = k
                self.assertEqual(set(by_fn), {helper})
                self.assertEqual(by_fn[helper], total)
        sp15_tree = ast.parse((SRC_PKG / "sp15_set_runner.py").read_text(
            encoding="utf-8"))
        for x in ast.walk(sp15_tree):
            self.assertFalse(
                (isinstance(x, ast.Name) and x.id == "KIND_CONTROL_REPEAT")
                or (isinstance(x, ast.Attribute)
                    and x.attr == "KIND_CONTROL_REPEAT")
                or (isinstance(x, ast.Constant) and x.value == "control_repeat")
                or (isinstance(x, ast.alias)
                    and x.name == "KIND_CONTROL_REPEAT"))
        # record 呼び出しの第1引数として使うのは sp11 helper 内の2回と
        # SP-15 ランナー helper 内の1回だけ
        record_calls = []
        for fname, t in _src_trees():
            for node in ast.walk(t):
                if (isinstance(node, ast.Call)
                        and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "record" and node.args
                        and _is_kind_ref(node.args[0])):
                    record_calls.append(fname)
        self.assertEqual(sorted(record_calls),
                         ["sp11_stage2_record.py"] * 2
                         + ["sp15_set_runner.py"])

    def test_no_adopted_as_center_true_in_src(self):
        # 退行: src のどこかが adopted_as_center=True (または定数 False 以外の値) を記録へ渡し、近傍採用の経路を作ると赤
        for fname, tree in _src_trees():
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    for kw in node.keywords:
                        if kw.arg == "adopted_as_center":
                            with self.subTest(fname):
                                self.assertIsInstance(kw.value, ast.Constant)
                                self.assertIs(kw.value.value, False)
                if isinstance(node, ast.Dict):
                    for k, v in zip(node.keys, node.values):
                        if (isinstance(k, ast.Constant)
                                and k.value == "adopted_as_center"):
                            with self.subTest(fname):
                                self.assertFalse(isinstance(v, ast.Constant)
                                                 and v.value is True)


# ---------------------------------------------------------------- 10. gate_result 必須

class TestGateResultRequired(L3Case):
    def test_record_stage2_result_without_gate_result_is_type_error(self):
        # 退行: gate_result に既定値を付ける・省略を許して3キー detail を書ける、型違いを台帳に書くと赤
        params = inspect.signature(record_stage2_result).parameters
        self.assertEqual(params["gate_result"].kind, inspect.Parameter.KEYWORD_ONLY)
        self.assertIs(params["gate_result"].default, inspect.Parameter.empty)
        gparams = inspect.signature(record_stage2_gate_runs).parameters
        for name, p in gparams.items():
            with self.subTest(name):
                self.assertIs(p.default, inspect.Parameter.empty)
        record_futility_judgement(self.led, self.J, **self.key())
        before = self.text()
        with self.assertRaises(TypeError):
            record_stage2_result(self.led, REPORT_OK, self.days, capital_c2=CAP,
                                 **self.key())
        self.assertEqual(self.text(), before)
        for bad in (None, (OK,), {"gate_codes": (OK,)},
                    types.SimpleNamespace(gate_codes=(OK,))):
            with self.subTest(bad=repr(bad)), self.assertRaises(ValueError):
                record_stage2_result(self.led, REPORT_OK, self.days,
                                     capital_c2=CAP, gate_result=bad,
                                     **self.key())
            self.assertEqual(self.text(), before)


# ---------------------------------------------------------------- 11. 将来採用

class TestFutureAdoptionNotBlocked(L3Case):
    def test_adopted_variant_after_l3_rows_counts_plus_one(self):
        # 退行: L3 の +0 行 (中心ハッシュ・中心 candidate_id) が、別ハッシュ・別 candidate_id の近傍採用行 (adopted_as_center=True) を拒否する・+0 にする・N_IS を増やさないと赤
        record_futility_judgement(self.led, self.J, **self.key())
        record_stage2_gate_runs(self.led, GATE_OK, **self.key())
        before = self.led.summary(D)
        rec = self.led.record(
            "stress_sensitivity", adopted_as_center=True, stage=STAGE_1,
            **self.key("r_variant", candidate_id="CAND1-E0-N1"))
        self.assertEqual(rec["kind"], "candidate_eval")
        self.assertIs(rec["counted"], True)
        after = self.led.summary(D)
        self.assertEqual(after["n_is"], before["n_is"] + 1)
        self.assertEqual(after["n_f"]["orb"], before["n_f"]["orb"] + 1)


if __name__ == "__main__":
    unittest.main()
