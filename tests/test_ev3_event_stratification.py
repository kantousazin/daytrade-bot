"""EV-3 (決算・配当落ち・市場イベント層別診断 + 開示前方記録) の単体テスト。

各テストは「どの退行で赤になるか」をコメントに明記する。実ネットワークは使わない。
"""
import copy
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.ev3_event_stratification import (
    DIVIDEND_LAYERS, EARNINGS_LAYERS, MARKET_EVENT_LAYERS, DisclosureEvent,
    build_ev3_report, classify_dividend_layer, classify_earnings_layer,
    classify_market_event_layer, disclosure_time_bucket, parse_summary_rows,
    save_daily_disclosures, second_friday,
)
from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade
from daytrade_bot.stage_diagnostics import compute_stage_diagnostics

JST = ZoneInfo("Asia/Tokyo")


def _weekdays(start: date, end: date) -> list[date]:
    out, d = [], start
    while d <= end:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


CAL = _weekdays(date(2026, 2, 2), date(2026, 4, 30))


def _trade(d, code="7203", entry=1000, exit_=1010, qty=100):
    return ReplayTrade(
        code=code, trading_date=d, qty=qty,
        entry_time=datetime(d.year, d.month, d.day, 9, 20, tzinfo=JST),
        exit_time=datetime(d.year, d.month, d.day, 15, 20, tzinfo=JST),
        entry_ref=Decimal(entry), exit_ref=Decimal(exit_),
        entry_exec_price=Decimal(entry), exit_exec_price=Decimal(exit_),
        net_pnl=Decimal(exit_ - entry) * qty,
        exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE,
    )


def _ev(d, t, code="7203"):
    return DisclosureEvent(code, d, t)


class TestDisclosureEvent(unittest.TestCase):
    def test_time_bucket_boundaries(self):
        # 退行検知: 09:00/15:30 の境界の開閉 (<, <=) を誤ると赤
        d = date(2026, 3, 10)
        cases = [(time(8, 59), "before_open"), (time(9, 0), "intraday"),
                 (time(15, 29), "intraday"), (time(15, 30), "after_close"),
                 (None, "unknown")]
        for t, want in cases:
            self.assertEqual(disclosure_time_bucket(_ev(d, t)), want, t)

    def test_invalid_event_fail_closed(self):
        # 退行検知: 空コード・型不正を黙って受理すると赤
        with self.assertRaises(ValueError):
            DisclosureEvent("", date(2026, 3, 10), None)
        with self.assertRaises(ValueError):
            DisclosureEvent("7203", "2026-03-10", None)
        with self.assertRaises(ValueError):
            DisclosureEvent("7203", date(2026, 3, 10), "15:00")


