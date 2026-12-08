"""データパイプラインと日足近似検証のテスト。各テスト冒頭が「どの退行で赤になるか」。"""
import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.daily_approx import (
    approx_trades_for_symbol,
    check_no_same_day_reentry,
)
from daytrade_bot.data_pipeline import select_universe, to_local_code


def master_row(code5, market="0111", prodcat="011", name="X"):
    return {"Code": code5, "Mkt": market, "ProdCat": prodcat, "CoName": name}


class TestCodeConversion(unittest.TestCase):
    def test_five_digit_to_four(self):
        # 退行: J-Quants 5桁コードの変換が崩れ、ブラックリスト (4桁) と照合できなくなったら赤
        self.assertEqual(to_local_code("99840"), "9984")
        self.assertEqual(to_local_code("72030"), "7203")


class TestSelectUniverse(unittest.TestCase):
    def setUp(self):
        self.master = [
            master_row("72030", name="トヨタ"),
            master_row("99840", name="SBG"),        # ブラックリスト
            master_row("94340", name="SB"),         # ブラックリスト
            master_row("67580", name="ソニー"),
            master_row("13010", market="0112", name="スタンダード銘柄"),  # プライムでない
            master_row("17730", prodcat="021", name="外国株"),            # 内国株でない
        ]
        self.avg = {"72030": 900.0, "99840": 5000.0, "94340": 4000.0,
                    "67580": 800.0, "13010": 9999.0, "17730": 9999.0}

    def test_blacklist_excluded_even_if_most_liquid(self):
        # 退行: 流動性上位のブラックリスト銘柄が採用に戻ったら赤 (二重防御の1層目)
        sel = select_universe(self.master, self.avg, top_n=10)
        codes = [s["code"] for s in sel["selected"]]
        self.assertNotIn("99840", codes)
        self.assertNotIn("94340", codes)
        self.assertIn("9984", sel["blacklisted_dropped"])
        self.assertIn("9434", sel["blacklisted_dropped"])

    def test_population_is_prime_domestic_only(self):
        # 退行: スタンダード市場や外国株が母集団に混ざったら赤
        sel = select_universe(self.master, self.avg, top_n=10)
        self.assertEqual(sel["population_count"], 4)
        codes = [s["code"] for s in sel["selected"]]
        self.assertNotIn("13010", codes)
        self.assertNotIn("17730", codes)

    def test_ranked_by_trading_value(self):
        # 退行: 流動性ランキング順でなくなったら赤
        sel = select_universe(self.master, self.avg, top_n=1)
        self.assertEqual(sel["selected"][0]["code"], "72030")


def daily_row(date, o, h, l, c, vo):
    return {"Date": date, "Code": "72030", "O": o, "H": h, "L": l, "C": c, "Vo": vo,
            "AdjO": o, "AdjH": h, "AdjL": l, "AdjC": c}


class TestDailyApprox(unittest.TestCase):
    def _rows(self, n=20):
        # 横ばい15日 + ブレイク日を作るための素地
        rows = [daily_row(f"2026-01-{d:02d}", 100, 105, 95, 100, 1000) for d in range(1, n + 1)]
        return rows

    def test_breakout_generates_long_trade(self):
        # 退行: 前日高値ブレイク＋出来高条件を満たしても近似トレードが生成されなくなったら赤
        rows = self._rows()
        rows.append(daily_row("2026-01-21", 100, 130, 99, 125, 3000))  # 高値・終値とも前日高値超え、出来高3倍
        trades = approx_trades_for_symbol("72030", rows)
        self.assertEqual(len(trades), 1)
        self.assertEqual(trades[0]["side"], "buy")  # 現物ロングのみ
        self.assertEqual(trades[0]["entry_ref"], Decimal("105"))

    def test_no_breakout_no_trade(self):
        # 退行: ブレイクしていない日にトレードが生成されたら赤
        rows = self._rows()
        rows.append(daily_row("2026-01-21", 100, 104, 96, 101, 3000))
        self.assertEqual(approx_trades_for_symbol("72030", rows), [])

    def test_low_volume_breakout_no_trade(self):
        # 退行: 出来高条件が外れ、価格だけでエントリーするようになったら赤
        rows = self._rows()
        rows.append(daily_row("2026-01-21", 100, 130, 99, 125, 1000))  # 出来高は平均並み
        self.assertEqual(approx_trades_for_symbol("72030", rows), [])


class TestC1Guard(unittest.TestCase):
    def test_same_day_reentry_rejected(self):
        # 退行: C-1前提 (同一銘柄の同日再エントリー禁止) のガードが消えたら赤
        trades = [{"code": "72030", "date": "2026-01-21"},
                  {"code": "72030", "date": "2026-01-21"}]
        with self.assertRaises(ValueError):
            check_no_same_day_reentry(trades)

    def test_different_days_or_symbols_ok(self):
        # 退行: 別日・別銘柄まで過剰に弾くようになったら赤
        trades = [{"code": "72030", "date": "2026-01-21"},
                  {"code": "72030", "date": "2026-01-22"},
                  {"code": "67580", "date": "2026-01-21"}]
        check_no_same_day_reentry(trades)  # 例外なし


if __name__ == "__main__":
    unittest.main()
