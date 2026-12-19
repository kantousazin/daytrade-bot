"""K-2 (OOS開封規律の追補) のテスト。

対象: TrialLedger.oos_open_counts、open_and_run_oos 系の trial_ledger 連携
(上限の二重強制＋開封の二重記録)、run_stage2 の IS-Validation 明細遮断。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.g1_runner import (  # noqa: E402
    OosOpenLimitExceeded, OosVault, Stage2Report, open_and_run_oos,
    open_and_run_oos_full, run_stage2,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CODE = "11111"
DIGEST = "a" * 64
_DIGEST_KW = dict(aux_dataset_digest="b" * 64, rolls_digest="c" * 64)
EHASH = "eval-hash"
RHASH = "rule-hash"


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def range_bars(day: date) -> list[MinuteBar]:
    out = []
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    for i in range(15):
        out.append(MinuteBar(ts=base + timedelta(minutes=i),
                             open=Decimal("1000"), high=Decimal("1010"),
                             low=Decimal("990"), close=Decimal("1000"),
                             volume=100))
    return out


def flat_day(day: date) -> DayInput:
    return DayInput(trading_date=day, bars_by_code={CODE: range_bars(day)},
                    prev_closes={CODE: Decimal("1000")})


def breakout_day(day: date) -> DayInput:
    bars = range_bars(day) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),
        bar(day, 9, 16, 1030, 1035, 1028, 1032),
        bar(day, 15, 20, 1040, 1042, 1038, 1040),
    ]
    return DayInput(trading_date=day, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")})


def math_cfg() -> G1MathConfig:
    return G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6)


def locked() -> LockedSizingParams:
    return LockedSizingParams(r_trade=Decimal("2500"),
                              alpha_stop_p75=Decimal("0.02"),
                              p_max=Decimal("1250"))


def month_days(n_months: int, breakout_months: set[int] = frozenset()) -> list[DayInput]:
    """2024-12 起点で n 暦月ぶん、毎月15日に1営業日。breakout_months は月index。"""
    out = []
    y, m = 2024, 12
    for i in range(n_months):
        d = date(y, m, 15)
        out.append(breakout_day(d) if i in breakout_months else flat_day(d))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def stage2(days) -> Stage2Report:
    return run_stage2(days, math_cfg=math_cfg(), locked=locked(),
                      engine_cfg=EngineConfig(volume_participation_rate=None))


def rule_for(family: str) -> str:
    # 2026-12-15裁定: 開封記録は昇格元候補の試行キーで書くため、
    # 系統ごとに別候補 (別 rule_spec_hash) を用意する。
    return f"{RHASH}-{family}"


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


def seed_candidate(ledger: TrialLedger, family: str,
                   digest: str = DIGEST) -> None:
    # SP-12正規形は3行のため、同じ試行が既にあれば再投入しない。
    if any(s["evaluator_hash"] == EHASH
           and s["rule_spec_hash"] == rule_for(family)
           for s in ledger.trial_states(digest)):
        return
    _seed_sp12_candidate(ledger, dataset_digest=digest, **_DIGEST_KW,
                         evaluator_hash=EHASH, rule_spec_hash=rule_for(family),
                         strategy_family=family)


def unseal(ledger: TrialLedger, family: str, digest: str = DIGEST) -> dict:
    seed_candidate(ledger, family, digest)
    return ledger.record("oos_unseal", dataset_digest=digest, **_DIGEST_KW,
                         evaluator_hash=EHASH, rule_spec_hash=rule_for(family),
                         strategy_family=family, stage=3)


class TestOosOpenCounts(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = TrialLedger(Path(self.tmp.name) / "trial.jsonl")

    def tearDown(self):
        self.tmp.cleanup()

    def test_counts_only_unseal_records(self):
        # 退行: candidate_eval 等の他種別まで数えると上限が早期に誤発動して赤
        self.ledger.record("candidate_eval", dataset_digest=DIGEST, **_DIGEST_KW,
                           evaluator_hash=EHASH, rule_spec_hash=RHASH,
                           strategy_family="orb", stage=1)
        unseal(self.ledger, "orb")
        unseal(self.ledger, "orb")
        unseal(self.ledger, "momentum")
        self.assertEqual(self.ledger.oos_open_counts(DIGEST), 3)
        self.assertEqual(self.ledger.oos_open_counts(DIGEST, "orb"), 2)
        self.assertEqual(self.ledger.oos_open_counts(DIGEST, "momentum"), 1)
        self.assertEqual(self.ledger.oos_open_counts("other-digest"), 0)

    def test_counts_reject_bad_keys(self):
        # 退行: 空白付きキーを受け入れると別キー集計で上限回避ができて赤
        with self.assertRaises(ValueError):
            self.ledger.oos_open_counts(" digest")
        with self.assertRaises(ValueError):
            self.ledger.oos_open_counts(DIGEST, "")


class TestTrialLedgerLinkage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.vault = OosVault(base / "oos.jsonl")
        self.ledger = TrialLedger(base / "trial.jsonl")
        self.days = [flat_day(date(2026, 7, 15))]

    def tearDown(self):
        self.tmp.cleanup()

    def open_oos(self, family: str = "orb", **kw):
        kw.setdefault("trial_ledger", self.ledger)
        kw.setdefault("evaluator_hash", EHASH)
        kw.setdefault("rule_spec_hash", rule_for(family))
        if kw["trial_ledger"] is not None:
            seed_candidate(self.ledger, family)
        kw.setdefault("aux_dataset_digest", _DIGEST_KW["aux_dataset_digest"])
        kw.setdefault("rolls_digest", _DIGEST_KW["rolls_digest"])
        return open_and_run_oos(self.vault, DIGEST, family, self.days,
                                math_cfg=math_cfg(), locked=locked(), **kw)

    def test_open_records_unseal_in_both_ledgers(self):
        # 退行: trial_ledger へ記録し忘れると K_OOS の単一真実源がずれて赤
        record, _ = self.open_oos()
        self.assertEqual(record["open_index_total"], 1)
        self.assertEqual(self.ledger.oos_open_counts(DIGEST), 1)
        self.assertEqual(self.ledger.summary(DIGEST)["k_oos"], 1)

    def test_total_limit_enforced_from_trial_ledger_even_if_vault_empty(self):
        # 退行: OosVault 側だけを見ると台帳喪失時に全体5回目の開封が通って赤
        for fam in ("orb", "orb", "momentum", "momentum"):
            unseal(self.ledger, fam)
        with self.assertRaises(OosOpenLimitExceeded):
            self.open_oos("vwap")
        self.assertEqual(self.vault.open_count(DIGEST), 0)  # 枠を消費していない

    def test_family_limit_enforced_from_trial_ledger(self):
        # 退行: 系統別上限を trial_ledger 側で見ないと同一系統3回目が通って赤
        unseal(self.ledger, "orb")
        unseal(self.ledger, "orb")
        with self.assertRaises(OosOpenLimitExceeded):
            self.open_oos("orb")
        self.assertEqual(self.vault.open_count(DIGEST), 0)
        # EIN-4: 片側記録のままでは次回開封を止めるため、金庫側を同じ
        # 既存2件へそろえた後なら、別系統は全体上限 (4) の範囲内で開封できる
        # EIN-5①: _open は試行キー3欄を既定値なしで必須にした。
        idk = dict(evaluator_hash=EHASH, rule_spec_hash=RHASH, candidate_id=None)
        self.vault._open(DIGEST, "orb", **_DIGEST_KW, **idk)
        self.vault._open(DIGEST, "orb", **_DIGEST_KW, **idk)
        record, _ = self.open_oos("momentum")
        self.assertEqual(record["open_index_family"], 1)

    def test_missing_hashes_fail_closed_before_opening(self):
        # 退行: ハッシュ欠落のまま開封すると片台帳だけに記録が残って赤
        with self.assertRaises(ValueError):
            self.open_oos(evaluator_hash=None)
        with self.assertRaises(ValueError):
            self.open_oos(rule_spec_hash=None)
        self.assertEqual(self.vault.open_count(DIGEST), 0)
        self.assertEqual(self.ledger.oos_open_counts(DIGEST), 0)

    def test_full_variant_also_links_trial_ledger(self):
        # 退行: open_and_run_oos_full だけ連携が漏れると3種実行で記録がずれて赤
        seed_candidate(self.ledger, "orb")
        record, *_ = open_and_run_oos_full(
            self.vault, DIGEST, "orb", self.days, math_cfg=math_cfg(),
            locked=locked(), trial_ledger=self.ledger,
            evaluator_hash=EHASH, rule_spec_hash=rule_for("orb"),
            **_DIGEST_KW)
        self.assertEqual(record["open_index_total"], 1)
        self.assertEqual(self.ledger.oos_open_counts(DIGEST, "orb"), 1)

    def test_without_trial_ledger_is_rejected_before_opening(self):
        # 退行: 台帳なし経路が戻るとIS受入照合なしで金庫枠を消費して赤
        with self.assertRaises(TypeError):
            open_and_run_oos(self.vault, DIGEST, "orb", self.days,
                             math_cfg=math_cfg(), locked=locked(),
                             **_DIGEST_KW)
        with self.assertRaisesRegex(ValueError, "trial_ledger is required"):
            open_and_run_oos(self.vault, DIGEST, "orb", self.days,
                             math_cfg=math_cfg(), locked=locked(),
                             trial_ledger=None, evaluator_hash=EHASH,
                             rule_spec_hash=rule_for("orb"), **_DIGEST_KW)
        self.assertEqual(self.vault.open_count(DIGEST), 0)
        self.assertFalse(self.ledger.ledger_path.exists())


class TestStage2InformationBarrier(unittest.TestCase):
    def test_validation_details_never_appear_in_report(self):
        # 退行: Validation のトレード明細がレポートに混入すると赤 (情報遮断)
        # 月index 13 = 2026-01 は IS-Validation 層 (12..17) の内側
        report = stage2(month_days(20, breakout_months={13}))
        self.assertEqual(report.validation_metrics.round_trips, 1)  # 集計は見える
        self.assertFalse(hasattr(report, "validation_result"))
        self.assertFalse(hasattr(report, "validation_trades"))
        payload = report.to_dict()
        self.assertNotIn("trades", payload["is_validation"])
        self.assertEqual(set(payload["is_validation"]), {"metrics", "codes"})
        blob = json.dumps(payload["is_validation"], ensure_ascii=False)
        self.assertNotIn("11111", blob)  # 銘柄コード等の明細情報も漏れない

    def test_train_details_are_viewable(self):
        # 退行: Train の明細まで遮断すると仮説構築の正規ルートが壊れて赤
        report = stage2(month_days(20, breakout_months={0}))
        self.assertEqual(len(report.train_result.trades), 1)
        payload = report.to_dict()
        self.assertEqual(len(payload["is_train"]["trades"]), 1)
        self.assertEqual(payload["is_train"]["trades"][0]["code"], CODE)

    def test_oos_days_in_input_are_not_executed(self):
        # 退行: 入力に含まれる OOS 日を Stage2 が実行してしまうと赤
        # 月index 19 = 2026-07 は Locked OOS 層。ブレイクしても集計へ出ない
        report = stage2(month_days(20, breakout_months={19}))
        self.assertEqual(report.train_metrics.round_trips, 0)
        self.assertEqual(report.validation_metrics.round_trips, 0)

    def test_validation_codes_come_from_aggregates_only(self):
        # 退行: 判定コードが集計と食い違う (負け Validation を ok と返す等) と赤
        report = stage2(month_days(20))  # 全て flat = トレード0件・純益0
        self.assertIn("validation_net_nonpositive", report.validation_codes)
        self.assertIn("validation_pf_below_1_25", report.validation_codes)
        self.assertNotIn("validation_ok", report.validation_codes)

    def test_run_stage2_rejects_empty_days(self):
        # 退行: 空入力を黙って通すと層分割なしの検証が成立してしまうため赤
        with self.assertRaises(ValueError):
            stage2([])


if __name__ == "__main__":
    unittest.main()
