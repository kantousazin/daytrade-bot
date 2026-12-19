"""UCAP-1: pit_universe.build_roll と select_preopen_subuniverse の配線テスト.

各テストは「どの退行で赤になるか」を docstring 先頭行に明記する。
"""
from __future__ import annotations

from decimal import Decimal
import unittest

from daytrade_bot.data_pipeline import to_local_code
from daytrade_bot.pit_universe import (
    build_roll,
    rolls_digest,
    truncate_window_rows,
    union_codes,
)
from daytrade_bot.subuniverse_selector import (
    MAX_SUBUNIVERSE_SYMBOLS,
    select_preopen_subuniverse,
)
from daytrade_bot.universe import filter_universe

ASOF = "2025-06-30"
DATES = ["2025-06-26", "2025-06-27", ASOF]  # liquidity_days=2 で使う


def master(code, name="X", mkt="0111", prod="011", dt=ASOF):
    return {
        "Date": dt,
        "Code": code,
        "CoName": name,
        "Mkt": mkt,
        "ProdCat": prod,
        "ScaleCat": "TOPIX Mid400",
    }


def bar(code, va, close=1000.0, dt=ASOF):
    # close=None (終値欠落) でも AdjC にダミー小値を入れておき、誤って AdjC を参照すると通ってしまう罠を張る
    adjc = close / 2 if close is not None else 500.0
    vo = 1000 if close is not None else 0
    return {
        "Date": dt,
        "Code": code,
        "Va": va,
        "C": close,
        "Vo": vo,
        "AdjC": adjc,
    }


def window(codes_va, dates=DATES):
    return {d: [bar(c, va, dt=d) for c, va in codes_va] for d in dates}


def non_blacklisted_codes(count: int, *, start: int = 2001) -> list[str]:
    """ブラックリスト非該当の5桁コード (例: '20010') を決定論的に count 件生成する。"""
    codes5: list[str] = []
    n = start
    while len(codes5) < count:
        code5 = f"{n:04d}0"
        local = to_local_code(code5)
        kept, dropped = filter_universe([local])
        if kept == [local] and not dropped:
            codes5.append(code5)
        n += 1
        if n > 9999:
            raise AssertionError("insufficient non-blacklisted 4-digit codes")
    return codes5


