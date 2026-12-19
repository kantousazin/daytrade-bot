"""PRO-3 確定維持ホライズンゲートのテスト。

各テストは退行検知のため、対応する不変条件をコメントで明記する。
合成データのみ（data/ は読まない）。
"""
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.pro3_horizon_gate import (
    EXIT_ALLOWED,
    EXIT_INSUFFICIENT,
    EXIT_PASSED,
    EXIT_UNCONFIRMED,
    HorizonGateLedger,
    HorizonGateRecord,
    classify_interruption,
    dsr_delta_for_rerun,
    evaluate_horizon_gate,
)


def _cal(start: date, n: int):
    """平日のみの営業日カレンダー（合成）。"""
    days = []
    d = start
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


AS_OF = date(2026, 1, 5)  # 月曜
CAL = _cal(AS_OF, 80)


def _eval(**kw):
    args = dict(
        phase="g2", as_of=AS_OF, business_days=CAL,
        deadline=CAL[30], inputs_confirmed=True, records_complete=True,
        account_prerequisite_met=True)
    args.update(kw)
    return evaluate_horizon_gate(**args)


class TestHorizonGate(unittest.TestCase):
    def test_g2_exactly_20_allowed(self):
        # 退行検知: G2の境界ちょうど20営業日をブロックすると開始不能になる
        r = _eval(deadline=CAL[20])
        self.assertEqual(r.horizon_business_days, 20)
        self.assertEqual(r.status, "allowed")
        self.assertEqual(r.exit_code, EXIT_ALLOWED)

    def test_g2_19_blocked_insufficient(self):
        # 退行検知: 19営業日で開始を許すと境界余裕なしにG2へ入る
        r = _eval(deadline=CAL[19])
        self.assertEqual(r.status, "blocked_insufficient_horizon")
        self.assertEqual(r.exit_code, EXIT_INSUFFICIENT)

    def test_pre_g2_threshold_is_5(self):
        # 退行検知: Pre-G2の必要日数がG2と混同されると過剰/過小に塞ぐ
        ok = _eval(phase="pre_g2", deadline=CAL[5])
        ng = _eval(phase="pre_g2", deadline=CAL[4])
        self.assertEqual(ok.status, "allowed")
        self.assertEqual(ng.status, "blocked_insufficient_horizon")
        self.assertEqual(ok.required_business_days, 5)

    def test_unconfirmed_inputs_never_fix_horizon(self):
        # 退行検知: 未確認入力でホライズンを確定扱いすると誤って開始できる
        r = _eval(inputs_confirmed=False)
        self.assertIsNone(r.horizon_business_days)
        self.assertEqual(r.status, "blocked_unconfirmed_inputs")
        self.assertEqual(r.exit_code, EXIT_UNCONFIRMED)

    def test_incomplete_records_block(self):
        # 退行検知: 記録不完全を素通りさせると欠けた実績で期限を数える
        r = _eval(records_complete=False)
        self.assertEqual(r.status, "blocked_unconfirmed_inputs")
        self.assertIsNone(r.horizon_business_days)

    def test_prerequisite_not_true_blocks(self):
        # 退行検知: 口座前提 None/False で satisfied 前提の開始を許さない
        for v in (None, False):
            r = _eval(account_prerequisite_met=v)
            self.assertEqual(r.status, "blocked_unconfirmed_inputs")

    def test_no_deadline_blocks_unconfirmed(self):
        # 退行検知: 期限なしを無期限とみなすと失効直前に開始できる
        r = _eval(deadline=None)
        self.assertEqual(r.status, "blocked_unconfirmed_inputs")
        self.assertIsNone(r.horizon_business_days)

    def test_deadline_passed_exit_code(self):
        # 退行検知: 期限切れを単なる不足と混同すると終了コードで区別できない
        r = _eval(deadline=CAL[0])
        self.assertEqual(r.status, "blocked_deadline_passed")
        self.assertEqual(r.exit_code, EXIT_PASSED)
        self.assertEqual(r.horizon_business_days, 0)

    def test_calendar_must_cover_deadline(self):
        # 退行検知: カレンダー範囲外の期限を数えたつもりで確定させない
        with self.assertRaises(ValueError):
            _eval(deadline=date(2030, 1, 1))

    def test_as_of_must_be_business_day(self):
        # 退行検知: 非営業日の as_of で営業日数をずらして数えない
        with self.assertRaises(ValueError):
            _eval(as_of=date(2026, 1, 3))  # 土曜

    def test_datetime_and_nonbool_rejected(self):
        # 退行検知: datetime や真偽値でない確認フラグを fail-closed にする
        with self.assertRaises(ValueError):
            _eval(as_of=datetime(2026, 1, 5))
        with self.assertRaises(ValueError):
            _eval(inputs_confirmed=1)

    def test_unknown_phase_rejected(self):
        # 退行検知: 未知フェーズの必要日数を捏造しない
        with self.assertRaises(ValueError):
            _eval(phase="g3")


