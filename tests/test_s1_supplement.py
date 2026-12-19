"""S-1／K-1／V-1追補 (s1_supplement) の単体テスト。

各テストは「どの退行で赤になるか」を1行コメントで明記する。
"""
import sys
import tempfile
import unittest
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.replay import DayInput
from daytrade_bot.s1_supplement import (
    MAX_OOS_FAMILY, MAX_OOS_TOTAL, NeighborhoodGate, OosReadBlocked, OosUnlock,
    assess_stage1_unit_fills, discrete_neighborhood, expand_discrete_sensitivity,
    guard_oos_load, intraday_equal_weight_benchmark, limit_fill_price,
    neighborhood_gate,
)
from daytrade_bot.strategy_orb import MinuteBar
from daytrade_bot.trial_ledger import TrialLedger

JST = ZoneInfo("Asia/Tokyo")
IS_DAYS = [date(2025, 1, 6), date(2025, 1, 7)]
OOS_DAYS = [date(2025, 6, 2), date(2025, 6, 3)]
DIGEST = "a" * 64
FAM = "orb"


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


def _unlock(**kw):
    base = dict(dataset_digest=DIGEST, strategy_family=FAM,
                stage3_explicit=True, recorded_in_ledger=True)
    base.update(kw)
    return OosUnlock(**base)


class FakeLedger:
    def __init__(self, total, family):
        self.total, self.family, self.calls = total, family, []

    def oos_open_counts(self, dataset_digest, strategy_family=None):
        self.calls.append((dataset_digest, strategy_family))
        return self.total if strategy_family is None else self.family


class TestOosReadGuard(unittest.TestCase):
    def test_no_overlap_returns_sorted_tuple(self):
        # 退行: IS のみの要求まで遮断する／ソート・タプル化をやめると赤
        got = guard_oos_load(list(reversed(IS_DAYS)), stage="stage1", oos_dates=OOS_DAYS)
        self.assertEqual(got, tuple(IS_DAYS))

    def test_stage1_overlap_blocked(self):
        # 退行: Stage1 で OOS 日を1日でも読めてしまうと赤
        with self.assertRaises(OosReadBlocked):
            guard_oos_load(IS_DAYS + OOS_DAYS[:1], stage="stage1", oos_dates=OOS_DAYS)

    def test_stage2_overlap_blocked_even_with_unlock(self):
        # 退行: Stage2 で解錠指定を渡すと OOS が開いてしまうと赤
        with self.assertRaises(OosReadBlocked):
            guard_oos_load(OOS_DAYS, stage="stage2", oos_dates=OOS_DAYS, unlock=_unlock())

    def test_invalid_stage_value_error(self):
        # 退行: 未知の stage 名を素通し (既定許可) にすると赤
        for s in ("stage0", "Stage3", "", None):
            with self.assertRaises(ValueError):
                guard_oos_load(IS_DAYS, stage=s, oos_dates=OOS_DAYS)

    def test_datetime_in_dates_rejected(self):
        # 退行: datetime 混入で日付照合がすり抜けても検出しなくなると赤
        with self.assertRaises(ValueError):
            guard_oos_load([datetime(2025, 6, 2, 9, 0)], stage="stage1", oos_dates=OOS_DAYS)

    def test_stage3_without_unlock_blocked(self):
        # 退行: Stage3 なら解錠指定なしで OOS を読めてしまうと赤
        with self.assertRaises(OosReadBlocked):
            guard_oos_load(OOS_DAYS, stage="stage3", oos_dates=OOS_DAYS)

    def test_stage3_incomplete_unlock_blocked(self):
        # 退行: 明示フラグ・台帳記録・digest/family のいずれかが欠けても通すと赤
        bad = [_unlock(stage3_explicit=False), _unlock(recorded_in_ledger=False),
               _unlock(dataset_digest=""), _unlock(strategy_family="  "),
               _unlock(dataset_digest=None)]
        for u in bad:
            with self.subTest(u=u), self.assertRaises(OosReadBlocked):
                guard_oos_load(OOS_DAYS, stage="stage3", oos_dates=OOS_DAYS, unlock=u)

    def test_stage3_total_limit_blocked(self):
        # 退行: 全体開封回数の上限 (4) 到達後も開封できると赤
        led = FakeLedger(total=MAX_OOS_TOTAL, family=0)
        with self.assertRaises(OosReadBlocked):
            guard_oos_load(OOS_DAYS, stage="stage3", oos_dates=OOS_DAYS,
                           unlock=_unlock(), trial_ledger=led)

    def test_stage3_family_limit_blocked(self):
        # 退行: 同一系統の開封上限 (2) 到達後も開封できる／系統で数えないと赤
        led = FakeLedger(total=0, family=MAX_OOS_FAMILY)
        with self.assertRaises(OosReadBlocked):
            guard_oos_load(OOS_DAYS, stage="stage3", oos_dates=OOS_DAYS,
                           unlock=_unlock(), trial_ledger=led)
        self.assertIn((DIGEST, None), led.calls)
        self.assertIn((DIGEST, FAM), led.calls)

    def test_stage3_valid_unlock_passes(self):
        # 退行: 正常解錠 (上限未満) まで遮断する／件数照会の引数を誤ると赤
        led = FakeLedger(total=MAX_OOS_TOTAL - 1, family=MAX_OOS_FAMILY - 1)
        got = guard_oos_load(OOS_DAYS + IS_DAYS, stage="stage3", oos_dates=OOS_DAYS,
                             unlock=_unlock(), trial_ledger=led)
        self.assertEqual(got, tuple(sorted(OOS_DAYS + IS_DAYS)))
        self.assertEqual(sorted(led.calls, key=str), sorted([(DIGEST, None), (DIGEST, FAM)], key=str))

    def test_stage3_with_real_trial_ledger(self):
        # 退行: 実 TrialLedger の oos_unseal 計数と接続できない／上限判定がずれると赤
        with tempfile.TemporaryDirectory() as td:
            led = TrialLedger(Path(td) / "ledger.jsonl")

            def unseal(rule):
                # 開封は昇格元候補のSP-12正規形ISが前提
                _seed_sp12_candidate(led, dataset_digest=DIGEST, aux_dataset_digest="b" * 64, rolls_digest="c" * 64, evaluator_hash="ev1",
                                     rule_spec_hash=rule, strategy_family=FAM)
                led.record("oos_unseal", dataset_digest=DIGEST, aux_dataset_digest="b" * 64, rolls_digest="c" * 64, evaluator_hash="ev1",
                           rule_spec_hash=rule, strategy_family=FAM, stage=3)

            unseal("r1")
            self.assertEqual(guard_oos_load(OOS_DAYS, stage="stage3", oos_dates=OOS_DAYS,
                                            unlock=_unlock(), trial_ledger=led), tuple(OOS_DAYS))
            unseal("r2")
            with self.assertRaises(OosReadBlocked):
                guard_oos_load(OOS_DAYS, stage="stage3", oos_dates=OOS_DAYS,
                               unlock=_unlock(), trial_ledger=led)