class TestPitUniverseUcap1(unittest.TestCase):
    def test_over_45_eligible_caps_at_45_and_preserves_full_eligible(self):
        """退行: 45銘柄上限の未適用、または既存 subuniverse_pmax まで45件へ切り詰めて全適格を失う退行で赤になる。"""
        codes5 = non_blacklisted_codes(50)
        # コードが大きい銘柄ほど Va を高くし、PiT 順位順 (コード降順) とコード昇順が一致しないようにする
        codes_va = [(c, float((idx + 1) * 10_000_000)) for idx, c in enumerate(codes5)]
        masters = [master(c) for c in codes5]
        win = window(codes_va)
        for d in DATES:
            for row in win[d]:
                row["C"] = 1800.0
                row["AdjC"] = 900.0

        roll = build_roll(
            masters,
            win,
            asof=ASOF,
            top_n=100,
            liquidity_days=2,
            warmup_days=2,
            warmup_lookback_days=3,
            pmax=3000.0,
        )

        expected_ranked = [to_local_code(c) for c in reversed(codes5)]
        self.assertEqual(roll["blacklisted_dropped"], [])
        self.assertEqual([e["code_local"] for e in roll["selected"]], expected_ranked)
        # 互換キー subuniverse_pmax と条件6確認用 eligible_before_cap は50銘柄すべて保持
        self.assertEqual(roll["subuniverse_pmax"], expected_ranked)
        self.assertEqual(roll["eligible_before_cap"], expected_ranked)
        self.assertIsNot(roll["subuniverse_pmax"], roll["eligible_before_cap"])
        # 45上限適用リストと超過5銘柄の分離
        self.assertEqual(len(roll["subuniverse_pmax_capped"]), MAX_SUBUNIVERSE_SYMBOLS)
        self.assertEqual(
            roll["subuniverse_pmax_capped"],
            expected_ranked[:MAX_SUBUNIVERSE_SYMBOLS],
        )
        self.assertEqual(
            roll["capped_out"],
            expected_ranked[MAX_SUBUNIVERSE_SYMBOLS:],
        )
        self.assertEqual(len(roll["capped_out"]), 5)
        self.assertEqual(roll["pmax_excluded"], [])
        self.assertEqual(roll["pmax_missing_close"], [])

    def test_pmax_unspecified_sets_subuniverses_none_and_diagnostics_empty(self):
        """退行: pmax=None 時に未評価と適格0件を混同して空リストを返す、または診断リストが None になる退行で赤になる。"""
        codes5 = non_blacklisted_codes(3)
        codes_va = [
            (codes5[0], 30_000_000.0),
            (codes5[1], 20_000_000.0),
            (codes5[2], 10_000_000.0),
        ]
        masters = [master(c) for c in codes5]
        win = window(codes_va)
        # pmax 指定時なら欠落・超過になるバーを混ぜても、pmax=None 時は未評価であることを確認
        win[ASOF][0] = bar(codes5[0], 30_000_000.0, close=None, dt=ASOF)
        win[ASOF][1] = bar(codes5[1], 20_000_000.0, close=50000.0, dt=ASOF)

        roll = build_roll(
            masters,
            win,
            asof=ASOF,
            liquidity_days=2,
            warmup_days=2,
            warmup_lookback_days=3,
            pmax=None,
        )

        self.assertEqual(roll["blacklisted_dropped"], [])
        self.assertIsNone(roll["pmax"])
        self.assertIsNone(roll["subuniverse_pmax"])
        self.assertIsNone(roll["eligible_before_cap"])
        self.assertIsNone(roll["subuniverse_pmax_capped"])
        self.assertEqual(roll["capped_out"], [])
        self.assertEqual(roll["pmax_excluded"], [])
        self.assertEqual(roll["pmax_missing_close"], [])

    def test_separates_missing_close_pmax_excluded_and_capped_out_with_slot_promotion(self):
        """退行: 終値欠落・Pmax超過・45上限超過の混同、欠落/超過銘柄の枠消費、または再ソートによるPiT順喪失で赤になる。"""
        # 合計52銘柄: 上位2件が終値欠落、次2件がPmax超過、残り48件が適格 (45件採用 + 3件capped_out)
        codes5 = non_blacklisted_codes(52)
        # コード逆順で Va ランク 1..52 を付与 (全バケットで PiT順 != コード昇順 になる)
        ranked_codes5 = list(reversed(codes5))
        missing_set = set(ranked_codes5[0:2])
        excluded_set = set(ranked_codes5[2:4])
        eligible_codes5 = ranked_codes5[4:]  # 48銘柄

        va_by_code = {
            c: float((len(ranked_codes5) - rank_idx) * 10_000_000)
            for rank_idx, c in enumerate(ranked_codes5)
        }
        masters = [master(c) for c in codes5]
        win: dict[str, list[dict]] = {}
        for d in DATES:
            rows = []
            for c in codes5:
                if d == ASOF and c in missing_set:
                    # 過去2営業日で warmup_days=2 を満たしつつ、ASOF 当日のみ終値欠落
                    rows.append(bar(c, va_by_code[c], close=None, dt=d))
                elif d == ASOF and c in excluded_set:
                    # 生値 C=4500 > pmax=3000 だが AdjC=2250 <= 3000 (AdjC 誤参照も同時に検出)
                    rows.append(bar(c, va_by_code[c], close=4500.0, dt=d))
                else:
                    rows.append(bar(c, va_by_code[c], close=2000.0, dt=d))
            win[d] = rows

        roll = build_roll(
            masters,
            win,
            asof=ASOF,
            top_n=100,
            liquidity_days=2,
            warmup_days=2,
            warmup_lookback_days=3,
            pmax=3000.0,
        )

        expected_missing = [to_local_code(c) for c in ranked_codes5[0:2]]
        expected_excluded = [to_local_code(c) for c in ranked_codes5[2:4]]
        expected_eligible = [to_local_code(c) for c in eligible_codes5]

        # PiT順がコード昇順と異なる前提自体を検証
        self.assertNotEqual(expected_missing, sorted(expected_missing))
        self.assertNotEqual(expected_excluded, sorted(expected_excluded))

        self.assertEqual(roll["blacklisted_dropped"], [])
        self.assertEqual(len(roll["selected"]), 52)
        self.assertEqual(roll["pmax_missing_close"], expected_missing)
        self.assertEqual(roll["pmax_excluded"], expected_excluded)
        self.assertEqual(roll["eligible_before_cap"], expected_eligible)
        self.assertEqual(roll["subuniverse_pmax"], expected_eligible)
        # 上位4銘柄 (欠落2 + 超過2) が枠を消費せず、全体5位〜49位の45銘柄が繰り上がって登録枠に入る
        self.assertEqual(roll["subuniverse_pmax_capped"], expected_eligible[:45])
        self.assertEqual(roll["capped_out"], expected_eligible[45:])
        self.assertEqual(len(roll["capped_out"]), 3)

        # 完全分割不変条件の検証
        self.assertEqual(
            roll["subuniverse_pmax_capped"] + roll["capped_out"],
            roll["eligible_before_cap"],
        )
        buckets = (
            roll["subuniverse_pmax_capped"],
            roll["capped_out"],
            roll["pmax_excluded"],
            roll["pmax_missing_close"],
        )
        seen: list[str] = []
        for b in buckets:
            seen.extend(b)
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(set(seen), {e["code_local"] for e in roll["selected"]})

    def test_pmax_boundary_allows_equal_and_rejects_raw_over_even_if_adjc_under(self):
        """退行: Pmax 境界値 (C == pmax) の誤除外、または生値 C ではなく AdjC で判定する退行で赤になる。"""
        codes5 = non_blacklisted_codes(2)
        masters = [master(c) for c in codes5]
        win = window([(codes5[0], 20_000_000.0), (codes5[1], 10_000_000.0)])
        # codes5[0]: C == 3000.0 (境界ちょうど -> 適格)
        # codes5[1]: C == 3000.5 > 3000.0 だが AdjC == 1500.25 <= 3000.0 (-> 除外)
        win[ASOF] = [
            bar(codes5[0], 20_000_000.0, close=3000.0, dt=ASOF),
            bar(codes5[1], 10_000_000.0, close=3000.5, dt=ASOF),
        ]

        roll = build_roll(
            masters,
            win,
            asof=ASOF,
            liquidity_days=2,
            warmup_days=2,
            warmup_lookback_days=3,
            pmax=3000.0,
        )

        c0, c1 = to_local_code(codes5[0]), to_local_code(codes5[1])
        self.assertEqual(roll["eligible_before_cap"], [c0])
        self.assertEqual(roll["subuniverse_pmax"], [c0])
        self.assertEqual(roll["subuniverse_pmax_capped"], [c0])
        self.assertEqual(roll["capped_out"], [])
        self.assertEqual(roll["pmax_excluded"], [c1])
        self.assertEqual(roll["pmax_missing_close"], [])

    def test_all_excluded_returns_empty_lists_distinct_from_pmax_none(self):
        """退行: pmax 指定時に適格0件となったケースを pmax=None と混同して None を返す退行で赤になる。"""
        codes5 = non_blacklisted_codes(2)
        masters = [master(c) for c in codes5]
        win = window([(codes5[0], 20_000_000.0), (codes5[1], 10_000_000.0)])
        win[ASOF] = [
            bar(codes5[0], 20_000_000.0, close=4000.0, dt=ASOF),
            bar(codes5[1], 10_000_000.0, close=5000.0, dt=ASOF),
        ]

        roll = build_roll(
            masters,
            win,
            asof=ASOF,
            liquidity_days=2,
            warmup_days=2,
            warmup_lookback_days=3,
            pmax=3000.0,
        )

        self.assertEqual(roll["subuniverse_pmax"], [])
        self.assertEqual(roll["eligible_before_cap"], [])
        self.assertEqual(roll["subuniverse_pmax_capped"], [])
        self.assertEqual(roll["capped_out"], [])
        self.assertEqual(
            roll["pmax_excluded"],
            [to_local_code(codes5[0]), to_local_code(codes5[1])],
        )
        self.assertEqual(roll["pmax_missing_close"], [])

    def test_parity_with_select_preopen_subuniverse_and_future_truncation_digest(self):
        """退行: build_roll が select_preopen_subuniverse と乖離する、または未来バー切断・digest 決定論が壊れる退行で赤になる。"""
        codes5 = non_blacklisted_codes(47)
        codes_va = [(c, float((47 - idx) * 10_000_000)) for idx, c in enumerate(codes5)]
        masters = [master(c) for c in codes5]
        win = window(codes_va)
        win[ASOF][0] = bar(codes5[0], 470_000_000.0, close=None, dt=ASOF)
        win[ASOF][1] = bar(codes5[1], 460_000_000.0, close=9000.0, dt=ASOF)

        # 未来日 (2025-07-01) に極端な価格変動を混入しても truncate_window_rows 後の再計算と完全一致すること
        win_with_future = dict(win)
        win_with_future["2025-07-01"] = [
            bar(c, 1.0, close=100.0, dt="2025-07-01") for c in codes5
        ]
        truncated = truncate_window_rows(win_with_future, ASOF)

        roll_base = build_roll(
            masters,
            win,
            asof=ASOF,
            top_n=100,
            liquidity_days=2,
            warmup_days=2,
            warmup_lookback_days=3,
            pmax=3000.0,
        )
        roll_trunc = build_roll(
            masters,
            truncated,
            asof=ASOF,
            top_n=100,
            liquidity_days=2,
            warmup_days=2,
            warmup_lookback_days=3,
            pmax=3000.0,
        )
        self.assertEqual(roll_base, roll_trunc)
        self.assertEqual(rolls_digest([roll_base]), rolls_digest([roll_trunc]))

        # 共通 select_preopen_subuniverse() 直接呼び出しとの完全一致
        ranked_codes = [e["code_local"] for e in roll_base["selected"]]
        prev_closes = {
            e["code_local"]: (
                Decimal(str(e["close_asof_raw"]))
                if e["close_asof_raw"] is not None
                else None
            )
            for e in roll_base["selected"]
        }
        direct = select_preopen_subuniverse(ranked_codes, prev_closes, Decimal("3000.0"))
        self.assertEqual(roll_base["eligible_before_cap"], list(direct.eligible_before_cap))
        self.assertEqual(roll_base["subuniverse_pmax"], list(direct.eligible_before_cap))
        self.assertEqual(roll_base["subuniverse_pmax_capped"], list(direct.registered))
        self.assertEqual(roll_base["capped_out"], list(direct.capped_out))
        self.assertEqual(roll_base["pmax_excluded"], list(direct.pmax_excluded))
        self.assertEqual(roll_base["pmax_missing_close"], list(direct.pmax_missing_close))

        # union_codes は45上限切り詰めの影響を受けず selected 全47銘柄の5桁コードを保持する
        self.assertEqual(union_codes([roll_base]), sorted(codes5))


if __name__ == "__main__":
    unittest.main()
