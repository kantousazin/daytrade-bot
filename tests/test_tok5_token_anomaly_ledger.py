"""TOK-5 テスト。各テストは完了条件の退行検知用。"""
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.tok5_token_anomaly_ledger import (  # noqa: E402
    DISQUALIFYING_KINDS,
    TokenAnomalyKind,
    TokenAnomalyLedger,
    TokenAnomalyRecord,
    TokenDaySummary,
    count_clean_run_days,
)

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 21)
DAY2 = date(2026, 12, 22)


def rec(kind, day=DAY, **kw):
    return TokenAnomalyRecord(
        trading_day=day,
        occurred_at=datetime(day.year, day.month, day.day, 10, 0, tzinfo=JST),
        kind=kind,
        **kw,
    )


class TestRecordValidation(unittest.TestCase):
    def test_all_six_kinds_are_disqualifying(self):
        # 退行検知: 6種のいずれかが不算入対象から外れたら検出
        self.assertEqual(DISQUALIFYING_KINDS, frozenset(TokenAnomalyKind))
        self.assertEqual(len(TokenAnomalyKind), 6)

    def test_secret_fields_rejected_from_dict(self):
        # 退行検知: 障害レコードへ秘密値が混入する経路ができたら検出
        base = rec(TokenAnomalyKind.INTRADAY_401, http_status=401).to_dict()
        for secret in ("token", "api_password", "secret", "authorization"):
            bad = dict(base, **{secret: "x"})
            with self.assertRaises(ValueError):
                TokenAnomalyRecord.from_dict(bad)

    def test_unknown_field_rejected_and_no_secret_attr(self):
        # 退行検知: 未知フィールド受入や秘密属性の追加を検出
        base = rec(TokenAnomalyKind.CLOSE_ONLY).to_dict()
        with self.assertRaises(ValueError):
            TokenAnomalyRecord.from_dict(dict(base, memo="x"))
        self.assertFalse(hasattr(rec(TokenAnomalyKind.CLOSE_ONLY), "token"))

    def test_roundtrip_preserves_allowed_fields_only(self):
        r = rec(TokenAnomalyKind.UNKNOWN_RECONCILE, http_status=401, generation=3, has_diff=True)
        self.assertEqual(TokenAnomalyRecord.from_dict(r.to_dict()), r)
        self.assertEqual(set(r.to_dict()), {"trading_day", "occurred_at", "kind", "http_status", "generation", "has_diff"})

    def test_invalid_inputs_fail_closed(self):
        # 退行検知: 不正なHTTP/世代/日付の受入を検出
        with self.assertRaises(ValueError):
            rec(TokenAnomalyKind.INTRADAY_401, http_status=99)
        with self.assertRaises(ValueError):
            rec(TokenAnomalyKind.INTRADAY_401, generation=-1)
        with self.assertRaises(ValueError):
            TokenAnomalyRecord(trading_day=DAY, occurred_at=datetime(2026, 12, 21, 10, 0), kind=TokenAnomalyKind.CLOSE_ONLY)
        with self.assertRaises(ValueError):
            TokenAnomalyRecord(trading_day=DAY, occurred_at=datetime(2026, 12, 22, 10, 0, tzinfo=JST), kind=TokenAnomalyKind.CLOSE_ONLY)


class TestCleanRun(unittest.TestCase):
    def test_each_kind_disqualifies_even_without_loss(self):
        # 退行検知: 無損失でも異常日がクリーンランに算入されたら検出
        for kind in TokenAnomalyKind:
            s = TokenDaySummary(trading_day=DAY, anomaly_kinds=(kind,), had_loss=False)
            self.assertFalse(s.clean_run_counted, kind)

    def test_reauth_success_no_loss_day_not_counted(self):
        # 完了条件: 再認証成功・無損失日が不算入であること
        s = TokenDaySummary(trading_day=DAY, anomaly_kinds=(TokenAnomalyKind.REFRESH_EXECUTED,), had_loss=False, reauth_succeeded=True)
        self.assertEqual(count_clean_run_days([s]), ())

    def test_external_cause_day_not_counted(self):
        # 完了条件: 手動操作等の外部起因日が不算入であること
        s = TokenDaySummary(trading_day=DAY, anomaly_kinds=(TokenAnomalyKind.INTRADAY_401,), external_cause=True)
        self.assertEqual(count_clean_run_days([s]), ())

    def test_clean_day_counted_and_sorted(self):
        a = TokenDaySummary(trading_day=DAY2)
        b = TokenDaySummary(trading_day=DAY)
        self.assertEqual(count_clean_run_days([a, b]), (DAY, DAY2))

    def test_duplicate_day_rejected(self):
        # 退行検知: 同日重複による水増しを検出
        with self.assertRaises(ValueError):
            count_clean_run_days([TokenDaySummary(trading_day=DAY), TokenDaySummary(trading_day=DAY)])


class TestLedger(unittest.TestCase):
    def test_ledger_summary_and_persistence(self):
        # 退行検知: 台帳の永続化・再読込で異常日判定が変わったら検出
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "tok5.jsonl"
            ledger = TokenAnomalyLedger(path)
            ledger.record(rec(TokenAnomalyKind.REGISTER_LIMIT_50, http_status=400, generation=1, has_diff=False))
            self.assertFalse(ledger.is_clean_run_day(DAY))
            self.assertTrue(ledger.is_clean_run_day(DAY2))
            reloaded = TokenAnomalyLedger(path)
            self.assertEqual(len(reloaded.records(DAY)), 1)
            self.assertFalse(reloaded.summarize_day(DAY, had_loss=False, reauth_succeeded=True).clean_run_counted)
            raw = path.read_text(encoding="utf-8")
            self.assertNotIn("token\"", raw.replace("kind", ""))  # kind値以外の秘密欄なし
            parsed = json.loads(raw.strip())
            self.assertEqual(set(parsed), {"trading_day", "occurred_at", "kind", "http_status", "generation", "has_diff"})

    def test_ledger_rejects_non_record(self):
        with self.assertRaises(ValueError):
            TokenAnomalyLedger().record({"kind": "x"})


if __name__ == "__main__":
    unittest.main()
