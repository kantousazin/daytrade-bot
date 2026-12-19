"""MKT-1 Close-Only 当日ラッチ＋再開時即時保護決済のテスト。

退行検知: 再開でラッチが外れたら、停止銘柄への当日再エントリーが復活する。
退行検知: 照合なしで再開売りが出たら、実保有とずれた推測発注が復活する。
退行検知: ラッチが決済売りを塞いだら、決済優越が壊れる。
"""
import unittest

from daytrade_bot.mkt1_halt_latch import (
    REASON_CODE_LATCHED,
    REASON_MARKET_LATCHED,
    REASON_RESUME_EXIT,
    HaltLatch,
)

CODES = ("11110", "22220", "33330")


class MockBroker:
    def __init__(self):
        self.calls = []

    def place_market_sell(self, symbol, qty, *, reason):
        self.calls.append((symbol, qty, reason))
        return f"ord-{len(self.calls)}"


def latch():
    return HaltLatch("2026-12-19", CODES)


class TestMkt1SingleHalt(unittest.TestCase):
    # 完了条件1: 単一銘柄停止→再開で当該銘柄のみ当日新規0件・他銘柄継続
    def test_single_halt_latches_only_that_code_and_survives_resume(self):
        h = latch()
        r = h.observe("11110", trading_halted=True)
        self.assertTrue(r.latched)
        self.assertFalse(r.market_latched)
        self.assertFalse(h.allow_new_entry("11110"))
        self.assertTrue(h.allow_new_entry("22220"))
        self.assertTrue(h.allow_new_entry("33330"))
        # 再開してもラッチは外れない
        r2 = h.observe("11110", trading_halted=False)
        self.assertTrue(r2.latched)
        self.assertFalse(h.allow_new_entry("11110"))
        d = h.check_new_entry("11110")
        self.assertIn(REASON_CODE_LATCHED, d.reasons)

    # 完了条件1: 保有建玉は再開後、照合を経て即時決済 (15:20 を待たない)
    def test_resume_with_position_exits_immediately_after_reconciliation(self):
        h = latch()
        h.set_position("11110", 100)
        h.observe("11110", trading_halted=True)
        r = h.observe("11110", trading_halted=False)
        self.assertTrue(r.resumed)
        self.assertTrue(r.exit_pending)
        b = MockBroker()
        # 照合未成功では発注しない
        self.assertIsNone(h.execute_resume_exit("11110", reconciled=False, broker=b))
        self.assertEqual(b.calls, [])
        self.assertTrue(h.exit_pending_codes == ("11110",))
        # 照合成功で即時 1 本だけ発注
        d = h.execute_resume_exit("11110", reconciled=True, broker=b)
        self.assertEqual(b.calls, [("11110", 100, REASON_RESUME_EXIT)])
        self.assertEqual(d.qty, 100)
        self.assertEqual(h.exit_pending_codes, ())
        # 二重売り経路なし: 再実行しても発注しない
        self.assertIsNone(h.execute_resume_exit("11110", reconciled=True, broker=b))
        self.assertEqual(len(b.calls), 1)

    def test_resume_without_position_creates_no_exit(self):
        h = latch()
        h.observe("11110", trading_halted=True)
        r = h.observe("11110", trading_halted=False, has_position=False)
        self.assertTrue(r.resumed)
        self.assertFalse(r.exit_pending)
        b = MockBroker()
        self.assertIsNone(h.execute_resume_exit("11110", reconciled=True, broker=b))
        self.assertEqual(b.calls, [])


class TestMkt1MarketHalt(unittest.TestCase):
    # 完了条件2: 全銘柄一斉停止→再開で全銘柄当日新規0件・保有建玉のみ決済
    def test_all_codes_halted_latches_market_and_blocks_all_new_entries(self):
        h = latch()
        h.set_position("22220", 200)
        for c in CODES:
            h.observe(c, trading_halted=True)
        self.assertTrue(h.market_latched)
        for c in CODES:
            h.observe(c, trading_halted=False)
            self.assertFalse(h.allow_new_entry(c))
            d = h.check_new_entry(c)
            self.assertIn(REASON_MARKET_LATCHED, d.reasons)
        b = MockBroker()
        # 建玉のある 22220 だけ決済され、建玉なしは発注されない
        self.assertIsNotNone(h.execute_resume_exit("22220", reconciled=True, broker=b))
        self.assertIsNone(h.execute_resume_exit("11110", reconciled=True, broker=b))
        self.assertEqual(b.calls, [("22220", 200, REASON_RESUME_EXIT)])

    def test_observe_market_halt_latches_everything(self):
        h = latch()
        h.observe_market_halt()
        self.assertTrue(h.market_latched)
        self.assertEqual(h.latched_codes, CODES)
        for c in CODES:
            self.assertFalse(h.allow_new_entry(c))


class TestMkt1Invariants(unittest.TestCase):
    # 決済優越: ラッチ中でも決済売りは常時通過
    def test_exit_always_allowed_even_when_latched(self):
        h = latch()
        h.observe_market_halt()
        for c in CODES:
            self.assertTrue(h.allow_exit(c))

    # 完了条件3: 新規戦略パラメータ 0 — 1 回の観測で即ラッチ (閾値なし)
    def test_single_observation_latches_without_any_threshold(self):
        h = latch()
        self.assertTrue(h.allow_new_entry("11110"))
        h.observe("11110", trading_halted=True)
        self.assertFalse(h.allow_new_entry("11110"))

    def test_unmonitored_code_is_fail_closed(self):
        h = latch()
        with self.assertRaises(ValueError):
            h.observe("99990", trading_halted=True)
        with self.assertRaises(ValueError):
            h.allow_new_entry("99990")
        with self.assertRaises(ValueError):
            h.allow_exit("99990")

    def test_invalid_inputs_are_fail_closed(self):
        with self.assertRaises(ValueError):
            HaltLatch("2026-12-19", ())
        with self.assertRaises(ValueError):
            HaltLatch("2026-12-19", ("11110", "11110"))
        h = latch()
        with self.assertRaises(ValueError):
            h.observe("11110", trading_halted=1)
        with self.assertRaises(ValueError):
            h.set_position("11110", -100)
        with self.assertRaises(ValueError):
            h.set_position("11110", True)

    def test_no_halt_day_allows_all_entries(self):
        h = latch()
        for c in CODES:
            h.observe(c, trading_halted=False)
            self.assertTrue(h.allow_new_entry(c))
        self.assertFalse(h.market_latched)
        self.assertEqual(h.latched_codes, ())


if __name__ == "__main__":
    unittest.main()
