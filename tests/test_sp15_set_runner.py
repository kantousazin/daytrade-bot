"""SP-15 L3: 候補集合ゲートの配線 (sp15_set_runner) のテスト。

合成値・一時台帳のみを使う (data/・実データ・台帳実物は読まない)。
重いリプレイは sp13 のテストと同じく g1_runner.run_historical_replay だけを
偽物に差し替え、本番経路 (_run_layer_result・sp11 の Train Sharpe 式・
sp13.m3_metas_from_replay・cost_stress.evaluate_cost_stability・
v2_luck_band.compute_pair_diff・sp15 分類表・L2 stage2_set_codes・台帳の
追記時検証と OOS 受入照合) は実物を通す。本番コードにテスト専用の
上書き口は足していない (台帳変化の注入は偽リプレイの呼び出し中に行う)。
Locked OOS の DayInput は触れると例外になる仕掛けで作る。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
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
SRC_PKG = ROOT / "src" / "daytrade_bot"
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import preregistry  # noqa: E402
from daytrade_bot import range_window_candidates as range_window  # noqa: E402
from daytrade_bot import sp10_stage2_gate as sp10  # noqa: E402
from daytrade_bot import sp11_stage2_record as sp11  # noqa: E402
from daytrade_bot import sp15_set_runner as runner  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, ReplayResult, ReplayTrade,
)
from daytrade_bot.sp15_candidate_classes import candidate_class_table  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402
from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_1, STAGE_2, STAGE_FUTILITY,
    TrialLedger,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
OTHER = "e" * 64
BASIS = sp11.STAGE2_SHARPE_BASIS
OK = "stage2_gate_ok"
M3_F = "stage2_m3_cost_gate_failed"
INELIGIBLE = ["sp15_ineligible_stage2"]
TABLE = candidate_class_table()
NATR_ID = next(c for c, e in TABLE.items() if e.classification == "filter_derived")
CAND1_ID = "CAND1-E0"
CAND_OTHER_ID = next(c for c, e in TABLE.items()
                     if e.classification == "nonorb_independent"
                     and c not in ("CAND1-E0", "CAND1-E4"))
_SAME = object()

# +0 行が中心試行と一致すべき欄、None であるべき欄
CENTER_FIELDS = ("dataset_digest", "aux_dataset_digest", "rolls_digest",
                 "evaluator_hash", "rule_spec_hash", "strategy_family",
                 "candidate_id", "exit_variant")
NONE_FIELDS = ("outcome", "is_sharpe", "return_series", "futility_detail",
               "stage2_detail", "config_snapshot", "stage2_set_gate")


def _monthly(n, y=2025, m=1):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        d = date(y + dy, mm + 1, 1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


DATES = _monthly(20)           # 1暦月1営業日 x 20: Train 12 / Validation 6 / OOS 2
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


def _trade(d, exit_):
    t0 = datetime(d.year, d.month, d.day, 9, 10, tzinfo=JST)
    entry, exit_ = Decimal("1000"), Decimal(exit_)
    return ReplayTrade(code="AAAA", trading_date=d, qty=100, entry_time=t0,
                       exit_time=t0.replace(hour=15, minute=20),
                       entry_ref=entry, exit_ref=exit_,
                       entry_exec_price=entry, exit_exec_price=exit_,
                       net_pnl=(exit_ - entry) * 100,
                       exit_reason=ExitReason.FORCE_CLOSE_1520,
                       ambiguity=AmbiguityFlag.NONE)


def _pattern(win, lose, special=None):
    """IS 18営業日に1件ずつ。k%3==2 が負け日。special={k: exit} で上書き。"""
    special = special or {}
    return tuple(_trade(d, special.get(k, lose if k % 3 == 2 else win))
                 for k, d in enumerate(IS_DATES))


# 既定のトレード列 (minimax: W05-E0 > ORB-E0 > ORB-E4、E0/E4 は逆転なし)
TRADES = {
    "ORB-E0": _pattern("1100", "990"),
    "ORB-E4": _pattern("1090", "990"),
    "ORB-W05-E0": _pattern("1150", "999"),
    "ORB-W05-E4": _pattern("1140", "999"),
    "ORB-W30-E0": _pattern("1100", "990"),
    "ORB-W30-E4": _pattern("1090", "990"),
}
# E4 が負け日3日だけ大きく勝ち、他の勝ち日で少し負ける: 全期間平均差 (E0-E4) は負、
# |Δ| 上位3日除外後は正 = 外れ日除外で逆転する
E4_REVERSAL = _pattern("1090", "990", special={2: "1040", 5: "1040", 8: "1040"})
# M3 PF < 1.10 になる (台帳 completed と矛盾させる) 列
LOSING = _pattern("1010", "980")

_SPEC_KEY = {(c.orb_params().range_minutes, c.exit_variant): c.candidate_id
             for c in (*preregistry.REGISTRY, *range_window.REGISTRY)}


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
        self.on_call = None

    def __call__(self, days, *, orb_params, cost_cfg, math_cfg, locked, **kw):
        days = list(days)
        ev = kw["engine_cfg"].exit_variant
        cid = _SPEC_KEY[(orb_params.range_minutes, ev)]
        self.calls.append(dict(cid=cid, dates=[d.trading_date for d in days],
                               orb_params=orb_params, engine_cfg=kw["engine_cfg"],
                               cost_cfg=cost_cfg, math_cfg=math_cfg,
                               locked=locked))
        if self.on_call is not None:
            hook, self.on_call = self.on_call, None
            hook()
        dates = {d.trading_date for d in days}
        return _result(t for t in self.trades[cid] if t.trading_date in dates)


def train_sharpe(trades):
    train = tuple(t for t in trades if t.trading_date in set(TRAIN))
    return sp11._sharpe_text(sp11._train_return_series(_days(), train, CAP))


# 例外文言の数値検出 (英字に続く "M3"・"E4" 等の識別子の数字は除く)
_NUMBER = re.compile(r"(?<![A-Za-z])\d")


def _has_number(value) -> bool:
    if isinstance(value, (bool, int, float, Decimal)):
        return True
    if isinstance(value, Mapping):
        return any(_has_number(v) for v in value.values())
    if isinstance(value, (list, tuple)):
        return any(_has_number(v) for v in value)
    return False


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.EH = sp10.compute_stage2_evaluator_hash()

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)
        self.trades = dict(TRADES)
        self.fake = FakeReplay(self.trades)

    def tearDown(self):
        self._td.cleanup()

    def reset(self):
        """subTest ごとに一時台帳と偽リプレイを作り直す。"""
        self.tearDown()
        self.setUp()

    def text(self):
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""

    def rows(self):
        return [json.loads(x) for x in self.text().splitlines()]

    def trial(self, cid, kind, *, sharpe=None, basis=BASIS, rule=None,
              family=None, candidate_id=_SAME, exit_variant=None, ev=None,
              aux=AUX, rolls=ROLLS):
        e = TABLE.get(cid)
        key = dict(
            dataset_digest=D, aux_dataset_digest=aux, rolls_digest=rolls,
            evaluator_hash=ev or self.EH,
            rule_spec_hash=rule or e.rule_spec_hashes[0],
            strategy_family=family or e.strategy_family,
            candidate_id=cid if candidate_id is _SAME else candidate_id,
            exit_variant=exit_variant or e.exit_variant)
        rec = self.led.record
        if kind == "s1rej":
            rec("candidate_eval", stage=STAGE_1, outcome=OUTCOME_REJECTED,
                is_sharpe=sharpe, **key)
            return key
        f_out = OUTCOME_REJECTED if kind == "s15rej" else OUTCOME_COMPLETED
        rec("candidate_eval", stage=STAGE_FUTILITY, outcome=f_out,
            futility_detail={"days": 12}, **key)
        detail = {"validation_codes": ["validation_ok"], "sharpe_basis": basis,
                  "sharpe_observations": 12}
        if kind == "s2ok":
            if sharpe is None:
                sharpe = train_sharpe(self.trades[cid])
            rec("candidate_eval", stage=STAGE_2, outcome=OUTCOME_COMPLETED,
                is_sharpe=sharpe, stage2_detail=dict(detail, gate_codes=[OK]),
                **key)
        elif kind == "s2rej":
            rec("candidate_eval", stage=STAGE_2, outcome=OUTCOME_REJECTED,
                is_sharpe=sharpe or "0.1",
                stage2_detail=dict(detail, gate_codes=[M3_F]), **key)
        elif kind == "s2_3key":
            rec("candidate_eval", stage=STAGE_2, outcome=OUTCOME_COMPLETED,
                is_sharpe=sharpe or "0.1", stage2_detail=detail, **key)
        else:
            assert kind in ("s15ok", "s15rej"), kind
        return key

    def call(self, days=None, **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS, expected_evaluator_hash=self.EH,
                  cost_cfg=COST, math_cfg=MATH, locked=LOCKED,
                  engine_cfg=EngineConfig(), expected_oos_days=OOS)
        kw.update(over)
        with mock.patch.object(g1_runner, "run_historical_replay", self.fake):
            return runner.run_stage2_set_gate(
                _days() if days is None else days, **kw)

    def h(self, cid):
        return TABLE[cid].rule_spec_hashes[0]

    def set_rows(self):
        return [r for r in self.rows() if r["kind"] == "stage2_set_gate"]

    def zero_rows(self):
        return [r for r in self.rows() if r["kind"] == "stress_sensitivity"]

    def assert_refused(self, setup, msg_re=None, **call_over):
        setup()
        before = self.text()
        with self.assertRaises(ValueError) as cm:
            self.call(**call_over)
        self.assertEqual(self.text(), before)
        if msg_re is not None:
            self.assertRegex(str(cm.exception), msg_re)
        return cm.exception


# ---------------------------------------------------------------- 通し

class TestFullPath(Case):
    def seed_mixed(self):
        keys = {cid: self.trial(cid, "s2ok")
                for cid in ("ORB-E0", "ORB-E4", "ORB-W05-E0")}
        self.trial("ORB-W30-E0", "s15rej")
        self.trial("ORB-W30-E4", "s2_3key")
        self.trial(NATR_ID, "s2rej")
        self.trial(CAND_OTHER_ID, "s15rej")
        return keys

    def test_eligible_candidates_selected_and_admitted(self):
        # 退行: 資格候補の再リプレイ (Train 1回・IS全域 1回、変種・ORB パラメータの束縛) が崩れる、minimax 順の選抜・最大2件が崩れる、ineligible (3キー・rejected・他分類) に資格扱いや数値が付く、+0 行が資格候補ごとに1本でない／中心と違う／数値を持つ、集合ゲート行が無い・最後でない、選抜候補が OOS 受入 (e) を通らない／非選抜が通る、OOS 日の中身に触れると赤
        keys = self.seed_mixed()
        n_is = self.led.summary(D)["n_is"]
        before = self.rows()
        res = self.call()
        self.assertIs(res.reused, False)
        self.assertEqual(res.payload["selected"],
                         [self.h("ORB-W05-E0"), self.h("ORB-E0")])
        codes = {m["candidate_id"]: m["codes"] for m in res.payload["members"]}
        self.assertEqual(codes["ORB-W05-E0"][0], "sp15_selected")
        self.assertEqual(codes["ORB-E0"][0], "sp15_selected")
        self.assertEqual(codes["ORB-E4"][0], "sp15_not_selected_rank")
        for cid in ("ORB-W30-E0", "ORB-W30-E4", NATR_ID, CAND_OTHER_ID):
            self.assertEqual(codes[cid], INELIGIBLE, cid)
        self.assertFalse(_has_number(res.payload))

        new = self.rows()[len(before):]
        self.assertEqual([r["kind"] for r in new],
                         ["stress_sensitivity"] * 3 + ["stage2_set_gate"])
        self.assertEqual(new[-1]["stage2_set_gate"], res.payload)
        self.assertEqual(res.payload["set_fingerprint"],
                         self.led.stage2_set_fingerprint(D))
        zero_by_cid = {r["candidate_id"]: r for r in new[:3]}
        self.assertEqual(set(zero_by_cid), set(keys))
        for cid, r in zero_by_cid.items():
            self.assertIs(r["counted"], False)
            self.assertIs(r["adopted_as_center"], False)
            self.assertIs(type(r["stage"]), int)
            self.assertEqual(r["stage"], STAGE_2)
            for f in CENTER_FIELDS:
                self.assertEqual(r[f], keys[cid][f], f)
            for f in NONE_FIELDS:
                self.assertIsNone(r[f], f)
        self.assertEqual(self.led.summary(D)["n_is"], n_is)

        by_cid = {}
        for c in self.fake.calls:
            by_cid.setdefault(c["cid"], []).append(c)
        self.assertEqual(set(by_cid), set(keys))
        for cid, calls in by_cid.items():
            self.assertEqual([c["dates"] for c in calls], [TRAIN, IS_DATES])
            for c in calls:
                self.assertEqual(c["engine_cfg"].exit_variant,
                                 TABLE[cid].exit_variant)
                self.assertIs(c["cost_cfg"], COST)
                self.assertIs(c["math_cfg"], MATH)
                self.assertIs(c["locked"], LOCKED)

        for cid in ("ORB-W05-E0", "ORB-E0"):
            self.led.check_oos_unseal_digests(**keys[cid])
        with self.assertRaises(ValueError):
            self.led.check_oos_unseal_digests(**keys["ORB-E4"])

    def test_no_eligible_writes_row_without_selection(self):
        # 退行: 資格0件でリプレイ・+0 行を行う、選抜ありにする、ineligible に数値やそれ以外のコードを付ける、行を書かないと赤
        self.trial("ORB-E0", "s2rej")
        self.trial("ORB-E4", "s15rej")
        self.trial("ORB-W05-E0", "s2_3key")
        res = self.call()
        self.assertEqual(res.payload["selected"], [])
        self.assertTrue(all(m["codes"] == INELIGIBLE
                            for m in res.payload["members"]))
        self.assertEqual(len(res.payload["members"]), 3)
        self.assertEqual(self.fake.calls, [])
        self.assertEqual(self.zero_rows(), [])
        self.assertEqual(len(self.set_rows()), 1)
        self.assertFalse(_has_number(res.payload))
        self.assertFalse(_has_number(self.set_rows()[0]["stage2_set_gate"]))


# ---------------------------------------------------------------- 完全性・fail-closed

class TestCompletenessRejections(Case):
    def test_ledger_and_argument_rejections_leave_file_unchanged(self):
        # 退行: 非終端試行・未知ID・candidate_id None・属性 (系統・変種・ハッシュ) 不一致・evaluator 不一致 (試行／期待値)・aux／rolls 不一致・sharpe_basis 不一致・basis 無しの is_sharpe・同一 candidate_id の completed 複数・cost_multiplier!=1・IMP-1 有効・固定利確 のどれかで集合ゲート行／+0 行を書く、またはリプレイ後に止めると赤
        cases = {
            "non_terminal_s15": lambda: (self.trial("ORB-E0", "s2ok"),
                                         self.trial("ORB-E4", "s15ok")),
            "unknown_id": lambda: self.trial(
                "ORB-E0", "s15rej", rule="f" * 64, candidate_id="ORB-E9"),
            "candidate_id_none": lambda: self.trial(
                "ORB-E0", "s15rej", candidate_id=None),
            "family_mismatch": lambda: self.trial(
                "ORB-E0", "s15rej", family="orb"),
            "variant_mismatch": lambda: self.trial(
                "ORB-E0", "s15rej", exit_variant="E4"),
            "hash_mismatch": lambda: self.trial(
                "ORB-E0", "s15rej", rule=self.h("ORB-E4")),
            "trial_evaluator_mismatch": lambda: self.trial(
                "ORB-E0", "s15rej", ev=OTHER),
            "basis_mismatch": lambda: self.trial(
                "ORB-E0", "s2rej", basis="other_basis_v1"),
            "sharpe_without_basis": lambda: self.trial(
                "ORB-E0", "s1rej", sharpe="0.5"),
            "duplicate_completed": lambda: (
                self.trial(CAND1_ID, "s2ok", sharpe="0.2",
                           rule=TABLE[CAND1_ID].rule_spec_hashes[0]),
                self.trial(CAND1_ID, "s2ok", sharpe="0.3",
                           rule=TABLE[CAND1_ID].rule_spec_hashes[1])),
        }
        for name, setup in cases.items():
            with self.subTest(name):
                self.reset()
                self.assert_refused(setup)
                self.assertEqual(self.fake.calls, [])
        call_cases = {
            "expected_evaluator_mismatch": dict(expected_evaluator_hash=OTHER),
            "aux_mismatch": dict(aux_dataset_digest=OTHER),
            "rolls_mismatch": dict(rolls_digest=OTHER),
            "cost_multiplier_2": dict(cost_cfg=CostConfig(
                cost_multiplier=Decimal("2"))),
            "imp1_enabled": dict(engine_cfg=EngineConfig(apply_imp1_filter=True)),
            "take_profit": dict(engine_cfg=EngineConfig(
                take_profit_rr=Decimal("2"))),
            "engine_wrong_type": dict(engine_cfg=object()),
        }
        for name, over in call_cases.items():
            with self.subTest(name):
                self.reset()
                self.assert_refused(
                    lambda: self.trial("ORB-E0", "s2ok"), **over)
                self.assertEqual(self.fake.calls, [])

    def test_empty_set_refused(self):
        # 退行: 計上試行0件で行を書く (members 空の集合ゲート) と赤
        self.assert_refused(lambda: None)

    def test_nonorb_eligible_without_cand1_inputs_refused_before_replay(self):
        # 退行: SP-19 N7 で nonorb_independent は本番再リプレイ実装済みになったが、
        # CAND1 資格候補の封印入力 (cand1_inputs_by_date) が無いのにリプレイを
        # 始める・選抜・記録する、CAND3 資格候補を内部リプレイせずに通すと赤
        self.assert_refused(
            lambda: (self.trial("ORB-E0", "s2ok"),
                     self.trial(CAND1_ID, "s2ok", sharpe="0.2")),
            msg_re="cand1_inputs_by_date")
        self.assertEqual(self.fake.calls, [])
        self.reset()
        # CAND3 は DayInput だけで内部リプレイされ、台帳 Sharpe と合わなければ
        # Train リプレイの照合で止まる (IS 全域は回らない)
        self.assert_refused(
            lambda: (self.trial("ORB-E0", "s2ok"),
                     self.trial(CAND_OTHER_ID, "s2ok", sharpe="0.2")),
            msg_re="sharpe")

    def test_train_sharpe_mismatch_refused_without_rows(self):
        # 退行: 再計算 Train Sharpe と台帳 is_sharpe の不一致を通す、+0 行や集合ゲート行を残す、例外文言に Sharpe 値・数値を出すと赤
        real = train_sharpe(TRADES["ORB-E0"])
        wrong = "0.000001" if real != "0.000001" else "0.000002"
        exc = self.assert_refused(
            lambda: self.trial("ORB-E0", "s2ok", sharpe=wrong),
            msg_re="sharpe")
        self.assertNotIn(real, str(exc))
        self.assertIsNone(_NUMBER.search(str(exc)))
        self.assertEqual([c["dates"] for c in self.fake.calls], [TRAIN])

    def test_m3_recompute_mismatch_refused_without_rows(self):
        # 退行: 再計算 M3 不合格なのに台帳 stage2_gate_ok の候補を通す・選抜する、+0 行や集合ゲート行を残す、例外文言に数値を出すと赤
        self.trades["ORB-E0"] = LOSING
        exc = self.assert_refused(lambda: self.trial("ORB-E0", "s2ok"),
                                  msg_re="M3")
        self.assertIsNone(_NUMBER.search(str(exc)))

    def test_k2_remaining_never_negative(self):
        # 退行: 開封数が上限を超えた (台帳破損) 状態で負の残り枠を L2 へ渡す、型違いを通すと赤
        self.assertEqual(runner._remaining(4, 4), 0)
        for bad in (5, -1, True, "1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                runner._remaining(4, bad)


# ---------------------------------------------------------------- E0/E4 逆転

class TestReversalPairs(Case):
    def test_reversal_affecting_allocation_refused(self):
        # 退行: 外れ日除外で E0/E4 が逆転するペアを、選抜がペアの片方だけを含む (配分に影響する) のに行を書くと赤 (是正(c))
        self.trades["ORB-E4"] = E4_REVERSAL
        self.assert_refused(lambda: [self.trial(c, "s2ok") for c in
                                     ("ORB-E0", "ORB-E4", "ORB-W05-E0")],
                            msg_re="reversal")

    def test_reversal_without_allocation_effect_is_recorded(self):
        # 退行: 逆転ペアを一律遮断する (両方選抜で配分に影響しないのに止める) と赤
        self.trades["ORB-E4"] = E4_REVERSAL
        self.trial("ORB-E0", "s2ok")
        self.trial("ORB-E4", "s2ok")
        res = self.call()
        self.assertEqual(sorted(res.payload["selected"]),
                         sorted([self.h("ORB-E0"), self.h("ORB-E4")]))

    def test_pair_detection_uses_is_full_trades(self):
        # 退行: 逆転判定を IS全域以外 (Train のみ等) のトレードで行う、ペアを同じ候補系以外 (ORB-E0 と W05-E4 等) で組むと赤
        seen = []
        real = runner.compute_pair_diff

        def spy(t0, t4):
            seen.append(({t.trading_date for t in t0},
                         {t.trading_date for t in t4}))
            return real(t0, t4)

        for c in ("ORB-E0", "ORB-E4", "ORB-W05-E4"):
            self.trial(c, "s2ok")
        with mock.patch.object(runner, "compute_pair_diff", spy):
            self.call()
        self.assertEqual(seen, [(set(IS_DATES), set(IS_DATES))])


# ---------------------------------------------------------------- 冪等性・台帳変化

class TestIdempotenceAndStaleness(Case):
    def test_existing_row_reused_without_replay_or_rows(self):
        # 退行: 現在の fingerprint と一致する既存行があるのに再計算・リプレイ・+0 行・新規行を行うと赤 (SP-18 以降 days は再利用前に検証されるため、リプレイ有無は偽リプレイの呼び出し数で見る)
        self.trial("ORB-E0", "s2ok")
        self.trial("ORB-E4", "s15rej")
        first = self.call()
        text = self.text()
        n_calls = len(self.fake.calls)
        second = self.call()
        self.assertIs(second.reused, True)
        self.assertEqual(second.payload, first.payload)
        self.assertEqual(self.text(), text)
        self.assertEqual(len(self.fake.calls), n_calls)

    def test_reuse_refuses_other_source_hash(self):
        # 退行: 同じ fingerprint の既存行が別ソースで計算されたものでも黙って再利用する、または同じ fingerprint の2行目を書くと赤
        self.trial("ORB-E0", "s2ok")
        self.call()
        text = self.text()
        with mock.patch.object(runner, "compute_set_gate_source_hash",
                               return_value="9" * 64):
            with self.assertRaises(ValueError):
                self.call()
        self.assertEqual(self.text(), text)

    def test_new_trial_invalidates_and_recomputes(self):
        # 退行: 集合ゲート後の新規計上試行で旧行を再利用する (fingerprint 失効を無視する) と赤
        self.trial("ORB-E0", "s2ok")
        self.call()
        n_calls = len(self.fake.calls)
        self.trial("ORB-E4", "s15rej")
        res = self.call()
        self.assertIs(res.reused, False)
        self.assertEqual(len(self.set_rows()), 2)
        self.assertEqual(len(self.zero_rows()), 2)
        self.assertGreater(len(self.fake.calls), n_calls)
        self.assertEqual(self.set_rows()[-1]["stage2_set_gate"], res.payload)

    def test_ledger_change_during_computation_aborts_without_rows(self):
        # 退行: 計算中 (リプレイ中) に台帳へ新規試行が加わっても +0 行・集合ゲート行を書く、例外にしないと赤
        self.trial("ORB-E0", "s2ok")
        self.fake.on_call = lambda: self.trial("ORB-W30-E0", "s15rej")
        with self.assertRaises(ValueError) as cm:
            self.call()
        self.assertRegex(str(cm.exception), "changed")
        self.assertEqual(self.zero_rows(), [])
        self.assertEqual(self.set_rows(), [])


# ---------------------------------------------------------------- OOS 窓照合 (SP-18 S1)

class TestExpectedOosWindow(Case):
    def test_expected_oos_days_is_required_keyword(self):
        # 退行: expected_oos_days を省略できる (デフォルト値が付く・必須でなくなる) と赤
        self.trial("ORB-E0", "s2ok")
        before = self.text()
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS, expected_evaluator_hash=self.EH,
                  cost_cfg=COST, math_cfg=MATH, locked=LOCKED,
                  engine_cfg=EngineConfig())
        with mock.patch.object(g1_runner, "run_historical_replay", self.fake):
            with self.assertRaises(TypeError):
                runner.run_stage2_set_gate(_days(), **kw)
        self.assertEqual(self.text(), before)
        self.assertEqual(self.fake.calls, [])

    def test_oos_window_mismatch_refused_without_rows(self):
        # 退行: days の OOS 窓と凍結窓の不一致 (片日差し替え・余分な日・欠け) を通す、リプレイ後や台帳記録後に止めると赤
        cases = {
            "one_day_replaced": [OOS[0], OOS[1] + timedelta(days=1)],
            "extra_expected_day": OOS + [OOS[-1] + timedelta(days=31)],
            "missing_expected_day": OOS[:1],
        }
        for name, expected in cases.items():
            with self.subTest(name):
                self.reset()
                self.assert_refused(lambda: self.trial("ORB-E0", "s2ok"),
                                    expected_oos_days=expected)
                self.assertEqual(self.fake.calls, [])

    def test_invalid_expected_oos_days_refused_without_rows(self):
        # 退行: expected_oos_days が None・空・datetime 混入・重複・非昇順でも照合を素通りする、台帳に書いてから止めると赤
        cases = {
            "none": None,
            "empty": [],
            "datetime": [datetime(OOS[0].year, OOS[0].month, OOS[0].day),
                         OOS[1]],
            "duplicate": [OOS[0], OOS[0], OOS[1]],
            "descending": [OOS[1], OOS[0]],
        }
        for name, expected in cases.items():
            with self.subTest(name):
                self.reset()
                self.assert_refused(lambda: self.trial("ORB-E0", "s2ok"),
                                    expected_oos_days=expected)
                self.assertEqual(self.fake.calls, [])

    def test_reuse_path_still_checks_oos_window(self):
        # 退行: 既存の集合ゲート行がある (冪等再利用で早期 return する) 場合に OOS 窓照合を飛ばして再利用ペイロードを返すと赤
        self.trial("ORB-E0", "s2ok")
        self.trial("ORB-E4", "s15rej")
        first = self.call()
        self.assertIs(first.reused, False)
        text = self.text()
        n_calls = len(self.fake.calls)
        with self.assertRaises(ValueError):
            self.call(expected_oos_days=[OOS[0], OOS[1] + timedelta(days=1)])
        self.assertEqual(self.text(), text)
        self.assertEqual(len(self.fake.calls), n_calls)
        # 一致する凍結窓なら従来どおり再利用される (照合が再利用自体を壊さない)
        again = self.call()
        self.assertIs(again.reused, True)
        self.assertEqual(again.payload, first.payload)


# ---------------------------------------------------------------- 構造 (AST)

RUNNER_TREE = ast.parse((SRC_PKG / "sp15_set_runner.py").read_text(
    encoding="utf-8"))


def _called_names(tree):
    out = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Name):
                out.append(f.id)
            elif isinstance(f, ast.Attribute):
                out.append(f.attr)
    return out


class TestStructure(unittest.TestCase):
    def test_runner_does_not_call_stage2_body_v1_or_sensitivity(self):
        # 退行: ランナーが run_stage2 本体・V-1 対照・感度・sp13 ゲート一式・sp11 の記録関数・素のリプレイを呼ぶ、層リプレイ口が Train／IS全域の2回でなくなると赤
        called = _called_names(RUNNER_TREE)
        for name in ("run_stage2", "run_control_test", "evaluate_stage2_gates",
                     "run_sensitivity", "evaluate_stage2_sensitivity",
                     "run_historical_replay", "run_layer",
                     "record_stage2_result", "record_stage2_gate_runs",
                     "record_futility_judgement", "run_futility_from_days"):
            self.assertNotIn(name, called, name)
        self.assertEqual(called.count("_run_layer_result"), 2)

    def test_runner_does_not_open_data_or_default_ledger(self):
        # 退行: ランナーが data/ や本番台帳の既定位置を自分で開く、open を直接呼ぶと赤
        for n in ast.walk(RUNNER_TREE):
            if isinstance(n, ast.Constant) and isinstance(n.value, str):
                self.assertNotRegex(n.value, r"(^|[^A-Za-z_])data/")
            if isinstance(n, ast.Name):
                self.assertNotIn(n.id, ("for_project", "default_trial_ledger_path",
                                        "TRIAL_LEDGER_RELATIVE_PATH", "open"))
            if isinstance(n, ast.Attribute):
                self.assertNotIn(n.attr, ("for_project", "default_trial_ledger_path",
                                          "TRIAL_LEDGER_RELATIVE_PATH"))

    def test_runner_outside_sp10_evaluator_closure(self):
        # 退行: sp10 の evaluator 閉包に SP-15 のモジュールが入る (evaluator_hash が集合ゲートの変更で変わる)、閉包の件数 (33。UCAP-2 SP-13配線で ucap2 2ファイル、SP-19 N5 の NONORB 拒否で nonorb_preregistry、SP-16 P1 の NATR 拒否で natr_filter が加わった) が変わると赤
        files = sp10.evaluator_source_files()
        self.assertEqual(len(files), 33)
        self.assertFalse([f for f in files if "sp15_" in f])

    def test_source_hash_covers_runner_gate_and_class_table(self):
        # 退行: set_gate_source_hash がランナー・純粋選抜・分類表・事前登録台帳のソースを含まない、決定論でない、sha256 でないと赤
        files = runner.set_gate_source_files()
        for name in ("sp15_set_runner.py", "sp15_set_gate.py",
                     "sp15_candidate_classes.py", "preregistry.py",
                     "range_window_candidates.py", "natr_filter.py",
                     "nonorb_preregistry.py"):
            self.assertIn(f"daytrade_bot/{name}", files)
        h1 = runner.compute_set_gate_source_hash()
        self.assertEqual(h1, runner.compute_set_gate_source_hash())
        self.assertRegex(h1, r"^[0-9a-f]{64}$")

    def test_result_type_has_no_numeric_fields(self):
        # 退行: 戻り値型に PF・往復数・損益・Sharpe 等の欄を足すと赤
        import dataclasses
        self.assertEqual([f.name for f in dataclasses.fields(
            runner.SetGateRunResult)], ["payload", "reused"])


if __name__ == "__main__":
    unittest.main()
