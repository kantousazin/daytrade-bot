"""SP-19 N5: sp10 の NONORB 手順1拒否と、sp6／g1_runner の external_intents 通し口のテスト。

合成値・一時台帳のみを使う (data/ や実データは読まない)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
フィクスチャは test_sp6_futility (Loop B: LB_MATH／LB_LOCKED／_bar_day) と
test_s1_replay_wiring (PluginOrderIntent: ref=1020・stop=1000・ts=09:15) に揃える。
"""
from __future__ import annotations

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
from daytrade_bot import sp6_futility as sp6  # noqa: E402
from daytrade_bot import sp10_stage2_gate as sp10  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.g1_runner import (  # noqa: E402
    LAYER_TRAIN, cost2x_config, filter_days, split_layers,
)
from daytrade_bot.nonorb_preregistry import NONORB_REGISTRY  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.sp6_futility import (  # noqa: E402
    DECISION_REJECT, REASON_N_BELOW_MIN, judge_futility,
    record_futility_judgement, run_futility_from_days,
)
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot.strategy_plugin import PluginOrderIntent  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
CODE = "11111"

LB_MATH = G1MathConfig(capital_c2=CAP, loss_streak_k=6, min_subuniverse_size=1)
LB_LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                               alpha_stop_p75=Decimal("0.02"),
                               p_max=Decimal("1250"))
NO_VOLCAP = EngineConfig(volume_participation_rate=None)

CAND1 = "RVOL_VWAP_PULLBACK_LONG"
CAND3 = "AM_PM_SESSION_CONTINUATION_MOMENTUM"
ORB_ATTRS = dict(strategy_family="orb", candidate_id="CAND1-E0", exit_variant="E0")


def _months(n, y, m):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        out.append((y + dy, mm + 1))
    return out


