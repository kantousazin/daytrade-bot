"""JQUANTS_API_KEY 経路 (GitHub Actions 用) のテスト。各テスト冒頭が「どの退行で赤になるか」。"""
import io
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.data_pipeline import _fetch_with_api_key


class _FakeResponse:
    def __init__(self, payload):
        self._body = json.dumps(payload).encode("utf-8")

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class _FakeOpener:
    """URL とヘッダーを記録し、登録済みペイロードを順に返す。"""

    def __init__(self, payloads):
        self._payloads = list(payloads)
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        return _FakeResponse(self._payloads.pop(0))


class FetchWithApiKeyTest(unittest.TestCase):
    def test_header_and_date_conversion(self):
        """x-api-key ヘッダーが付かず素通りする退行、日付が YYYY-MM-DD のまま送られる退行で赤になる。"""
        opener = _FakeOpener([{"data": [{"Code": "72030"}]}])
        rows = _fetch_with_api_key("/v2/equities/bars/minute",
                                   {"code": "72030", "date": "2026-12-04"},
                                   "dummy-key", opener=opener)
        self.assertEqual(rows, [{"Code": "72030"}])
        req = opener.requests[0]
        self.assertEqual(req.get_header("X-api-key"), "dummy-key")
        self.assertIn("date=20261204", req.full_url)

    def test_pagination_followed(self):
        """pagination_key を辿らず1ページ目で打ち切る退行で赤になる。"""
        opener = _FakeOpener([
            {"data": [{"n": 1}], "pagination_key": "k2"},
            {"data": [{"n": 2}]},
        ])
        rows = _fetch_with_api_key("/v2/equities/bars/daily", {"code": "72030"},
                                   "dummy-key", opener=opener)
        self.assertEqual(rows, [{"n": 1}, {"n": 2}])
        self.assertIn("pagination_key=k2", opener.requests[1].full_url)


if __name__ == "__main__":
    unittest.main()
