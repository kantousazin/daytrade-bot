"""corporate_action.py (EV-1 CA既定値・日跨ぎ調整ブリッジ) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
1/3 のような循環小数係数は Decimal の有限精度変換を経るため、係数を掛け戻した
値の厳密一致 (==) はごく下位の桁で丸め誤差を拾う可能性がある。該当する検証は
_close (許容誤差 1e-10、実際の歪みバグが生む誤差 (3倍・10倍相当) に対して
十分小さい) で比較し、係数の影響を受けない整数値はそのまま assertEqual する。
"""
from __future__ import annotations

import sys
import unittest
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.corporate_action import (  # noqa: E402
    bridge_daily_rows, bridged_prev_close, is_corporate_action_day,
)

TOLERANCE = Decimal("1e-10")


def _close(a: Decimal, b: Decimal, tol: Decimal = TOLERANCE) -> bool:
    return abs(a - b) < tol


class TestIsCorporateActionDay(unittest.TestCase):
    def test_factor_one_is_not_corporate_action(self):
        # 退行: 無事象日 (factor=1.0) を True と誤判定すると赤 (無関係日の新規除外)
        self.assertFalse(is_corporate_action_day(Decimal("1.0")))

    def test_split_half_factor_is_corporate_action(self):
        # 退行: 1:2分割相当 (factor=0.5) を False にすると赤 (分割当日を除外できない)
        self.assertTrue(is_corporate_action_day(Decimal("0.5")))

    def test_merger_double_factor_is_corporate_action(self):
        # 退行: 併合相当 (factor=2.0) を False にすると赤
        self.assertTrue(is_corporate_action_day(Decimal("2.0")))

    def test_one_third_factor_is_corporate_action(self):
        # 退行: 1:3分割相当 (factor=1/3) を False にすると赤
        self.assertTrue(is_corporate_action_day(Decimal("1") / Decimal("3")))

    def test_none_is_value_error(self):
        # 退行: 欠損 adj_factor を fail-closed にせず通すと赤 (未判定を無事象扱いする危険)
        with self.assertRaises(ValueError):
            is_corporate_action_day(None)

    def test_zero_is_value_error(self):
        # 退行: 0 を許容すると赤 (ゼロ除算系の不正値を無事象扱いしてしまう)
        with self.assertRaises(ValueError):
            is_corporate_action_day(Decimal("0"))

    def test_negative_is_value_error(self):
        # 退行: 負値を許容すると赤
        with self.assertRaises(ValueError):
            is_corporate_action_day(Decimal("-0.5"))

    def test_nan_is_value_error(self):
        # 退行: NaN を許容すると赤 (非有限値の fail-closed 検証漏れ)
        with self.assertRaises(ValueError):
            is_corporate_action_day(Decimal("NaN"))


def _split_rows() -> list[dict]:
    # 1:3分割モック: 分割前 C=900・Vo=3000、分割当日 factor=1/3・C=310、翌日 C=300。
    # O/H/L は 1/3 倍で丸め誤差なく確認できるよう 3 の倍数で揃える
    return [
        {"Date": "2026-01-05", "O": 903, "H": 912, "L": 894, "C": 900,
         "Vo": 3000, "AdjFactor": 1},
        {"Date": "2026-01-06", "O": 300, "H": 315, "L": 298, "C": 310,
         "Vo": 9100, "AdjFactor": Decimal("1") / Decimal("3")},
        {"Date": "2026-01-07", "O": 311, "H": 312, "L": 295, "C": 300,
         "Vo": 9500, "AdjFactor": 1},
    ]


class TestBridgeDailyRows(unittest.TestCase):
    def test_bridges_past_price_and_volume_to_split_day_scale(self):
        # 退行: target=分割当日で過去行の価格が ×1/3・出来高が ×3 にならないと赤
        rows = _split_rows()
        out = bridge_daily_rows(rows, 1)
        self.assertTrue(_close(out[0]["C"], Decimal("300")))
        self.assertTrue(_close(out[0]["O"], Decimal("301")))
        self.assertTrue(_close(out[0]["H"], Decimal("304")))
        self.assertTrue(_close(out[0]["L"], Decimal("298")))
        self.assertTrue(_close(out[0]["Vo"], Decimal("9000")))
        self.assertEqual(out[0]["AdjFactor"], Decimal("1"))
        # target 行自身は scale=1 で不変 (AdjFactor だけ 1 に正規化)
        self.assertEqual(out[1]["C"], Decimal("310"))
        self.assertEqual(out[1]["Vo"], Decimal("9100"))
        self.assertEqual(out[1]["AdjFactor"], Decimal("1"))

    def test_bridges_past_price_and_volume_to_next_day_scale(self):
        # 退行: target=翌日でも過去行 (分割前) が同じ ×1/3・×3 スケールにならないと赤
        rows = _split_rows()
        out = bridge_daily_rows(rows, 2)
        self.assertTrue(_close(out[0]["C"], Decimal("300")))
        self.assertTrue(_close(out[0]["Vo"], Decimal("9000")))
        # 分割当日行は target=翌日からは scale=1 (翌日の factor=1 のため不変)
        self.assertEqual(out[1]["C"], Decimal("310"))
        self.assertEqual(out[1]["Vo"], Decimal("9100"))
        self.assertEqual(out[2]["C"], Decimal("300"))
        self.assertEqual(out[2]["AdjFactor"], Decimal("1"))

    def test_original_rows_are_not_mutated(self):
        # 退行: 入力 rows を書き換える (呼び出し側の再利用で汚染) と赤
        rows = _split_rows()
        snapshot = [dict(r) for r in rows]
        bridge_daily_rows(rows, 1)
        self.assertEqual(rows, snapshot)

    def test_target_index_out_of_range_is_value_error(self):
        # 退行: 範囲外 target_index をサイレントに許すと赤
        rows = _split_rows()
        with self.assertRaises(ValueError):
            bridge_daily_rows(rows, len(rows))
        with self.assertRaises(ValueError):
            bridge_daily_rows(rows, -1)

    def test_invalid_adj_factor_is_value_error(self):
        # 退行: 不正な AdjFactor (0以下) を許して無言で歪んだ結果を返すと赤
        rows = _split_rows()
        rows[1]["AdjFactor"] = 0
        with self.assertRaises(ValueError):
            bridge_daily_rows(rows, 1)