class TestEarningsLayer(unittest.TestCase):
    D = date(2026, 3, 10)

    def _cls(self, events, d=None):
        return classify_earnings_layer(d or self.D, "7203", {"7203": events}, CAL)

    def test_same_day_buckets(self):
        # 退行検知: 同日開示の時刻バケット→層名の対応が崩れると赤
        self.assertEqual(self._cls([_ev(self.D, time(8, 0))]), "earnings_before_open")
        self.assertEqual(self._cls([_ev(self.D, time(13, 0))]), "earnings_intraday")
        self.assertEqual(self._cls([_ev(self.D, time(15, 30))]), "earnings_after_close")

    def test_earliest_same_day_wins(self):
        # 退行検知: 同日複数開示で最初/最後の要素を採用 (最早時刻でない) と赤
        evs = [_ev(self.D, time(16, 0)), _ev(self.D, time(8, 30)), _ev(self.D, time(11, 0))]
        self.assertEqual(self._cls(evs), "earnings_before_open")

    def test_unknown_time_only(self):
        # 退行検知: 時刻不明のみの同日開示を no_event や他層へ倒すと赤
        self.assertEqual(self._cls([_ev(self.D, None)]), "earnings_unknown_time")

    def test_next_trading_day_after_close(self):
        # 退行検知: 前営業日 (金曜) 引け後開示の翌営業日 (月曜) を検出できないと赤
        fri, mon = date(2026, 3, 6), date(2026, 3, 9)
        self.assertEqual(self._cls([_ev(fri, time(15, 45))], mon), "earnings_next_trading_day")
        # 前営業日の場中開示は next_trading_day にならない
        self.assertEqual(self._cls([_ev(fri, time(13, 0))], mon), "no_earnings_event")

    def test_same_day_beats_next_trading_day(self):
        # 退行検知: 同日開示より翌営業日判定を優先すると赤
        prev = date(2026, 3, 9)
        evs = [_ev(prev, time(15, 45)), _ev(self.D, time(13, 0))]
        self.assertEqual(self._cls(evs), "earnings_intraday")

    def test_no_event_and_other_code(self):
        # 退行検知: 開示なし・他銘柄の開示で該当ありになると赤
        self.assertEqual(self._cls([]), "no_earnings_event")
        self.assertEqual(
            classify_earnings_layer(self.D, "6758", {"7203": [_ev(self.D, time(8, 0))]}, CAL),
            "no_earnings_event")

    def test_calendar_edge_not_faked(self):
        # 退行検知: カレンダー先頭で前営業日不明なのに next_trading_day を偽装すると赤
        first = CAL[0]
        evs = [_ev(first - timedelta(days=3), time(16, 0))]
        self.assertEqual(self._cls(evs, first), "no_earnings_event")

    def test_out_of_calendar_and_bad_calendar(self):
        # 退行検知: カレンダー外の日付・不正カレンダーを黙って受理すると赤
        with self.assertRaises(ValueError):
            self._cls([], date(2026, 3, 7))  # 土曜
        with self.assertRaises(ValueError):
            classify_earnings_layer(self.D, "7203", {}, [])
        with self.assertRaises(ValueError):
            classify_earnings_layer(self.D, "7203", {}, list(reversed(CAL)))


class TestDividendLayer(unittest.TestCase):
    def test_calendar_mode_quarter_end(self):
        # 退行検知: 3月最終営業日/その翌営業日が window にならない、通常日が window になると赤
        self.assertEqual(classify_dividend_layer(date(2026, 3, 31), CAL), "dividend_ex_window")
        self.assertEqual(classify_dividend_layer(date(2026, 4, 1), CAL), "dividend_ex_window")
        self.assertEqual(classify_dividend_layer(date(2026, 4, 2), CAL), "dividend_normal")
        self.assertEqual(classify_dividend_layer(date(2026, 3, 30), CAL), "dividend_normal")
        # 3・6・9・12月以外の月末は対象外
        self.assertEqual(classify_dividend_layer(date(2026, 2, 27), CAL), "dividend_normal")

    def test_explicit_ex_dates_mode(self):
        # 退行検知: 個別日モードでカレンダー近似が混ざる/集合外が window になると赤
        ex = {date(2026, 3, 27)}
        self.assertEqual(classify_dividend_layer(date(2026, 3, 27), CAL, ex), "dividend_ex_window")
        self.assertEqual(classify_dividend_layer(date(2026, 3, 31), CAL, ex), "dividend_normal")
        self.assertEqual(classify_dividend_layer(date(2026, 4, 1), CAL, ex), "dividend_normal")


class TestMarketEventLayer(unittest.TestCase):
    def test_second_friday(self):
        # 退行検知: 第2金曜日の算出 (月初が金曜の月を含む) を誤ると赤
        self.assertEqual(second_friday(2026, 3), date(2026, 3, 13))
        self.assertEqual(second_friday(2026, 5), date(2026, 5, 8))  # 5/1 が金曜
        self.assertEqual(second_friday(2026, 12), date(2026, 12, 11))

    def test_major_sq(self):
        # 退行検知: メジャーSQ日が sq 層にならないと赤
        self.assertEqual(classify_market_event_layer(date(2026, 3, 13)), "sq")

    def test_monthly_sq_excluded(self):
        # 退行検知: 月次SQ (3・6・9・12月以外の第2金曜日) を sq に含めると赤
        self.assertEqual(classify_market_event_layer(date(2026, 4, 10)), "no_market_event")

    def test_boj_and_multiple(self):
        # 退行検知: 供給された日銀日程を無視、または同日重複を単層に潰すと赤
        boj = {date(2026, 3, 19), date(2026, 3, 13)}
        self.assertEqual(classify_market_event_layer(date(2026, 3, 19), boj), "boj_day2")
        self.assertEqual(classify_market_event_layer(date(2026, 3, 13), boj), "multiple_events")
        self.assertEqual(
            classify_market_event_layer(date(2026, 3, 30), None, {date(2026, 3, 30)}),
            "index_rebalance")

    def test_none_supplied_means_no_event(self):
        # 退行検知: 未供給 (None) の日程を捏造して該当ありにすると赤
        self.assertEqual(classify_market_event_layer(date(2026, 3, 19)), "no_market_event")


