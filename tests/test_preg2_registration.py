import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import FALLBACK_CODES, Blacklist
from daytrade_bot.preg2_registration import (
    REASON_OBSERVATION_MISSING, REASON_REGISTER_FAILED,
    REASON_SYMBOLS_EXTRA, REASON_SYMBOLS_MISSING, REASON_UNREGISTER_FAILED,
    RegistrationState, StartupRegistration,
)

BL = Blacklist(codes=FALLBACK_CODES, source="fallback")
TARGETS = ("7203", "6758", "8306")


def make(targets=TARGETS):
    return StartupRegistration(targets, BL)


def to_unverified(r=None):
    r = r or make()
    r.mark_unregister_all(True)
    r.mark_register(True)
    return r


class TestStartupRegistration(unittest.TestCase):
    def test_exact_match_ready(self):
        # 退行: 完全一致でも ready にならない／観測順違いを不一致扱い／targets を再ソートすると赤
        result = to_unverified().verify(reversed(TARGETS))
        self.assertTrue(result.ready)
        self.assertEqual(result.targets, TARGETS)

    def test_register_before_unregister_rejected(self):
        # 退行: 前回登録を消さずに登録できると赤
        with self.assertRaises(ValueError):
            make().mark_register(True)

    def test_verify_before_register_rejected(self):
        # 退行: 未登録のまま観測一致で ready になれると赤
        r = make()
        r.mark_unregister_all(True)
        with self.assertRaises(ValueError):
            r.verify(TARGETS)

    def test_45_ok_46_rejected(self):
        # 退行: 公式上限50への安全マージン45が崩れると赤
        codes = tuple(f"{1000 + i}" for i in range(46))
        self.assertEqual(len(make(codes[:45]).targets), 45)
        with self.assertRaises(ValueError):
            make(codes)

    def test_invalid_targets_rejected(self):
        # 退行: 空・重複・不正コード・文字列一括渡しを通すと赤
        for bad in ((), ("7203", "7203"), ("72030",), ("",), (7203,), "7203"):
            with self.assertRaises(ValueError, msg=repr(bad)):
                make(bad)

    def test_blacklisted_target_rejected(self):
        # 退行: ブラックリスト銘柄を登録対象にできると赤
        with self.assertRaises(ValueError):
            make(("7203", "9984"))

    def test_blacklist_injection_required(self):
        # 退行: ブラックリスト渡し忘れで素通りすると赤
        with self.assertRaises(ValueError):
            StartupRegistration(TARGETS, None)

    def test_missing_and_extra_not_ready(self):
        # 退行: 不足・余分のどちらかを見落として ready にすると赤
        result = to_unverified().verify(("7203", "6758", "9983"))
        self.assertFalse(result.ready)
        self.assertEqual(result.missing, ("8306",))
        self.assertEqual(result.extra, ("9983",))
        self.assertEqual(set(result.reasons),
                         {REASON_SYMBOLS_MISSING, REASON_SYMBOLS_EXTRA})

    def test_none_observation_not_ready(self):
        # 退行: 観測欠落を正常と読むと赤
        result = to_unverified().verify(None)
        self.assertEqual(result.state, RegistrationState.FAILED)
        self.assertEqual(result.reasons, (REASON_OBSERVATION_MISSING,))

    def test_failures_require_full_restart(self):
        # 退行: 失敗後に登録だけ再試行できると赤
        r = make()
        self.assertEqual(r.mark_unregister_all(False).reasons,
                         (REASON_UNREGISTER_FAILED,))
        with self.assertRaises(ValueError):
            r.mark_register(True)
        r.restart()
        r.mark_unregister_all(True)
        self.assertEqual(r.mark_register(False).reasons,
                         (REASON_REGISTER_FAILED,))
        with self.assertRaises(ValueError):
            r.mark_register(True)
        r.restart()
        self.assertTrue(to_unverified(r).verify(TARGETS).ready)

    def test_non_bool_confirmation_rejected(self):
        # 退行: 真値っぽい値で成功確認を素通りすると赤
        with self.assertRaises(ValueError):
            make().mark_unregister_all(1)


if __name__ == "__main__":
    unittest.main()
