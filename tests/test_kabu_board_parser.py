"""kabu_board_parser (BoardSuccess パーサ) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import copy
import sys
import unittest
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.kabu_board_parser import KabuBoard, parse_board  # noqa: E402
from daytrade_bot.p3_board_guard import (  # noqa: E402
    ASK_MISSING,
    BID_MISSING,
    validate_board,
)
from daytrade_bot.preg2_minute_builder import BoardObservation  # noqa: E402

JST = timezone(timedelta(hours=9))
SYM = "7203"


def _payload(**overrides):
    base = {
        "Symbol": SYM,
        "Exchange": 1,
        "CurrentPrice": 1000,
        "CurrentPriceTime": "2026-12-10T09:30:00+09:00",
        "CurrentPriceStatus": 1,
        "TradingVolume": 12300,
        "Sell1": {"Time": "2026-12-10T09:30:01+09:00", "Sign": "0101",
                  "Price": 1001, "Qty": 300},
        "Buy1": {"Time": "2026-12-10T09:30:02+09:00", "Sign": "0101",
                 "Price": 999, "Qty": 500},
        # 公式定義上 BidPrice=Sell1 / AskPrice=Buy1 (名称逆転)。わざと矛盾値を置く。
        "BidPrice": 5555, "BidQty": 1, "BidSign": "0102",
        "AskPrice": 4444, "AskQty": 2, "AskSign": "0118",
    }
    base.update(overrides)
    return base


def _parse(**overrides) -> KabuBoard:
    return parse_board(_payload(**overrides), expected_symbol=SYM)


class BboSourceTest(unittest.TestCase):
    def test_reversed_bid_ask_fields_ignored(self):
        # 退行: BidPrice/AskPrice 等 (名称逆転フィールド) を BBO に読むと赤。
        snap = _parse().snapshot
        self.assertEqual(snap.ask, Decimal("1001"))
        self.assertEqual(snap.bid, Decimal("999"))
        self.assertEqual(snap.ask_qty, 300)
        self.assertEqual(snap.bid_qty, 500)
        self.assertFalse(snap.special_quote)
        self.assertFalse(snap.continuous_quote)

    def test_missing_side_yields_none_flagged_by_p3(self):
        # 退行: 片側欠落を 0 や反対側で補完すると p3 が欠落を検出できず赤。
        board = _parse(Sell1=None, Buy1={"Time": "2026-12-10T09:30:02+09:00"})
        snap = board.snapshot
        self.assertIsNone(snap.ask)
        self.assertIsNone(snap.bid)
        self.assertEqual(snap.ask_qty, 0)
        self.assertEqual(snap.bid_qty, 0)
        verdict = validate_board(snap, now=snap.ts + timedelta(seconds=1))
        self.assertFalse(verdict.ok)
        self.assertIn(ASK_MISSING, verdict.reasons)
        self.assertIn(BID_MISSING, verdict.reasons)

    def test_float_price_converts_exactly_via_str(self):
        # 退行: Decimal(float) 直変換で 1234.5 以外の誤差桁が混入すると赤。
        board = _parse(Sell1={"Price": 1234.5, "Qty": 100.0,
                              "Time": "2026-12-10T09:30:01+09:00"},
                       CurrentPrice=1234.1)
        self.assertEqual(board.snapshot.ask, Decimal("1234.5"))
        self.assertEqual(str(board.current_price), "1234.1")
        self.assertEqual(board.snapshot.ask_qty, 100)


class FlagTest(unittest.TestCase):
    def test_special_quote_from_either_side(self):
        # 退行: 特別気配 (0102/0108) を片側だけで判定すると赤。
        for side in ("Sell1", "Buy1"):
            for sign in ("0102", "0108"):
                p = _payload()
                p[side] = dict(p[side], Sign=sign)
                snap = parse_board(p, expected_symbol=SYM).snapshot
                self.assertTrue(snap.special_quote, (side, sign))
                self.assertFalse(snap.continuous_quote, (side, sign))

    def test_continuous_quote_from_either_side(self):
        # 退行: 連続約定気配 (0118/0119) を片側だけで判定すると赤。
        for side in ("Sell1", "Buy1"):
            for sign in ("0118", "0119"):
                p = _payload()
                p[side] = dict(p[side], Sign=sign)
                snap = parse_board(p, expected_symbol=SYM).snapshot
                self.assertTrue(snap.continuous_quote, (side, sign))
                self.assertFalse(snap.special_quote, (side, sign))

    def test_halt_status_mapping(self):
        # 退行: 停止系 CurrentPriceStatus を停止扱いしないと赤。
        for status in (4, 5, 6, 9, 12, 16, 18, 21):
            board = _parse(CurrentPriceStatus=status)
            self.assertTrue(board.snapshot.trading_halted, status)
            self.assertEqual(board.current_price_status, status)

    def test_normal_status_not_halted(self):
        # 退行: 通常系ステータスや欠落を停止扱いにすると赤。
        for status in (1, 2, 3, 7, 8, 10, 11, 13, 14, 15, 17, 19, 20, 22, 23):
            self.assertFalse(
                _parse(CurrentPriceStatus=status).snapshot.trading_halted,
                status)
        self.assertFalse(_parse(CurrentPriceStatus=None).snapshot.trading_halted)


class RejectTest(unittest.TestCase):
    def _bad(self, payload, symbol=SYM):
        with self.assertRaises(ValueError):
            parse_board(payload, expected_symbol=symbol)

    def test_unknown_sign_rejected(self):
        # 退行: 未知の Sign を素通しすると赤。
        p = _payload()
        p["Buy1"] = dict(p["Buy1"], Sign="0199")
        self._bad(p)
        p["Buy1"] = dict(p["Buy1"], Sign=101)
        self._bad(p)

    def test_symbol_mismatch_rejected(self):
        # 退行: 別銘柄の板を受理すると赤。
        self._bad(_payload(Symbol="6758"))
        self._bad(_payload(), symbol="")
        p = _payload()
        del p["Symbol"]
        self._bad(p)

    def test_non_tse_exchange_rejected(self):
        # 退行: 東証以外 (または bool True) の Exchange を受理すると赤。
        self._bad(_payload(Exchange=3))
        self._bad(_payload(Exchange=True))
        self._bad(_payload(Exchange="1"))
        self.assertEqual(_parse(Exchange=None).snapshot.code, SYM)

    def test_naive_time_rejected(self):
        # 退行: tz 無し時刻を受理すると赤。
        self._bad(_payload(CurrentPriceTime="2026-12-10T09:30:00"))
        p = _payload()
        p["Sell1"] = dict(p["Sell1"], Time="2026-12-10T09:30:01")
        self._bad(p)

    def test_trailing_z_accepted(self):
        # 退行: 末尾 Z の UTC 表記を拒否すると赤。
        board = _parse(CurrentPriceTime="2026-12-10T00:31:00Z")
        self.assertEqual(board.current_price_time,
                         datetime(2026, 12, 10, 0, 31, tzinfo=timezone.utc))

    def test_no_timestamps_rejected(self):
        # 退行: 時刻が一切無い板を壁時計で補完して受理すると赤。
        self._bad(_payload(CurrentPriceTime=None, Sell1={"Price": 1001},
                           Buy1={"Price": 999}))

    def test_non_integral_qty_rejected(self):
        # 退行: 小数の数量や出来高を切り捨て受理すると赤。
        p = _payload()
        p["Sell1"] = dict(p["Sell1"], Qty=100.5)
        self._bad(p)
        self._bad(_payload(TradingVolume=10.5))
        p = _payload()
        p["Buy1"] = dict(p["Buy1"], Qty=-1)
        self._bad(p)

    def test_bool_numbers_rejected(self):
        # 退行: bool を int として受理すると赤。
        for key in ("Price", "Qty"):
            p = _payload()
            p["Sell1"] = dict(p["Sell1"], **{key: True})
            self._bad(p)
        self._bad(_payload(CurrentPrice=True))
        self._bad(_payload(TradingVolume=False))
        self._bad(_payload(CurrentPriceStatus=True))

    def test_other_malformed_rejected(self):
        # 退行: 非 Mapping・負値・非有限・範囲外ステータスを受理すると赤。
        self._bad([("Symbol", SYM)])
        self._bad(_payload(CurrentPrice=-1))
        self._bad(_payload(CurrentPrice=float("nan")))
        self._bad(_payload(CurrentPriceStatus=0))
        self._bad(_payload(CurrentPriceStatus=24))
        self._bad(_payload(Sell1=[1001, 300]))


class ObservationTest(unittest.TestCase):
    def test_observation_present_with_price_time_volume(self):
        # 退行: 揃った板から BoardObservation を作らない/値を取り違えると赤。
        obs = _parse().observation()
        self.assertEqual(obs, BoardObservation(
            code=SYM,
            exchange_time=datetime(2026, 12, 10, 9, 30, tzinfo=JST),
            price=Decimal("1000"),
            cumulative_volume=12300,
        ))

    def test_observation_none_when_volume_missing(self):
        # 退行: 累積出来高欠落時に観測を作ると赤。
        self.assertIsNone(_parse(TradingVolume=None).observation())

    def test_observation_none_when_price_zero_or_missing(self):
        # 退行: 現在値0/欠落で観測を作ると赤。
        self.assertIsNone(_parse(CurrentPrice=0).observation())
        self.assertIsNone(_parse(CurrentPrice=None).observation())

    def test_observation_none_when_time_missing(self):
        # 退行: CurrentPriceTime 欠落時に気配時刻等で代用して観測を作ると赤。
        self.assertIsNone(_parse(CurrentPriceTime=None).observation())


class TimestampTest(unittest.TestCase):
    def test_snapshot_ts_is_latest_exchange_time(self):
        # 退行: ts に最新でない時刻 (例 CurrentPriceTime 固定) を使うと赤。
        self.assertEqual(_parse().snapshot.ts,
                         datetime(2026, 12, 10, 9, 30, 2, tzinfo=JST))
        board = _parse(CurrentPriceTime="2026-12-10T09:31:00+09:00")
        self.assertEqual(board.snapshot.ts,
                         datetime(2026, 12, 10, 9, 31, tzinfo=JST))

    def test_ts_from_single_available_time(self):
        # 退行: 片方の時刻しか無い板を拒否/壁時計補完すると赤。
        board = _parse(CurrentPriceTime=None, Buy1=None,
                       Sell1={"Time": "2026-12-10T09:29:00+09:00",
                              "Price": 1001, "Qty": 1})
        self.assertEqual(board.snapshot.ts,
                         datetime(2026, 12, 10, 9, 29, tzinfo=JST))

    def test_input_not_mutated(self):
        # 退行: パーサが入力 payload を書き換えると赤。
        p = _payload()
        before = copy.deepcopy(p)
        parse_board(p, expected_symbol=SYM)
        self.assertEqual(p, before)


if __name__ == "__main__":
    unittest.main()