class TestEv3Report(unittest.TestCase):
    def _inputs(self):
        e0 = [_trade(date(2026, 3, 10), entry=1000, exit_=1020),
              _trade(date(2026, 3, 13), entry=1000, exit_=990),
              _trade(date(2026, 3, 31), code="6758", entry=2000, exit_=2010),
              _trade(date(2026, 4, 1), entry=1000, exit_=1005)]
        e4 = [_trade(date(2026, 3, 10), entry=1000, exit_=1005),
              _trade(date(2026, 4, 2), code="6758", entry=2000, exit_=1990)]
        disc = {"7203": [_ev(date(2026, 3, 10), time(13, 0))],
                "6758": [_ev(date(2026, 4, 1), time(15, 30))]}
        return {"E0": e0, "E4": e4}, disc

    def test_two_variants_all_layers_and_overall(self):
        # 退行検知: 変種の欠落・層行の欠落・overall の分母規約ずれで赤
        tv, disc = self._inputs()
        rep = build_ev3_report(tv, CAL, disc, boj_day2_dates={date(2026, 3, 13)})
        self.assertEqual(set(rep.variant_reports), {"E0", "E4"})
        for label, trades in tv.items():
            vr = rep.variant_reports[label]
            self.assertEqual(vr.overall, compute_stage_diagnostics(trades))
            self.assertEqual(tuple(r.layer for r in vr.earnings_rows), EARNINGS_LAYERS)
            self.assertEqual(tuple(r.layer for r in vr.dividend_rows), DIVIDEND_LAYERS)
            self.assertEqual(tuple(r.layer for r in vr.market_event_rows), MARKET_EVENT_LAYERS)
            for rows in (vr.earnings_rows, vr.dividend_rows, vr.market_event_rows):
                self.assertEqual(sum(r.diagnostics.round_trips for r in rows), len(trades))
        e0 = {r.layer: r for r in rep.variant_reports["E0"].earnings_rows}
        self.assertEqual(e0["earnings_intraday"].diagnostics.round_trips, 1)
        self.assertEqual(e0["earnings_intraday"].trade_share, Decimal("0.25"))
        e4 = {r.layer: r for r in rep.variant_reports["E4"].earnings_rows}
        self.assertEqual(e4["earnings_next_trading_day"].diagnostics.round_trips, 1)
        e0m = {r.layer: r for r in rep.variant_reports["E0"].market_event_rows}
        self.assertEqual(e0m["multiple_events"].diagnostics.round_trips, 1)  # SQ+日銀
        e0d = {r.layer: r for r in rep.variant_reports["E0"].dividend_rows}
        self.assertEqual(e0d["dividend_ex_window"].diagnostics.round_trips, 2)
        json.dumps(rep.to_dict())  # JSON 化可能

    def test_empty_variant_rows_none_bps(self):
        # 退行検知: 0件変種で行が欠ける、または bps を捏造すると赤
        rep = build_ev3_report({"E0": [], "E4": []}, CAL, {})
        d = rep.to_dict()
        for label in ("E0", "E4"):
            for key, names in (("earnings_rows", EARNINGS_LAYERS),
                               ("dividend_rows", DIVIDEND_LAYERS),
                               ("market_event_rows", MARKET_EVENT_LAYERS)):
                rows = d[label][key]
                self.assertEqual([r["layer"] for r in rows], list(names))
                for r in rows:
                    self.assertEqual(r["round_trips"], 0)
                    self.assertIsNone(r["net_bps"])
                    self.assertIsNone(r["gross_mid_bps"])
        with self.assertRaises(ValueError):
            build_ev3_report({}, CAL, {})

    def test_inputs_unchanged(self):
        # 退行検知: レポート構築が入力トレード列を変更 (並べ替え・差し替え) すると赤。
        # 回帰テスト: 拡張前後でシグナル・約定履歴が変わらないことの固定として、
        # build 前後のトレード列の等価性と overall 一致で担保する
        tv, disc = self._inputs()
        before = copy.deepcopy(tv)
        overall_before = {k: compute_stage_diagnostics(v) for k, v in tv.items()}
        rep = build_ev3_report(tv, CAL, disc)
        self.assertEqual(tv, before)
        for k in tv:
            self.assertEqual(rep.variant_reports[k].overall, overall_before[k])

    def test_completes_without_fins_data(self):
        # 退行検知: /fins/* 取得不可 (開示データ空) でレポートが完走しないと赤
        tv, _ = self._inputs()
        rep = build_ev3_report(tv, CAL, {})
        e0 = {r.layer: r for r in rep.variant_reports["E0"].earnings_rows}
        self.assertEqual(e0["no_earnings_event"].diagnostics.round_trips, 4)

    def test_no_gate_reference_from_trading_logic(self):
        # 退行検知: 売買判定モジュールが ev3_event_stratification を参照 (ゲート接続) すると赤
        src_root = Path(__file__).resolve().parents[1] / "src" / "daytrade_bot"
        for name in ("replay.py", "risk_gate.py", "strategy_orb.py", "g1_runner.py", "paper.py"):
            self.assertNotIn("ev3_event_stratification",
                             (src_root / name).read_text(encoding="utf-8"),
                             f"{name} must not reference ev3_event_stratification")