class TestStage1UnitFills(unittest.TestCase):
    def test_sub_unit_only_candidate_rejected(self):
        # 退行: 参加率キャップで 100株未満 (0株) しか成立しない候補が Stage1 を通ると赤
        a = assess_stage1_unit_fills("c1", [0] * 50, minimum_effective_fills=30)
        self.assertFalse(a.passed)
        self.assertEqual(a.effective_fills, 0)
        self.assertEqual(a.reason, "insufficient_effective_unit_fills")

    def test_threshold_boundary(self):
        # 退行: 実効件数 == 最低基準を棄却する／基準未満を通す (境界の向き違い) と赤
        ok = assess_stage1_unit_fills("c2", [100] * 30 + [0] * 5)
        self.assertTrue(ok.passed)
        self.assertIsNone(ok.reason)
        self.assertEqual((ok.effective_fills, ok.minimum_required), (30, 30))
        ng = assess_stage1_unit_fills("c3", [200] * 29 + [0] * 10)
        self.assertFalse(ng.passed)

    def test_empty_rejected(self):
        # 退行: 約定0件の候補を通す (空列の素通し) と赤
        a = assess_stage1_unit_fills("c4", [])
        self.assertFalse(a.passed)
        self.assertEqual(a.effective_fills, 0)

    def test_invalid_quantities_value_error(self):
        # 退行: 端株・負数・bool・非int の約定株数を黙って数える／無視すると赤
        for bad in ([50], [-100], [True], [100.0], [Decimal("100")], ["100"]):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                assess_stage1_unit_fills("c5", bad)

    def test_invalid_minimum_value_error(self):
        # 退行: 最低基準 0・負・bool を許してふるいが無効化されると赤
        for bad in (0, -1, True, 1.5):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                assess_stage1_unit_fills("c6", [100], minimum_effective_fills=bad)


