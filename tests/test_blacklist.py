"""ブラックリストのテスト。各テスト冒頭が「どの退行で赤になるか」。"""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.blacklist import FALLBACK_CODES, load_blacklist
from daytrade_bot.universe import filter_universe

REQUIRED = {"9984", "9434", "4689", "4498", "2148", "7036", "3092", "2678"}
# U-3 (2026-12-07) で追加したソフトバンク系列の上場銘柄
U3_ADDED = {"2491", "2484", "299A", "7115"}


class TestBlacklist(unittest.TestCase):
    def test_required_softbank_codes_loaded_from_yaml(self):
        # 退行: ブラックリストYAMLから必須のソフトバンク系銘柄が欠けたら赤
        bl = load_blacklist()
        for code in REQUIRED:
            self.assertTrue(bl.contains(code), f"{code} missing (source={bl.source})")

    def test_u3_added_codes_loaded_from_yaml(self):
        # 退行: U-3で追加した系列銘柄 (英字コード 299A を含む) がYAMLパーサで
        # 読み落とされ、ブラックリストをすり抜けるようになったら赤
        bl = load_blacklist()
        for code in U3_ADDED:
            self.assertTrue(bl.contains(code), f"{code} missing (source={bl.source})")
        kept, dropped = filter_universe(["299A", "7203"])
        self.assertEqual(kept, ["7203"])
        self.assertEqual(dropped, ["299A"])

    def test_fallback_covers_required_codes(self):
        # 退行: YAMLが読めない環境でブラックリストが空になる (フェイルオープン) と赤
        for code in REQUIRED | U3_ADDED:
            self.assertIn(code, FALLBACK_CODES)

    def test_universe_filter_drops_blacklisted(self):
        # 退行: ユニバース選定でブラックリスト銘柄が残るようになったら赤
        kept, dropped = filter_universe(["7203", "9984", "9434", "6758"])
        self.assertEqual(kept, ["7203", "6758"])
        self.assertEqual(sorted(dropped), ["9434", "9984"])

    def test_missing_file_falls_back_closed(self):
        # 退行: ファイル欠落時に例外で落ちる/空で通すようになったら赤
        bl = load_blacklist(path="/nonexistent/blacklist.yaml")
        self.assertEqual(bl.source, "fallback")
        self.assertTrue(bl.contains("9984"))


if __name__ == "__main__":
    unittest.main()
