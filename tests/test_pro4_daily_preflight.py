"""PRO-4 日次定期確認・プリフライト注入のテスト。

各テストは退行検知用: 欠損を unknown でなく正常扱いする変更、欠損時
に G2 新規開始を許可する変更、発注系への依存混入を検出する。
"""
import ast
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.pro2_professional_plan import (
    AccountPrerequisites,
    CategorizedExecution,
    ELIGIBLE_CATEGORY,
)
from daytrade_bot.pro4_daily_preflight import (
    DailyPreflightLedger,
    DailyPreflightRecord,
    DailyPreflightResult,
    STATUS_BLOCKED,
    STATUS_OK,
    STATUS_UNKNOWN,
    evaluate_daily_preflight,
    run_preflight,
)


def _calendar():
    days = []
    d = date(2026, 9, 1)
    while d <= date(2027, 6, 30):
        if d.weekday() < 5:
            days.append(d)
        d += timedelta(days=1)
    return days


AS_OF = date(2026, 12, 10)
EXECUTIONS = [CategorizedExecution(date(2026, 11, 20), ELIGIBLE_CATEGORY)]
PREREQ = AccountPrerequisites(account_open=True)


def _ok_kwargs():
    return dict(business_day=AS_OF, business_days=_calendar(),
                executions=EXECUTIONS, records_complete=True,
                prerequisites=PREREQ)