class TestDiscreteNeighborhood(unittest.TestCase):
    def test_basic_and_floor(self):
        # 退行: 近傍の向き・昇順が崩れる／0以下を含めると赤
        self.assertEqual(discrete_neighborhood(15), (14, 15, 16))
        self.assertEqual(discrete_neighborhood(1), (1, 2))
        self.assertEqual(discrete_neighborhood(2, step=5), (2, 7))

    def test_invalid_args(self):
        # 退行: bool・0・負・非int の中心/ステップを受け付けると赤
        for c in (0, -1, True, 1.0):
            with self.subTest(c=c), self.assertRaises(ValueError):
                discrete_neighborhood(c)
        with self.assertRaises(ValueError):
            discrete_neighborhood(3, step=0)
        with self.assertRaises(ValueError):
            discrete_neighborhood(3, step=False)

    def test_expand_product_dedup_and_order(self):
        # 退行: 直積の重複排除漏れ／キー昇順の決定論的順序が崩れると赤
        got = expand_discrete_sensitivity({"range_minutes": 15, "k": 1})
        self.assertEqual(len(got), 2 * 3)
        self.assertEqual(len({tuple(sorted(d.items())) for d in got}), len(got))
        self.assertEqual(got[0], {"k": 1, "range_minutes": 14})
        self.assertEqual(got[-1], {"k": 2, "range_minutes": 16})
        self.assertEqual([list(d) for d in got], [["k", "range_minutes"]] * 6)
        self.assertEqual(got, expand_discrete_sensitivity({"k": 1, "range_minutes": 15}))

    def test_expand_empty_value_error(self):
        # 退行: 空マッピングを空結果で素通しすると赤
        with self.assertRaises(ValueError):
            expand_discrete_sensitivity({})


