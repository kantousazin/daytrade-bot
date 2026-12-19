"""X-4 tests: 08:30 preflight extension (API unresponsive, version change,
historical data missing, intraday collection gaps, operational checklist)."""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

import unittest
from dataclasses import FrozenInstanceError, replace
from datetime import datetime, timedelta, timezone

from daytrade_bot.x4_preflight import (
    CHECKLIST_DEPLOY_WINDOW, CHECKLIST_NO_OTHER_AI_TOOLS,
    REASON_API_SCHEMA_INVALID, REASON_API_UNRESPONSIVE,
    REASON_HISTORICAL_DATA_MISSING, REASON_INTRADAY_COLLECTION_GAP,
    REASON_ORDER, WARN_VERSION_BASELINE_MISSING, WARN_VERSION_CHANGED,
    WARN_VERSION_UNAVAILABLE,
    PreflightInputs, PreflightResult, evaluate_preflight, run_preflight,
    symbol_entry_allowed,
)

JST = timezone(timedelta(hours=9))
CHECKED_AT = datetime(2026, 12, 9, 8, 30, tzinfo=JST)


def _inputs(**overrides):
    base = dict(
        api_responsive=True,
        api_schema_ok=True,
        gateway_version="5.40.0.0",
        previous_version="5.40.0.0",
        historical_missing_days=(),
        collection_gap_symbols=(),
        checked_at=CHECKED_AT,
    )
    base.update(overrides)
    return PreflightInputs(**base)


class TestPreflightDecisions(unittest.TestCase):
    def test_all_ok_passes(self):
        # Regression: a clean preflight must not latch or emit any reason/warning, else the bot never trades.
        result = evaluate_preflight(_inputs())
        self.assertFalse(result.entry_halt_latched)
        self.assertEqual(result.reason_codes, ())
        self.assertEqual(result.warnings, ())
        self.assertFalse(result.version_changed)
        self.assertFalse(result.schema_strict_mode)
        self.assertEqual(result.blocked_symbols, frozenset())
        self.assertTrue(symbol_entry_allowed(result, "7203"))

    def test_api_unresponsive_latches(self):
        # Regression: kabu station auto-update waiting (API no-response) must latch ENTRY_HALT for the day.
        result = evaluate_preflight(_inputs(api_responsive=False))
        self.assertTrue(result.entry_halt_latched)
        self.assertEqual(result.reason_codes, (REASON_API_UNRESPONSIVE,))
        self.assertFalse(symbol_entry_allowed(result, "7203"))

    def test_schema_invalid_latches(self):
        # Regression: an API response failing schema validation must never be traded on.
        result = evaluate_preflight(_inputs(api_schema_ok=False))
        self.assertTrue(result.entry_halt_latched)
        self.assertEqual(result.reason_codes, (REASON_API_SCHEMA_INVALID,))

    def test_historical_missing_single_day_latches(self):
        # Regression: even one missing day in ORB/RVOL/universe history corrupts signals; must latch.
        result = evaluate_preflight(_inputs(historical_missing_days=("2026-12-08",)))
        self.assertTrue(result.entry_halt_latched)
        self.assertEqual(result.reason_codes, (REASON_HISTORICAL_DATA_MISSING,))
        self.assertFalse(symbol_entry_allowed(result, "6758"))

    def test_collection_gap_blocks_only_that_symbol(self):
        # Regression: an intraday gap on one symbol must not halt the whole day, only that symbol.
        result = evaluate_preflight(_inputs(collection_gap_symbols=("7203",)))
        self.assertFalse(result.entry_halt_latched)
        self.assertEqual(result.reason_codes, (REASON_INTRADAY_COLLECTION_GAP,))
        self.assertEqual(result.blocked_symbols, frozenset({"7203"}))
        self.assertFalse(symbol_entry_allowed(result, "7203"))
        self.assertTrue(symbol_entry_allowed(result, "6758"))

    def test_gap_with_latch_blocks_everything_and_orders_reasons(self):
        # Regression: reason codes must follow the defined order regardless of which conditions fired.
        result = evaluate_preflight(_inputs(
            api_responsive=False, api_schema_ok=False,
            historical_missing_days=("2026-12-05", "2026-12-08"),
            collection_gap_symbols=("7203",),
        ))
        self.assertTrue(result.entry_halt_latched)
        self.assertEqual(result.reason_codes, REASON_ORDER)
        self.assertFalse(symbol_entry_allowed(result, "7203"))
        self.assertFalse(symbol_entry_allowed(result, "6758"))


