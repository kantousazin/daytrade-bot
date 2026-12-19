"""TOK-2 テスト。各テストは推測コード/部分一致の誤爆という退行を検知する。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.tok2_error_classification import (  # noqa: E402
    CLOSE_ONLY, HARD_AUTH_HALT, HARD_STOP, LOCK_SYMBOL_DAY,
    REAUTH_ONCE, RECONCILE_ORDERS, Tok2ActionTracker, Tok2ErrorInfo,
    classify_tok2_error,
)


class TestKeywordFalsePositives(unittest.TestCase):
    def test_tsuushin_you_timeout_is_reconcile_not_hard_stop(self):
        # 退行: "通信用" が "信用" に部分一致して HARD_STOP へ誤爆する
        d = classify_tok2_error(Tok2ErrorInfo(
            http_status=None, timed_out=True, endpoint_kind="order",
            message="通信用チャネルの short read"))
        self.assertEqual(d.category, RECONCILE_ORDERS)
        self.assertTrue(d.requires_unfilled_check)

    def test_haishin_and_cash_shortage_are_not_invariant(self):
        # 退行: "配信用"/"cash shortage" の文言で HARD_STOP になる
        d = classify_tok2_error(Tok2ErrorInfo(
            http_status=400, endpoint_kind="order", symbol="72030",
            message="配信用エラー: cash shortage"))
        self.assertEqual(d.category, LOCK_SYMBOL_DAY)

    def test_token_bucket_429_is_close_only_not_reauth(self):
        # 退行: "token bucket" の "token" で REAUTH_ONCE へ誤爆する
        d = classify_tok2_error(Tok2ErrorInfo(
            http_status=429, endpoint_kind="board",
            error_code="RATE_LIMIT", message="token bucket exhausted"))
        self.assertEqual(d.category, CLOSE_ONLY)
        self.assertFalse(d.may_reauth)

    def test_guessed_codes_are_ignored(self):
        # 退行: 推測コード "400100" / "TOKEN_EXPIRED" が分類を左右する
        for code in ("400100", "TOKEN_EXPIRED", "UNAUTHORIZED"):
            d = classify_tok2_error(Tok2ErrorInfo(
                http_status=400, endpoint_kind="order", symbol="67580",
                error_code=code))
            self.assertEqual(d.category, LOCK_SYMBOL_DAY, code)


class TestTypedInvariant(unittest.TestCase):
    def test_typed_invariant_is_hard_stop(self):
        d = classify_tok2_error(Tok2ErrorInfo(
            http_status=400, endpoint_kind="order", symbol="72030",
            invariant_violation=True))
        self.assertEqual(d.category, HARD_STOP)
        self.assertFalse(d.requires_unfilled_check)

    def test_invariant_with_indeterminate_keeps_reconcile(self):
        # 退行: 不変条件優先で突合必須が落ち、未約定を見逃す
        d = classify_tok2_error(Tok2ErrorInfo(
            http_status=None, timed_out=True, endpoint_kind="order",
            invariant_violation=True))
        self.assertEqual(d.category, HARD_STOP)
        self.assertTrue(d.requires_unfilled_check)


class TestTokenEndpoint(unittest.TestCase):
    def test_token_401_is_hard_auth_halt_not_reauth(self):
        # 退行: /token 自体の401が再認証ループに入る
        d = classify_tok2_error(Tok2ErrorInfo(
            http_status=401, endpoint_kind="token"))
        self.assertEqual(d.category, HARD_AUTH_HALT)
        self.assertFalse(d.may_reauth)

    def test_token_400_and_timeout_are_hard_auth_halt(self):
        for kw in (dict(http_status=400), dict(http_status=None, timed_out=True)):
            d = classify_tok2_error(Tok2ErrorInfo(endpoint_kind="token", **kw))
            self.assertEqual(d.category, HARD_AUTH_HALT, kw)


class TestHttpClassification(unittest.TestCase):
    def test_5xx_and_none_are_reconcile(self):
        for kw in (dict(http_status=503), dict(http_status=None),
                   dict(http_status=500, timed_out=False)):
            d = classify_tok2_error(Tok2ErrorInfo(endpoint_kind="order", **kw))
            self.assertEqual(d.category, RECONCILE_ORDERS, kw)
            self.assertTrue(d.requires_unfilled_check)

    def test_non_token_401_is_reauth_once_with_reconcile(self):
        d = classify_tok2_error(Tok2ErrorInfo(
            http_status=401, endpoint_kind="order", symbol="72030"))
        self.assertEqual(d.category, REAUTH_ONCE)
        self.assertTrue(d.may_reauth)
        self.assertTrue(d.requires_unfilled_check)

    def test_symbol_less_4xx_is_close_only(self):
        # 退行: symbol=None の4xxが LOCK_SYMBOL_DAY の no-op で fail-open になる
        for status in (400, 403, 429):
            d = classify_tok2_error(Tok2ErrorInfo(
                http_status=status, endpoint_kind="order"))
            self.assertEqual(d.category, CLOSE_ONLY, status)
            tracker = Tok2ActionTracker()
            tracker.apply(d)
            self.assertTrue(tracker.close_only)
            self.assertEqual(tracker.locked_symbols, set())

    def test_symbol_less_4xx_on_reconcile_endpoint_is_hard_stop(self):
        for kind in ("orders", "positions", "wallet"):
            d = classify_tok2_error(Tok2ErrorInfo(
                http_status=400, endpoint_kind=kind))
            self.assertEqual(d.category, HARD_STOP, kind)

    def test_symbol_less_4xx_reconcile_impossible_is_hard_stop(self):
        d = classify_tok2_error(Tok2ErrorInfo(
            http_status=429, endpoint_kind="board", reconcile_possible=False))
        self.assertEqual(d.category, HARD_STOP)

    def test_non_error_status_is_rejected(self):
        with self.assertRaises(ValueError):
            classify_tok2_error(Tok2ErrorInfo(
                http_status=200, endpoint_kind="order"))


class TestTrackerAndProhibitions(unittest.TestCase):
    def test_apply_does_not_consume_reauth(self):
        # 退行: 分類適用時点で reauth_used が立ち、並行401で枠を二重消費する
        tracker = Tok2ActionTracker()
        d = classify_tok2_error(Tok2ErrorInfo(
            http_status=401, endpoint_kind="board"))
        tracker.apply(d)
        tracker.apply(d)
        self.assertFalse(tracker.reauth_consumed)
        self.assertTrue(tracker.record_reauth_executed(2))
        self.assertTrue(tracker.reauth_consumed)
        self.assertFalse(tracker.record_reauth_executed(3))

    def test_never_resend_or_change_quantity(self):
        cases = [
            Tok2ErrorInfo(http_status=503),
            Tok2ErrorInfo(http_status=401, endpoint_kind="order"),
            Tok2ErrorInfo(http_status=400, endpoint_kind="order", symbol="72030"),
            Tok2ErrorInfo(http_status=429, endpoint_kind="board"),
            Tok2ErrorInfo(http_status=401, endpoint_kind="token"),
            Tok2ErrorInfo(http_status=400, invariant_violation=True),
        ]
        for info in cases:
            d = classify_tok2_error(info)
            self.assertFalse(d.may_resend, info)
            self.assertFalse(d.may_change_quantity, info)

    def test_invalid_inputs_fail_closed(self):
        for kw in (dict(http_status=True), dict(http_status=99),
                   dict(timed_out=1), dict(invariant_violation="yes"),
                   dict(endpoint_kind="nope"), dict(symbol="  "),
                   dict(symbol=123)):
            with self.assertRaises(ValueError, msg=str(kw)):
                Tok2ErrorInfo(**kw)


if __name__ == "__main__":
    unittest.main()