def _monthly(n=20, y=2025, m=1):
    # test_sp10_stage2_gate と同じ: 各月の最初の平日
    out = []
    for yy, mm in _months(n, y, m):
        d = date(yy, mm, 1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


def _lb_dates(n=20):
    # test_sp6_futility の Loop B と同じ毎月15日 (2024-12 起点)
    return [date(y, m, 15) for y, m in _months(n, 2024, 12)]


def _bar_day(d: date) -> DayInput:
    # test_sp6_futility._bar_day と同じ構成 (内部 ORB なら1日1往復が成立する)
    base = datetime.combine(d, time(9, 0), tzinfo=JST)
    bars = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(15)]
    bars.append(MinuteBar(ts=base + timedelta(minutes=15), open=Decimal("1015"),
                          high=Decimal("1025"), low=Decimal("1012"),
                          close=Decimal("1020"), volume=200))
    bars.append(MinuteBar(ts=base + timedelta(minutes=16), open=Decimal("1030"),
                          high=Decimal("1035"), low=Decimal("1028"),
                          close=Decimal("1032"), volume=100))
    bars.append(MinuteBar(ts=datetime.combine(d, time(15, 20), tzinfo=JST),
                          open=Decimal("1040"), high=Decimal("1042"),
                          low=Decimal("1038"), close=Decimal("1040"), volume=100))
    return DayInput(trading_date=d, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")})


def _intent(d: date) -> PluginOrderIntent:
    # test_s1_replay_wiring と同じ形: 09:15 シグナル、09:16 約定
    return PluginOrderIntent(symbol=CODE, ref_price=Decimal("1020"),
                             stop_price=Decimal("1000"),
                             ts=datetime.combine(d, time(9, 15), tzinfo=JST))


def _must_not_run(*args, **kwargs):
    raise AssertionError("must not run before the NONORB rejection")


# ---------------------------------------------------------------- sp10 NONORB 拒否

class TestSp10NonorbRejection(unittest.TestCase):
    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.path = Path(self._td.name) / "trial_ledger.jsonl"
        self.led = TrialLedger(self.path)
        # 既存の ORB futility 行を1本置き、台帳のバイト列が変わらないことを見る
        record_futility_judgement(
            self.led, judge_futility(_monthly(12), [], [], CAP),
            dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
            evaluator_hash="seed-eval", rule_spec_hash="seed", **ORB_ATTRS)
        self.days = [DayInput(trading_date=d, bars_by_code={}, prev_closes={})
                     for d in _monthly(20)]

    def tearDown(self):
        self._td.cleanup()

    def bytes_(self):
        return self.path.read_bytes()

    def kw(self, **over):
        kw = dict(ledger=self.led, dataset_digest=D, aux_dataset_digest=AUX,
                  rolls_digest=ROLLS,
                  expected_evaluator_hash=sp10.compute_stage2_evaluator_hash(),
                  rule_spec_hash="r1", strategy_family=CAND1,
                  candidate_id="CAND1-E0", exit_variant="E0",
                  orb_params=OrbParams(), cost_cfg=CostConfig(),
                  math_cfg=LB_MATH, locked=LB_LOCKED, engine_cfg=NO_VOLCAP)
        kw.update(over)
        return kw

    def call_guarded(self, **over):
        # 拒否より後の処理 (hash 計算・台帳確認・futility・記録・ゲート・Stage 2) は全て呼ばれたら赤
        kw = self.kw(**over)
        names = ("compute_stage2_evaluator_hash", "_precheck_ledger",
                 "run_futility_from_days", "record_futility_judgement",
                 "evaluate_stage2_gates", "record_stage2_gate_runs",
                 "require_futility_gate", "run_stage2", "record_stage2_result")
        patches = [mock.patch.object(sp10, n, _must_not_run) for n in names]
        for p in patches:
            p.start()
        try:
            return sp10.run_stage2_with_futility_gate(self.days, **kw)
        finally:
            for p in patches:
                p.stop()

    def test_registry_attrs_rejected_without_ledger_write(self):
        # 退行: NONORB 正規属性 (CAND1-E0/E4・CAND3-E0 とその entry_system) の試行を受け入れて ORB リプレイ結果を NONORB 試行として記録する、または拒否前に台帳を読み書き・hash 計算・futility を行うと赤
        cases = [(s.candidate_id, s.entry_system, s.exit_variant)
                 for s in NONORB_REGISTRY]
        self.assertIn(("CAND1-E0", CAND1, "E0"), cases)
        self.assertIn(("CAND3-E0", CAND3, "E0"), cases)
        before = self.bytes_()
        for cid, fam, ev in cases:
            with self.subTest(cid):
                with self.assertRaisesRegex(ValueError, "NONORB"):
                    self.call_guarded(candidate_id=cid, strategy_family=fam,
                                      exit_variant=ev)
                self.assertEqual(self.bytes_(), before)

    def test_entry_system_rejected_regardless_of_candidate_id(self):
        # 退行: strategy_family が NONORB の entry_system でも candidate_id が台帳外・None・別系統なら通してしまうと赤
        before = self.bytes_()
        for fam in (CAND1, CAND3):
            for cid in (None, "X-1", "CAND3-E0" if fam == CAND1 else "CAND1-E0"):
                with self.subTest(fam=fam, cid=cid):
                    with self.assertRaisesRegex(ValueError, "NONORB"):
                        self.call_guarded(strategy_family=fam, candidate_id=cid)
                    self.assertEqual(self.bytes_(), before)

    def test_rejection_precedes_hash_check_and_ledger_type_check(self):
        # 退行: NONORB 拒否が手順1でなく、evaluator_hash 照合・ledger 型確認・days 検証の後に来る (順序が崩れる) と赤
        before = self.bytes_()
        with self.assertRaisesRegex(ValueError, "NONORB"):
            sp10.run_stage2_with_futility_gate(
                self.days, **self.kw(expected_evaluator_hash="wrong-hash"))
        with self.assertRaisesRegex(ValueError, "NONORB"):
            sp10.run_stage2_with_futility_gate(
                self.days, **self.kw(ledger=None))
        with self.assertRaisesRegex(ValueError, "NONORB"):
            sp10.run_stage2_with_futility_gate([], **self.kw())
        self.assertEqual(self.bytes_(), before)

    def test_orb_family_with_cand_id_not_rejected(self):
        # 退行: candidate_id だけで NONORB と判定し、既存テストの汎用 ORB 属性 (strategy_family="orb", candidate_id="CAND1-E0") まで拒否すると赤
        for cid in ("CAND1-E0", "CAND1-E4", "CAND3-E0", None):
            with self.subTest(cid):
                self.assertIsNone(sp10.reject_nonorb_trial("orb", cid))
        # 入口全体でも NONORB 拒否を通過し、次の evaluator_hash 照合で止まる
        before = self.bytes_()
        with self.assertRaises(ValueError) as cm:
            sp10.run_stage2_with_futility_gate(
                self.days, **self.kw(expected_evaluator_hash="wrong-hash",
                                     **ORB_ATTRS))
        self.assertNotIn("NONORB", str(cm.exception))
        self.assertIn("evaluator_hash mismatch", str(cm.exception))
        self.assertEqual(self.bytes_(), before)

    def test_closure_includes_nonorb_preregistry(self):
        # 退行: sp10 が NONORB 台帳を import しない (拒否の真実源が閉包外になる)、閉包件数が 33 (SP-16 P1 で natr_filter 追加後) からずれる、余計なファイルが混入すると赤
        files = sp10.evaluator_source_files()
        self.assertEqual(len(files), 33)
        self.assertIn("daytrade_bot/nonorb_preregistry.py", files)


# ---------------------------------------------------------------- sp6 通し口

class TestSp6ExternalIntentsPassthrough(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dates = _lb_dates()
        cls.days = [_bar_day(d) for d in cls.dates]
        cls.train_dates = split_layers(cls.dates)[LAYER_TRAIN]
        assert list(cls.train_dates) == cls.dates[:12]
        cls.train_days = filter_days(cls.days, cls.train_dates)
        # Train 内の2日だけにインテント (内部 ORB なら 12 往復、外部駆動なら 2 往復)
        cls.train_intents = {cls.dates[0]: (_intent(cls.dates[0]),),
                             cls.dates[3]: (_intent(cls.dates[3]),)}

    def run_wrapper(self, **kw):
        return run_futility_from_days(self.days, math_cfg=LB_MATH,
                                      locked=LB_LOCKED, engine_cfg=NO_VOLCAP, **kw)

    def direct_judgement(self, intents):
        base = CostConfig()
        common = dict(orb_params=OrbParams(), math_cfg=LB_MATH, locked=LB_LOCKED,
                      engine_cfg=NO_VOLCAP, external_intents=intents)
        normal = run_historical_replay(self.train_days, cost_cfg=base, **common)
        cost2x = run_historical_replay(self.train_days,
                                       cost_cfg=cost2x_config(base), **common)
        return judge_futility(self.train_dates, normal.trades, cost2x.trades, CAP)

    def test_passthrough_matches_direct_train_replays(self):
        # 退行: external_intents をリプレイへ渡さない (内部 ORB の 12 往復で判定する)、片方のリプレイにしか渡さない、Train 以外で判定すると赤
        j = self.run_wrapper(external_intents=self.train_intents)
        want = self.direct_judgement(self.train_intents)
        self.assertEqual(j, want)
        self.assertEqual((j.decision, j.reasons), (want.decision, want.reasons))
        self.assertEqual((j.round_trips, j.cost2x_round_trips),
                         (want.round_trips, want.cost2x_round_trips))
        self.assertEqual(j.return_series, want.return_series)
        # コスト2倍側は本フィクスチャでは約定0件になる (直接リプレイでも同値。
        # 件数の固定でなく直接リプレイとの一致が本テストの担保)
        self.assertEqual((j.days, j.round_trips), (12, 2))
        self.assertEqual(j.cost2x_round_trips, want.cost2x_round_trips)

    def test_out_of_train_intents_dropped_before_replay(self):
        # 退行: Validation／OOS 日付のインテントを絞らずにリプレイへ渡し replay が ValueError を上げる、または Train 外のインテントで判定が変わると赤
        mixed = dict(self.train_intents)
        mixed[self.dates[12]] = (_intent(self.dates[12]),)  # IS-Validation 初日
        mixed[self.dates[19]] = (_intent(self.dates[19]),)  # Locked OOS
        # 絞らずに渡すと replay が拒否する (この退行を捕まえる前提の確認)
        with self.assertRaises(ValueError):
            run_historical_replay(self.train_days, orb_params=OrbParams(),
                                  cost_cfg=CostConfig(), math_cfg=LB_MATH,
                                  locked=LB_LOCKED, engine_cfg=NO_VOLCAP,
                                  external_intents=mixed)
        j = self.run_wrapper(external_intents=mixed)
        self.assertEqual(j, self.run_wrapper(external_intents=self.train_intents))

    def test_both_replays_get_same_train_only_mapping(self):
        # 退行: 通常とコスト2倍で別のインテントを渡す、Train 外の日付キーを残す、Train 内のキーを落とすと赤
        mixed = dict(self.train_intents)
        mixed[self.dates[12]] = (_intent(self.dates[12]),)
        real = sp6.run_historical_replay
        seen = []

        def spy(ds, **kw):
            seen.append(kw)
            return real(ds, **kw)

        with mock.patch.object(sp6, "run_historical_replay", spy):
            self.run_wrapper(external_intents=mixed)
        self.assertEqual(len(seen), 2)
        self.assertIs(seen[0]["external_intents"], seen[1]["external_intents"])
        self.assertEqual(seen[0]["external_intents"], self.train_intents)
        self.assertEqual(sorted(kw["cost_cfg"].cost_multiplier for kw in seen),
                         [Decimal("1"), Decimal("2")])

    def test_default_behavior_unchanged(self):
        # 退行: 既定 (引数なし／None) で external_intents をリプレイへ渡す (空 Mapping 等で外部駆動になり往復が 0 になる)、従来の判定が変わると赤
        real = sp6.run_historical_replay
        seen = []

        def spy(ds, **kw):
            seen.append(kw)
            return real(ds, **kw)

        with mock.patch.object(sp6, "run_historical_replay", spy):
            a = self.run_wrapper()
            b = self.run_wrapper(external_intents=None)
        self.assertEqual(a, b)
        self.assertEqual(len(seen), 4)
        for kw in seen:
            self.assertNotIn("external_intents", kw)
        # 変更前と同じ結果 (test_sp6_futility の Loop B 実リプレイと同値)
        self.assertEqual((a.days, a.round_trips), (12, 12))
        self.assertEqual((a.decision, a.reasons),
                         (DECISION_REJECT, (REASON_N_BELOW_MIN,)))


# ---------------------------------------------------------------- g1 通し口

class TestG1RunLayerResultPassthrough(unittest.TestCase):
    def setUp(self):
        self.dates = _lb_dates(3)
        self.days = [_bar_day(d) for d in self.dates]
        self.intents = {self.dates[1]: (_intent(self.dates[1]),)}
        self.common = dict(orb_params=OrbParams(), cost_cfg=CostConfig(),
                           math_cfg=LB_MATH, locked=LB_LOCKED,
                           engine_cfg=NO_VOLCAP)

    def test_intents_passed_through_unchanged(self):
        # 退行: _run_layer_result が external_intents を受けない・リプレイへ渡さない・加工して渡すと赤 (sp15 が直接呼ぶプラグイン経路の口)
        got = g1_runner._run_layer_result(self.days, external_intents=self.intents,
                                          **self.common)
        want = run_historical_replay(self.days, external_intents=self.intents,
                                     **self.common)
        self.assertEqual(got.trades, want.trades)
        self.assertEqual(dict(got.rejected_counts), dict(want.rejected_counts))
        self.assertEqual(len(got.trades), 1)
        real = g1_runner.run_historical_replay
        seen = []

        def spy(ds, **kw):
            seen.append(kw)
            return real(ds, **kw)

        with mock.patch.object(g1_runner, "run_historical_replay", spy):
            g1_runner._run_layer_result(self.days, external_intents=self.intents,
                                        **self.common)
        self.assertIs(seen[0]["external_intents"], self.intents)

    def test_default_omits_intents(self):
        # 退行: 既定で external_intents=None 等をリプレイへ渡す、または内部 ORB 経路の結果が変わると赤
        got = g1_runner._run_layer_result(self.days, **self.common)
        want = run_historical_replay(self.days, **self.common)
        self.assertEqual(got.trades, want.trades)
        self.assertEqual(dict(got.rejected_counts), dict(want.rejected_counts))
        self.assertEqual(len(got.trades), 3)
        real = g1_runner.run_historical_replay
        seen = []

        def spy(ds, **kw):
            seen.append(kw)
            return real(ds, **kw)

        with mock.patch.object(g1_runner, "run_historical_replay", spy):
            g1_runner._run_layer_result(self.days, **self.common)
        self.assertNotIn("external_intents", seen[0])


if __name__ == "__main__":
    unittest.main()