class TestDailyPreflight(unittest.TestCase):
    def test_complete_inputs_allow_g2(self):
        # 退行検知: 充足＋ホライズン十分でも開始を許可しない変更を検出
        r = evaluate_daily_preflight(**_ok_kwargs())
        self.assertEqual(r.status, STATUS_OK)
        self.assertTrue(r.g2_new_start_allowed)
        self.assertEqual(r.exit_code, 0)
        self.assertEqual(r.plan_current_status, "qualified")
        self.assertEqual(r.horizon_status, "allowed")

    def test_no_qualifying_execution_blocks(self):
        # 退行検知: 実績なしでも G2 開始を許可する変更を検出
        kw = _ok_kwargs()
        kw["executions"] = []
        r = evaluate_daily_preflight(**kw)
        self.assertEqual(r.status, STATUS_BLOCKED)
        self.assertFalse(r.g2_new_start_allowed)

    def test_missing_calendar_is_unknown_and_blocks(self):
        # 退行検知: カレンダー欠損を捏造補完する変更を検出
        kw = _ok_kwargs()
        kw["business_days"] = None
        r = evaluate_daily_preflight(**kw)
        self.assertEqual(r.status, STATUS_UNKNOWN)
        self.assertFalse(r.g2_new_start_allowed)
        self.assertIsNone(r.plan_current_status)
        self.assertIn("calendar_missing", r.reasons)

    def test_empty_calendar_is_unknown(self):
        # 退行検知: 空カレンダーを正常扱いする変更を検出
        kw = _ok_kwargs()
        kw["business_days"] = []
        r = evaluate_daily_preflight(**kw)
        self.assertEqual(r.status, STATUS_UNKNOWN)
        self.assertIn("calendar_empty", r.reasons)

    def test_missing_records_and_prereq_list_all_reasons(self):
        # 退行検知: 複数欠損の一部しか理由に出さない変更を検出
        kw = _ok_kwargs()
        kw["executions"] = None
        kw["records_complete"] = None
        kw["prerequisites"] = None
        r = evaluate_daily_preflight(**kw)
        self.assertEqual(r.status, STATUS_UNKNOWN)
        self.assertIn("execution_records_missing", r.reasons)
        self.assertIn("records_complete_flag_missing", r.reasons)
        self.assertIn("account_prerequisites_missing", r.reasons)

    def test_as_of_outside_calendar_is_unknown_not_crash(self):
        # 退行検知: データ不足を例外で落とす／素通しする変更を検出
        kw = _ok_kwargs()
        kw["business_days"] = [d for d in _calendar()
                               if d < date(2026, 12, 1)]
        r = evaluate_daily_preflight(**kw)
        self.assertEqual(r.status, STATUS_UNKNOWN)
        self.assertFalse(r.g2_new_start_allowed)
        self.assertIn(
            "evaluation_unavailable_insufficient_data", r.reasons)

    def test_datetime_business_day_raises(self):
        # 退行検知: 型不正を unknown へ倒して握り潰す変更を検出
        kw = _ok_kwargs()
        kw["business_day"] = datetime(2026, 12, 10, 9, 0)
        with self.assertRaises(ValueError):
            evaluate_daily_preflight(**kw)

    def test_non_bool_records_complete_raises(self):
        # 退行検知: 非boolの真偽値解釈で充足扱いする変更を検出
        kw = _ok_kwargs()
        kw["records_complete"] = "yes"
        with self.assertRaises(ValueError):
            evaluate_daily_preflight(**kw)

    def test_non_increasing_calendar_raises(self):
        # 退行検知: カレンダー順序の検証を外す変更を検出
        kw = _ok_kwargs()
        cal = _calendar()
        cal[10], cal[11] = cal[11], cal[10]
        kw["business_days"] = cal
        with self.assertRaises(ValueError):
            evaluate_daily_preflight(**kw)

    def test_unknown_result_cannot_allow_g2(self):
        # 退行検知: 結果型レベルで unknown＋開始許可を許す変更を検出
        with self.assertRaises(ValueError):
            DailyPreflightResult(
                business_day=AS_OF, status=STATUS_UNKNOWN, exit_code=3,
                g2_new_start_allowed=True, plan_current_status=None,
                plan_continuation_status=None, reminder_stage=None,
                reminder_due=None, horizon_status=None,
                horizon_business_days=None, reasons=())

    def test_result_has_no_order_fields(self):
        # 退行検知: 通知専用結果へ発注系フィールドが混入する変更を検出
        r = evaluate_daily_preflight(**_ok_kwargs())
        for name in ("symbol", "quantity", "price", "order", "side"):
            self.assertFalse(hasattr(r, name), name)

    def test_module_imports_no_order_api(self):
        # 退行検知: 発注系モジュールへの依存混入を検出
        src = Path(__file__).resolve().parents[1] / (
            "src/daytrade_bot/pro4_daily_preflight.py")
        tree = ast.parse(src.read_text(encoding="utf-8"))
        imported = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported += [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported.append(node.module or "")
        joined = " ".join(imported)
        for banned in ("broker", "order", "kabu", "gateway"):
            self.assertNotIn(banned, joined)


class TestRunPreflight(unittest.TestCase):
    def test_providers_supplying_all_inputs(self):
        # 退行検知: プロバイダ経路が直接経路と違う判定をする変更を検出
        r = run_preflight(
            business_day=AS_OF,
            calendar_provider=_calendar,
            records_provider=lambda: (EXECUTIONS, True),
            prerequisites_provider=lambda: PREREQ)
        self.assertEqual(r.status, STATUS_OK)
        self.assertTrue(r.g2_new_start_allowed)

    def test_provider_returning_none_is_unknown(self):
        # 退行検知: プロバイダ None を欠損扱いしない変更を検出
        r = run_preflight(
            business_day=AS_OF,
            calendar_provider=lambda: None,
            records_provider=lambda: (EXECUTIONS, True),
            prerequisites_provider=lambda: PREREQ)
        self.assertEqual(r.status, STATUS_UNKNOWN)
        self.assertFalse(r.g2_new_start_allowed)

    def test_provider_exception_is_unknown_without_leak(self):
        # 退行検知: プロバイダ例外の伝播／内容漏出を検出
        def boom():
            raise RuntimeError("secret-token-value")
        r = run_preflight(
            business_day=AS_OF,
            calendar_provider=_calendar,
            records_provider=boom,
            prerequisites_provider=lambda: PREREQ)
        self.assertEqual(r.status, STATUS_UNKNOWN)
        self.assertNotIn("secret-token-value", " ".join(r.reasons))

    def test_missing_provider_is_unknown(self):
        # 退行検知: プロバイダ未注入を正常扱いする変更を検出
        r = run_preflight(
            business_day=AS_OF, calendar_provider=None,
            records_provider=lambda: (EXECUTIONS, True),
            prerequisites_provider=lambda: PREREQ)
        self.assertEqual(r.status, STATUS_UNKNOWN)


class TestDailyPreflightLedger(unittest.TestCase):
    def test_record_and_reload_and_duplicate_rejected(self):
        # 退行検知: 同日重複記録や再読込での喪失を検出
        with TemporaryDirectory() as td:
            path = Path(td) / "ledger.jsonl"
            ledger = DailyPreflightLedger(path)
            ledger.record(evaluate_daily_preflight(**_ok_kwargs()))
            again = DailyPreflightLedger(path)
            self.assertEqual(len(again.records), 1)
            self.assertEqual(again.records[0].status, STATUS_OK)
            with self.assertRaises(ValueError):
                again.record(evaluate_daily_preflight(**_ok_kwargs()))

    def test_forbidden_field_rejected(self):
        # 退行検知: 台帳へ秘密系フィールドを受け入れる変更を検出
        with self.assertRaises(ValueError):
            DailyPreflightRecord.from_dict({
                "business_day": "2026-12-10", "status": "ok",
                "exit_code": 0, "g2_new_start_allowed": True,
                "horizon_status": "allowed", "token": "x"})

    def test_missing_trailing_newline_rejected(self):
        # 退行検知: 破損台帳を自動補正して読み進める変更を検出
        with TemporaryDirectory() as td:
            path = Path(td) / "ledger.jsonl"
            rec = DailyPreflightRecord(
                business_day=AS_OF, status=STATUS_BLOCKED, exit_code=2,
                g2_new_start_allowed=False, horizon_status="blocked")
            import json as _json
            path.write_text(_json.dumps(rec.to_dict()), encoding="utf-8")
            with self.assertRaises(ValueError):
                DailyPreflightLedger(path)


if __name__ == "__main__":
    unittest.main()
