import sys, unittest
from dataclasses import replace
from datetime import date, datetime, timedelta
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.g3_section_c import (
    G3CDayRecord, G3CRecoveryEvidence, evaluate_g3_section_c)

START = date(2026, 1, 5)
ZERO = dict(process_crashes=0, reconciler_mismatches=0, orphan_orders=0,
            residual_shares_1523=0, api_rate_limit_errors=0,
            cash_only_violation_attempts=0, settlement_violation_attempts=0)
FULL = G3CRecoveryEvidence(True, True, True, True)
OFF = "off"  # 非稼働日マーカー


def rec(d, rt=0, operated=True, **faults):
    return G3CDayRecord(d, operated, rt, **{**ZERO, **faults})


def spread(n_days, total):
    """n_days 日に total 往復を均等配分した日次往復数。"""
    base, extra = divmod(total, n_days)
    return [base + (1 if i < extra else 0) for i in range(n_days)]


def build(spec):
    """spec の各要素: int=往復数のクリーン日 / OFF=非稼働日 / dict=障害日。"""
    ds = tuple(START + timedelta(days=i) for i in range(len(spec)))
    rs = []
    for d, s in zip(ds, spec):
        if s == OFF:
            rs.append(rec(d, operated=False))
        elif isinstance(s, dict):
            rs.append(rec(d, **s))
        else:
            rs.append(rec(d, s))
    return ds, rs


def recovery_spec(pre_days=19, pre_rt=50, post_days=20, post_rt=50,
                  fault=None):
    """pre クリーン日 + 障害1日（往復0）+ post クリーン日。"""
    fault = fault or {"reconciler_mismatches": 1}
    return spread(pre_days, pre_rt) + [fault] + spread(post_days, post_rt)


class TestNoFaultPath(unittest.TestCase):
    def test_clean_pass(self):
        # 退行検知: 全日稼働・全カウンタ0を落とす、または停止/HALTを立てると赤
        v = evaluate_g3_section_c(*build([3] * 5))
        self.assertTrue(v.passed, v.reasons)
        self.assertFalse(v.halt_required)
        self.assertFalse(v.stop_required)
        self.assertEqual(v.fault_days, ())

    def test_no_fault_path_does_not_rejudge_sample_size(self):
        # 退行検知: 障害なし経路で G3 A の40日/100往復を二重判定すると赤
        v = evaluate_g3_section_c(*build([1] * 3))
        self.assertTrue(v.passed, v.reasons)

    def test_non_operated_day_blocks(self):
        # 退行検知: 非稼働日を残建玉0株100%の証拠として通すと赤
        v = evaluate_g3_section_c(*build([3, 3, OFF, 3]))
        self.assertFalse(v.passed)
        self.assertIn("non_operated_day_present", v.reasons)
        self.assertFalse(v.stop_required)
        self.assertEqual(v.non_operated_dates, (START + timedelta(days=2),))