class TestNeighborhoodGate(unittest.TestCase):
    def test_majority_and_median_pass(self):
        # 退行: 過半数＋中央値>0 を満たす近傍を不合格にすると赤
        g = neighborhood_gate([Decimal("5"), Decimal("3"), Decimal("-1")])
        self.assertEqual(g, NeighborhoodGate(True, 3, 2, Decimal("3")))

    def test_half_is_not_majority(self):
        # 退行: ちょうど半数を「過半数」と扱うと赤 (偶数件の中央値は中間2値平均)
        g = neighborhood_gate([Decimal("10"), Decimal("4"), Decimal("-1"), Decimal("-2")])
        self.assertFalse(g.passed)
        self.assertEqual(g.passing, 2)
        self.assertEqual(g.median_net, Decimal("1.5"))

    def test_median_nonpositive_fails(self):
        # 退行: 過半数でも中央値<=0 を合格にすると赤
        g = neighborhood_gate([1, 1, 0, -100, -100, 1, 0])
        self.assertFalse(g.passed)

    def test_empty_not_fabricated(self):
        # 退行: 空列で合格・中央値0 などを捏造すると赤
        self.assertEqual(neighborhood_gate([]), NeighborhoodGate(False, 0, 0, None))

    def test_non_finite_rejected(self):
        # 退行: NaN/Inf/bool が集計へ漏出すると赤
        for bad in (float("nan"), float("inf"), Decimal("NaN"), Decimal("-Infinity"), True, "1"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                neighborhood_gate([Decimal(1), bad])


def _bar(d, hh, mm, o, c=None, low=None, tz=JST):
    o = Decimal(str(o))
    c = o if c is None else Decimal(str(c))
    lo = min(o, c) if low is None else Decimal(str(low))
    return MinuteBar(ts=datetime(d.year, d.month, d.day, hh, mm, tzinfo=tz),
                     open=o, high=max(o, c), low=lo, close=c, volume=1000)


class TestIntradayBenchmark(unittest.TestCase):
    D1, D2 = date(2026, 1, 5), date(2026, 1, 6)

    def _days(self):
        d1, d2 = self.D1, self.D2
        day1 = DayInput(trading_date=d1, prev_closes={}, bars_by_code={
            # A: E0 (1020-1000)/1000=+0.02, E4 (1010-1000)/1000=+0.01
            "A": [_bar(d1, 15, 20, 1020), _bar(d1, 9, 0, 1000), _bar(d1, 11, 20, 1010)],
            # B: 15:20以降の実在バー無し→最終close 490: E0 -0.02 / E4 11:25 open 520: +0.04
            "B": [_bar(d1, 9, 0, 500), _bar(d1, 11, 25, 520), _bar(d1, 15, 19, 495, c=490)],
            "C": [],                                   # バー無し→除外
            "D": [_bar(d1, 9, 0, 0), _bar(d1, 15, 20, 10)],  # entry<=0→除外
        })
        day2 = DayInput(trading_date=d2, prev_closes={}, bars_by_code={
            # A: E0 15:21 open 206: +0.03 / E4 11:30 open 202: +0.01
            "A": [_bar(d2, 9, 0, 200), _bar(d2, 11, 30, 202), _bar(d2, 15, 21, 206)],
        })
        return [day1, day2]

    def test_hand_calculated_e0(self):
        # 退行: 出口参照 (15:20以降最初の open／無ければ最終 close)・除外規則・均等平均・bps換算のずれで赤
        # (0.02 - 0.02 + 0.03) / 3 * 10000 = 100
        self.assertEqual(intraday_equal_weight_benchmark(self._days()), Decimal("100"))

    def test_hand_calculated_e4(self):
        # 退行: E4 の出口時刻 11:20 を使わない／バー順序に依存すると赤
        # (0.01 + 0.04 + 0.01) / 3 * 10000 = 200
        self.assertEqual(intraday_equal_weight_benchmark(self._days(), exit_variant="E4"),
                         Decimal("200"))

    def test_timezone_converted_to_jst(self):
        # 退行: UTC 表記の aware ts を JST へ変換せず出口時刻を誤判定すると赤
        d = self.D1
        day = DayInput(trading_date=d, prev_closes={}, bars_by_code={"A": [
            _bar(d, 0, 0, 100, tz=timezone.utc),    # 09:00 JST
            _bar(d, 6, 20, 101, tz=timezone.utc),   # 15:20 JST
        ]})
        self.assertEqual(intraday_equal_weight_benchmark([day]), Decimal("100"))

    def test_empty_none_and_invalid_variant(self):
        # 退行: 対象0件で 0 を捏造する／不正な出口区分を既定へ丸めると赤
        self.assertIsNone(intraday_equal_weight_benchmark([]))
        d = self.D1
        self.assertIsNone(intraday_equal_weight_benchmark(
            [DayInput(trading_date=d, prev_closes={}, bars_by_code={"C": []})]))
        with self.assertRaises(ValueError):
            intraday_equal_weight_benchmark(self._days(), exit_variant="E1")

    def test_naive_ts_rejected(self):
        # 退行: naive datetime を暗黙にローカル解釈して出口時刻がずれると赤
        d = self.D1
        b = MinuteBar(ts=datetime(2026, 1, 5, 9, 0), open=Decimal(100), high=Decimal(100),
                      low=Decimal(100), close=Decimal(100), volume=1)
        with self.assertRaises(ValueError):
            intraday_equal_weight_benchmark(
                [DayInput(trading_date=d, prev_closes={}, bars_by_code={"A": [b]})])


class TestLimitFill(unittest.TestCase):
    D = date(2026, 1, 5)
    LIMIT = Decimal("1000")

    def test_touch_only_no_fill(self):
        # 退行: low == limit のタッチだけで約定させると赤
        nb = _bar(self.D, 9, 31, 1005, c=1003, low=1000)
        self.assertIsNone(limit_fill_price(signal_bar_close_confirmed=True,
                                           limit_price=self.LIMIT, next_bar=nb))

    def test_penetration_fills_at_limit(self):
        # 退行: 1呼値下抜け貫通 (low < limit) で約定しない／約定値が指値でないと赤
        nb = _bar(self.D, 9, 31, 1005, c=1003, low=999)
        self.assertEqual(limit_fill_price(signal_bar_close_confirmed=True,
                                          limit_price=self.LIMIT, next_bar=nb), self.LIMIT)

    def test_above_limit_no_fill(self):
        # 退行: 次バー安値が指値より上でも約定させると赤
        nb = _bar(self.D, 9, 31, 1010, c=1008, low=1001)
        self.assertIsNone(limit_fill_price(signal_bar_close_confirmed=True,
                                           limit_price=self.LIMIT, next_bar=nb))

    def test_unconfirmed_same_bar_no_fill(self):
        # 退行: シグナルバー未確定 (同一バー内タッチ) で約定させると赤
        nb = _bar(self.D, 9, 31, 1005, c=990, low=980)
        self.assertIsNone(limit_fill_price(signal_bar_close_confirmed=False,
                                           limit_price=self.LIMIT, next_bar=nb))

    def test_no_next_bar_no_fill(self):
        # 退行: 次実在バー無しで約定を捏造すると赤
        self.assertIsNone(limit_fill_price(signal_bar_close_confirmed=True,
                                           limit_price=self.LIMIT, next_bar=None))

    def test_invalid_limit_value_error(self):
        # 退行: 0・負・NaN・Inf・float の指値を受け付けると赤
        nb = _bar(self.D, 9, 31, 1005, low=999)
        for bad in (Decimal(0), Decimal(-1), Decimal("NaN"), Decimal("Infinity"), 1000.0, 1000):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                limit_fill_price(signal_bar_close_confirmed=True, limit_price=bad, next_bar=nb)


if __name__ == "__main__":
    unittest.main()
