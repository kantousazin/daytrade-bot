import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import FALLBACK_CODES, Blacklist
from daytrade_bot.preg2_registration import (
    REASON_SYMBOLS_EXTRA, REASON_SYMBOLS_MISSING, REASON_UNREGISTER_FAILED,
    RegistrationState, StartupRegistration,
)
from daytrade_bot.preg2_registration_client import (
    RegistrationClientError, RegistrationHttpResponse,
    run_startup_registration,
)

BL = Blacklist(codes=FALLBACK_CODES, source="fallback")
TARGETS = ("7203", "6758", "8306")
MAX = 65536


def make():
    return StartupRegistration(TARGETS, BL)


def ok(payload):
    return RegistrationHttpResponse(200, json.dumps(payload).encode())


def regist(*codes):
    return ok({"RegistList": [{"Symbol": c, "Exchange": 1} for c in codes]})


class FakeTransport:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def __call__(self, method, path, body):
        self.calls.append((method, path, body))
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response


def run(registration, transport, max_body_bytes=MAX):
    return run_startup_registration(
        registration, transport, max_body_bytes=max_body_bytes)


class TestRegistrationClient(unittest.TestCase):
    def test_happy_path_exact_calls(self):
        # 退行: 端点・順序・登録本文（入力順の対象のみ・東証1）がずれると赤
        t = FakeTransport(ok({"RegistList": []}), regist(*reversed(TARGETS)))
        result = run(make(), t)
        self.assertTrue(result.ready)
        self.assertEqual(t.calls[0], ("PUT", "/kabusapi/unregister/all", None))
        self.assertEqual(t.calls[1][:2], ("PUT", "/kabusapi/register"))
        self.assertEqual(json.loads(t.calls[1][2]), {"Symbols": [
            {"Symbol": c, "Exchange": 1} for c in TARGETS]})
        self.assertEqual(len(t.calls), 2)

    def test_unregister_nonempty_stops_before_register(self):
        # 退行: 全解除できていない残存リストで登録へ進むと赤
        t = FakeTransport(regist("7203"))
        result = run(make(), t)
        self.assertEqual(result.state, RegistrationState.FAILED)
        self.assertEqual(result.reasons, (REASON_UNREGISTER_FAILED,))
        self.assertEqual(len(t.calls), 1)

    def test_missing_and_extra_are_failed_result(self):
        # 退行: 不足・余分を例外化したり ready にしたりすると赤
        t = FakeTransport(ok({"RegistList": []}), regist("7203", "6758", "9433"))
        result = run(make(), t)
        self.assertEqual(result.state, RegistrationState.FAILED)
        self.assertEqual(result.missing, ("8306",))
        self.assertEqual(result.extra, ("9433",))
        self.assertEqual(set(result.reasons),
                         {REASON_SYMBOLS_MISSING, REASON_SYMBOLS_EXTRA})

    def test_empty_register_list_missing_all(self):
        # 退行: 空の登録応答を正常と読むと赤
        t = FakeTransport(ok({"RegistList": []}), ok({"RegistList": []}))
        result = run(make(), t)
        self.assertFalse(result.ready)
        self.assertEqual(result.missing, tuple(sorted(TARGETS)))

    def test_non_200_error_without_body(self):
        # 退行: 非200を通す・上流本文をエラーへ漏らすと赤
        t = FakeTransport(RegistrationHttpResponse(401, b'{"secret":"x"}'))
        r = make()
        with self.assertRaises(RegistrationClientError) as ctx:
            run(r, t)
        self.assertIn("401", str(ctx.exception))
        self.assertNotIn("secret", str(ctx.exception))
        self.assertEqual(r.result.state, RegistrationState.FAILED)
        self.assertEqual(len(t.calls), 1)

    def test_transport_exception_fails_step_and_requires_restart(self):
        # 退行: 成否不明の登録をそのまま再送できる状態に残すと赤
        boom = ConnectionError("down")
        r = make()
        with self.assertRaises(ConnectionError):
            run(r, FakeTransport(ok({"RegistList": []}), boom))
        self.assertEqual(r.result.state, RegistrationState.FAILED)
        t = FakeTransport()
        with self.assertRaises(ValueError):
            run(r, t)
        self.assertEqual(t.calls, [])
        r.restart()
        t = FakeTransport(ok({"RegistList": []}), regist(*TARGETS))
        self.assertTrue(run(r, t).ready)
        self.assertEqual(t.calls[0][1], "/kabusapi/unregister/all")

    def test_malformed_register_responses_fail_closed(self):
        # 退行: 東証以外・重複・不正コード・未知キーを観測として通すと赤
        bad = [
            {"RegistList": [{"Symbol": "7203", "Exchange": 3}]},
            {"RegistList": [{"Symbol": "7203", "Exchange": True}]},
            {"RegistList": [{"Symbol": "7203", "Exchange": 1},
                            {"Symbol": "7203", "Exchange": 1}]},
            {"RegistList": [{"Symbol": "299a", "Exchange": 1}]},
            {"RegistList": {}},
            {"RegistList": [{"Symbol": "7203", "Exchange": 1, "X": 1}]},
            {"RegistList": [], "Extra": 1},
            {},
        ]
        for payload in bad:
            with self.subTest(payload=payload):
                r = make()
                with self.assertRaises(RegistrationClientError):
                    run(r, FakeTransport(ok({"RegistList": []}), ok(payload)))
                self.assertEqual(r.result.state, RegistrationState.FAILED)

    def test_strict_json_and_size(self):
        # 退行: 重複キー・NaN・上限超過・非オブジェクトを通すと赤
        bodies = [
            b'{"RegistList":[],"RegistList":[]}',
            b'{"RegistList":NaN}',
            b'[]',
            b'',
            b'\xff',
        ]
        for body in bodies:
            with self.subTest(body=body):
                r = make()
                with self.assertRaises(RegistrationClientError):
                    run(r, FakeTransport(RegistrationHttpResponse(200, body)))
                self.assertEqual(r.result.state, RegistrationState.FAILED)
        r = make()
        with self.assertRaises(RegistrationClientError):
            run(r, FakeTransport(ok({"RegistList": []})), max_body_bytes=4)

    def test_prevalidation_zero_calls(self):
        # 退行: 非INITIAL・不正上限・非callableで transport を呼ぶと赤
        r = make()
        r.mark_unregister_all(True)
        t = FakeTransport()
        with self.assertRaises(ValueError):
            run(r, t)
        for bad_max in (0, -1, True, "10"):
            with self.assertRaises(ValueError):
                run(make(), t, max_body_bytes=bad_max)
        with self.assertRaises(ValueError):
            run(make(), None)
        with self.assertRaises(ValueError):
            run("nope", t)
        self.assertEqual(t.calls, [])


if __name__ == "__main__":
    unittest.main()