class TestFaultClassification(unittest.TestCase):
    def test_each_fatal_type_requires_halt(self):
        # 退行検知: 致命的4種（取引制約は現物/差金の2系統）のどれかでHALTを立てないと赤
        cases = {"reconciler_mismatches": "reconciler_mismatch",
                 "orphan_orders": "orphan_order",
                 "residual_shares_1523": "residual_position_1523",
                 "cash_only_violation_attempts": "cash_only_violation_attempt",
                 "settlement_violation_attempts": "settlement_violation_attempt"}
        for field, code in cases.items():
            with self.subTest(field=field):
                v = evaluate_g3_section_c(*build([3, {field: 1}, 3]))
                fault_day = START + timedelta(days=1)
                self.assertTrue(v.halt_required)
                self.assertEqual(v.halt_dates, (fault_day,))
                self.assertTrue(v.stop_required)
                self.assertEqual(v.fault_days[0].fatal_reasons, (code,))
                self.assertFalse(v.passed)

    def test_residual_one_share_is_fatal_without_exception(self):
        # 退行検知: 特別気配等の例外を発明し残建玉1株をHALT対象外にすると赤
        v = evaluate_g3_section_c(*build([{"residual_shares_1523": 1}]))
        self.assertTrue(v.halt_required)

    def test_non_fatal_stop_without_halt(self):
        # 退行検知: クラッシュ/レート制限で停止を要求しない、またはHALTフラグを立てると赤
        for field, code in (("process_crashes", "process_crash"),
                            ("api_rate_limit_errors", "api_rate_limit_error")):
            with self.subTest(field=field):
                v = evaluate_g3_section_c(*build([3, {field: 2}]))
                self.assertTrue(v.stop_required)
                self.assertFalse(v.halt_required)
                self.assertEqual(v.halt_dates, ())
                self.assertEqual(v.stop_dates, (START + timedelta(days=1),))
                self.assertEqual(v.fault_days[0].non_fatal_reasons, (code,))
                self.assertFalse(v.fault_days[0].halt_required)
                self.assertFalse(v.passed)

    def test_multiple_reasons_collected(self):
        # 退行検知: 同日・複数日の理由コードを取りこぼすと赤
        v = evaluate_g3_section_c(*build([
            {"process_crashes": 1, "orphan_orders": 1}, 3,
            {"api_rate_limit_errors": 1}]))
        self.assertEqual(v.fault_days[0].fatal_reasons, ("orphan_order",))
        self.assertEqual(v.fault_days[0].non_fatal_reasons, ("process_crash",))
        self.assertEqual(v.halt_dates, (START,))
        self.assertEqual(v.stop_dates, (START, START + timedelta(days=2)))
        self.assertEqual(set(v.all_reason_codes),
                         {"orphan_order", "process_crash", "api_rate_limit_error"})
        self.assertEqual(v.last_fault_date, START + timedelta(days=2))


class TestFaultRecoveryPath(unittest.TestCase):
    def test_full_recovery_exact_boundaries_pass(self):
        # 退行検知: 復旧完備＋末尾ちょうど20日/50往復＋累積ちょうど40日/100往復を落とすと赤
        v = evaluate_g3_section_c(*build(recovery_spec()), FULL)
        self.assertTrue(v.passed, v.reasons)
        self.assertTrue(v.halt_required)
        self.assertEqual((len(v.clean_run_dates), v.clean_run_round_trips),
                         (20, 50))
        self.assertEqual((v.cumulative_operating_days, v.cumulative_round_trips),
                         (40, 100))
        self.assertGreater(v.clean_run_dates[0], v.last_fault_date)

    def test_non_fatal_fault_also_needs_recovery(self):
        # 退行検知: 非致命的障害なら復旧手続きなしで通すと赤
        spec = recovery_spec(fault={"process_crashes": 1})
        self.assertFalse(evaluate_g3_section_c(*build(spec)).passed)
        self.assertTrue(evaluate_g3_section_c(*build(spec), FULL).passed)

    def test_fault_without_recovery_evidence_fails(self):
        # 退行検知: 復旧証拠欠落を捏造して通す/理由を残さないと赤
        v = evaluate_g3_section_c(*build(recovery_spec()))
        self.assertFalse(v.passed)
        self.assertEqual(v.reasons, ("recovery_evidence_missing",))

    def test_any_recovery_false_fails(self):
        # 退行検知: 復旧4条件のどれか1つが False でも通すと赤
        fields = {"cause_identified": "recovery_cause_not_identified",
                  "code_fixed": "recovery_code_not_fixed",
                  "regression_test_added": "recovery_regression_test_not_added",
                  "user_approved": "recovery_user_not_approved"}
        for field, code in fields.items():
            with self.subTest(field=field):
                ev = replace(FULL, **{field: False})
                v = evaluate_g3_section_c(*build(recovery_spec()), ev)
                self.assertFalse(v.passed)
                self.assertEqual(v.reasons, (code,))

    def test_trailing_19_days_fails(self):
        # 退行検知: 再開後19営業日で通すと赤
        v = evaluate_g3_section_c(
            *build(recovery_spec(pre_days=20, post_days=19)), FULL)
        self.assertEqual(v.reasons,
                         ("post_recovery_clean_run_below_20_business_days",))

    def test_trailing_49_round_trips_fails(self):
        # 退行検知: 再開後49往復で通すと赤
        v = evaluate_g3_section_c(
            *build(recovery_spec(pre_rt=51, post_rt=49)), FULL)
        self.assertEqual(v.reasons, ("post_recovery_round_trips_below_50",))

    def test_cumulative_short_fails(self):
        # 退行検知: 累積39営業日や累積99往復で通すと赤
        v = evaluate_g3_section_c(
            *build(recovery_spec(pre_days=18)), FULL)
        self.assertEqual(v.reasons, ("cumulative_operating_days_below_40",))
        v = evaluate_g3_section_c(
            *build(recovery_spec(pre_rt=49)), FULL)
        self.assertEqual(v.reasons, ("cumulative_round_trips_below_100",))

    def test_clean_interval_before_later_fault_not_reused(self):
        # 退行検知: 後の障害より前のクリーン区間を再開後ランとして再利用すると赤
        spec = recovery_spec(post_days=25, post_rt=60) + [
            {"api_rate_limit_errors": 1}] + spread(5, 20)
        v = evaluate_g3_section_c(*build(spec), FULL)
        self.assertFalse(v.passed)
        self.assertEqual(len(v.clean_run_dates), 5)
        self.assertEqual(v.last_fault_date, START + timedelta(days=45))
        self.assertIn("post_recovery_clean_run_below_20_business_days",
                      v.reasons)

    def test_fault_on_last_day_has_empty_run(self):
        # 退行検知: 末尾が障害日なのに直前の区間をランに数えると赤
        spec = spread(40, 100) + [{"orphan_orders": 1}]
        v = evaluate_g3_section_c(*build(spec), FULL)
        self.assertEqual(v.clean_run_dates, ())
        self.assertFalse(v.passed)

    def test_non_operated_day_breaks_trailing_run(self):
        # 退行検知: 再開後の非稼働日を跨いでランを連結すると赤
        spec = (recovery_spec(pre_days=20, post_days=10, post_rt=25)
                + [OFF] + spread(19, 50))
        v = evaluate_g3_section_c(*build(spec), FULL)
        self.assertEqual(len(v.clean_run_dates), 19)
        self.assertIn("post_recovery_clean_run_below_20_business_days",
                      v.reasons)
        self.assertFalse(v.passed)


