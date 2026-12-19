"""CCA-3 単元株切り出し清算ガードのテスト。

退行検知: 単元未満を含む全量成行が復活したら (150株を1本で出す等)、
単元エラーで単元部分まで売れ残る経路が戻るため各ケースで発注数量を固定する。
退行検知: qty不一致で原価が上書き/消去されたら CA_QTY_MISMATCH の保全が壊れる。
"""
import unittest
from decimal import Decimal

from daytrade_bot.cca3_ca_guard import (
    REASON_CA_QTY_MISMATCH,
    REASON_POSITION_MISSING,
    REASON_SUBLOT_SUPPRESSED,
    REASON_UNRECORDED_POSITION,
    RecordedPosition,
    evaluate_ca_liquidation,
)


class MockBroker:
    """単元未満の発注を受けたら例外にする (市場側の単元エラーを模す)。"""

    def __init__(self):
        self.calls = []

    def place_market_sell(self, symbol, qty, *, reason):
        if qty % 100 != 0:
            raise ValueError("unit violation")
        self.calls.append((symbol, qty, reason))
        return f"ord-{len(self.calls)}"


def pos(symbol, qty, cost="200000"):
    return RecordedPosition(symbol, qty, Decimal(cost))


class TestCca3(unittest.TestCase):
    # 完了条件1: 100->200 (分割) は 200株発注 + 不一致CRITICAL + 原価保全
    def test_split_100_to_200_sells_200_with_mismatch_alert_and_cost_preserved(self):
        b = MockBroker()
        rec = {"72030": pos("72030", 100)}
        ev = evaluate_ca_liquidation(rec, {"72030": 200}, b)
        self.assertEqual(b.calls, [("72030", 200, "ca_carryover_liquidation")])
        d = ev.decisions[0]
        self.assertEqual((d.sell_qty, d.sublot_qty), (200, 0))
        self.assertIn(REASON_CA_QTY_MISMATCH, d.reasons)
        self.assertTrue(any(a.reason_code == REASON_CA_QTY_MISMATCH for a in ev.alerts))
        self.assertEqual(ev.preserved_costs, {"72030": Decimal("200000")})
        self.assertEqual(rec["72030"].qty, 100)  # 記録は自動で書き換えない

    # 完了条件2: 100->150 は 100株のみ発注 + 50株抑止・遮断継続
    def test_100_to_150_sells_only_unit_part_and_suppresses_50(self):
        b = MockBroker()
        ev = evaluate_ca_liquidation({"72030": pos("72030", 100)}, {"72030": 150}, b)
        self.assertEqual([c[1] for c in b.calls], [100])
        d = ev.decisions[0]
        self.assertEqual((d.sell_qty, d.sublot_qty), (100, 50))
        self.assertIn(REASON_SUBLOT_SUPPRESSED, d.reasons)
        self.assertIn("72030", ev.blocked_symbols)

    # 完了条件3: 100->50 (併合) は発注0件 + CRITICAL・遮断継続
    def test_100_to_50_sells_nothing_and_blocks(self):
        b = MockBroker()
        ev = evaluate_ca_liquidation({"72030": pos("72030", 100)}, {"72030": 50}, b)
        self.assertEqual(b.calls, [])
        d = ev.decisions[0]
        self.assertEqual((d.sell_qty, d.sublot_qty), (0, 50))
        self.assertIn("72030", ev.blocked_symbols)
        self.assertEqual(ev.preserved_costs["72030"], Decimal("200000"))

    # 完了条件4a: 記録銘柄の消失は売らず遮断継続・自動消込なし
    def test_missing_symbol_not_sold_and_blocked(self):
        b = MockBroker()
        ev = evaluate_ca_liquidation({"72030": pos("72030", 100)}, {}, b)
        self.assertEqual(b.calls, [])
        d = ev.decisions[0]
        self.assertIn(REASON_POSITION_MISSING, d.reasons)
        self.assertIn("72030", ev.blocked_symbols)
        self.assertEqual(d.entry_cost_total, Decimal("200000"))

    # 完了条件4b: 未記録銘柄の出現は売らず遮断継続・記録を自動作成しない
    def test_unrecorded_symbol_not_sold_and_blocked(self):
        b = MockBroker()
        ev = evaluate_ca_liquidation({}, {"99840": 100}, b)
        self.assertEqual(b.calls, [])
        d = ev.decisions[0]
        self.assertIn(REASON_UNRECORDED_POSITION, d.reasons)
        self.assertIsNone(d.entry_cost_total)
        self.assertIn("99840", ev.blocked_symbols)

    # 通常系: 一致・単元ちょうどは全量発注し遮断しない
    def test_exact_unit_match_sells_all_without_block(self):
        b = MockBroker()
        ev = evaluate_ca_liquidation({"72030": pos("72030", 100)}, {"72030": 100}, b)
        self.assertEqual([c[1] for c in b.calls], [100])
        self.assertEqual(ev.blocked_symbols, ())
        self.assertEqual(ev.alerts, ())

    # 一致でも単元未満を含む保有 (150株) は単元部分のみ
    def test_matching_150_sells_100_and_suppresses_50(self):
        b = MockBroker()
        ev = evaluate_ca_liquidation({"72030": pos("72030", 150)}, {"72030": 150}, b)
        self.assertEqual([c[1] for c in b.calls], [100])
        self.assertEqual(ev.decisions[0].sublot_qty, 50)

    # fail-closed: 不正入力
    def test_invalid_inputs_rejected(self):
        b = MockBroker()
        with self.assertRaises(ValueError):
            evaluate_ca_liquidation({"72030": pos("72030", 100)}, {"72030": 0}, b)
        with self.assertRaises(ValueError):
            evaluate_ca_liquidation({"72030": pos("72030", 100)}, {"72030": True}, b)
        with self.assertRaises(ValueError):
            RecordedPosition("72030", 100, Decimal("-1"))
        with self.assertRaises(ValueError):
            RecordedPosition("72030", 100, 1.5)
        with self.assertRaises(ValueError):  # キーと銘柄の不一致
            evaluate_ca_liquidation({"72030": pos("67580", 100)}, {"67580": 100}, b)
        with self.assertRaises(ValueError):
            evaluate_ca_liquidation({}, {}, b, unit_shares=0)
        self.assertEqual(b.calls, [])

    # ブローカー例外は再試行せず伝播する
    def test_broker_error_propagates_without_retry(self):
        class Boom:
            def __init__(self):
                self.n = 0

            def place_market_sell(self, symbol, qty, *, reason):
                self.n += 1
                raise RuntimeError("unit error")

        boom = Boom()
        with self.assertRaises(RuntimeError):
            evaluate_ca_liquidation({"72030": pos("72030", 100)}, {"72030": 100}, boom)
        self.assertEqual(boom.n, 1)


if __name__ == "__main__":
    unittest.main()
