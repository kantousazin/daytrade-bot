"""SP-17 L2: 集合ゲートランナーの外部トレード差し込み口 (external_trades) のテスト。

合成値・一時台帳のみを使う (data/・実データ・台帳実物は読まない)。作法は
tests/test_sp15_set_runner.py を踏襲する: g1_runner.run_historical_replay だけを
偽物に差し替え、台帳 TrialLedger・ReplayTrade・sp11 の Train Sharpe 式・
sp13.m3_metas_from_replay・cost_stress・sp17_set_inputs・L2 stage2_set_codes は
実物を通す。外部トレード列も ReplayTrade 実物で作り、entry_time は DayInput の
バー (9:00〜9:09) より後 (9:10) にする。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import json
import re
import sys
import tempfile
import unittest
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import natr_filter  # noqa: E402
from daytrade_bot import preregistry  # noqa: E402
from daytrade_bot import range_window_candidates as range_window  # noqa: E402
from daytrade_bot import sp10_stage2_gate as sp10  # noqa: E402
from daytrade_bot import sp11_stage2_record as sp11  # noqa: E402
from daytrade_bot import sp15_set_runner as runner  # noqa: E402
from daytrade_bot import sp17_set_inputs  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, ReplayResult, ReplayTrade,
)
from daytrade_bot.sp15_candidate_classes import candidate_class_table  # noqa: E402
from daytrade_bot.sp15_set_gate import Rg3Inputs  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402
from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_2, STAGE_FUTILITY, TrialLedger,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
BASIS = sp11.STAGE2_SHARPE_BASIS
OK = "stage2_gate_ok"
M3_F = "stage2_m3_cost_gate_failed"
INELIGIBLE = ["sp15_ineligible_stage2"]
TABLE = candidate_class_table()
NATR_ID = next(c for c, e in TABLE.items() if e.classification == "filter_derived")
CAND1_ID = "CAND1-E0"
PARTNER_ID = TABLE[CAND1_ID].overlap_partner_id      # "ORB-E0"
# overlap 相手を持たない nonorb_independent (外部トレード列で計算する候補)
CAND_OTHER_ID = next(c for c, e in TABLE.items()
                     if e.classification == "nonorb_independent"
                     and e.overlap_partner_id is None)


def _monthly(n, y=2025, m=1):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        d = date(y + dy, mm + 1, 1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


DATES = _monthly(20)           # Train 12 / Validation 6 / OOS 2
TRAIN, VAL, OOS = DATES[:12], DATES[12:18], DATES[18:]
IS_DATES = TRAIN + VAL
MATH = G1MathConfig(capital_c2=CAP)
LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                            alpha_stop_p75=Decimal("0.01"),
                            p_max=Decimal("2500"))
COST = CostConfig()


class OosTouched(AssertionError):
    """Locked OOS の DayInput の中身 (trading_date 以外) に触れた。"""


class _Trap(Mapping):
    def __getitem__(self, k):
        raise OosTouched("OOS content touched")

    def __iter__(self):
        raise OosTouched("OOS content touched")

    def __len__(self):
        raise OosTouched("OOS content touched")

    def __contains__(self, k):
        raise OosTouched("OOS content touched")


def _is_day(d):
    bars = [MinuteBar(ts=datetime(d.year, d.month, d.day, 9, m, tzinfo=JST),
                      open=Decimal("1000"), high=Decimal("1005"),
                      low=Decimal("995"), close=Decimal("1000"), volume=1000)
            for m in range(10)]
    return DayInput(trading_date=d, bars_by_code={"AAAA": bars},
                    prev_closes={"AAAA": Decimal("1000")})


def _oos_day(d):
    t = _Trap()
    return DayInput(trading_date=d, bars_by_code=t, prev_closes=t,
                    topix500_codes=t, sector_map=t, rvol_by_code=t,
                    adj_factors=t, ranked_codes=t)


def _days():
    return [_is_day(d) for d in IS_DATES] + [_oos_day(d) for d in OOS]


def _trade(d, exit_, code="AAAA"):
    t0 = datetime(d.year, d.month, d.day, 9, 10, tzinfo=JST)
    entry, exit_ = Decimal("1000"), Decimal(exit_)
    return ReplayTrade(code=code, trading_date=d, qty=100, entry_time=t0,
                       exit_time=t0.replace(hour=15, minute=20),
                       entry_ref=entry, exit_ref=exit_,
                       entry_exec_price=entry, exit_exec_price=exit_,
                       net_pnl=(exit_ - entry) * 100,
                       exit_reason=ExitReason.FORCE_CLOSE_1520,
                       ambiguity=AmbiguityFlag.NONE)


def _pattern(win, lose, code="AAAA"):
    """IS 18営業日に1件ずつ。k%3==2 が負け日。"""
    return tuple(_trade(d, lose if k % 3 == 2 else win, code)
                 for k, d in enumerate(IS_DATES))


EXT = _pattern("1120", "990")                       # 外部候補列 (M3 合格)
# SP-19 N7: CAND1 の封印入力の受け口。日付キーの有無だけが入口の事前検査の
# 対象で、ドライバ生成意図の中身は FakeReplay が external_intents の有無で
# 引くため、ここでは全 IS 日に空の銘柄マップを用意する
CAND1_INPUTS = {d: {} for d in IS_DATES}
TRADES = {
    "ORB-E0": _pattern("1100", "990"),
    "ORB-E4": _pattern("1090", "990"),
    "ORB-W05-E0": _pattern("1150", "999"),
    "ORB-W05-E4": _pattern("1140", "999"),
    # SP-18 S7: NATR はランナーが NATR 有効 engine で内部リプレイする
    # (偽リプレイは apply_natr_filter で NATR 候補を引く)
    NATR_ID: EXT,
}
PARTNER_SAME = _pattern("1100", "990")              # 候補と同じ (日付, 銘柄)
PARTNER_DISJOINT = _pattern("1100", "990", "BBBB")  # 重複なし
LOSING = _pattern("1010", "980")                    # M3 不合格

_SPEC_KEY = {(c.orb_params().range_minutes, c.exit_variant): c.candidate_id
             for c in (*preregistry.REGISTRY, *range_window.REGISTRY)}
_NATR_KEY = {c.exit_variant: c.candidate_id for c in natr_filter.REGISTRY}


def _result(trades):
    trades = tuple(trades)
    net = sum((t.net_pnl for t in trades), Decimal("0"))
    gp = sum((t.net_pnl for t in trades if t.net_pnl > 0), Decimal("0"))
    gl = -sum((t.net_pnl for t in trades if t.net_pnl < 0), Decimal("0"))
    pf = gp / gl if gl > 0 else (Decimal("Infinity") if gp > 0 else None)
    eq = peak = dd = Decimal("0")
    for t in trades:
        eq += t.net_pnl
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return ReplayResult(trades=trades, rejected_counts={}, events=(),
                        subuniverse_shortage_days=(), eod_leak_days=(),
                        ambiguous_ratio=Decimal("0"), net_profit=net,
                        profit_factor=pf, max_drawdown=dd)


class FakeReplay:
    """g1_runner.run_historical_replay の差し替え。候補は (窓, 変種) で引く。"""

    def __init__(self, trades):
        self.trades = trades
        self.calls = []

    def __call__(self, days, *, orb_params, cost_cfg, math_cfg, locked, **kw):
        days = list(days)
        eng = kw["engine_cfg"]
        if "external_intents" in kw:   # SP-19 N7: NONORB 本番再リプレイ
            cid = "NONORB"
            self.calls.append(dict(cid=cid, dates=[d.trading_date for d in days],
                                   engine_cfg=eng, orb_params=orb_params,
                                   external_intents=kw["external_intents"]))
            dates = {d.trading_date for d in days}
            return _result(t for t in EXT if t.trading_date in dates)
        if eng.apply_natr_filter:   # SP-18 S7: NATR 有効 engine は NATR 候補
            cid = _NATR_KEY[eng.exit_variant]
        else:
            cid = _SPEC_KEY[(orb_params.range_minutes, eng.exit_variant)]
        self.calls.append(dict(cid=cid, dates=[d.trading_date for d in days],
                               engine_cfg=eng, orb_params=orb_params))
        dates = {d.trading_date for d in days}
        return _result(t for t in self.trades[cid] if t.trading_date in dates)


def train_sharpe(trades):
    train = tuple(t for t in trades if t.trading_date in set(TRAIN))
    return sp11._sharpe_text(sp11._train_return_series(_days(), train, CAP))


_NUMBER = re.compile(r"(?<![A-Za-z])\d")


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.EH = sp10.compute_stage2_evaluator_hash()

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)
        self.fake = FakeReplay(dict(TRADES))

    def tearDown(self):
        self._td.cleanup()

    def reset(self):
        self.tearDown()
        self.setUp()

    def text(self):
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""

    def rows(self):
        return [json.loads(x) for x in self.text().splitlines()]

    def set_rows(self):
        return [r for r in self.rows() if r["kind"] == "stage2_set_gate"]

    def zero_rows(self):
        return [r for r in self.rows() if r["kind"] == "stress_sensitivity"]

    def h(self, cid):
        return TABLE[cid].rule_spec_hashes[0]

    def trial(self, cid, kind, *, sharpe=None):
        e = TABLE[cid]
        key = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
                   evaluator_hash=self.EH, rule_spec_hash=e.rule_spec_hashes[0],
                   strategy_family=e.strategy_family, candidate_id=cid,
                   exit_variant=e.exit_variant)
        rec = self.led.record
        f_out = OUTCOME_REJECTED if kind == "s15rej" else OUTCOME_COMPLETED
        rec("candidate_eval", stage=STAGE_FUTILITY, outcome=f_out,
            futility_detail={"days": 12}, **key)
        detail = {"validation_codes": ["validation_ok"], "sharpe_basis": BASIS,
                  "sharpe_observations": 12}
        if kind == "s2ok":
            if sharpe is None:
                sharpe = train_sharpe(self.fake.trades[cid])
            rec("candidate_eval", stage=STAGE_2, outcome=OUTCOME_COMPLETED,
                is_sharpe=sharpe, stage2_detail=dict(detail, gate_codes=[OK]),
                **key)
        elif kind == "s2rej":
            rec("candidate_eval", stage=STAGE_2, outcome=OUTCOME_REJECTED,
                is_sharpe=sharpe or "0.1",
                stage2_detail=dict(detail, gate_codes=[M3_F]), **key)
        else:
            assert kind == "s15rej", kind
        return key

    def call(self, **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS, expected_evaluator_hash=self.EH,
                  cost_cfg=COST, math_cfg=MATH, locked=LOCKED,
                  engine_cfg=EngineConfig(), expected_oos_days=OOS)
        kw.update(over)
        with mock.patch.object(g1_runner, "run_historical_replay", self.fake):
            return runner.run_stage2_set_gate(_days(), **kw)

    def assert_refused(self, setup, msg_re=None, check_numbers=True,
                       **call_over):
        setup()
        before = self.text()
        with self.assertRaises(ValueError) as cm:
            self.call(**call_over)
        self.assertEqual(self.text(), before)
        if msg_re is not None:
            self.assertRegex(str(cm.exception), msg_re)
        if check_numbers:  # 既存の SP-15 文言は識別子 "RG-3" を含むので除外できる
            self.assertIsNone(_NUMBER.search(str(cm.exception)))
        return cm.exception

    @staticmethod
    def codes(res):
        return {m["candidate_id"]: m["codes"] for m in res.payload["members"]}


# ---------------------------------------------------------------- 提供口なし

class TestWithoutExternal(Case):
    def test_nonorb_eligible_refused_or_replayed_without_external_supply(self):
        # 退行: SP-19 N7 で nonorb_independent は本番再リプレイ実装済みになった。
        # CAND1 資格候補を封印入力なしでリプレイ・計算・記録する、CAND3 資格
        # 候補を内部リプレイせず拒否する、external_trades で NONORB 列を外部
        # 供給させて本番リプレイを差し替えると赤
        for over in ({}, {"external_trades": None}):
            with self.subTest(cid=CAND1_ID, over=over):
                self.reset()
                self.assert_refused(
                    lambda: (self.trial("ORB-E0", "s2ok"),
                             self.trial(CAND1_ID, "s2ok", sharpe="0.2")),
                    msg_re="cand1_inputs_by_date", check_numbers=False,
                    **over)
                self.assertEqual(self.fake.calls, [])
        with self.subTest(cid=CAND_OTHER_ID):
            # CAND3 は DayInput だけで内部リプレイされ、台帳 Sharpe が合えば進む
            self.reset()
            self.trial(CAND_OTHER_ID, "s2ok", sharpe=train_sharpe(EXT))
            res = self.call()
            self.assertIn(self.h(CAND_OTHER_ID), res.payload["selected"])
            self.assertTrue(any(c["cid"] == "NONORB"
                                for c in self.fake.calls))
        with self.subTest("external_supply_of_nonorb_refused"):
            self.reset()
            self.assert_refused(
                lambda: (self.trial(CAND_OTHER_ID, "s2ok",
                                    sharpe=train_sharpe(EXT)),),
                msg_re="external_trades",
                external_trades={CAND_OTHER_ID: EXT})
            self.assertEqual(self.fake.calls, [])

    def test_empty_mapping_equals_none_for_orb_only_set(self):
        # 退行: 空の external_trades で ORB 系だけの集合の挙動 (選抜・行) が None と変わると赤
        payloads = []
        for ext in (None, {}):
            self.reset()
            self.trial("ORB-E0", "s2ok")
            self.trial("ORB-W05-E0", "s2ok")
            payloads.append(self.call(external_trades=ext).payload)
        self.assertEqual(payloads[0]["selected"], payloads[1]["selected"])
        self.assertEqual(payloads[0]["members"], payloads[1]["members"])


# ---------------------------------------------------------------- NATR (RG-3)

class TestFilterDerivedInternal(Case):
    """SP-18 S7 で外部供給前提から内部リプレイ (NATR 有効 engine) へ追随。"""

    def test_natr_rg3_failure_code_via_l1_builder(self):
        # 退行: 内部リプレイした NATR 列を RG-3 計算 (L1 build_rg3_inputs) に通さない、渡す列・全日付列・台帳・凍結表エントリが違う、往復数不足でも選抜する、NATR をリプレイしない／NATR 無効 engine で回す、ORB ベースラインに NATR を付ける、+0 行が資格候補ごとに1本でないと赤
        self.trial("ORB-E0", "s2ok")
        self.trial(NATR_ID, "s2ok", sharpe=train_sharpe(EXT))
        real = sp17_set_inputs.build_rg3_inputs
        with mock.patch.object(sp17_set_inputs, "build_rg3_inputs",
                               wraps=real) as spy:
            res = self.call()
        self.assertEqual(spy.call_count, 1)
        kw = spy.call_args.kwargs
        self.assertEqual(tuple(kw["candidate_trades"]), EXT)
        self.assertEqual(list(kw["dates"]), DATES)
        self.assertIs(kw["ledger"], self.led)
        self.assertEqual(kw["dataset_digest"], D)
        self.assertEqual(kw["candidate_entry"], TABLE[NATR_ID])
        self.assertEqual(sorted(s["candidate_id"] for s in kw["states"]),
                         sorted(["ORB-E0", NATR_ID]))
        codes = self.codes(res)
        self.assertIn("sp15_rg3_round_trips_failed", codes[NATR_ID])
        self.assertNotIn(self.h(NATR_ID), res.payload["selected"])
        self.assertEqual(res.payload["selected"], [self.h("ORB-E0")])
        self.assertEqual({c["cid"] for c in self.fake.calls},
                         {"ORB-E0", NATR_ID})
        _, natr_params, theta = natr_filter.binding_for(NATR_ID)
        for c in self.fake.calls:
            if c["cid"] == NATR_ID:
                self.assertIs(c["engine_cfg"].apply_natr_filter, True)
                self.assertEqual(c["engine_cfg"].natr_theta, theta)
                self.assertEqual(c["orb_params"], natr_params)
            else:
                self.assertIs(c["engine_cfg"].apply_natr_filter, False)
        self.assertEqual(sorted(r["candidate_id"] for r in self.zero_rows()),
                         sorted(["ORB-E0", NATR_ID]))
        self.assertEqual(len(self.set_rows()), 1)
        self.assertEqual(self.set_rows()[0]["stage2_set_gate"], res.payload)

    def test_natr_selected_when_rg3_inputs_pass(self):
        # 退行: RG-3 合格の注入値でも内部リプレイの NATR を選抜しない (rg3 が MemberEval に渡らない／別の値で上書きされる)、NATR をリプレイしないと赤
        self.trial(NATR_ID, "s2ok", sharpe=train_sharpe(EXT))
        passing = Rg3Inputs(is_round_trips=1000, is_period_days=18,
                            oos_period_days=18,
                            candidate_dsr_after_addition=Decimal("0.9"),
                            baseline_dsr=Decimal("0.5"))
        with mock.patch.object(sp17_set_inputs, "build_rg3_inputs",
                               return_value=passing):
            res = self.call()
        self.assertEqual(res.payload["selected"], [self.h(NATR_ID)])
        self.assertEqual(self.codes(res)[NATR_ID], ["sp15_selected"])
        self.assertEqual([(c["cid"], c["dates"]) for c in self.fake.calls],
                         [(NATR_ID, TRAIN), (NATR_ID, IS_DATES)])

    def test_internal_m3_recompute_mismatch_refused(self):
        # 退行: 内部リプレイ列の M3 再計算が不合格なのに台帳 completed の NATR を通す、行を残すと赤
        self.fake.trades[NATR_ID] = LOSING
        self.assert_refused(
            lambda: self.trial(NATR_ID, "s2ok", sharpe=train_sharpe(LOSING)),
            msg_re="M3")

    def test_external_supply_of_natr_refused(self):
        # 退行: filter_derived (資格・非資格を問わず) の列を external_trades で外部供給させて本番リプレイを差し替える、リプレイを始めてから止めると赤
        self.assert_refused(
            lambda: (self.trial("ORB-E0", "s2ok"),
                     self.trial(NATR_ID, "s2ok", sharpe=train_sharpe(EXT))),
            msg_re="filter_derived", external_trades={NATR_ID: EXT})
        self.assertEqual(self.fake.calls, [])


# ---------------------------------------------------------------- CAND1 (重複)

class TestCand1External(Case):
    def test_ineligible_partner_replayed_and_overlap_skips(self):
        # 退行: 資格でない相手の列をランナーの ORB リプレイ (Train→IS全域) で作らない、相手の台帳 is_sharpe で照合せず進む、重複率が高く非重複損益<=0 でも CAND1 を選抜する、相手リプレイ分の +0 行を作ると赤
        self.trial(PARTNER_ID, "s2rej",           # 相手は資格候補でない
                   sharpe=train_sharpe(TRADES[PARTNER_ID]))
        self.trial(CAND1_ID, "s2ok", sharpe=train_sharpe(EXT))
        real = sp17_set_inputs.build_overlap_inputs
        with mock.patch.object(sp17_set_inputs, "build_overlap_inputs",
                               wraps=real) as spy:
            res = self.call(cand1_inputs_by_date=CAND1_INPUTS)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(tuple(spy.call_args.kwargs["candidate_trades"]), EXT)
        self.assertEqual(tuple(spy.call_args.kwargs["partner_trades"]),
                         TRADES[PARTNER_ID])
        codes = self.codes(res)
        self.assertIn("sp15_nonorb_overlap_skip", codes[CAND1_ID])
        self.assertEqual(codes[PARTNER_ID], INELIGIBLE)
        self.assertEqual(res.payload["selected"], [])
        self.assertEqual([(c["cid"], c["dates"]) for c in self.fake.calls
                          if c["cid"] == PARTNER_ID],
                         [(PARTNER_ID, TRAIN), (PARTNER_ID, IS_DATES)])
        self.assertEqual([r["candidate_id"] for r in self.zero_rows()],
                         [CAND1_ID])

    def test_disjoint_replayed_partner_lets_cand1_be_selected(self):
        # 退行: リプレイした相手列の中身を重複判定に使わない (常に見送り等)、相手列を相手リプレイ以外から作ると赤
        self.fake.trades[PARTNER_ID] = PARTNER_DISJOINT
        self.trial(PARTNER_ID, "s2rej", sharpe=train_sharpe(PARTNER_DISJOINT))
        self.trial(CAND1_ID, "s2ok", sharpe=train_sharpe(EXT))
        res = self.call(cand1_inputs_by_date=CAND1_INPUTS)
        self.assertEqual(res.payload["selected"], [self.h(CAND1_ID)])
        self.assertEqual({c["cid"] for c in self.fake.calls},
                         {PARTNER_ID, "NONORB"})

    def test_partner_without_verifiable_ledger_trial_refused(self):
        # 退行: 相手の台帳試行が無い・is_sharpe を持たない (stage 1.5 rejected) のに相手列を作って重複を計算する、行を書く、リプレイを始めてから止めると赤
        setups = {
            "partner_absent": lambda: (
                self.trial("ORB-W05-E0", "s2ok"),
                self.trial(CAND1_ID, "s2ok", sharpe=train_sharpe(EXT))),
            "partner_without_is_sharpe": lambda: (
                self.trial(PARTNER_ID, "s15rej"),
                self.trial(CAND1_ID, "s2ok", sharpe=train_sharpe(EXT))),
        }
        for name, setup in setups.items():
            with self.subTest(name):
                self.reset()
                self.assert_refused(setup, msg_re="overlap partner",
                                    cand1_inputs_by_date=CAND1_INPUTS)
                self.assertEqual(self.zero_rows(), [])
                self.assertEqual(self.fake.calls, [])

    def test_partner_train_sharpe_mismatch_refused(self):
        # 退行: 相手リプレイの Train Sharpe と相手の台帳 is_sharpe の不一致を通す、+0 行・集合ゲート行を残す、相手の IS全域を回す、例外文言に数値を出すと赤
        real = train_sharpe(TRADES[PARTNER_ID])
        wrong = "0.000001" if real != "0.000001" else "0.000002"
        exc = self.assert_refused(
            lambda: (self.trial(PARTNER_ID, "s2rej", sharpe=wrong),
                     self.trial(CAND1_ID, "s2ok", sharpe=train_sharpe(EXT))),
            msg_re="overlap partner", cand1_inputs_by_date=CAND1_INPUTS)
        self.assertNotIn(real, str(exc))
        self.assertEqual(self.zero_rows(), [])
        self.assertEqual([(c["cid"], c["dates"]) for c in self.fake.calls
                          if c["cid"] == PARTNER_ID],
                         [(PARTNER_ID, TRAIN)])

    def test_partner_key_in_external_refused_even_if_ineligible(self):
        # 退行: 資格でない相手 (台帳試行あり・無し) の列を external_trades で外部供給させる (真正性未検証の入力で重複判定が決まる)、リプレイを始めてから止めると赤
        setups = {
            "partner_s2rej": lambda: (
                self.trial(PARTNER_ID, "s2rej",
                           sharpe=train_sharpe(TRADES[PARTNER_ID])),
                self.trial(CAND1_ID, "s2ok", sharpe=train_sharpe(EXT))),
            "partner_absent": lambda: self.trial(
                CAND1_ID, "s2ok", sharpe=train_sharpe(EXT)),
        }
        for name, setup in setups.items():
            for partner in (PARTNER_SAME, PARTNER_DISJOINT):
                with self.subTest(name, disjoint=partner is PARTNER_DISJOINT):
                    self.reset()
                    self.assert_refused(
                        setup, msg_re="overlap partner",
                        external_trades={CAND1_ID: EXT, PARTNER_ID: partner})
                    self.assertEqual(self.fake.calls, [])

    def test_eligible_orb_partner_trades_are_reused(self):
        # 退行: 相手が資格 ORB 候補のとき、そのリプレイ IS全域列を相手列に再利用しない、相手列の重複供給を通すと赤
        self.trial(PARTNER_ID, "s2ok")
        self.trial(CAND1_ID, "s2ok", sharpe=train_sharpe(EXT))
        real = sp17_set_inputs.build_overlap_inputs
        with mock.patch.object(sp17_set_inputs, "build_overlap_inputs",
                               wraps=real) as spy:
            res = self.call(cand1_inputs_by_date=CAND1_INPUTS)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(tuple(spy.call_args.kwargs["candidate_trades"]), EXT)
        self.assertEqual(tuple(spy.call_args.kwargs["partner_trades"]),
                         TRADES[PARTNER_ID])
        self.assertIn("sp15_nonorb_overlap_skip", self.codes(res)[CAND1_ID])
        self.assertEqual(res.payload["selected"], [self.h(PARTNER_ID)])

        self.reset()
        self.assert_refused(
            lambda: (self.trial(PARTNER_ID, "s2ok"),
                     self.trial(CAND1_ID, "s2ok", sharpe=train_sharpe(EXT))),
            msg_re="overlap partner",
            external_trades={CAND1_ID: EXT, PARTNER_ID: PARTNER_SAME})
        self.assertEqual(self.fake.calls, [])


# ---------------------------------------------------------------- 入力の拒否

class TestExternalInputRejections(Case):
    # SP-18 S7: 外部列で計算する候補は nonorb_independent だけになったため、
    # 入力拒否の検査対象を NATR から overlap 相手なしの nonorb (CAND_OTHER_ID) へ移した
    def test_bad_external_inputs_refused_without_rows_or_replay(self):
        # 退行: 無関係キー・資格 ORB 候補へのキーを黙って無視する、Mapping 以外 (list・callable) を受け付ける、IS 外 (OOS・範囲外) の日付や ReplayTrade 以外の要素・非 Sequence 値を通す、ORB リプレイを始めてから止めると赤
        oos_trade = _trade(OOS[0], "1100")
        far_trade = _trade(date(2030, 1, 7), "1100")
        X = CAND_OTHER_ID
        cases = {
            "unrelated_key": {X: EXT, "ORB-W05-E4": EXT},
            "eligible_orb_key": {X: EXT, "ORB-E0": EXT},
            "list_not_mapping": [(X, EXT)],
            "callable": lambda cid: EXT,
            "oos_date": {X: EXT + (oos_trade,)},
            "outside_all_days": {X: EXT + (far_trade,)},
            "non_trade_element": {X: EXT + ({"trading_date": TRAIN[0]},)},
            "non_sequence_value": {X: iter(EXT)},
            "str_value": {X: "trades"},
        }
        for name, ext in cases.items():
            with self.subTest(name):
                self.reset()
                self.assert_refused(
                    lambda: (self.trial("ORB-E0", "s2ok"),
                             self.trial(X, "s2ok",
                                        sharpe=train_sharpe(EXT))),
                    external_trades=ext)
                self.assertEqual(self.fake.calls, [])

    def test_external_train_sharpe_mismatch_refused(self):
        # 退行: SP-19 N7 で CAND3 は内部リプレイになったため、本番再リプレイ列
        # から再計算した Train Sharpe と台帳 is_sharpe の不一致を通す、+0 行・
        # 集合ゲート行を残す、例外文言に Sharpe 値・数値を出すと赤
        real = train_sharpe(EXT)
        wrong = "0.000001" if real != "0.000001" else "0.000002"
        exc = self.assert_refused(
            lambda: self.trial(CAND_OTHER_ID, "s2ok", sharpe=wrong),
            msg_re="sharpe")
        self.assertNotIn(real, str(exc))
        self.assertEqual(self.zero_rows(), [])

    def test_ineligible_natr_supply_refused(self):
        # 退行: ineligible (rejected) な NATR への外部列供給を黙って無視する、または資格扱いして数値を持ち込むと赤
        for kind in ("s2rej", "s15rej"):
            with self.subTest(kind):
                self.reset()
                self.assert_refused(
                    lambda: (self.trial("ORB-E0", "s2ok"),
                             self.trial(NATR_ID, kind)),
                    msg_re="external_trades",
                    external_trades={NATR_ID: EXT})
                self.assertEqual(self.fake.calls, [])


if __name__ == "__main__":
    unittest.main()