class TestVersionDetection(unittest.TestCase):
    def test_version_change_sets_strict_mode_and_warning_without_latch(self):
        # Regression: a kabu station update alone must warn + enable strict schema, not halt the day.
        result = evaluate_preflight(_inputs(gateway_version="5.41.0.0"))
        self.assertTrue(result.version_changed)
        self.assertTrue(result.schema_strict_mode)
        self.assertFalse(result.entry_halt_latched)
        self.assertEqual(result.reason_codes, ())
        self.assertEqual(len(result.warnings), 1)
        self.assertTrue(result.warnings[0].startswith(WARN_VERSION_CHANGED))
        self.assertIn("5.40.0.0", result.warnings[0])
        self.assertIn("5.41.0.0", result.warnings[0])

    def test_version_change_with_schema_invalid_latches(self):
        # Regression: after an update, a strict-schema failure must latch via api_schema_invalid.
        result = evaluate_preflight(_inputs(gateway_version="5.41.0.0", api_schema_ok=False))
        self.assertTrue(result.version_changed)
        self.assertTrue(result.entry_halt_latched)
        self.assertEqual(result.reason_codes, (REASON_API_SCHEMA_INVALID,))

    def test_version_unchanged_no_strict_mode(self):
        # Regression: strict mode must not be stuck on when the version is identical.
        result = evaluate_preflight(_inputs())
        self.assertFalse(result.version_changed)
        self.assertFalse(result.schema_strict_mode)

    def test_unknown_version_fails_closed_to_strict_mode(self):
        # Regression: an unreadable version or missing baseline must not be silently treated as unchanged.
        unavailable = evaluate_preflight(_inputs(gateway_version=None))
        self.assertFalse(unavailable.version_changed)
        self.assertTrue(unavailable.schema_strict_mode)
        self.assertTrue(unavailable.warnings[0].startswith(WARN_VERSION_UNAVAILABLE))
        baseline = evaluate_preflight(_inputs(previous_version=None))
        self.assertTrue(baseline.schema_strict_mode)
        self.assertTrue(baseline.warnings[0].startswith(WARN_VERSION_BASELINE_MISSING))


class TestInputValidation(unittest.TestCase):
    def test_naive_datetime_rejected(self):
        # Regression: a naive timestamp makes the 08:30 check time ambiguous; must fail closed.
        with self.assertRaises(ValueError):
            _inputs(checked_at=datetime(2026, 12, 9, 8, 30))

    def test_blank_gap_symbol_rejected(self):
        # Regression: a blank symbol in the gap list would block nothing real; must fail closed.
        for bad in ("", "   "):
            with self.assertRaises(ValueError):
                _inputs(collection_gap_symbols=("7203", bad))

    def test_duplicate_missing_days_rejected(self):
        # Regression: duplicate missing days indicate a broken upstream inspector; must fail closed.
        with self.assertRaises(ValueError):
            _inputs(historical_missing_days=("2026-12-08", "2026-12-08"))

    def test_bad_version_strings_rejected(self):
        # Regression: blank or negative version strings would make change detection meaningless.
        for bad in ("", "  ", "-1"):
            with self.assertRaises(ValueError):
                _inputs(gateway_version=bad)
            with self.assertRaises(ValueError):
                _inputs(previous_version=bad)

    def test_non_bool_flags_and_bad_dates_rejected(self):
        # Regression: truthy non-bool flags (e.g. "false") must not be silently accepted as True.
        with self.assertRaises(ValueError):
            _inputs(api_responsive="false")
        with self.assertRaises(ValueError):
            _inputs(api_schema_ok=1)
        with self.assertRaises(ValueError):
            _inputs(historical_missing_days=("2026/12/08",))

    def test_symbol_entry_allowed_rejects_blank_symbol(self):
        # Regression: querying with a blank symbol must not return an "allowed" answer.
        result = evaluate_preflight(_inputs())
        with self.assertRaises(ValueError):
            symbol_entry_allowed(result, " ")


class TestChecklistAndPurity(unittest.TestCase):
    def test_checklist_contains_operational_rules(self):
        # Regression: deployment-window and no-other-AI-tools rules must always be recorded in the output.
        for result in (evaluate_preflight(_inputs()),
                       evaluate_preflight(_inputs(api_responsive=False))):
            self.assertIn(CHECKLIST_DEPLOY_WINDOW, result.checklist)
            self.assertIn(CHECKLIST_NO_OTHER_AI_TOOLS, result.checklist)
        self.assertIn("08:25", CHECKLIST_DEPLOY_WINDOW)
        self.assertIn("AI", CHECKLIST_NO_OTHER_AI_TOOLS)

    def test_determinism(self):
        # Regression: evaluation must be pure; identical inputs must give equal results.
        inputs = _inputs(gateway_version="5.41.0.0", collection_gap_symbols=("7203", "6758"),
                         historical_missing_days=("2026-12-08",))
        self.assertEqual(evaluate_preflight(inputs), evaluate_preflight(inputs))
        self.assertEqual(evaluate_preflight(inputs), run_preflight(replace(inputs)))

    def test_result_is_frozen(self):
        # Regression: a mutable result would let callers clear the ENTRY_HALT latch.
        result = evaluate_preflight(_inputs(api_responsive=False))
        with self.assertRaises(FrozenInstanceError):
            result.entry_halt_latched = False  # type: ignore[misc]
        self.assertIsInstance(result, PreflightResult)


if __name__ == "__main__":
    unittest.main()