def _true_range(cur: dict, prev: dict) -> Decimal:
    return max(cur["H"] - cur["L"], abs(cur["H"] - prev["C"]), abs(cur["L"] - prev["C"]))


def _natr14(rows: list[dict]) -> Decimal:
    """テスト用: 直近14本の True Range 平均 / 直近終値 (natr_filter.natr14 相当)。"""
    trs = [_true_range(rows[i], rows[i - 1]) for i in range(1, len(rows))]
    atr = sum(trs[-14:], Decimal("0")) / Decimal(14)
    return atr / rows[-1]["C"]


class TestBridgedNatrNoDistortion(unittest.TestCase):
    def _build_rows(self) -> list[dict]:
        # 分割前 (900円帯) 20日・分割当日 (factor=1/3、300円帯) の合成系列。
        # 分割前後とも TR/終値 が一定比率 (2%) になるよう構成する
        # (900/909/891 はいずれも 3 の倍数で ×1/3 の丸め誤差が実質無視できる)
        rows: list[dict] = []
        for i in range(20):
            rows.append({"Date": f"pre-{i}", "O": 900, "H": 909, "L": 891,
                        "C": 900, "Vo": 1000, "AdjFactor": 1})
        rows.append({"Date": "split", "O": 300, "H": 303, "L": 297,
                    "C": 300, "Vo": 3000, "AdjFactor": Decimal("1") / Decimal("3")})
        return rows

    def test_bridged_natr_matches_true_value_across_split(self):
        # 退行: 分割跨ぎの NATR14 がブリッジなし生値 (大きく歪む) のままだと赤。
        # ブリッジ後は分割前後とも一定 2% の真値に一致するはず
        rows = self._build_rows()
        target_index = len(rows) - 1  # 分割当日
        bridged = bridge_daily_rows(rows, target_index)
        bridged_natr = _natr14(bridged)
        self.assertTrue(_close(bridged_natr, Decimal("0.02")))

        raw_natr = _natr14(rows[:target_index + 1])
        self.assertFalse(_close(raw_natr, Decimal("0.02"), Decimal("0.01")))


class TestBridgedRvolNoDistortion(unittest.TestCase):
    def test_bridged_rvol_ratio_preserves_true_activity_ratio(self):
        # 退行: 分割跨ぎの RVOL (当日出来高/過去平均) がブリッジなしで3倍に歪んだまま
        # (無関係な株数変化を実活動の変化と誤認する) だと赤。ブリッジ後は真の比率
        # (同じ売買代金水準なら1.0) に一致するはず
        rows = [
            {"Date": f"pre-{i}", "O": 900, "H": 905, "L": 895, "C": 900,
             "Vo": 3000, "AdjFactor": 1}
            for i in range(5)
        ]
        rows.append({"Date": "split", "O": 300, "H": 305, "L": 295, "C": 300,
                    "Vo": 9000, "AdjFactor": Decimal("1") / Decimal("3")})
        target_index = len(rows) - 1
        bridged = bridge_daily_rows(rows, target_index)

        bridged_past_avg = sum((r["Vo"] for r in bridged[:-1]), Decimal("0")) / Decimal(5)
        raw_past_avg = sum((Decimal(r["Vo"]) for r in rows[:-1]), Decimal("0")) / Decimal(5)
        today_vo = Decimal(rows[target_index]["Vo"])

        self.assertTrue(_close(bridged_past_avg, Decimal("9000")))
        self.assertEqual(raw_past_avg, Decimal("3000"))

        bridged_rvol = today_vo / bridged_past_avg
        raw_rvol = today_vo / raw_past_avg
        self.assertTrue(_close(bridged_rvol, Decimal("1")))
        self.assertEqual(raw_rvol, Decimal("3"))
        self.assertFalse(_close(raw_rvol, bridged_rvol, Decimal("0.1")))


class TestBridgedPrevClose(unittest.TestCase):
    def test_bridged_prev_close_uses_target_scale(self):
        # 退行: 前営業日終値を target スケールへ変換せず生値のまま返すと赤
        rows = _split_rows()
        self.assertTrue(_close(bridged_prev_close(rows, 1), Decimal("300")))

    def test_target_index_zero_or_negative_is_none(self):
        # 退行: 先頭日 (前営業日が存在しない) で None を返さず例外・誤値を返すと赤
        rows = _split_rows()
        self.assertIsNone(bridged_prev_close(rows, 0))
        self.assertIsNone(bridged_prev_close(rows, -1))


if __name__ == "__main__":
    unittest.main()
