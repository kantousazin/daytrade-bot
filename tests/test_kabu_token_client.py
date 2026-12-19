import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.kabu_token_client import (
    KabuTokenSession, TokenClientError, TokenHttpResponse, issue_token,
)

MAX = 65536
PW = "dummy-password-for-test"


def ok(token="tok-1", code=0):
    return TokenHttpResponse(
        200, json.dumps({"ResultCode": code, "Token": token}).encode())


class TestIssueToken(unittest.TestCase):
    def test_posts_official_shape_once(self):
        # 退行: 端点・本文キーが公式 RequestToken からずれる/複数回送る
        calls = []
        def transport(method, path, body):
            calls.append((method, path, json.loads(body)))
            return ok()
        self.assertEqual(issue_token(transport, lambda: PW, max_body_bytes=MAX), "tok-1")
        self.assertEqual(calls, [("POST", "/kabusapi/token", {"APIPassword": PW})])

    def test_non200_and_result_code_fail_without_body(self):
        # 退行: エラー応答を成功扱いする/上流本文をエラーへ漏らす
        for resp in (TokenHttpResponse(401, b'{"secret":"x"}'), ok(code=4001001)):
            with self.assertRaises(TokenClientError) as cm:
                issue_token(lambda *a: resp, lambda: PW, max_body_bytes=MAX)
            self.assertNotIn("secret", str(cm.exception))
            self.assertNotIn(PW, str(cm.exception))

    def test_transport_exception_is_sanitized(self):
        # 退行: transport 例外が要求本文（パスワード）を反響して伝播する
        def transport(method, path, body):
            raise OSError(f"failed sending {body!r}")
        with self.assertRaises(TokenClientError) as cm:
            issue_token(transport, lambda: PW, max_body_bytes=MAX)
        self.assertNotIn(PW, str(cm.exception))
        self.assertIsNone(cm.exception.__cause__)

    def test_malformed_responses_fail_closed(self):
        # 退行: 未知キー・重複キー・空トークン・制御文字・過大本文を受理する
        bodies = [
            b'{"ResultCode":0,"Token":"t","Extra":1}',
            b'{"ResultCode":0,"ResultCode":0,"Token":"t"}',
            b'{"ResultCode":0,"Token":""}',
            b'{"ResultCode":0,"Token":"a\\nb"}',
            b'{"ResultCode":true,"Token":"t"}',
            b'not json', b'',
        ]
        for body in bodies:
            with self.subTest(body=body), self.assertRaises(TokenClientError):
                issue_token(lambda *a: TokenHttpResponse(200, body),
                            lambda: PW, max_body_bytes=MAX)
        with self.assertRaises(TokenClientError):
            issue_token(lambda *a: ok(), lambda: PW, max_body_bytes=4)

    def test_bad_inputs_do_not_call_transport(self):
        # 退行: 不正な上限・空パスワードでも発行要求を送る
        calls = []
        def transport(*a):
            calls.append(a); return ok()
        with self.assertRaises(ValueError):
            issue_token(transport, lambda: PW, max_body_bytes=0)
        with self.assertRaises(ValueError):
            issue_token(transport, lambda: "", max_body_bytes=MAX)
        self.assertEqual(calls, [])


class TestSession(unittest.TestCase):
    def test_token_issued_once_and_reused(self):
        # 退行: 要求ごとに再発行し旧トークンを無効化し続ける
        calls = []
        def transport(*a):
            calls.append(a); return ok(f"tok-{len(calls)}")
        s = KabuTokenSession(transport, lambda: PW, max_body_bytes=MAX)
        self.assertEqual((s.token(), s.token()), ("tok-1", "tok-1"))
        self.assertEqual(len(calls), 1)
        self.assertNotIn("tok-1", repr(s))

    def test_failed_refresh_drops_old_token(self):
        # 退行: 再発行失敗時に無効化済みの可能性がある旧トークンへ戻る
        responses = [ok("tok-1"), TokenHttpResponse(500, b"{}"), ok("tok-3")]
        s = KabuTokenSession(lambda *a: responses.pop(0), lambda: PW,
                             max_body_bytes=MAX)
        self.assertEqual(s.token(), "tok-1")
        with self.assertRaises(TokenClientError):
            s.refresh()
        self.assertEqual(s.token(), "tok-3")


if __name__ == "__main__":
    unittest.main()
