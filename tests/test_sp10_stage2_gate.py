"""SP-10 Loop 3: futility 必須の Stage 2 入口 (sp10_stage2_gate) のテスト。

合成値・一時台帳のみを使う (data/ や実データは読まない)。リプレイは
run_futility_from_days / run_stage2 の差し替えで省き、台帳は実物を通す。
SP-11 Loop 3 の配線では record_stage2_result も spy に差し替える (sp11 本体の
照合・Sharpe 計算は test_sp11_stage2_record で検証済み)。再開時の件数検査では
spy が実台帳へ有効な detail 付き Stage 2 行を ledger.record で1回書く。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
import contextlib
import dataclasses
import inspect
import itertools
import shutil
import sys
import tempfile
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
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, ReplayTrade,
)
from daytrade_bot.sp6_futility import (  # noqa: E402
    DECISION_CONTINUE_TO_STAGE2, DECISION_REJECT,
    futility_detail_from_judgement, judge_futility, record_futility_judgement,
)
from daytrade_bot.sp11_stage2_record import STAGE2_SHARPE_BASIS  # noqa: E402
from daytrade_bot.sp13_stage2_gate import Stage2GateResult  # noqa: E402
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402
from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_1, STAGE_2, STAGE_FUTILITY,
    TrialLedger, compute_evaluator_hash,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
OTHER = "e" * 64
ATTRS = dict(strategy_family="orb", candidate_id="CAND1-E0", exit_variant="E0")

_SEQ = itertools.count()


def _trade(d: date, net, entry=1000, qty=100):
    # test_sp6_futility と同じ合成トレード (entry_time をずらして別トレードにする)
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


def _monthly(n, y=2025, m=1):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        d = date(y + dy, mm + 1, 1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


def _uniform(net, net2, per_day=20, step=1):
    # SP-14 ① 追随: 既定 (step=1) は日ごとに損益を net+k とずらし、1.5 系列の
    # 標準偏差を 0 にしない (定数系列は新設の事前遮断で止まるため)。
    # step=0 は全日同額の定数系列 (標準偏差0) を作る
    days = _monthly(12)
    return (days, [_trade(d, net + step * k) for k, d in enumerate(days)
                   for _ in range(per_day)],
            [_trade(d, net2) for d in days for _ in range(per_day)])


# SP-13 L3 追随: 配線後の Stage 2 行は gate_codes 付き4キー形式
_STAGE2_DETAIL = {"validation_codes": ["validation_ok"],
                  "sharpe_basis": STAGE2_SHARPE_BASIS, "sharpe_observations": 12,
                  "gate_codes": ["stage2_gate_ok"]}


class _Spies:
    """run_futility_from_days / run_stage2 / record_stage2_result の差し替え。

    呼び出し順と引数、および各呼び出し時に台帳の transaction 区間が保持
    されていたか (held) を記録する。record は既定では台帳へ書かずに識別用の
    dict を返す (既存の配線テストを邪魔しない)。write_stage2=True なら実台帳へ
    有効な detail 付き Stage 2 行を1回 ledger.record で書き、その戻り値を返す
    (sp11 本体の照合・Sharpe 計算は通さない。そこは test_sp11_stage2_record)。

    SP-13 L3: evaluate_stage2_gates も差し替える (gates)。既存テストの
    events／held の並びを変えないよう、ゲート計算の呼び出しは gate_calls と
    gate_held に別に控え、既定では全合格の Stage2GateResult を返す
    (record_stage2_gate_runs は実物のまま +0 行を実台帳へ書く)。配線の
    順序・区間・例外は test_sp13_l3_wiring で検証する。
    """

    def __init__(self, led, judgements, stage2_effects=(), record_effects=(),
                 write_stage2=False, gate_effects=()):
        self.led = led
        self.judgements = list(judgements)
        self.stage2_effects = list(stage2_effects)
        self.record_effects = list(record_effects)
        self.gate_effects = list(gate_effects)
        self.write_stage2 = write_stage2
        self.events = []
        self.held = []
        self.stage2_returned = []
        self.record_calls = []
        self.record_returned = []
        self.gate_calls = []
        self.gate_held = []
        self.gate_returned = []

    def gates(self, days, **kw):
        self.gate_held.append(self.led._held_transaction_file())
        self.gate_calls.append((days, kw))
        effect = (self.gate_effects.pop(0) if self.gate_effects
                  else Stage2GateResult(("stage2_gate_ok",)))
        if isinstance(effect, BaseException):
            raise effect
        self.gate_returned.append(effect)
        return effect

    def _mark(self, name):
        # 呼び出し時点で現スレッドが保持する transaction 区間のファイル (無ければ None)
        self.held.append((name, self.led._held_transaction_file()))

    def futility(self, days, **kw):
        self._mark("futility")
        self.events.append(("futility", days, kw, None))
        return self.judgements.pop(0)

    def stage2(self, days, **kw):
        self._mark("stage2")
        # Stage 2 開始時点の台帳状態を控える (記録→確認→Stage 2 の順序検査用)
        state = self.led.trial_states(D)
        self.events.append(("stage2", days, kw, state))
        effect = self.stage2_effects.pop(0) if self.stage2_effects else object()
        if isinstance(effect, BaseException):
            raise effect
        self.stage2_returned.append(effect)
        return effect

    def record(self, ledger, report, days, **kw):
        self._mark("record")
        self.events.append(("record", days, kw, None))
        self.record_calls.append((ledger, report, days, kw))
        effect = self.record_effects.pop(0) if self.record_effects else None
        if isinstance(effect, BaseException):
            raise effect
        if self.write_stage2:
            row_kw = {k: v for k, v in kw.items()
                      if k not in ("capital_c2", "gate_result")}
            detail = dict(_STAGE2_DETAIL,
                          gate_codes=list(kw["gate_result"].gate_codes))
            out = ledger.record("candidate_eval", stage=STAGE_2,
                                outcome=OUTCOME_COMPLETED, is_sharpe="0.500000",
                                return_series=None,
                                stage2_detail=detail, **row_kw)
        else:
            out = {"spy_stage2_record": len(self.record_returned)}
        self.record_returned.append(out)
        return out

    def names(self):
        return [e[0] for e in self.events]


class GateCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.EH = sp10.compute_stage2_evaluator_hash()
        cls.reject_j = judge_futility(_monthly(12), [], [], CAP)
        cls.cont_j = judge_futility(*_uniform(100, 1), CAP)
        cls.cont_j2 = judge_futility(*_uniform(200, 1), CAP)
        # SP-14 ①: futility は継続だが 1.5 系列が定数 (標準偏差0) の判定
        cls.const_j = judge_futility(*_uniform(100, 1, step=0), CAP)
        assert cls.reject_j.decision == DECISION_REJECT
        assert cls.cont_j.decision == DECISION_CONTINUE_TO_STAGE2
        assert cls.cont_j2.decision == DECISION_CONTINUE_TO_STAGE2
        assert cls.const_j.decision == DECISION_CONTINUE_TO_STAGE2
        assert cls.cont_j.return_series != cls.cont_j2.return_series
        assert len(set(cls.cont_j.return_series)) > 1
        assert len(set(cls.cont_j2.return_series)) > 1
        assert len(set(cls.const_j.return_series)) == 1

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)
        self.days = [DayInput(trading_date=d, bars_by_code={}, prev_closes={})
                     for d in _monthly(20)]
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

    def text(self):
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""

    def key(self, rule, **over):
        k = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
                 evaluator_hash=self.EH, rule_spec_hash=rule, **ATTRS)
        k.update(over)
        return k

    def rec(self, j, rule):
        return record_futility_judgement(self.led, j, **self.key(rule))

    def raw(self, rule, stage, outcome, rs=None, detail=None):
        return self.led.record("candidate_eval", stage=stage, outcome=outcome,
                               return_series=rs, futility_detail=detail,
                               **self.key(rule))

    def gate(self, rule, **over):
        return sp10.require_futility_gate(self.led, **self.key(rule, **over))

    def call(self, spies, rule="r1", patch_futility=True, spy_gate=False,
             **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS, expected_evaluator_hash=self.EH,
                  rule_spec_hash=rule, orb_params=self.orb, cost_cfg=self.cost,
                  math_cfg=self.math, locked=self.locked,
                  engine_cfg=self.engine, **ATTRS)
        kw.update(over)
        real_gate = sp10.require_futility_gate

        def gate_spy(ledger, **gkw):
            # 実ゲートへ委ねつつ、呼び出し順・引数・その時点の台帳状態・区間保持を控える
            spies._mark("gate")
            spies.events.append(("gate", ledger, gkw, self.led.trial_states(D)))
            return real_gate(ledger, **gkw)

        with contextlib.ExitStack() as stack:
            stack.enter_context(
                mock.patch.object(sp10, "run_stage2", spies.stage2))
            stack.enter_context(
                mock.patch.object(sp10, "record_stage2_result", spies.record))
            stack.enter_context(
                mock.patch.object(sp10, "evaluate_stage2_gates", spies.gates))
            if spy_gate:
                stack.enter_context(
                    mock.patch.object(sp10, "require_futility_gate", gate_spy))
            if patch_futility:
                stack.enter_context(mock.patch.object(
                    sp10, "run_futility_from_days", spies.futility))
            return sp10.run_stage2_with_futility_gate(self.days, **kw)

    def stage2_rows(self):
        return [r for r in self.led._records()
                if r.get("kind") == "candidate_eval" and r.get("stage") == STAGE_2]


# ---------------------------------------------------------------- require_futility_gate

class TestRequireFutilityGate(GateCase):
    def test_continue_record_passes(self):
        # 退行: 正しい Stage 1.5 継続記録 (detail・digest・属性・系列長が揃う) までゲートが拒否すると赤
        self.rec(self.cont_j, "r1")
        st = self.gate("r1")
        self.assertEqual(st["stage_outcomes"], {"1.5": OUTCOME_COMPLETED})
        self.assertEqual(st["futility_detail"],
                         futility_detail_from_judgement(self.cont_j))

    def test_no_trial_record_refused(self):
        # 退行: 試行記録が無い (空台帳、または config_snapshot だけの) 試行でゲートを通すと赤 (Loop1 限界の解消)
        with self.assertRaises(ValueError):
            self.gate("r1")
        self.led.record("config_snapshot", dataset_digest=D,
                        aux_dataset_digest=AUX, rolls_digest=ROLLS,
                        evaluator_hash=self.EH, rule_spec_hash="r1",
                        config_snapshot={"resolved_config": {}, "config_hash": "x"})
        with self.assertRaises(ValueError):
            self.gate("r1")

    def test_futility_not_completed_refused(self):
        # 退行: 1.5 rejected、または Stage 1 だけで 1.5 未記録の試行をゲートが通すと赤
        self.rec(self.reject_j, "r_rej")
        self.raw("r_s1", STAGE_1, OUTCOME_COMPLETED)
        for rule in ("r_rej", "r_s1"):
            with self.subTest(rule), self.assertRaises(ValueError):
                self.gate(rule)

    def test_legacy_row_without_detail_refused(self):
        # 退行: detail の無い旧形式の 1.5 completed 行をゲートが通すと赤
        self.raw("r1", STAGE_FUTILITY, OUTCOME_COMPLETED,
                 rs=list(self.cont_j.return_series))
        with self.assertRaises(ValueError):
            self.gate("r1")

    def test_detail_not_supporting_continue_refused(self):
        # 退行: detail を再判定せず outcome=completed だけを信じる (棄却 detail・定数改竄 detail を通す) と赤
        reject_detail = futility_detail_from_judgement(self.reject_j)
        self.raw("r_flip", STAGE_FUTILITY, OUTCOME_COMPLETED,
                 rs=list(self.reject_j.return_series), detail=reject_detail)
        tampered = dict(futility_detail_from_judgement(self.cont_j), seed=1)
        self.raw("r_tamper", STAGE_FUTILITY, OUTCOME_COMPLETED,
                 rs=list(self.cont_j.return_series), detail=tampered)
        for rule in ("r_flip", "r_tamper"):
            with self.subTest(rule), self.assertRaises(ValueError):
                self.gate(rule)

    def test_final_stage_beyond_futility_refused(self):
        # 退行: Stage 2 記録済み (final_stage が 1.5 でない) 試行で再びゲートを通すと赤
        self.rec(self.cont_j, "r1")
        self.raw("r1", STAGE_2, OUTCOME_COMPLETED)
        with self.assertRaises(ValueError):
            self.gate("r1")

    def test_digest_mismatch_refused(self):
        # 退行: aux／rolls のどちらかが記録と違うのにゲートが通る (digest 照合の省略・片側だけの照合) と赤
        self.rec(self.cont_j, "r1")
        for name, over in (("aux", dict(aux_dataset_digest=OTHER)),
                           ("rolls", dict(rolls_digest=OTHER))):
            with self.subTest(name), self.assertRaises(ValueError):
                self.gate("r1", **over)

    def test_attribute_mismatch_refused(self):
        # 退行: strategy_family／candidate_id／exit_variant の不一致 (None による照合省略を含む) でゲートが通ると赤
        self.rec(self.cont_j, "r1")
        for over in (dict(strategy_family="other"), dict(candidate_id="CAND2"),
                     dict(candidate_id=None), dict(exit_variant="E1"),
                     dict(exit_variant=None)):
            with self.subTest(over), self.assertRaises(ValueError):
                self.gate("r1", **over)

    def test_return_series_length_mismatch_refused(self):
        # 退行: detail の days と台帳 return_series の長さ不一致 (欠落を含む) をゲートが通すと赤 (Loop2 限界の解消)
        detail = futility_detail_from_judgement(self.cont_j)
        self.raw("r_short", STAGE_FUTILITY, OUTCOME_COMPLETED,
                 rs=list(self.cont_j.return_series)[:-1], detail=detail)
        self.raw("r_none", STAGE_FUTILITY, OUTCOME_COMPLETED, detail=detail)
        for rule in ("r_short", "r_none"):
            with self.subTest(rule), self.assertRaises(ValueError):
                self.gate(rule)

    def test_gate_is_read_only(self):
        # 退行: ゲート確認が台帳へ書き込む (通過時・拒否時とも) と赤
        self.rec(self.cont_j, "r1")
        before = self.text()
        self.gate("r1")
        with self.assertRaises(ValueError):
            self.gate("r1", aux_dataset_digest=OTHER)
        self.assertEqual(self.text(), before)


# ---------------------------------------------------------------- run_stage2_with_futility_gate

class TestWrapperFlow(GateCase):
    def test_continue_records_then_gates_then_stage2_with_same_objects(self):
        # 退行: futility→記録→Stage 2→Stage 2 記録の順序が崩れる、記録前に Stage 2 を呼ぶ、futility と Stage 2 で違う引数オブジェクトを渡すと赤
        spies = _Spies(self.led, [self.cont_j])
        res = self.call(spies)
        self.assertEqual(spies.names(), ["futility", "stage2", "record"])
        for _, days, kw, _ in spies.events[:2]:
            self.assertIs(days, self.days)
            self.assertEqual(set(kw), {"orb_params", "cost_cfg", "math_cfg",
                                       "locked", "engine_cfg"})
            self.assertIs(kw["orb_params"], self.orb)
            self.assertIs(kw["cost_cfg"], self.cost)
            self.assertIs(kw["math_cfg"], self.math)
            self.assertIs(kw["locked"], self.locked)
            self.assertIs(kw["engine_cfg"], self.engine)
        state_at_stage2 = spies.events[1][3]
        self.assertEqual([s["stage_outcomes"] for s in state_at_stage2],
                         [{"1.5": OUTCOME_COMPLETED}])
        self.assertIs(res.stage2, spies.stage2_returned[0])
        self.assertEqual((res.decision, res.reasons),
                         (DECISION_CONTINUE_TO_STAGE2, ()))
        self.assertEqual((res.futility_record["stage"],
                          res.futility_record["evaluator_hash"],
                          res.futility_record["counted"]),
                         (STAGE_FUTILITY, self.EH, True))

    def test_reject_skips_stage2_and_keeps_detail(self):
        # 退行: 棄却でも gate・Stage 2・Stage 2 記録を呼ぶ、stage2／stage2_record に値を入れる、棄却の detail を台帳に残さないと赤
        spies = _Spies(self.led, [self.reject_j])
        res = self.call(spies, spy_gate=True)
        self.assertEqual(spies.names(), ["futility"])
        self.assertIsNone(res.stage2)
        self.assertIsNone(res.stage2_record)
        self.assertEqual(self.stage2_rows(), [])
        self.assertEqual((res.decision, res.reasons),
                         (DECISION_REJECT, self.reject_j.reasons))
        st = self.led.trial_states(D)[0]
        self.assertEqual(st["stage_outcomes"], {"1.5": OUTCOME_REJECTED})
        self.assertEqual(st["futility_detail"],
                         futility_detail_from_judgement(self.reject_j))

    def test_evaluator_hash_mismatch_stops_before_futility(self):
        # 退行: expected_evaluator_hash の照合を省く／リプレイ後に照合すると赤
        spies = _Spies(self.led, [self.cont_j])
        with self.assertRaises(ValueError):
            self.call(spies, expected_evaluator_hash="0" * 64)
        self.assertEqual(spies.names(), [])
        self.assertEqual(self.text(), "")

    def test_precheck_stops_rejected_or_stage2_trials_before_futility(self):
        # 退行: Stage1/1.5 で棄却済み、または Stage 2 記録済みの試行で futility を再実行し Stage 2 へ進めると赤
        self.raw("r_s1rej", STAGE_1, OUTCOME_REJECTED)
        self.rec(self.reject_j, "r_15rej")
        self.rec(self.cont_j, "r_s2")
        self.raw("r_s2", STAGE_2, OUTCOME_COMPLETED)
        for rule in ("r_s1rej", "r_15rej", "r_s2"):
            spies = _Spies(self.led, [self.cont_j])
            with self.subTest(rule):
                before = self.text()
                with self.assertRaises(ValueError):
                    self.call(spies, rule=rule)
                self.assertEqual(spies.names(), [])
                self.assertEqual(self.text(), before)

    def test_precheck_stops_digest_mismatch_before_futility(self):
        # 退行: 既存試行と aux／rolls が違う再実行を事前確認で止めずリプレイへ進むと赤
        self.rec(self.cont_j, "r1")
        for name, over in (("aux", dict(aux_dataset_digest=OTHER)),
                           ("rolls", dict(rolls_digest=OTHER))):
            spies = _Spies(self.led, [self.cont_j])
            with self.subTest(name):
                with self.assertRaises(ValueError):
                    self.call(spies, **over)
                self.assertEqual(spies.names(), [])

    def test_attribute_mismatch_never_reaches_stage2(self):
        # 退行: 既存試行と candidate_id／exit_variant／strategy_family が違う実行で Stage 2 を回すと赤
        self.rec(self.cont_j, "r1")
        for over in (dict(candidate_id="CAND2"), dict(exit_variant="E1"),
                     dict(strategy_family="other")):
            spies = _Spies(self.led, [self.cont_j])
            with self.subTest(over):
                with self.assertRaises(ValueError):
                    self.call(spies, **over)
                self.assertNotIn("stage2", spies.names())

    def test_corrupt_existing_futility_rows_never_reach_stage2(self):
        # 退行: detail なし旧行・系列長不一致・系列欠落の既存 1.5 行があるのに Stage 2 を回すと赤
        detail = futility_detail_from_judgement(self.cont_j)
        series = list(self.cont_j.return_series)
        self.raw("r_nodetail", STAGE_FUTILITY, OUTCOME_COMPLETED, rs=series)
        self.raw("r_short", STAGE_FUTILITY, OUTCOME_COMPLETED,
                 rs=series[:-1], detail=detail)
        self.raw("r_none", STAGE_FUTILITY, OUTCOME_COMPLETED, detail=detail)
        for rule in ("r_nodetail", "r_short", "r_none"):
            spies = _Spies(self.led, [self.cont_j])
            with self.subTest(rule):
                with self.assertRaises(ValueError):
                    self.call(spies, rule=rule)
                self.assertNotIn("stage2", spies.names())

    def test_record_oserror_stops_stage2(self):
        # 退行: 台帳記録の失敗 (OSError) を握りつぶして Stage 2 を回すと赤
        spies = _Spies(self.led, [self.cont_j])
        with mock.patch.object(self.led, "record", side_effect=OSError("disk")):
            with self.assertRaises(OSError):
                self.call(spies)
        self.assertEqual(spies.names(), ["futility"])
        self.assertEqual(self.text(), "")

    def test_gate_rechecked_after_record_and_before_stage2(self):
        # 退行: 継続経路の順序 futility→gate→Stage 2→Stage 2 記録が崩れる (gate を消す・記録前や Stage 2 後へ動かす、記録を Stage 2 前へ動かす)、gate を別の台帳・キー・属性で呼ぶと赤
        spies = _Spies(self.led, [self.cont_j])
        self.call(spies, spy_gate=True)
        self.assertEqual(spies.names(), ["futility", "gate", "stage2", "record"])
        _, gate_ledger, gate_kw, state_at_gate = spies.events[1]
        self.assertIs(gate_ledger, self.led)
        self.assertEqual(gate_kw, self.key("r1"))
        self.assertEqual([s["stage_outcomes"] for s in state_at_gate],
                         [{"1.5": OUTCOME_COMPLETED}])

    def test_gate_stage2_record_run_inside_one_transaction(self):
        # 退行: gate・Stage 2・Stage 2 記録のどれかを ledger.transaction() 区間の外で呼ぶ、区間を分割する (別区間で呼ぶ)、または区間終了後もロック保持が残ると赤
        spies = _Spies(self.led, [self.cont_j])
        self.call(spies, spy_gate=True)
        held = dict(spies.held)
        self.assertEqual([n for n, _ in spies.held],
                         ["futility", "gate", "stage2", "record"])
        # futility の記録は区間外でもよい (ここでは固定しない)
        for name in ("gate", "stage2", "record"):
            with self.subTest(name):
                self.assertIsNotNone(held[name])
        self.assertIs(held["stage2"], held["gate"])
        self.assertIs(held["record"], held["gate"])
        self.assertIsNone(self.led._held_transaction_file())

    def test_record_called_once_with_exact_arguments(self):
        # 退行: Stage 2 記録を呼ばない・2回呼ぶ、別の台帳・report・days・capital_c2 (math_cfg 以外)・digest・evaluator_hash・rule・属性を渡す、戻り値を stage2_record に入れない／作り直すと赤
        spies = _Spies(self.led, [self.cont_j])
        res = self.call(spies)
        self.assertEqual(len(spies.record_calls), 1)
        ledger, report, days, kw = spies.record_calls[0]
        self.assertIs(ledger, self.led)
        self.assertIs(report, spies.stage2_returned[0])
        self.assertIs(report, res.stage2)
        self.assertIs(days, self.days)
        # SP-13 L3 追随: 同じ回のゲート計算結果 (オブジェクト同一) を gate_result で渡す
        self.assertEqual(len(spies.gate_returned), 1)
        self.assertEqual(kw, dict(capital_c2=CAP,
                                  gate_result=spies.gate_returned[0],
                                  **self.key("r1")))
        self.assertIs(kw["gate_result"], spies.gate_returned[0])
        self.assertIs(kw["capital_c2"], self.math.capital_c2)
        self.assertEqual(kw["evaluator_hash"], sp10.compute_stage2_evaluator_hash())
        self.assertIs(res.stage2_record, spies.record_returned[0])

    def test_record_failure_propagates_unwrapped_without_result(self):
        # 退行: Stage 2 記録の例外 (OSError／ValueError) を握りつぶす・別例外に包む・Stage 2 結果を返す、または例外後も区間のロックが残ると赤
        for exc in (OSError("disk"), ValueError("ledger conflict")):
            spies = _Spies(self.led, [self.cont_j], record_effects=[exc])
            with self.subTest(type(exc).__name__):
                with self.assertRaises(type(exc)) as cm:
                    self.call(spies)
                self.assertIs(cm.exception, exc)
                self.assertEqual(spies.names(), ["futility", "stage2", "record"])
                self.assertEqual(self.stage2_rows(), [])
                self.assertIsNone(self.led._held_transaction_file())

    def test_stage2_exception_skips_record(self):
        # 退行: Stage 2 が例外でも Stage 2 記録を呼ぶ (例外を握りつぶして記録へ進む) と赤
        spies = _Spies(self.led, [self.cont_j],
                       stage2_effects=[RuntimeError("boom")])
        with self.assertRaises(RuntimeError):
            self.call(spies)
        self.assertEqual(spies.names(), ["futility", "stage2"])
        self.assertEqual(spies.record_calls, [])
        self.assertIsNone(self.led._held_transaction_file())

    def test_resume_after_pre_record_failure_leaves_single_stage2_row(self):
        # 退行: 記録前障害 (Stage 2 例外・記録例外) の後の同引数再開で Stage 2 行が0件／2件になる、失敗時に Stage 2 行が残る、再開時に記録へ届かないと赤
        cases = {
            "stage2_error": (dict(stage2_effects=[RuntimeError("boom")]),
                             RuntimeError,
                             ["futility", "stage2",
                              "futility", "stage2", "record"]),
            "record_error": (dict(record_effects=[OSError("disk")]), OSError,
                             ["futility", "stage2", "record",
                              "futility", "stage2", "record"]),
        }
        for name, (effects, exc_type, expected_names) in cases.items():
            with self.subTest(name):
                self.path = Path(self._td.name) / f"{name}.jsonl"
                self.led = TrialLedger(self.path)
                spies = _Spies(self.led, [self.cont_j, self.cont_j],
                               write_stage2=True, **effects)
                with self.assertRaises(exc_type):
                    self.call(spies)
                self.assertEqual(self.stage2_rows(), [])
                self.assertEqual(self.led.trial_states(D)[0]["final_stage"],
                                 STAGE_FUTILITY)
                res = self.call(spies)
                self.assertEqual(spies.names(), expected_names)
                rows = self.stage2_rows()
                self.assertEqual(len(rows), 1)
                self.assertEqual(res.stage2_record, rows[0])
                self.assertIs(res.stage2_record, spies.record_returned[-1])
                st = self.led.trial_states(D)[0]
                self.assertEqual(st["stage_outcomes"],
                                 {"1.5": OUTCOME_COMPLETED,
                                  "2": OUTCOME_COMPLETED})
                self.assertEqual(st["stage2_detail"], _STAGE2_DETAIL)
                self.assertEqual(self.led.summary(D)["n_is"], 1)

    def test_rerun_after_stage2_record_stops_at_precheck(self):
        # 退行: Stage 2 記録済み試行の再呼び出しが事前確認で止まらず futility・gate・Stage 2・記録へ進む、または台帳へ追記すると赤
        spies = _Spies(self.led, [self.cont_j, self.cont_j], write_stage2=True)
        self.call(spies)
        self.assertEqual(len(self.stage2_rows()), 1)
        before = self.text()
        n_events = len(spies.events)
        with self.assertRaises(ValueError):
            self.call(spies, spy_gate=True)
        self.assertEqual(len(spies.events), n_events)
        self.assertEqual(self.text(), before)

    def test_gate_refusal_after_record_stops_stage2(self):
        # 退行: 記録後の台帳読み直しゲートを省き、判定 (decision) だけを信じて detail の無い 1.5 行のまま Stage 2・Stage 2 記録を呼ぶ、または拒否後も区間のロックが残ると赤
        spies = _Spies(self.led, [self.cont_j])

        def record_without_detail(ledger, judgement, **kw):
            # 旧形式相当: detail を付けずに 1.5 completed 行だけを残す
            return ledger.record("candidate_eval", stage=STAGE_FUTILITY,
                                 outcome=OUTCOME_COMPLETED,
                                 return_series=list(judgement.return_series),
                                 **kw)

        with mock.patch.object(sp10, "record_futility_judgement",
                               record_without_detail):
            with self.assertRaises(ValueError):
                self.call(spies, spy_gate=True)
        self.assertEqual(spies.names(), ["futility", "gate"])
        self.assertEqual(spies.record_calls, [])
        self.assertIsNone(self.led._held_transaction_file())
        st = self.led.trial_states(D)[0]
        self.assertEqual(st["stage_outcomes"], {"1.5": OUTCOME_COMPLETED})
        self.assertIsNone(st["futility_detail"])

    def test_config_snapshot_only_with_other_digest_never_reaches_stage2(self):
        # 退行: config_snapshot だけが別 aux digest で記録済みの試行キーで、digest 拘束を素通りして 1.5 を記録し Stage 2 を回すと赤
        self.led.record("config_snapshot", dataset_digest=D,
                        aux_dataset_digest=OTHER, rolls_digest=ROLLS,
                        evaluator_hash=self.EH, rule_spec_hash="r1",
                        config_snapshot={"resolved_config": {}, "config_hash": "x"})
        before = self.text()
        spies = _Spies(self.led, [self.cont_j])
        with self.assertRaises(ValueError):
            self.call(spies)
        self.assertNotIn("stage2", spies.names())
        self.assertEqual(self.text(), before)

    def test_rerun_after_stage2_failure_is_idempotent(self):
        # 退行: Stage 2 失敗後の再呼び出しで futility を飛ばす、再計上して K を増やす、同一内容の再記録を拒否する、失敗した回で Stage 2 記録を呼ぶと赤
        spies = _Spies(self.led, [self.cont_j, self.cont_j],
                       stage2_effects=[RuntimeError("boom")])
        with self.assertRaises(RuntimeError):
            self.call(spies)
        res = self.call(spies)
        self.assertEqual(spies.names(),
                         ["futility", "stage2", "futility", "stage2", "record"])
        self.assertFalse(res.futility_record["counted"])
        self.assertIsNotNone(res.stage2)
        self.assertEqual(self.led.summary(D)["n_is"], 1)

    def test_conflicting_rerun_refused_before_stage2(self):
        # 退行: 中身の違う futility 再実行を上書き・追記して Stage 2・Stage 2 記録を再度呼ぶと赤
        spies = _Spies(self.led, [self.cont_j, self.cont_j2])
        self.call(spies)
        before = self.text()
        with self.assertRaises(ValueError):
            self.call(spies)
        self.assertEqual(spies.names(),
                         ["futility", "stage2", "record", "futility"])
        self.assertEqual(self.text(), before)

    def test_non_unit_cost_multiplier_refused_by_real_futility(self):
        # 退行: ラッパーが cost_cfg を sp6 へ渡さない／倍率1以外の拒否を迂回して記録・Stage 2 へ進むと赤
        spies = _Spies(self.led, [])
        with self.assertRaises(ValueError):
            self.call(spies, patch_futility=False,
                      cost_cfg=CostConfig(cost_multiplier=Decimal("2")))
        self.assertEqual(spies.names(), [])
        self.assertEqual(self.text(), "")

    def test_non_sequence_days_refused(self):
        # 退行: ジェネレータ等の days を受けて futility で消費し、Stage 2 に空の入力を渡しうると赤
        spies = _Spies(self.led, [self.cont_j])
        self.days = iter(self.days)
        with self.assertRaises(ValueError):
            self.call(spies)
        self.assertEqual(spies.names(), [])


class TestStage2SharpePrecheck(GateCase):
    """SP-14 ①: 1.5 系列で Stage 2 Sharpe が定義できない試行の事前遮断。"""

    def futility_rows(self):
        return [r for r in self.led._records()
                if r.get("kind") == "candidate_eval"
                and r.get("stage") == STAGE_FUTILITY]

    def test_constant_series_first_run_stops_before_gates(self):
        # 退行: futility 継続でも 1.5 系列が定数 (標準偏差0) のまま通過ゲート・+0 行・require_futility_gate・Stage 2・Stage 2 記録へ進む、futility 行以外を書く、ロックを残すと赤
        spies = _Spies(self.led, [self.const_j])
        with mock.patch.object(sp10, "record_stage2_gate_runs") as gate_runs:
            with self.assertRaises(ValueError):
                self.call(spies, spy_gate=True)
        self.assertEqual(spies.names(), ["futility"])
        self.assertEqual(spies.gate_calls, [])
        self.assertEqual(gate_runs.call_count, 0)
        self.assertEqual(spies.stage2_returned, [])
        self.assertEqual(spies.record_calls, [])
        rows = self.led._records()
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.futility_rows(), rows)
        self.assertEqual(rows[0]["outcome"], OUTCOME_COMPLETED)
        self.assertIs(rows[0]["counted"], True)
        self.assertEqual(self.stage2_rows(), [])
        self.assertIsNone(self.led._held_transaction_file())

    def test_constant_series_resume_stops_before_futility(self):
        # 退行: 定数系列で止まった試行の同引数再開が事前確認で止まらず futility を再計算・再記録する (重複行を足す)、ゲート・Stage 2 へ進む、台帳を変えると赤
        with self.assertRaises(ValueError):
            self.call(_Spies(self.led, [self.const_j]))
        before = self.text()
        spies = _Spies(self.led, [self.const_j])
        with mock.patch.object(sp10, "record_stage2_gate_runs") as gate_runs:
            with self.assertRaises(ValueError):
                self.call(spies, spy_gate=True)
        self.assertEqual(spies.names(), [])
        self.assertEqual(spies.gate_calls, [])
        self.assertEqual(gate_runs.call_count, 0)
        self.assertEqual(spies.record_calls, [])
        self.assertEqual(self.text(), before)
        self.assertEqual(len(self.futility_rows()), 1)

    def test_check_uses_ledger_series_not_judgement(self):
        # 退行: 事前遮断が台帳を読み直さず手元の判定 (ばらつきのある系列) だけを見て、台帳に記録された定数系列のまま通過ゲート・Stage 2 へ進むと赤
        spies = _Spies(self.led, [self.cont_j])
        const = self.const_j

        def record_constant(ledger, judgement, **kw):
            # 判定は継続のまま、台帳には定数系列の 1.5 行を残す
            return record_futility_judgement(ledger, const, **kw)

        with mock.patch.object(sp10, "record_futility_judgement",
                               record_constant):
            with self.assertRaises(ValueError):
                self.call(spies, spy_gate=True)
        self.assertEqual(spies.names(), ["futility"])
        self.assertEqual(spies.gate_calls, [])
        self.assertEqual(self.stage2_rows(), [])

    def test_varying_series_still_reaches_gates(self):
        # 退行: 事前遮断がばらつきのある正常な 1.5 系列まで止め、通過ゲート・Stage 2・記録へ進めなくなると赤
        spies = _Spies(self.led, [self.cont_j])
        res = self.call(spies)
        self.assertEqual(len(spies.gate_calls), 1)
        self.assertEqual(spies.names(), ["futility", "stage2", "record"])
        self.assertIs(res.stage2_record, spies.record_returned[0])


class TestPublicSurface(unittest.TestCase):
    def test_signatures_have_no_defaults_or_overrides(self):
        # 退行: キーワード引数に既定値を付ける (属性・engine_cfg の省略を許す)、閾値・シード・層・倍率の上書き口を足すと赤
        P = inspect.Parameter
        cases = {
            sp10.run_stage2_with_futility_gate: (
                "days", ["ledger", "dataset_digest", "aux_dataset_digest",
                         "rolls_digest", "expected_evaluator_hash",
                         "rule_spec_hash", "strategy_family", "candidate_id",
                         "exit_variant", "orb_params", "cost_cfg", "math_cfg",
                         "locked", "engine_cfg"]),
            sp10.require_futility_gate: (
                "ledger", ["dataset_digest", "aux_dataset_digest",
                           "rolls_digest", "evaluator_hash", "rule_spec_hash",
                           "strategy_family", "candidate_id", "exit_variant"]),
        }
        for fn, (first, kwonly) in cases.items():
            params = list(inspect.signature(fn).parameters.values())
            self.assertEqual([p.name for p in params], [first] + kwonly)
            self.assertEqual([p.kind for p in params],
                             [P.POSITIONAL_OR_KEYWORD] + [P.KEYWORD_ONLY] * len(kwonly))
            for p in params:
                self.assertIs(p.default, P.empty, p.name)

    def test_result_fields_fixed_and_frozen(self):
        # 退行: 結果型に合格／pass 系の欄を足す、欄が変わる (stage2_record の欠落・改名を含む)、frozen でなくなると赤
        names = [f.name for f in dataclasses.fields(sp10.FutilityGatedStage2Result)]
        self.assertEqual(names, ["futility_record", "decision", "reasons",
                                 "stage2", "stage2_record"])
        res = sp10.FutilityGatedStage2Result({}, DECISION_REJECT, (), None, None)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            res.stage2 = object()


# ---------------------------------------------------------------- evaluator 閉包

# SP-13 L3 追随: sp10／sp11 が sp13_stage2_gate を import するため、sp13 と
# その import 先のうち未収載の cost_stress が閉包に加わる (27 -> 29)
# UCAP-2 SP-13配線追随: sp13 が ucap2_v1_control (母集合ラッパー) を import
# するため、その推移先 ucap2_mother_set とあわせて閉包に加わる (29 -> 31)
# SP-19 N5 追随: sp10 が NONORB 拒否のため nonorb_preregistry (標準ライブラリ
# のみ import) を import し、閉包に加わる (31 -> 32)
# SP-16 P1 追随: sp10 が NATR 拒否のため natr_filter (import 先は収載済み) を
# import し、閉包に加わる (32 -> 33)
EXPECTED_CLOSURE = tuple(sorted(f"daytrade_bot/{n}" for n in (
    "backtester.py", "blacklist.py", "config.py", "corporate_action.py",
    "cost_stress.py",
    "data_pipeline.py", "ein4_digest_gate.py", "g1_runner.py", "heat_audit.py",
    "join_guard.py", "natr_filter.py", "nonorb_preregistry.py",
    "portfolio_heat.py", "price_limit_guard.py",
    "price_series.py", "range_window.py", "replay.py", "sector33.py",
    "sector_cluster.py", "sp10_stage2_gate.py", "sp11_stage2_record.py",
    "sp13_stage2_gate.py",
    "sp3_stationary_bootstrap.py",
    "sp4_control_excess.py", "sp6_futility.py", "stage_diagnostics.py",
    "strategy_orb.py", "subuniverse_selector.py", "trial_ledger.py",
    "ucap2_mother_set.py", "ucap2_v1_control.py",
    "universe.py", "v1_control.py",
)))


class TestEvaluatorClosure(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.pkg = Path(self._td.name) / "daytrade_bot"
        self.pkg.mkdir()
        for rel in sp10.evaluator_source_files():
            shutil.copyfile(ROOT / "src" / rel, self.pkg / Path(rel).name)

    def tearDown(self):
        self._td.cleanup()

    def append(self, name, text):
        p = self.pkg / name
        p.write_text(p.read_text(encoding="utf-8") + text, encoding="utf-8")

    def test_closure_snapshot_includes_sp3_sp6_and_sp11(self):
        # 退行: 閉包の追跡漏れ (推移的 import・sp3/sp6/sp11 記録関数・sp13 通過ゲートとその import 先 cost_stress・UCAP-2 母集合ラッパー2ファイル・SP-19 N5 の nonorb_preregistry・SP-16 P1 の natr_filter の欠落)、余計なファイルの混入、並びの非決定性、件数 (33) の変化で赤
        files = sp10.evaluator_source_files()
        self.assertIn("daytrade_bot/sp3_stationary_bootstrap.py", files)
        self.assertIn("daytrade_bot/sp6_futility.py", files)
        self.assertIn("daytrade_bot/sp11_stage2_record.py", files)
        self.assertIn("daytrade_bot/sp13_stage2_gate.py", files)
        self.assertIn("daytrade_bot/cost_stress.py", files)
        self.assertIn("daytrade_bot/ucap2_v1_control.py", files)
        self.assertIn("daytrade_bot/ucap2_mother_set.py", files)
        self.assertEqual(len(files), 33)
        self.assertEqual(files, EXPECTED_CLOSURE)

    def test_hash_covers_paths_and_bodies_of_closure_only(self):
        # 退行: ハッシュに相対パスを入れない／順序が変わる／閉包内ソース (sp3・sp6・sp11・sp13) の変更で変わらない／閉包外ファイルで変わると赤
        real = sp10.compute_stage2_evaluator_hash()
        texts = []
        for rel in EXPECTED_CLOSURE:
            texts += [rel, (ROOT / "src" / rel).read_text(encoding="utf-8")]
        self.assertEqual(real, compute_evaluator_hash(texts))
        self.assertEqual(sp10._closure_hash(self.pkg), real)
        (self.pkg / "unrelated_module.py").write_text("X = 1\n", encoding="utf-8")
        self.assertEqual(sp10._closure_hash(self.pkg), real)
        for name in ("sp3_stationary_bootstrap.py", "sp6_futility.py",
                     "sp11_stage2_record.py", "sp13_stage2_gate.py"):
            original = (self.pkg / name).read_text(encoding="utf-8")
            with self.subTest(name):
                self.append(name, "# changed\n")
                self.assertNotEqual(sp10._closure_hash(self.pkg), real)
            (self.pkg / name).write_text(original, encoding="utf-8")
        self.assertEqual(sp10._closure_hash(self.pkg), real)

    def test_closure_follows_transitive_function_level_import(self):
        # 退行: 閉包が sp10 直下の import しか見ない、または関数内の相対 import を追わないと赤
        (self.pkg / "extra_mod.py").write_text("Y = 1\n", encoding="utf-8")
        self.append("sp3_stationary_bootstrap.py",
                    "\n\ndef _late():\n    from .extra_mod import Y\n    return Y\n")
        files = sp10._import_closure(self.pkg, "sp10_stage2_gate")
        self.assertIn("daytrade_bot/extra_mod.py", files)

    def test_absolute_package_import_refused(self):
        # 退行: 閉包内の絶対 import (daytrade_bot.*) を黙って無視し、追跡漏れのままハッシュを出すと赤
        self.append("v1_control.py", "\nfrom daytrade_bot.config import CostConfig\n")
        with self.assertRaises(ValueError):
            sp10._closure_hash(self.pkg)

    def test_untraceable_import_forms_refused(self):
        # 退行: パッケージ外への相対 import・サブモジュール形式・ast.Import 形式の絶対 import・実在しない相対 import 先を黙って無視し、追跡漏れのままハッシュを出すと赤
        self.assertEqual(sp10._closure_hash(self.pkg),
                         sp10.compute_stage2_evaluator_hash())
        target = self.pkg / "v1_control.py"
        original = target.read_text(encoding="utf-8")
        cases = {
            "relative_beyond_package": "\nfrom ..other_pkg import X\n",
            "submodule": "\nfrom .sub.mod import X\n",
            "ast_import_absolute": "\nimport daytrade_bot.config as cfg\n",
            "missing_module": "\nfrom .no_such_module import X\n",
        }
        for name, text in cases.items():
            with self.subTest(name):
                self.append("v1_control.py", text)
                try:
                    with self.assertRaises(ValueError):
                        sp10._closure_hash(self.pkg)
                finally:
                    target.write_text(original, encoding="utf-8")


# ---------------------------------------------------------------- 参照範囲

def _refs_run_stage2(tree) -> bool:
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "run_stage2":
            return True
        if isinstance(node, ast.Attribute) and node.attr == "run_stage2":
            return True
        if (isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and node.name == "run_stage2"):
            return True
        if isinstance(node, (ast.Import, ast.ImportFrom)) and any(
                "run_stage2" in (a.name, a.asname) for a in node.names):
            return True
        if isinstance(node, ast.Constant) and node.value == "run_stage2":
            return True
    return False


class TestReferenceBoundaries(unittest.TestCase):
    def test_only_sp10_and_definition_reference_run_stage2_in_src(self):
        # 退行: sp10 以外の src モジュールが run_stage2 を import・参照し、futility ゲートを経ない実データ経路ができると赤
        refs = {p.name for p in SRC_PKG.glob("*.py")
                if _refs_run_stage2(ast.parse(p.read_text(encoding="utf-8")))}
        self.assertEqual(refs, {"g1_runner.py", "sp10_stage2_gate.py"})

    def test_desk_forward_test_closure_does_not_reach_sp10(self):
        # 退行: 机上テスト経路が (推移的にでも) sp10 を import し、机上テストから実データ Stage 2 入口へ届くと赤
        files = sp10._import_closure(SRC_PKG, "desk_forward_test")
        self.assertIn("daytrade_bot/desk_forward_test.py", files)
        self.assertNotIn("daytrade_bot/sp10_stage2_gate.py", files)


if __name__ == "__main__":
    unittest.main()
