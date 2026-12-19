"""preg2_rate_limits tests (explicit times, no network).

Each test states the regression it catches in one line.
"""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
import unittest
from datetime import datetime, timedelta, timezone

from daytrade_bot.preg2_rate_limits import (
    INFO, WALLET, KabuReadRateLimiter, RateLimitedError,
)

JST = timezone(timedelta(hours=9))
T0 = datetime(2026, 12, 11, 9, 0, tzinfo=JST)


def limiter(info=5, wallet=5):
    return KabuReadRateLimiter(info_per_second=info, wallet_per_second=wallet)


class TestRateLimits(unittest.TestCase):
    def test_config_above_half_official_rejected(self):
        # Catches: a config above half the official nominal 10/s being accepted.
        for kwargs in ({"info": 6}, {"wallet": 6}, {"info": 0},
                       {"info": True}, {"wallet": 2.5}):
            with self.assertRaises(ValueError):
                limiter(**kwargs)

    def test_sixth_in_window_denied_without_consuming(self):
        # Catches: burst+refill letting a 1s window exceed the ceiling, or a
        # denied request eating a slot.
        lim = limiter(info=2)
        self.assertTrue(lim.acquire(INFO, T0).allowed)
        self.assertTrue(lim.acquire(INFO, T0 + timedelta(milliseconds=400)).allowed)
        denied = lim.acquire(INFO, T0 + timedelta(milliseconds=900))
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.retry_at, T0 + timedelta(seconds=1))
        # 拒否が枠を消費していなければ、最古が外れる時刻ちょうどに通る。
        self.assertTrue(lim.acquire(INFO, T0 + timedelta(seconds=1)).allowed)

    def test_categories_are_independent(self):
        # Catches: info traffic starving wallet checks (official limits are per tag).
        lim = limiter(info=1, wallet=1)
        self.assertTrue(lim.acquire(INFO, T0).allowed)
        self.assertFalse(lim.acquire(INFO, T0).allowed)
        self.assertTrue(lim.acquire(WALLET, T0).allowed)

    def test_unknown_and_unlimited_categories_rejected_before_call(self):
        # Catches: inventing limits for auth/register, or order bypassing IMP-4.
        lim = limiter()
        calls = []
        for category in ("order", "auth", "register", ""):
            with self.assertRaises(ValueError):
                lim.run(category, T0, lambda: calls.append(1))
        self.assertEqual(calls, [])

    def test_run_calls_once_and_exception_keeps_slot_consumed(self):
        # Catches: retrying a failed request, or refunding a slot for a
        # request that may have reached upstream.
        lim = limiter(info=1)
        calls = []

        def boom():
            calls.append(1)
            raise TimeoutError("unknown outcome")

        with self.assertRaises(TimeoutError):
            lim.run(INFO, T0, boom)
        self.assertEqual(len(calls), 1)
        with self.assertRaises(RateLimitedError):
            lim.run(INFO, T0 + timedelta(milliseconds=500), boom)
        self.assertEqual(len(calls), 1)

    def test_run_returns_value(self):
        # Catches: the limiter swallowing or wrapping the call result.
        self.assertEqual(limiter().run(WALLET, T0, lambda: {"ok": True}),
                         {"ok": True})

    def test_naive_and_backwards_time_fail_closed(self):
        # Catches: naive/backwards clocks silently widening the window.
        lim = limiter()
        with self.assertRaises(ValueError):
            lim.acquire(INFO, datetime(2026, 12, 11, 9, 0))
        lim.acquire(INFO, T0 + timedelta(seconds=5))
        with self.assertRaises(ValueError):
            lim.acquire(INFO, T0)
        # 別カテゴリの時計は独立。
        self.assertTrue(lim.acquire(WALLET, T0).allowed)


if __name__ == "__main__":
    unittest.main()