class TestSummaryRecording(unittest.TestCase):
    def test_parse_rows(self):
        # 退行検知: 5桁コード変換漏れ・空 DiscTime を None にしないと赤
        rows = [{"Code": "72030", "DiscDate": "2026-11-05", "DiscTime": "13:25:00",
                 "DocType": "x"},
                {"Code": "67580", "DiscDate": "2026-11-05", "DiscTime": ""}]
        evs = parse_summary_rows(rows)
        self.assertEqual(evs[0], DisclosureEvent("7203", date(2026, 11, 5), time(13, 25)))
        self.assertEqual(evs[1].code, "6758")
        self.assertIsNone(evs[1].disclosed_time)

    def test_parse_rows_invalid(self):
        # 退行検知: 形式不正の日付・時刻を暗黙に捨てる/通すと赤
        bad = [{"Code": "72030", "DiscDate": "2026/11/05", "DiscTime": "13:25:00"},
               {"Code": "72030", "DiscDate": "2026-11-05", "DiscTime": "25:00:00"},
               {"Code": "72030", "DiscTime": "13:25:00"},
               {"Code": "", "DiscDate": "2026-11-05", "DiscTime": ""}]
        for row in bad:
            with self.assertRaises(ValueError, msg=row):
                parse_summary_rows([row])

    def test_save_daily_disclosures(self):
        # 退行検知: 取得パス/パラメータ違い、保存内容が取得行と不一致だと赤
        rows = [{"Code": "72030", "DiscDate": "2026-12-04", "DiscTime": "15:30:00",
                 "DocType": "決算短信"}]

        class FakeFetcher:
            def __init__(self):
                self.calls = []

            def fetch(self, path, params):
                self.calls.append((path, params))
                return rows

        f = FakeFetcher()
        with tempfile.TemporaryDirectory() as tmp:
            p = save_daily_disclosures(f, date(2026, 12, 4), Path(tmp) / "sub")
            self.assertEqual(p.name, "2026-12-04.json")
            self.assertEqual(json.loads(p.read_text(encoding="utf-8")), rows)
            self.assertIn("決算短信", p.read_text(encoding="utf-8"))  # ensure_ascii=False
        self.assertEqual(f.calls, [("/v2/fins/summary", {"date": "2026-12-04"})])


if __name__ == "__main__":
    unittest.main()
