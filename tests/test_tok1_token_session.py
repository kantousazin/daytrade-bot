import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.kabu_token_client import TokenClientError, TokenHttpResponse
from daytrade_bot.tok1_token_session import (
    FilePortLock,
    GuardedTokenSession,
    ThreadingPortLock,
    TokenLockError,
    TokenState,
    TokenStateError,
)

MAX = 65536
PW = "dummy-password-for-test-tok1"
PORT = 39181  # テスト専用ポート (他テストと競合しない値)


def ok(token):
    return TokenHttpResponse(
        200, json.dumps({"ResultCode": 0, "Token": token}).encode())


class CountingTransport:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, path, body):
        self.calls.append((method, path))
        item = self.responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def make(responses, port=PORT, **kw):
    transport = CountingTransport(responses)
    session = GuardedTokenSession(
        transport, lambda: PW, max_body_bytes=MAX, port=port, **kw)
    return session, transport


class TestTok1GuardedSession(unittest.TestCase):
    def test_token_before_bootstrap_never_calls_transport(self):
        # 退行: 未 bootstrap の token() が暗黙に初回発行する
        s, t = make([ok("tok-1")], port=PORT + 1)
        with self.assertRaises(TokenStateError):
            s.token()
        self.assertEqual(t.calls, [])
        self.assertEqual(s.state, TokenState.UNINITIALIZED)
        self.assertEqual(s.generation, 0)

    def test_bootstrap_issues_once_and_token_reuses(self):
        # 退行: bootstrap 後に token() が再発行する/世代が進まない
        s, t = make([ok("tok-1")], port=PORT + 2)
        self.addCleanup(s.close)
        self.assertEqual(s.bootstrap(), "tok-1")
        self.assertEqual((s.token(), s.token()), ("tok-1", "tok-1"))
        self.assertEqual(len(t.calls), 1)
        self.assertEqual(s.state, TokenState.ACTIVE)
        self.assertEqual(s.generation, 1)

    def test_double_bootstrap_rejected_without_transport(self):
        # 退行: ACTIVE での bootstrap が二重発行する
        s, t = make([ok("tok-1"), ok("tok-2")], port=PORT + 3)
        self.addCleanup(s.close)
        s.bootstrap()
        with self.assertRaises(TokenStateError):
            s.bootstrap()
        self.assertEqual(len(t.calls), 1)

    def test_refresh_success_increments_generation(self):
        # 退行: refresh で世代が単調増加しない/旧トークンが残る
        s, t = make([ok("tok-1"), ok("tok-2")], port=PORT + 4)
        self.addCleanup(s.close)
        s.bootstrap()
        self.assertEqual(s.refresh(), "tok-2")
        self.assertEqual(s.token(), "tok-2")
        self.assertEqual(s.generation, 2)
        self.assertEqual(len(t.calls), 2)

    def test_failed_refresh_invalidates_and_token_stays_silent(self):
        # 退行: refresh 失敗後に旧トークンへ戻る/token() が暗黙再発行する
        s, t = make([ok("tok-1"), TokenHttpResponse(500, b"{}"), ok("tok-3")],
                    port=PORT + 5)
        self.addCleanup(s.close)
        s.bootstrap()
        with self.assertRaises(TokenClientError):
            s.refresh()
        self.assertEqual(s.state, TokenState.INVALIDATED)
        self.assertEqual(s.generation, 1)  # 失敗では巻き戻らない・進まない
        calls_after_failure = len(t.calls)
        with self.assertRaises(TokenStateError):
            s.token()
        self.assertEqual(len(t.calls), calls_after_failure)  # 追加呼び出し 0
        # 明示 bootstrap でのみ復旧し、世代は単調に進む
        self.assertEqual(s.bootstrap(), "tok-3")
        self.assertEqual(s.generation, 2)

    def test_refresh_before_bootstrap_rejected_without_transport(self):
        # 退行: refresh が初回発行の迂回路になる
        s, t = make([ok("tok-1")], port=PORT + 6)
        with self.assertRaises(TokenStateError):
            s.refresh()
        self.assertEqual(t.calls, [])

    def test_invalidate_blocks_token_without_transport(self):
        # 退行: invalidate 後も保持トークンが返る/無効化で発行が走る
        s, t = make([ok("tok-1")], port=PORT + 7)
        self.addCleanup(s.close)
        s.bootstrap()
        s.invalidate()
        self.assertEqual(s.state, TokenState.INVALIDATED)
        with self.assertRaises(TokenStateError):
            s.token()
        self.assertEqual(len(t.calls), 1)

    def test_port_lock_contention_stops_before_sending(self):
        # 退行: 同一ポートの第2セッションがロック競合でも発行を送る
        s1, t1 = make([ok("tok-1")], port=PORT + 8)
        self.addCleanup(s1.close)
        s2, t2 = make([ok("tok-2")], port=PORT + 8)
        self.addCleanup(s2.close)
        s1.bootstrap()
        with self.assertRaises(TokenLockError):
            s2.bootstrap()
        self.assertEqual(t2.calls, [])  # 送信前に停止
        # 所有者が close で解放すれば第2セッションが取得できる
        s1.close()
        self.assertEqual(s2.bootstrap(), "tok-2")

    def test_different_ports_do_not_block_each_other(self):
        # 退行: ポート単位でない全体ロックが無関係なセッションを止める
        s1, _ = make([ok("tok-1")], port=PORT + 9)
        self.addCleanup(s1.close)
        s2, _ = make([ok("tok-2")], port=PORT + 10)
        self.addCleanup(s2.close)
        s1.bootstrap()
        self.assertEqual(s2.bootstrap(), "tok-2")

    def test_secrets_never_leak_into_repr_or_errors(self):
        # 退行: トークン・パスワードが repr/例外文字列に混入する
        s, _ = make([ok("tok-secret-1")], port=PORT + 11)
        self.addCleanup(s.close)
        s.bootstrap()
        self.assertNotIn("tok-secret-1", repr(s))
        self.assertNotIn(PW, repr(s))
        s.invalidate()
        with self.assertRaises(TokenStateError) as cm:
            s.token()
        self.assertNotIn("tok-secret-1", str(cm.exception))
        self.assertNotIn(PW, str(cm.exception))

    def test_bad_inputs_rejected_before_any_lock_or_transport(self):
        # 退行: 不正なポート・上限でもロック取得や発行が走る
        t = CountingTransport([ok("tok-1")])
        for bad in (0, 65536, True, "18080"):
            with self.subTest(port=bad), self.assertRaises(ValueError):
                GuardedTokenSession(t, lambda: PW, max_body_bytes=MAX, port=bad)
        with self.assertRaises(ValueError):
            GuardedTokenSession(t, lambda: PW, max_body_bytes=0, port=PORT + 12)
        self.assertEqual(t.calls, [])

    def test_close_releases_lock_and_clears_token(self):
        # 退行: close 後もトークンが返る/ロックが解放されない
        s, t = make([ok("tok-1")], port=PORT + 13)
        s.bootstrap()
        s.close()
        self.assertEqual(s.state, TokenState.UNINITIALIZED)
        with self.assertRaises(TokenStateError):
            s.token()
        self.assertEqual(len(t.calls), 1)
        # 世代は close でも巻き戻らない
        self.assertEqual(s.generation, 1)


class TestFilePortLock(unittest.TestCase):
    def test_file_lock_is_exclusive_across_instances(self):
        # 退行: 別プロセス相当の第2インスタンスが同時取得できてしまう
        with tempfile.TemporaryDirectory() as d:
            path = str(Path(d) / "port.lock")
            a, b = FilePortLock(path), FilePortLock(path)
            self.assertTrue(a.try_acquire())
            self.assertFalse(b.try_acquire())
            a.release()
            self.assertTrue(b.try_acquire())
            b.release()

    def test_threading_lock_reacquire_by_owner_is_idempotent(self):
        # 退行: 所有者自身の再取得でデッドロック/二重取得扱いになる
        lock = ThreadingPortLock(PORT + 99)
        self.assertTrue(lock.try_acquire())
        self.assertTrue(lock.try_acquire())
        lock.release()
        other = ThreadingPortLock(PORT + 99)
        self.assertTrue(other.try_acquire())
        other.release()


if __name__ == "__main__":
    unittest.main()
