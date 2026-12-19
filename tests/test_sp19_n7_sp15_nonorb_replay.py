"""SP-19 N7: sp15 集合ゲートランナーの NONORB 本番再リプレイのテスト。

合成データのみ (data/・実データ・台帳実物は読まない)。CAND3 は実リプレイ
(run_historical_replay 本物) で集合ゲートを通し、CAND1 は封印入力の入口
検査とバインディングの fail-closed を固定する (CAND1 ドライバ自体は N4、
封印入力の構築は N3 のテストが担保)。
各テストには「どの退行で赤になるか」を1行で明記する。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import sp11_stage2_record as sp11  # noqa: E402
from daytrade_bot import sp15_set_runner as runner  # noqa: E402
from daytrade_bot import sp10_stage2_gate as sp10  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams)
from daytrade_bot.sp15_candidate_classes import candidate_class_table  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, STAGE_2, STAGE_FUTILITY, TrialLedger)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
BASIS = sp11.STAGE2_SHARPE_BASIS
OK = "stage2_gate_ok"
TABLE = candidate_class_table()
CAND3_ID = "CAND3-E0"
CAND1_ID = "CAND1-E0"
MATH = G1MathConfig(capital_c2=CAP)
LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                            alpha_stop_p75=Decimal("0.02"),
                            p_max=Decimal("1250"))
COST = CostConfig()
ENGINE = EngineConfig(volume_participation_rate=None)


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
CODE = "72030"


def _bar(d, hh, mm, o, h, l, c, v=10000):
    return MinuteBar(
        ts=datetime.combine(d, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def _cand3_day(d):
    # 決済価格を日ごとに変えて Train Sharpe の分散を 0 でなくし、負け日も
    # 混ぜて minimax PF を有限にする (全勝だと PF=Infinity で L2 が拒否する)
    exit_px = (1120, 1090, 1030, 1150, 1060)[DATES.index(d) % 5]
    bars = [_bar(d, 9, 0, 1000, 1005, 998, 1004),
            _bar(d, 10, 0, 1004, 1020, 1003, 1018),
            _bar(d, 11, 30, 1018, 1030, 1015, 1030),
            _bar(d, 12, 30, 1030, 1040, 1029, 1038, v=20000),
            _bar(d, 12, 31, 1039, 1042, 1036, 1040),
            _bar(d, 15, 20, exit_px, exit_px + 1, exit_px - 1, exit_px)]
    return DayInput(trading_date=d, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")})


class _Trap(Mapping):
    def __getitem__(self, k):
        raise AssertionError("OOS content touched")

    def __iter__(self):
        raise AssertionError("OOS content touched")

    def __len__(self):
        raise AssertionError("OOS content touched")

    def __contains__(self, k):
        raise AssertionError("OOS content touched")


def _oos_day(d):
    t = _Trap()
    return DayInput(trading_date=d, bars_by_code=t, prev_closes=t,
                    topix500_codes=t, sector_map=t, rvol_by_code=t,
                    adj_factors=t, ranked_codes=t)


def _days():
    return [_cand3_day(d) for d in IS_DATES] + [_oos_day(d) for d in OOS]


def _expected_train_sharpe():
    days = _days()
    is_days = days[:len(IS_DATES)]
    entry = TABLE[CAND3_ID]
    intents = runner._nonorb_intents(
        entry, entry.rule_spec_hashes[0], is_days=is_days, cand1_inputs=None)
    train_days = is_days[:len(TRAIN)]
    train_intents = {d: v for d, v in intents.items() if d in set(TRAIN)}
    result = g1_runner._run_layer_result(
        train_days, orb_params=OrbParams(), cost_cfg=COST, math_cfg=MATH,
        locked=LOCKED, engine_cfg=ENGINE, external_intents=train_intents)
    series = sp11._train_return_series(days, result.trades, CAP)
    return sp11._sharpe_text(series), len(result.trades)


class TestCand3ProductionReplay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.EH = sp10.compute_stage2_evaluator_hash()
        cls.sharpe, cls.train_trades = _expected_train_sharpe()

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)
        e = TABLE[CAND3_ID]
        key = dict(dataset_digest=D, aux_dataset_digest=AUX,
                   rolls_digest=ROLLS, evaluator_hash=self.EH,
                   rule_spec_hash=e.rule_spec_hashes[0],
                   strategy_family=e.strategy_family, candidate_id=CAND3_ID,
                   exit_variant=e.exit_variant)
        self.led.record("candidate_eval", stage=STAGE_FUTILITY,
                        outcome=OUTCOME_COMPLETED,
                        futility_detail={"days": 12}, **key)
        detail = {"validation_codes": ["validation_ok"], "sharpe_basis": BASIS,
                  "sharpe_observations": 12, "gate_codes": [OK]}
        self.led.record("candidate_eval", stage=STAGE_2,
                        outcome=OUTCOME_COMPLETED, is_sharpe=self.sharpe,
                        stage2_detail=detail, **key)

    def tearDown(self):
        self._td.cleanup()

    def call(self, **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS, expected_evaluator_hash=self.EH,
                  cost_cfg=COST, math_cfg=MATH, locked=LOCKED,
                  engine_cfg=ENGINE, expected_oos_days=OOS)
        kw.update(over)
        return runner.run_stage2_set_gate(_days(), **kw)

    def rows(self):
        if not self.path.exists():
            return []
        return [json.loads(x)
                for x in self.path.read_text(encoding="utf-8").splitlines()]

    def test_cand3_replayed_by_runner_and_recorded(self):
        # 退行: CAND3 資格候補を外部列で計算する・リプレイせずに選抜する、
        # Train Sharpe 照合を省く、+0 行／集合ゲート行を書かない、OOS に触れると赤
        self.assertGreater(self.train_trades, 0)
        res = self.call()
        self.assertFalse(res.reused)
        members = {m["candidate_id"]: m["codes"]
                   for m in res.payload["members"]}
        self.assertIn(CAND3_ID, members)
        kinds = [r["kind"] for r in self.rows()]
        self.assertEqual(kinds.count("stage2_set_gate"), 1)
        self.assertEqual(kinds.count("stress_sensitivity"), 1)

    def test_second_call_reuses_row(self):
        # 退行: NONORB 本番経路の集合ゲート行が fingerprint 再利用で止まらない
        # (再リプレイや +0 行の再追記が起きる) と赤 (MINOR-3 の置き換え)
        first = self.call()
        n_rows = len(self.rows())
        second = self.call()
        self.assertTrue(second.reused)
        self.assertEqual(second.payload, first.payload)
        self.assertEqual(len(self.rows()), n_rows)

    def test_intents_cover_is_only(self):
        # 退行: 意図生成が Locked OOS 日まで及ぶ (OOS DayInput の中身に触れる)
        # ・Train／Validation のどちらかが欠けると赤
        entry = TABLE[CAND3_ID]
        intents = runner._nonorb_intents(
            entry, entry.rule_spec_hashes[0], is_days=_days()[:len(IS_DATES)],
            cand1_inputs=None)
        self.assertEqual(sorted(intents), sorted(IS_DATES))
        self.assertTrue(all(len(v) == 1 for v in intents.values()))


class TestCand1IntentInputs(unittest.TestCase):
    def test_missing_inputs_refused(self):
        # 退行: CAND1 の封印入力が無い・IS 日が欠けるのに意図を作る (黙って
        # 0 件にして Sharpe 不一致へ化けさせる) と赤
        entry = TABLE[CAND1_ID]
        is_days = _days()[:len(IS_DATES)]
        with self.assertRaises(ValueError):
            runner._nonorb_intents(entry, entry.rule_spec_hashes[0],
                                   is_days=is_days, cand1_inputs=None)
        with self.assertRaises(ValueError):
            runner._nonorb_intents(entry, entry.rule_spec_hashes[0],
                                   is_days=is_days, cand1_inputs={})

    def test_tampered_hash_refused(self):
        # 退行: 未知・改ざん rule_spec_hash を CAND1／CAND3 のパラメータへ
        # 束縛してリプレイすると赤
        for cid in (CAND1_ID, CAND3_ID):
            with self.subTest(cid):
                entry = TABLE[cid]
                with self.assertRaises(ValueError):
                    runner._nonorb_intents(entry, "0" * 64,
                                           is_days=_days()[:len(IS_DATES)],
                                           cand1_inputs={})

    def test_bad_cand1_input_structure_refused(self):
        # 退行: cand1_inputs_by_date の構造 (datetime キー・封印入力でない値・
        # 日付／銘柄の対応ずれ) を通すと赤
        good_day = IS_DATES[0]
        cases = [
            {datetime(2025, 1, 1, tzinfo=JST): {}},
            {good_day: {"72030": object()}},
            ["not-a-mapping"],
        ]
        for bad in cases:
            with self.subTest(bad=type(bad).__name__):
                with self.assertRaises(ValueError):
                    runner._normalize_cand1_inputs(bad)


if __name__ == "__main__":
    unittest.main()
