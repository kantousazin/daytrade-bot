"""BKP-4 復元後起動遮断のテスト。各テストは対応する退行で赤になる。"""
import unittest
from datetime import date, datetime

from daytrade_bot.bkp4_restore_startup import (
    evaluate_restore_startup,
    is_restore_clean_run_excluded,
    restored_ledger_count,
)


def _evaluate(**overrides):
    values = dict(
        reconciliation_matched=True,
        incomplete_wal_intent_count=0,
        restored_wal_final_sequence=42,
        recorded_final_sequence=42,
    )
    values.update(overrides)
    return evaluate_restore_startup(**values)


class Bkp4RestoreStartupTest(unittest.TestCase):
    def test_all_three_conditions_allow_entry(self):
        # 退行: 3条件を満たしても遮断し続けると復元後運用へ戻れない。
        verdict = _evaluate()
        self.assertTrue(verdict.entry_allowed)
        self.assertTrue(verdict.exit_allowed)
        self.assertEqual(verdict.reasons, ())

    def test_each_unmet_condition_alone_blocks_entry_but_not_exit(self):
        # 退行: どれか1条件の検査が脱落すると、その単独違反で新規を許す。
        cases = (
            (dict(reconciliation_matched=False),
             "restore_reconciliation_mismatch"),
            (dict(incomplete_wal_intent_count=1),
             "restore_incomplete_wal_intents"),
            (dict(restored_wal_final_sequence=41),
             "restore_wal_sequence_mismatch"),
            (dict(restored_wal_final_sequence=43),
             "restore_wal_sequence_mismatch"),
        )
        for overrides, reason in cases:
            with self.subTest(overrides=overrides):
                verdict = _evaluate(**overrides)
                self.assertFalse(verdict.entry_allowed)
                self.assertTrue(verdict.exit_allowed)
                self.assertEqual(verdict.reasons, (reason,))

    def test_multiple_unmet_conditions_are_all_reported(self):
        # 退行: 最初の違反で打ち切ると残りの復旧対象が見えなくなる。
        verdict = _evaluate(reconciliation_matched=False,
                            incomplete_wal_intent_count=2,
                            restored_wal_final_sequence=0)
        self.assertEqual(len(verdict.reasons), 3)
        self.assertFalse(verdict.entry_allowed)

    def test_high_water_wins_and_loss_is_counted(self):
        # 退行: 復元件数をそのまま使うと喪失分だけDSR試行数が減る。
        count = restored_ledger_count(restored_record_count=7,
                                      recorded_high_water=10)
        self.assertEqual(count.dsr_trial_count, 10)
        self.assertEqual(count.lost_record_count, 3)
        equal = restored_ledger_count(restored_record_count=10,
                                      recorded_high_water=10)
        self.assertEqual((equal.dsr_trial_count, equal.lost_record_count),
                         (10, 0))

    def test_restore_days_are_excluded_from_clean_run(self):
        # 退行: 復元日か復元後初日のどちらかを数えるとクリーンランが水増しされる。
        kwargs = dict(restore_day=date(2026, 12, 19),
                      first_day_after_restore=date(2026, 12, 21))
        self.assertTrue(is_restore_clean_run_excluded(
            day=date(2026, 12, 19), **kwargs))
        self.assertTrue(is_restore_clean_run_excluded(
            day=date(2026, 12, 21), **kwargs))
        self.assertFalse(is_restore_clean_run_excluded(
            day=date(2026, 12, 22), **kwargs))

    def test_invalid_inputs_are_rejected(self):
        # 退行: boolや負数、datetimeを件数・日付として受けると遮断判定がずれる。
        for overrides in (dict(reconciliation_matched=1),
                          dict(incomplete_wal_intent_count=True),
                          dict(restored_wal_final_sequence=-1),
                          dict(recorded_final_sequence=42.0)):
            with self.subTest(overrides=overrides):
                with self.assertRaises(ValueError):
                    _evaluate(**overrides)
        with self.assertRaises(ValueError):
            restored_ledger_count(restored_record_count=-1,
                                  recorded_high_water=0)
        with self.assertRaises(ValueError):
            is_restore_clean_run_excluded(
                day=datetime(2026, 12, 19), restore_day=date(2026, 12, 19),
                first_day_after_restore=date(2026, 12, 21))
        with self.assertRaises(ValueError):
            is_restore_clean_run_excluded(
                day=date(2026, 12, 19), restore_day=date(2026, 12, 19),
                first_day_after_restore=date(2026, 12, 19))


if __name__ == "__main__":
    unittest.main()
