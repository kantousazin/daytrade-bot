import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import FALLBACK_CODES, Blacklist
from daytrade_bot.kabu_board_client import BoardHttpResponse
from daytrade_bot.preg2_board_transport import RegisteredRateLimitedBoardTransport
from daytrade_bot.preg2_rate_limits import KabuReadRateLimiter, RateLimitedError
from daytrade_bot.preg2_registration import StartupRegistration

BL = Blacklist(codes=FALLBACK_CODES, source="fallback")
T0 = datetime(2026, 12, 11, 9, 0, tzinfo=timezone(timedelta(hours=9)))
PATH = "/kabusapi/board/7203@1"


def registration(ready=True):
    r = StartupRegistration(("7203", "6758"), BL)
    if ready:
        r.mark_unregister_all(True)
        r.mark_register(True)
        r.verify(("7203", "6758"))
    return r


class Harness:
    def __init__(self, ready=True, info=2, error=None):
        self.calls, self.clock_calls, self.now, self.error = [], 0, T0, error
        def transport(method, path):
            self.calls.append((method, path))
            if self.error:
                raise self.error
            return BoardHttpResponse(200, b"{}")
        def clock():
            self.clock_calls += 1
            return self.now
        self.limiter = KabuReadRateLimiter(info_per_second=info, wallet_per_second=1)
        self.t = RegisteredRateLimitedBoardTransport(
            transport, registration=registration(ready),
            limiter=self.limiter, clock=clock)


class TestBoardTransport(unittest.TestCase):
    def test_registered_get_passes_once(self):
        # 退行: READYな登録対象の板GETが下流へ1回届かないと赤
        h = Harness()
        self.assertEqual(h.t("GET", PATH).status, 200)
        self.assertEqual(h.calls, [("GET", PATH)])

    def test_unregistered_symbol_refused_without_clock_or_slot(self):
        # 退行: 未登録銘柄GETが上流へ届き自動登録されると赤
        h = Harness(info=1)
        with self.assertRaises(ValueError):
            h.t("GET", "/kabusapi/board/8306@1")
        self.assertEqual((h.calls, h.clock_calls), ([], 0))
        h.t("GET", PATH)  # 枠は未消費

    def test_not_ready_refused(self):
        # 退行: 登録完全一致確認前の板GETを通すと赤
        h = Harness(ready=False)
        with self.assertRaises(ValueError):
            h.t("GET", PATH)
        self.assertEqual(h.calls, [])

    def test_non_board_and_orders_refused(self):
        # 退行: 発注・取消・クエリ付き・他市場を情報系枠で送れると赤
        h = Harness()
        for method, path in (("POST", "/kabusapi/sendorder"),
                             ("PUT", "/kabusapi/cancelorder"),
                             ("GET", PATH + "?x=1"),
                             ("GET", "/kabusapi/board/7203@3"),
                             ("GET", "/kabusapi/orders")):
            with self.assertRaises(ValueError, msg=path):
                h.t(method, path)
        self.assertEqual((h.calls, h.clock_calls), ([], 0))

    def test_info_limit_blocks_downstream(self):
        # 退行: 情報系枠超過でも下流を呼ぶ／窓明けに回復しないと赤
        h = Harness(info=2)
        h.t("GET", PATH); h.t("GET", PATH)
        with self.assertRaises(RateLimitedError):
            h.t("GET", PATH)
        self.assertEqual(len(h.calls), 2)
        h.now = T0 + timedelta(seconds=1)
        h.t("GET", PATH)
        self.assertEqual(len(h.calls), 3)

    def test_downstream_error_propagates_and_keeps_slot(self):
        # 退行: 下流例外を再送する／枠を戻して同秒に再送できると赤
        h = Harness(info=1, error=TimeoutError("x"))
        with self.assertRaises(TimeoutError):
            h.t("GET", PATH)
        with self.assertRaises(RateLimitedError):
            h.t("GET", PATH)
        self.assertEqual(len(h.calls), 1)


if __name__ == "__main__":
    unittest.main()
