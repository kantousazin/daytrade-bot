"""SP-18 S7: sp15 集合ゲートの filter_derived (NATR) 本番再リプレイ配線のテスト。

合成値・一時台帳のみを使う (data/・実データ・台帳実物は読まない)。
tests/test_sp15_set_runner.py／test_sp17_set_runner.py と違い、リプレイは
偽物に差し替えず replay.run_historical_replay の実物を通す (NATR フィルター
が集合ゲートのリプレイで実際に効くことを固定するため)。分足の組み方は
tests/test_replay.py の前例 (レンジ 9:00-9:14 H1010/L990、9:15 ブレイク、
9:16 始値約定、ストップ 1000) に合わせ、勝ち日は 15:20 強制決済、負け日は
9:20 のギャップでストップ決済にする (PF 有限・M3 合格)。
台帳の is_sharpe は、テスト内で「NATR 有効エンジン＋binding の OrbParams」で
Train を直接リプレイした結果から作る (ハードコードしない)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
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
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import natr_filter  # noqa: E402
from daytrade_bot import sp10_stage2_gate as sp10  # noqa: E402
from daytrade_bot import sp11_stage2_record as sp11  # noqa: E402
from daytrade_bot import sp15_set_runner as runner  # noqa: E402
from daytrade_bot import sp17_set_inputs  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.sp15_candidate_classes import candidate_class_table  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402
from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, STAGE_2, STAGE_FUTILITY, TrialLedger,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
BASIS = sp11.STAGE2_SHARPE_BASIS
CODE = "AAAA"
TABLE = candidate_class_table()
NATR_ID = "ORB-NATR14-E0"
assert TABLE[NATR_ID].classification == "filter_derived"
_SPEC, NATR_PARAMS, THETA = natr_filter.binding_for(NATR_ID)
assert THETA == Decimal("0.010")
NATR_HIGH = Decimal("0.015")   # θ 以上 (エントリー許可)
NATR_LOW = Decimal("0.005")    # θ 未満 (natr_below_threshold で不許可)

# 呼値1円・CostConfig 既定の前提は tests/test_replay.py と同じ
MATH = G1MathConfig(capital_c2=CAP, loss_streak_k=6)
LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                            alpha_stop_p75=Decimal("0.02"),
                            p_max=Decimal("1250"))
COST = CostConfig()
# 出来高キャップは小出来高 fixture に合わせて無効 (test_replay の run() と同じ)。
# NATR は付けない (付けるのはランナーの役目)
BASE = EngineConfig(volume_participation_rate=None)
# ランナーとは独立に組み立てた「NATR 有効エンジン」(台帳 is_sharpe の作成用)
NATR_ENGINE = EngineConfig(volume_participation_rate=None,
                           exit_variant=_SPEC.exit_variant,
                           apply_natr_filter=True, natr_theta=THETA)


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


def _bar(d, hh, mm, o, h, l, c, v=100):
    return MinuteBar(ts=datetime.combine(d, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def _bars(d, win: bool):
    out = [_bar(d, 9, m, 1000, 1010, 990, 1000) for m in range(15)]
    out.append(_bar(d, 9, 15, 1015, 1021, 1015, 1020, 200))   # ブレイク
    out.append(_bar(d, 9, 16, 1030, 1035, 1028, 1032))        # 約定バー
    if win:
        out.append(_bar(d, 15, 20, 1100, 1102, 1098, 1100))   # 強制決済
    else:
        out.append(_bar(d, 9, 20, 990, 992, 985, 988))        # ギャップでストップ
        out.append(_bar(d, 15, 20, 990, 992, 988, 990))
    return out


def _days(low_dates=()):
    """IS 18日 (k%3==2 が負け日) は natr_by_code を持ち、OOS は触ると例外。"""
    out = []
    for k, d in enumerate(IS_DATES):
        natr = NATR_LOW if d in low_dates else NATR_HIGH
        out.append(DayInput(trading_date=d,
                            bars_by_code={CODE: _bars(d, k % 3 != 2)},
                            prev_closes={CODE: Decimal("1000")},
                            natr_by_code={CODE: natr}))
    for d in OOS:
        t = _Trap()
        out.append(DayInput(trading_date=d, bars_by_code=t, prev_closes=t,
                            topix500_codes=t, sector_map=t, rvol_by_code=t,
                            natr_by_code=t, adj_factors=t, ranked_codes=t))
    return out


def _direct(days, dates, engine=NATR_ENGINE):
    """binding の OrbParams＋指定エンジンで、指定日の層を直接リプレイする。"""
    keep = set(dates)
    layer = [x for x in days if x.trading_date in keep]
    return tuple(run_historical_replay(
        layer, orb_params=NATR_PARAMS, cost_cfg=COST, math_cfg=MATH,
        locked=LOCKED, engine_cfg=engine).trades)


def _train_sharpe(days, train_trades):
    return sp11._sharpe_text(sp11._train_return_series(days, train_trades, CAP))


class Case(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.EH = sp10.compute_stage2_evaluator_hash()

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)

    def tearDown(self):
        self._td.cleanup()

    def text(self):
        return self.path.read_text(encoding="utf-8") if self.path.exists() else ""

    def rows(self):
        return [json.loads(x) for x in self.text().splitlines()]

    def trial_s2ok(self, cid, sharpe):
        e = TABLE[cid]
        key = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
                   evaluator_hash=self.EH, rule_spec_hash=e.rule_spec_hashes[0],
                   strategy_family=e.strategy_family, candidate_id=cid,
                   exit_variant=e.exit_variant)
        self.led.record("candidate_eval", stage=STAGE_FUTILITY,
                        outcome=OUTCOME_COMPLETED,
                        futility_detail={"days": 12}, **key)
        detail = {"validation_codes": ["validation_ok"], "sharpe_basis": BASIS,
                  "sharpe_observations": 12, "gate_codes": ["stage2_gate_ok"]}
        self.led.record("candidate_eval", stage=STAGE_2,
                        outcome=OUTCOME_COMPLETED, is_sharpe=sharpe,
                        stage2_detail=detail, **key)

    def call(self, days, **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS, expected_evaluator_hash=self.EH,
                  cost_cfg=COST, math_cfg=MATH, locked=LOCKED,
                  engine_cfg=BASE, expected_oos_days=OOS)
        kw.update(over)
        return runner.run_stage2_set_gate(days, **kw)

    def assert_refused_unchanged(self, days, msg_re, **over):
        before = self.text()
        spy = mock.Mock(wraps=g1_runner.run_historical_replay)
        with mock.patch.object(g1_runner, "run_historical_replay", spy):
            with self.assertRaises(ValueError) as cm:
                self.call(days, **over)
        self.assertEqual(self.text(), before)
        self.assertRegex(str(cm.exception), msg_re)
        return cm.exception, spy


class TestNatrInternalReplay(Case):
    def test_natr_only_set_completes_without_external_trades(self):
        # 退行: filter_derived 資格候補を external_trades 無しで拒否する ("not implemented" のまま)、NATR 無効／binding 以外の OrbParams・θ でリプレイして台帳 Train Sharpe と食い違う、RG-3 に内部リプレイ以外の列を渡す、+0 行・集合ゲート行を記録しないと赤
        days = _days()
        train = _direct(days, TRAIN)
        self.assertEqual(len(train), len(TRAIN))   # 前提: 全 Train 日で約定する fixture
        self.trial_s2ok(NATR_ID, _train_sharpe(days, train))
        expected_is = _direct(days, IS_DATES)

        real = sp17_set_inputs.build_rg3_inputs
        with mock.patch.object(sp17_set_inputs, "build_rg3_inputs",
                               wraps=real) as spy:
            res = self.call(days)
        self.assertIs(res.reused, False)
        self.assertEqual(spy.call_count, 1)
        self.assertEqual(tuple(spy.call_args.kwargs["candidate_trades"]),
                         expected_is)
        codes = {m["candidate_id"]: m["codes"] for m in res.payload["members"]}
        # 往復数が少ない合成 fixture なので RG-3 で落ちる (選抜はされない)
        self.assertIn("sp15_rg3_round_trips_failed", codes[NATR_ID])
        self.assertEqual(res.payload["selected"], [])
        kinds = [r["kind"] for r in self.rows()]
        self.assertEqual(kinds[-2:], ["stress_sensitivity", "stage2_set_gate"])
        self.assertEqual(self.rows()[-1]["stage2_set_gate"], res.payload)
        self.assertEqual(self.rows()[-2]["candidate_id"], NATR_ID)

    def test_m3_uses_the_natr_engine_of_the_replay(self):
        # 退行: M3 メタ計算 (m3_metas_from_replay) に渡す engine がリプレイに使った NATR 有効 engine と別物 (exit_variant だけ差し替えた NATR 無し等) になると赤
        days = _days()
        self.trial_s2ok(NATR_ID, _train_sharpe(days, _direct(days, TRAIN)))
        replay_engines, m3_engines = [], []
        real_replay = g1_runner.run_historical_replay
        real_m3 = runner.m3_metas_from_replay

        def replay_spy(*a, **kw):
            replay_engines.append(kw["engine_cfg"])
            return real_replay(*a, **kw)

        def m3_spy(*a, **kw):
            m3_engines.append(kw["engine_cfg"])
            return real_m3(*a, **kw)

        with mock.patch.object(g1_runner, "run_historical_replay", replay_spy), \
                mock.patch.object(runner, "m3_metas_from_replay", m3_spy):
            self.call(days)
        self.assertEqual(len(replay_engines), 2)          # Train／IS全域
        self.assertEqual(replay_engines[0], replay_engines[1])
        self.assertEqual(m3_engines, [replay_engines[0]])
        # = BASE に変種と binding の θ で NATR を付けたもの (ランナーと独立に構築)
        self.assertEqual(m3_engines[0], NATR_ENGINE)

    def test_below_theta_day_changes_train_sharpe_and_is_refused(self):
        # 退行: 集合ゲートのリプレイで NATR フィルターが効かない (natr_by_code が θ 未満の日のトレードを落とさない) と、台帳 (全日 θ 以上の時の) Train Sharpe と一致して通ってしまい赤
        high_days = _days()
        sharpe_high = _train_sharpe(high_days, _direct(high_days, TRAIN))
        low_days = _days(low_dates={TRAIN[0]})        # 勝ち日1日を θ 未満にする
        low_train = _direct(low_days, TRAIN)
        self.assertEqual(len(low_train), len(TRAIN) - 1)
        sharpe_low = _train_sharpe(low_days, low_train)
        self.assertNotEqual(sharpe_low, sharpe_high)   # 前提: その日が落ちると Sharpe が変わる
        # NATR を付けないリプレイなら θ 未満の日も落ちず、高 NATR 時と同じ Sharpe になる
        no_natr = _direct(low_days, TRAIN, engine=BASE)
        self.assertEqual(_train_sharpe(low_days, no_natr), sharpe_high)

        self.trial_s2ok(NATR_ID, sharpe_high)
        exc, _ = self.assert_refused_unchanged(low_days, "sharpe")
        self.assertNotIn(sharpe_high, str(exc))
        self.assertNotIn(sharpe_low, str(exc))

    def test_below_theta_day_matches_ledger_built_with_natr(self):
        # 退行: 低 NATR 日を含む days で、NATR 有効の直接リプレイから作った台帳 Sharpe と集合ゲートの再計算が一致しない (ランナーが NATR を付けない・θ が binding と違う) と赤
        low_days = _days(low_dates={TRAIN[0]})
        self.trial_s2ok(NATR_ID, _train_sharpe(low_days, _direct(low_days, TRAIN)))
        res = self.call(low_days)
        self.assertEqual([m["candidate_id"] for m in res.payload["members"]],
                         [NATR_ID])


class TestRefusals(Case):
    def test_external_trades_with_filter_derived_key_refused(self):
        # 退行: external_trades に filter_derived のキーを渡すと本番リプレイが外部列で差し替わる・黙って無視される、リプレイを始めてから止める、行を残すと赤
        days = _days()
        self.trial_s2ok(NATR_ID, _train_sharpe(days, _direct(days, TRAIN)))
        for ext in ({NATR_ID: ()}, {NATR_ID: _direct(days, IS_DATES)}):
            with self.subTest(n=len(ext[NATR_ID])):
                _, spy = self.assert_refused_unchanged(
                    days, "filter_derived", external_trades=ext)
                self.assertEqual(spy.call_count, 0)

    def test_base_engine_with_natr_filter_refused(self):
        # 退行: 呼び出し側の base engine_cfg に NATR が付いていても受け付ける (ORB ベースライン・overlap 相手まで NATR で汚染される)、リプレイ後に止める、行を残すと赤
        days = _days()
        self.trial_s2ok(NATR_ID, _train_sharpe(days, _direct(days, TRAIN)))
        natr_base = EngineConfig(volume_participation_rate=None,
                                 apply_natr_filter=True, natr_theta=THETA)
        _, spy = self.assert_refused_unchanged(days, "NATR",
                                               engine_cfg=natr_base)
        self.assertEqual(spy.call_count, 0)


if __name__ == "__main__":
    unittest.main()