class TestInterruptionAndDsr(unittest.TestCase):
    def test_planned_pause_prohibited(self):
        # 退行検知: G2途中の計画休止を許すとクリーンランが水増しされる
        with self.assertRaises(ValueError):
            classify_interruption(
                kind="planned_pause", reset_recorded=True,
                strategy_changed=False, frozen_fingerprint_same=True)

    def test_disruption_requires_reset_record(self):
        # 退行検知: リセット記録なしの障害再開を許さない
        with self.assertRaises(ValueError):
            classify_interruption(
                kind="disruption", reset_recorded=False,
                strategy_changed=False, frozen_fingerprint_same=True)

    def test_disruption_same_frozen_strategy_dsr_zero(self):
        # 退行検知: 同一凍結戦略の再走にDSRを計上すると試行数が膨らむ
        out = classify_interruption(
            kind="disruption", reset_recorded=True,
            strategy_changed=False, frozen_fingerprint_same=True)
        self.assertTrue(out.rerun_allowed)
        self.assertEqual(out.dsr_delta, 0)

    def test_changed_strategy_dsr_one(self):
        # 退行検知: 変更を伴う再走を +0 にすると多重検定補正が崩れる
        self.assertEqual(dsr_delta_for_rerun(
            strategy_changed=True, frozen_fingerprint_same=True), 1)
        self.assertEqual(dsr_delta_for_rerun(
            strategy_changed=False, frozen_fingerprint_same=False), 1)
        self.assertEqual(dsr_delta_for_rerun(
            strategy_changed=False, frozen_fingerprint_same=True), 0)


class TestLedger(unittest.TestCase):
    def test_append_reload_and_duplicate_rejected(self):
        # 退行検知: 台帳の重複記録で同日の判定を二重計上しない
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "ledger.jsonl"
            led = HorizonGateLedger(path)
            led.record(_eval(), business_day=AS_OF)
            with self.assertRaises(ValueError):
                led.record(_eval(), business_day=AS_OF)
            again = HorizonGateLedger(path)
            self.assertEqual(len(again.records), 1)
            self.assertEqual(again.records[0].status, "allowed")

    def test_record_rejects_secret_and_unknown_fields(self):
        # 退行検知: 台帳へ秘密系・未知フィールドを持ち込ませない
        base = _eval().to_dict() if hasattr(_eval(), "to_dict") else None
        rec = HorizonGateRecord(
            business_day=AS_OF, phase="g2", status="allowed",
            exit_code=0, horizon_business_days=30,
            required_business_days=20)
        d = rec.to_dict()
        for bad in ({"token": "x"}, {"extra": 1}):
            merged = dict(d)
            merged.update(bad)
            with self.assertRaises(ValueError):
                HorizonGateRecord.from_dict(merged)
        self.assertIsNone(base)  # ゲート結果自体は台帳形式を持たない

    def test_ledger_refuses_unterminated_file(self):
        # 退行検知: 改行で終わらない台帳を自動補正して読み直さない
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "ledger.jsonl"
            rec = HorizonGateRecord(
                business_day=AS_OF, phase="g2", status="allowed",
                exit_code=0, horizon_business_days=30,
                required_business_days=20)
            path.write_text(json.dumps(rec.to_dict()), encoding="utf-8")
            with self.assertRaises(ValueError):
                HorizonGateLedger(path)


if __name__ == "__main__":
    unittest.main()