class TestFailClosedInputs(unittest.TestCase):
    def test_calendar_and_record_errors(self):
        # 退行検知: 空/datetime/逆順カレンダー、重複/欠落/範囲外レコードを黙って通すと赤
        ds, rs = build([1, 1, 1])
        bad = [
            ((), rs),
            ((datetime(2026, 1, 5),) + ds[1:], rs),
            (tuple(reversed(ds)), rs),
            (ds, rs + [rs[0]]),
            (ds, rs[:2]),
            (ds[:2], rs),
            (ds, rs[:2] + ["not-a-record"]),
        ]
        for cal, records in bad:
            with self.subTest(cal=cal, n=len(records)):
                with self.assertRaises(ValueError):
                    evaluate_g3_section_c(cal, records)
        with self.assertRaises(ValueError):
            evaluate_g3_section_c(ds, rs, recovery=True)

    def test_record_field_errors(self):
        # 退行検知: bool/負の件数、datetime日付、bool以外のoperated/復旧証拠を受け付けると赤
        with self.assertRaises(ValueError):
            rec(START, rt=True)
        with self.assertRaises(ValueError):
            rec(START, orphan_orders=-1)
        with self.assertRaises(ValueError):
            rec(START, process_crashes=False)
        with self.assertRaises(ValueError):
            rec(datetime(2026, 1, 5))
        with self.assertRaises(ValueError):
            rec(START, operated=1)
        with self.assertRaises(ValueError):
            G3CRecoveryEvidence(1, True, True, True)

    def test_trades_or_faults_on_non_operated_day_rejected(self):
        # 退行検知: 非稼働日に往復や障害を計上したレコードを黙って受け付けると赤
        with self.assertRaises(ValueError):
            rec(START, rt=1, operated=False)
        for field in ZERO:
            with self.subTest(field=field):
                with self.assertRaises(ValueError):
                    rec(START, operated=False, **{field: 1})


if __name__ == "__main__":
    unittest.main()
