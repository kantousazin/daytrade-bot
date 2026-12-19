"""机上フォワードテスト (ゲート外) の固定設定・配管テスト。合成データのみ。"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.desk_forward_test import (  # noqa: E402
    DESK_CAPITAL, DeskDataNotPublished, check_desk_minute_counts, check_desk_minute_digests,
    check_desk_calendar_unchanged, check_desk_results_overwrite,
    check_desk_universe_unchanged, check_minute_publication,
    desk_configs, desk_premature_run, diagnose_desk_days, desk_run_lock, desk_trading_days, desk_universe_snapshot,
    extract_desk_universe, fetch_fresh_desk_minutes, fetch_fresh_prev_closes,
    extract_prev_closes, load_or_freeze_desk_calendar, load_saved_desk_calendar,
    parse_saved_desk_calendar, parse_saved_desk_results,
    parse_saved_desk_universe,
    desk_weekly_goal, run_desk_replay,
    summarize,
    validate_desk_state, write_json_atomic)
from daytrade_bot.replay import DayInput  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 12, 14)


def bar(hh, mm, o, h, l, c, v=10000):
    return MinuteBar(ts=datetime.combine(DAY, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


class TestDeskForward(unittest.TestCase):
    def test_fixed_300k_constraints(self):
        # 退行: 30万円・R1,500円・Pmax1,500円・ORB-E0の事前固定が緩むと赤
        cfg = desk_configs()
        self.assertEqual(cfg["math_cfg"].capital_c2, Decimal("300000"))
        self.assertEqual(cfg["locked"].r_trade, Decimal("1500"))
        self.assertEqual(cfg["locked"].p_max, Decimal("1500"))
        self.assertEqual(cfg["math_cfg"].max_positions_npos, 2)
        self.assertEqual(cfg["engine_cfg"].exit_variant, "E0")
        self.assertFalse(cfg["engine_cfg"].apply_imp1_filter)
        self.assertEqual(cfg["orb_params"].range_minutes, 15)

    def test_protocol_values_do_not_follow_mainline_defaults(self):
        # 退行: 本線のコスト・リスク・エンジン既定値変更で机上テストの
        # PROTOCOL固定ルール (通常コスト・参加率10%・利確なし・決済時刻)
        # が期間中に黙って変わると赤
        cfg = desk_configs()
        self.assertEqual(cfg["cost_cfg"].slippage_ticks, 2)
        self.assertEqual(cfg["cost_cfg"].commission_per_order_yen, Decimal("0"))
        self.assertEqual(cfg["cost_cfg"].cost_multiplier, Decimal("1"))
        self.assertEqual(cfg["cost_cfg"].one_way_cost_floor_rate,
                         Decimal("0.0005"))
        self.assertEqual(cfg["engine_cfg"].volume_participation_rate,
                         Decimal("0.10"))
        self.assertIsNone(cfg["engine_cfg"].take_profit_rr)
        self.assertFalse(cfg["engine_cfg"].apply_topix500_ticks)
        self.assertFalse(cfg["engine_cfg"].apply_ev1_guards)
        self.assertEqual(cfg["engine_cfg"].min_or_bars, 10)
        self.assertEqual(cfg["risk_cfg"].max_positions_npos, 2)
        self.assertEqual(cfg["risk_cfg"].no_new_orders_after, time(15, 18))
        self.assertEqual(cfg["risk_cfg"].force_close_at, time(15, 20))
        self.assertEqual(cfg["risk_cfg"].flat_confirm_at, time(15, 23))
        self.assertTrue(cfg["risk_cfg"].cash_only)

    def test_synthetic_day_pipeline_and_balance(self):
        # 退行: 合成1日が約定→15:20決済→残高集計まで通らなくなると赤
        base = datetime.combine(DAY, time(9, 0), tzinfo=JST)
        bars = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                          high=Decimal("1005"), low=Decimal("995"),
                          close=Decimal("1000"), volume=10000) for i in range(15)]
        bars += [bar(9, 15, 1004, 1009, 1003, 1008, v=20000),
                 bar(9, 16, 1008, 1012, 1006, 1010),
                 bar(15, 20, 1020, 1022, 1018, 1020)]
        day = DayInput(trading_date=DAY, bars_by_code={"1111": bars},
                       prev_closes={"1111": Decimal("1000")})
        result = run_desk_replay([day])
        self.assertEqual(len(result.trades), 1)
        out = summarize(result, [DAY], {"1111": "合成"})
        self.assertEqual(Decimal(out["balance_yen"]),
                         DESK_CAPITAL + Decimal(out["cumulative_pnl_yen"]))
        self.assertEqual(out["by_day"][0]["trades"][0]["code"], "1111")

    def test_outside_window_rejected(self):
        # 退行: 対象週の外の日付 (OOS期間等) を机上テスト名義で回せると赤
        day = DayInput(trading_date=date(2026, 12, 7), bars_by_code={},
                       prev_closes={})
        with self.assertRaises(ValueError):
            run_desk_replay([day])


    def test_skipped_duplicate_or_reordered_days_rejected(self):
        # 退行: 途中の日を飛ばす・重複・逆順で累積損益を作り替えられると赤
        def day(d):
            return DayInput(trading_date=d, bars_by_code={}, prev_closes={})
        d14, d15, d16 = date(2026,12,14), date(2026,12,15), date(2026,12,16)
        for days in ([], [day(d15)], [day(d14), day(d16)],
                     [day(d14), day(d14)], [day(d15), day(d14)]):
            with self.assertRaises(ValueError):
                run_desk_replay(days)

    def test_summarize_rejects_non_prefix_and_stray_result(self):
        # 退行: 集計側だけ日付を差し替える／範囲外トレードを黙って落とすと赤
        day = DayInput(trading_date=DAY, bars_by_code={}, prev_closes={})
        result = run_desk_replay([day])
        with self.assertRaises(ValueError):
            summarize(result, [date(2026,12,15)])
        from dataclasses import replace
        from types import SimpleNamespace
        stray = replace(result, events=(SimpleNamespace(
            kind="x", trading_date=date(2026,12,15), code="1111"),))
        with self.assertRaises(ValueError):
            summarize(stray, [DAY])

    def test_blacklisted_input_rejected_in_both_code_forms(self):
        # 退行: ユニバース／状態ファイル経由で禁止銘柄が机上テストへ
        # 混入する、または5桁表記で二重防御をすり抜けると赤
        for code in ("9984", "99840", " 9434 "):
            for day in (
                    DayInput(trading_date=DAY, bars_by_code={code: []},
                             prev_closes={}),
                    DayInput(trading_date=DAY, bars_by_code={},
                             prev_closes={code: Decimal("1000")})):
                with self.assertRaises(ValueError):
                    run_desk_replay([day])

    def test_summarize_rejects_blacklisted_result(self):
        # 退行: 入力ガードを通らない経路の禁止銘柄結果を報告できると赤
        from dataclasses import replace
        from types import SimpleNamespace
        result = run_desk_replay([DayInput(
            trading_date=DAY, bars_by_code={}, prev_closes={})])
        bad = replace(result, events=(SimpleNamespace(
            kind="x", trading_date=DAY, code="46890"),))
        with self.assertRaises(ValueError):
            summarize(bad, [DAY])

    def test_input_mismatch_or_stray_bar_rejected(self):
        # 退行: 前日終値欠落・Pmax超過・当日外バーが replay で無言に
        # 外れ、日次対象が取得不整合のまま変わると赤
        good_bar = bar(9, 0, 1000, 1000, 1000, 1000)
        stray = MinuteBar(
            ts=datetime.combine(date(2026,12,15), time(9,0), tzinfo=JST),
            open=Decimal("1000"), high=Decimal("1000"),
            low=Decimal("1000"), close=Decimal("1000"), volume=10000)
        cases = (
            DayInput(DAY, {"1111": [good_bar]}, {}),
            DayInput(DAY, {}, {"1111": Decimal("1000")}),
            DayInput(DAY, {"1111": [good_bar]}, {"1111": Decimal("1500.01")}),
            DayInput(DAY, {"1111": [good_bar]}, {"1111": Decimal("NaN")}),
            DayInput(DAY, {"1111": [stray]}, {"1111": Decimal("1000")}),
        )
        for day in cases:
            with self.subTest(day=day), self.assertRaises(ValueError):
                run_desk_replay([day])

    def test_zero_bar_eligible_symbol_not_rejected(self):
        # 退行: 終日0バーの対象銘柄まで入力不整合として止めると赤
        result = run_desk_replay([DayInput(
            DAY, {"1111": []}, {"1111": Decimal("1500")})])
        self.assertEqual(result.trades, ())


    def test_summarize_rejects_overnight_anomaly(self):
        # 退行: 決済不能ポジションが統計から隔離されたまま、初期資金＋
        # 決済済み損益を正常な残高として報告すると赤
        from dataclasses import replace
        from types import SimpleNamespace
        result = run_desk_replay([DayInput(
            trading_date=DAY, bars_by_code={}, prev_closes={})])
        cases = (
            replace(result, eod_leak_days=(DAY,)),
            replace(result, events=(SimpleNamespace(
                kind="OVERNIGHT_ANOMALY", trading_date=DAY, code="1111"),)),
        )
        for bad in cases:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                summarize(bad, [DAY])

    def test_summarize_rejects_net_profit_mismatch(self):
        # 退行: trades とエンジン集計 net_profit が食い違う結果を
        # そのまま日次残高へ変換すると赤
        from dataclasses import replace
        result = run_desk_replay([DayInput(
            trading_date=DAY, bars_by_code={}, prev_closes={})])
        with self.assertRaises(ValueError):
            summarize(replace(result, net_profit=Decimal("1")), [DAY])


class TestMinutePublicationGuard(unittest.TestCase):
    ROWS = [{"Date": "2026-12-14", "Code": "11110", "Vo": 0},
            {"Date": "2026-12-14", "Code": "22220", "Vo": None},
            {"Date": "2026-12-14", "Code": "33330", "Vo": 52300.0},
            {"Date": "2026-12-14", "Code": "99990", "Vo": 1}]

    def test_halt_and_traded_symbols_allowed(self):
        # 退行: 終日停止 (出来高0／欠損で0バー) や通常銘柄、対象0銘柄の日まで
        # 未公開・不整合扱いになり、その日が永久に完了できなくなると赤
        check_minute_publication(["11110", "22220", "33330"], self.ROWS,
                                 {"11110": 0, "22220": 0, "33330": 300}, DAY)
        check_minute_publication([], self.ROWS, {}, DAY)

    def test_positive_volume_zero_bars_is_not_published(self):
        # 退行: 分足が一部銘柄だけ未公開 (日足出来高>0 で0バー) の日を
        # 0バー日として凍結すると赤
        with self.assertRaises(DeskDataNotPublished):
            check_minute_publication(["11110", "33330"], self.ROWS,
                                     {"11110": 0, "33330": 0}, DAY)

    def test_missing_daily_row_is_not_published(self):
        # 退行: 当日日足に対象銘柄の行が無いのに検証を素通りすると赤
        with self.assertRaises(DeskDataNotPublished):
            check_minute_publication(["44440"], self.ROWS, {"44440": 0}, DAY)
        with self.assertRaises(DeskDataNotPublished):
            check_minute_publication(["44440"], [], {"44440": 300}, DAY)

    def test_hard_inconsistencies_fail_closed(self):
        # 退行: 出来高0なのにバーあり・数値異常・対象との不一致・重複を
        # 「後で再試行」扱いや無言通過にして不整合データで凍結すると赤
        cases = (
            (["11110"], self.ROWS, {"11110": 5}),
            (["22220"], self.ROWS, {"22220": 5}),
            (["33330"], self.ROWS, {"33330": -1}),
            (["33330"], self.ROWS, {"33330": True}),
            (["33330"], self.ROWS, {"33330": 1.5}),
            (["33330"], [{"Date": "2026-12-14", "Code": "33330", "Vo": float("nan")}], {"33330": 1}),
            (["33330"], [{"Date": "2026-12-14", "Code": "33330", "Vo": -5}], {"33330": 1}),
            (["33330"], [{"Date": "2026-12-14", "Code": "33330", "Vo": 10.5}], {"33330": 1}),
            (["33330"], [{"Date": "2026-12-14", "Code": "33330", "Vo": True}], {"33330": 1}),
            (["33330"], [{"Date": "2026-12-14", "Code": "33330", "Vo": "100"}], {"33330": 1}),
            (["33330", "33330"], self.ROWS, {"33330": 1}),
            (["33330"], self.ROWS, {"33330": 1, "99990": 1}),
            (["33330", "99990"], self.ROWS, {"33330": 1}),
            (["33330"], self.ROWS + [{"Date": "2026-12-14", "Code": "33330", "Vo": 1}], {"33330": 1}),
            # 不整合は同時に未公開の銘柄があっても優先して止める
            (["11110", "44440"], self.ROWS, {"11110": 5, "44440": 0}),
        )
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ValueError):
                check_minute_publication(*args, DAY)


    def test_non_list_daily_rows_rejected(self):
        # 退行: dict／文字列の当日日足応答が AttributeError になると赤
        for rows in ({"Code": "11110"}, "x"):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                check_minute_publication(["11110"], rows, {"11110": 0}, DAY)

    def test_falsy_malformed_daily_rows_rejected_empty_list_pending(self):
        # 退行: None／{}／""／0／False の不正な falsy 応答が未公開・再試行
        # 待ち扱いになる、または正規の空listが不整合扱いになると赤
        for rows in (None, {}, "", 0, False):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                check_minute_publication(["11110"], rows, {"11110": 0}, DAY)
        with self.assertRaises(DeskDataNotPublished):
            check_minute_publication(["11110"], [], {"11110": 0}, DAY)

    def test_script_target_daily_not_short_circuited_as_unpublished(self):
        # 退行: 実行スクリプトが check_minute_publication より前で falsy を
        # 一括して終了コード3にし、不正応答の fail-closed を迂回すると赤
        script = (Path(__file__).resolve().parents[1] / "hidden_files"
                  / "desk_test_20261214_18" / "run_desk_test.py").read_text(
                      encoding="utf-8")
        body = script.split("def ensure_day", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("check_minute_publication(", body)
        self.assertNotIn("if not target_daily:", body)

    def test_non_mapping_daily_row_rejected(self):
        # 退行: 非Mapping行を含む日足応答が AttributeError になると赤
        for rows in ([None], [["x"]], self.ROWS + [None]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                check_minute_publication(["11110"], rows, {"11110": 0}, DAY)

    def test_valid_non_target_mapping_still_ignored(self):
        # 退行: 形状検証で正常な対象外Mapping行まで弾くようになると赤
        check_minute_publication(
            ["33330"], self.ROWS + [{"Code": "88880", "Vo": "bad"}],
            {"33330": 300}, DAY)

    def test_wrong_or_missing_daily_date_rejected(self):
        # 退行: 別日の日足応答を当日出来高として分足公開判定に使うと赤
        for row in ({"Date": "2026-12-11", "Code": "33330", "Vo": 1},
                    {"Code": "33330", "Vo": 1},
                    {"Date": "20261214", "Code": "33330", "Vo": 1}):
            with self.subTest(row=row), self.assertRaises(ValueError):
                check_minute_publication(["33330"], [row], {"33330": 1}, DAY)


class TestDeskStateValidation(unittest.TestCase):
    @staticmethod
    def state(**over):
        s = {"date": "2026-12-14", "prev_trading_day": "2026-12-11",
             "eligible": [
                 {"code": "285A0", "code_local": "285A", "name": "合成A",
                  "prev_close": "1234.5"},
                 {"code": "11110", "code_local": "1111", "name": "",
                  "prev_close": "1500"}],
             "fetched_at": "2026-12-14T17:30:00+09:00"}
        s.update(over)
        return s

    @staticmethod
    def entry(**over):
        e = {"code": "22220", "code_local": "2222", "name": "合成B",
             "prev_close": "1000"}
        e.update(over)
        return e

    def test_valid_state_passes(self):
        # 退行: 実データ形 (285A0/285A・Pmax ちょうど・空の name) の正常な状態を拒否すると赤
        s = self.state()
        self.assertIs(validate_desk_state(s, DAY), s)

    def test_wrong_or_out_of_window_date_rejected(self):
        # 退行: 別日の状態ファイル・窓外の日付・非正規の日付表記を当日分として使うと赤
        for s, d in ((self.state(date="2026-12-15"), DAY),
                     (self.state(date="20261214"), DAY),
                     (self.state(date=None), DAY),
                     (self.state(date="2026-12-07", prev_trading_day="2026-12-04"),
                      date(2026, 12, 7))):
            with self.subTest(s=s, d=d), self.assertRaises(ValueError):
                validate_desk_state(s, d)

    def test_prev_trading_day_not_before_date_rejected(self):
        # 退行: 前営業日が当日以降・欠落の状態で前日終値を信用すると赤
        for prev in ("2026-12-14", "2026-12-15", None, "garbage"):
            with self.subTest(prev=prev), self.assertRaises(ValueError):
                validate_desk_state(self.state(prev_trading_day=prev), DAY)

    def test_duplicate_symbol_rejected(self):
        # 退行: code_local／code の重複が dict 詰め替えで無言に上書きされると赤
        base = self.state()["eligible"]
        for dup in (dict(base[0], prev_close="999"),
                    dict(base[0], code="285A0", code_local="285A", name="別名")):
            with self.subTest(dup=dup), self.assertRaises(ValueError):
                validate_desk_state(self.state(eligible=base + [dup]), DAY)

    def test_code_local_mismatch_rejected(self):
        # 退行: code と code_local が別銘柄を指す・形式違いの行で検証対象が入れ替わると赤
        for code, local in (("22220", "3333"), ("22221", "2222"),
                            ("2222", "2222"), ("222200", "2222"),
                            ("22220", "22220"), (22220, "2222")):
            with self.subTest(code=code, local=local), self.assertRaises(ValueError):
                validate_desk_state(self.state(eligible=[
                    self.entry(code=code, code_local=local)]), DAY)

    def test_malformed_or_out_of_range_prev_close_rejected(self):
        # 退行: 壊れた・非有限・0以下・Pmax超の前日終値が状態ファイル経由で通ると赤
        for prev in ("abc", "", "NaN", "Infinity", "0", "-1", "1500.01",
                     None, 1000, True):
            with self.subTest(prev=prev), self.assertRaises(ValueError):
                validate_desk_state(self.state(eligible=[
                    self.entry(prev_close=prev)]), DAY)

    def test_malformed_structure_or_empty_eligible_rejected(self):
        # 退行: 非 mapping・eligible 欠落／空 (取得失敗の疑い) の状態を凍結・使用すると赤
        for s in ([], None, self.state(eligible=None), self.state(eligible={}),
                  self.state(eligible=[]), self.state(eligible=["22220"]),
                  self.state(eligible=[self.entry(name=None)])):
            with self.subTest(s=s), self.assertRaises(ValueError):
                validate_desk_state(s, DAY)

    def test_state_must_be_fixed_universe_subset(self):
        # 退行: 形式だけ正しいユニバース外銘柄・名前違い・順序崩れが
        # 状態ファイル再利用経路で日次対象になると赤
        universe = [{"code": "285A0", "code_local": "285A", "name": "合成A"},
                    {"code": "11110", "code_local": "1111", "name": "合成C"},
                    {"code": "22220", "code_local": "2222", "name": "合成B"}]
        good = self.state(eligible=[
            dict(self.state()["eligible"][0]),
            self.entry()])
        self.assertIs(validate_desk_state(good, DAY, universe), good)
        cases = (
            [self.entry(code="33330", code_local="3333")],          # 外
            [self.entry(name="別名")],                              # 名前違い
            [self.entry(), dict(self.state()["eligible"][0])],      # 順序崩れ
        )
        for eligible in cases:
            with self.subTest(eligible=eligible), self.assertRaises(ValueError):
                validate_desk_state(self.state(eligible=eligible), DAY, universe)

    # 前日終値照合用の固定ユニバース: 11110 は Pmax 超、22220 は終値なし (キー無し)
    PC_UNIVERSE = [{"code": "285A0", "code_local": "285A", "name": "合成A"},
                   {"code": "11110", "code_local": "1111", "name": "合成C"},
                   {"code": "22220", "code_local": "2222", "name": "合成B"},
                   {"code": "33330", "code_local": "3333", "name": "合成D"}]

    @staticmethod
    def pc_closes():
        return {"285A0": Decimal("1234.5"), "11110": Decimal("1500.5"),
                "33330": Decimal("1500")}

    def pc_entry(self, code, prev):
        u = next(u for u in self.PC_UNIVERSE if u["code"] == code)
        return {**u, "prev_close": prev}

    def pc_state(self, *entries):
        return self.state(eligible=[self.pc_entry(*e) for e in entries])

    def test_exact_derived_eligible_set_accepted(self):
        # 退行: Pmax超・終値なし銘柄を正しく除いた導出集合や数値的に等しい表記 ("1234.50") を拒否すると赤
        closes = self.pc_closes()
        for prev_a in ("1234.5", "1234.50"):
            s = self.pc_state(("285A0", prev_a), ("33330", "1500"))
            with self.subTest(prev_a=prev_a):
                self.assertIs(validate_desk_state(
                    s, DAY, self.PC_UNIVERSE, prev_closes=closes), s)

    def test_omitted_eligible_symbol_refused(self):
        # 退行: 前日終値 ≦ Pmax の銘柄を落とした再利用状態ファイルを通すと赤
        s = self.pc_state(("285A0", "1234.5"))
        validate_desk_state(s, DAY, self.PC_UNIVERSE)  # 部分集合検証だけなら通る
        with self.assertRaises(ValueError):
            validate_desk_state(s, DAY, self.PC_UNIVERSE,
                                prev_closes=self.pc_closes())

    def test_over_pmax_or_no_close_symbol_included_refused(self):
        # 退行: 実際の前日終値が Pmax 超・終値なしの銘柄を範囲内の prev_close で混入させて通すと赤
        for extra in (("11110", "1500"), ("22220", "1000")):
            s = self.pc_state(("285A0", "1234.5"), extra, ("33330", "1500"))
            validate_desk_state(s, DAY, self.PC_UNIVERSE)  # 部分集合検証だけなら通る
            with self.subTest(extra=extra), self.assertRaises(ValueError):
                validate_desk_state(s, DAY, self.PC_UNIVERSE,
                                    prev_closes=self.pc_closes())

    def test_different_in_range_prev_close_refused(self):
        # 退行: 範囲内だが実際の前日終値と異なる prev_close を持つ状態を通すと赤
        s = self.pc_state(("285A0", "1234"), ("33330", "1500"))
        validate_desk_state(s, DAY, self.PC_UNIVERSE)  # 部分集合検証だけなら通る
        with self.assertRaises(ValueError):
            validate_desk_state(s, DAY, self.PC_UNIVERSE,
                                prev_closes=self.pc_closes())

    def test_prev_closes_without_universe_refused(self):
        # 退行: universe 無しで prev_closes 照合を黙って省略すると赤
        s = self.pc_state(("285A0", "1234.5"), ("33330", "1500"))
        with self.assertRaises(ValueError):
            validate_desk_state(s, DAY, prev_closes=self.pc_closes())

    def test_malformed_prev_closes_refused(self):
        # 退行: 形の崩れた prev_closes (ユニバース外・非Decimal・非有限・0以下) で導出集合を決めて通すと赤
        s = self.pc_state(("285A0", "1234.5"), ("33330", "1500"))
        base = self.pc_closes()
        cases = (
            list(base.items()),
            {**base, "44440": Decimal("2000")},      # ユニバース外 (Pmax超でも拒否)
            {**base, 22220: Decimal("2000")},        # 非文字列キー
            {**base, "11110": 2000},                 # int
            {**base, "11110": 2000.0},               # float
            {**base, "11110": "2000"},               # str
            {**base, "11110": True},                 # bool
            {**base, "11110": Decimal("NaN")},
            {**base, "11110": Decimal("Infinity")},
            {**base, "11110": Decimal("0")},
            {**base, "11110": Decimal("-5")},
        )
        for bad in cases:
            with self.subTest(bad=repr(bad)[-40:]), self.assertRaises(ValueError):
                validate_desk_state(s, DAY, self.PC_UNIVERSE, prev_closes=bad)

    def test_blacklisted_entry_rejected(self):
        # 退行: 禁止銘柄 (9984) が状態ファイル経由で日次対象に混入すると赤
        bad = self.state(eligible=self.state()["eligible"] + [
            self.entry(code="99840", code_local="9984")])
        with self.assertRaises(ValueError):
            validate_desk_state(bad, DAY)

    def test_fetched_at_at_or_after_gate_accepted(self):
        # 退行: 17:00 ちょうど・後日補完の取得時刻を拒否し、正規の状態ファイルで止まると赤
        for ts in ("2026-12-14T17:00:00+09:00", "2026-12-14T23:59:59+09:00",
                   "2026-12-16T09:05:00+09:00"):
            s = self.state(fetched_at=ts)
            with self.subTest(ts=ts):
                self.assertIs(validate_desk_state(s, DAY), s)

    def test_runner_format_fetched_at_accepted(self):
        # 退行: 実行スクリプトの書式 (ZoneInfo JST・秒精度) と検証の期待がずれ毎回止まると赤
        ts = datetime(2026, 12, 14, 18, 3, 7, 123456, tzinfo=JST).isoformat(
            timespec="seconds")
        validate_desk_state(self.state(fetched_at=ts), DAY)

    def test_fetched_at_before_gate_rejected(self):
        # 退行: 17:00 JST 公開ゲート前に取得したと記す状態ファイルを完了日として通すと赤
        for ts in ("2026-12-14T16:59:59+09:00", "2026-12-14T09:00:00+09:00",
                   "2026-12-13T20:00:00+09:00"):
            with self.subTest(ts=ts), self.assertRaises(ValueError):
                validate_desk_state(self.state(fetched_at=ts), DAY)

    def test_malformed_fetched_at_rejected(self):
        # 退行: 欠落・非文字列・壊れた・naive・他オフセット・小数秒・非正規の fetched_at を通すと赤
        s = self.state()
        del s["fetched_at"]
        cases = [s] + [self.state(fetched_at=v) for v in (
            None, 1765700000, "garbage", "",
            "2026-12-14T17:30:00",                 # naive
            "2026-12-14T08:30:00+00:00",           # 同時刻でも UTC 表記
            "2026-12-14T08:30:00Z",
            "2026-12-14T18:30:00+10:00",
            "2026-12-14T17:30:00.500000+09:00",    # 小数秒
            "2026-12-14T17:30:00.000+09:00",
            "2026-12-14T17:30+09:00",              # 秒なし
            "2026-12-14 17:30:00+09:00",           # 区切りが空白
            "2026-12-14T17:30:00+0900",
            "20261214T173000+09:00")]
        for bad in cases:
            with self.subTest(fetched_at=bad.get("fetched_at", "<missing>")), \
                    self.assertRaises(ValueError):
                validate_desk_state(bad, DAY)

    @staticmethod
    def days():
        # 合成カレンダー: 12-05/06・12-12/13 が週末 (desk_trading_days 済みの形)
        return desk_trading_days(
            [{"Date": date(2026, 12, d).isoformat(),
              "HolDiv": "0" if d in (5, 6, 12, 13) else "1"} for d in range(1, 19)])

    def test_actual_previous_trading_day_accepted(self):
        # 退行: 週末を挟む正しい前営業日 (12-14→12-11) や連続営業日 (12-15→12-14) を拒否すると赤
        days = self.days()
        for d, prev in ((DAY, "2026-12-11"), (date(2026, 12, 15), "2026-12-14")):
            s = self.state(date=d.isoformat(), prev_trading_day=prev,
                           fetched_at=f"{d.isoformat()}T17:30:00+09:00")
            with self.subTest(d=d):
                self.assertIs(validate_desk_state(s, d, None, days), s)
        tuple_days = tuple(days)
        s = self.state()
        self.assertIs(validate_desk_state(s, DAY, trading_days=tuple_days), s)

    def test_older_trading_day_as_prev_rejected(self):
        # 退行: 前営業日より古い営業日を prev_trading_day とする再利用状態で古い前日終値を通すと赤
        for d, prev in ((DAY, "2026-12-10"), (DAY, "2026-12-04"),
                        (date(2026, 12, 15), "2026-12-11")):
            with self.subTest(d=d, prev=prev), self.assertRaises(ValueError):
                validate_desk_state(
                    self.state(date=d.isoformat(), prev_trading_day=prev,
                               fetched_at=f"{d.isoformat()}T17:30:00+09:00"),
                    d, trading_days=self.days())
        # 同じ古い前営業日でも trading_days なしなら従来どおり通る (拒否の原因が照合であることの確認)
        self.assertIsNotNone(validate_desk_state(
            self.state(prev_trading_day="2026-12-10"), DAY))

    def test_non_trading_day_as_prev_rejected(self):
        # 退行: 週末 (非営業日) を prev_trading_day とする状態を前日終値の基準として通すと赤
        for prev in ("2026-12-12", "2026-12-13"):
            with self.subTest(prev=prev), self.assertRaises(ValueError):
                validate_desk_state(self.state(prev_trading_day=prev), DAY,
                                    trading_days=self.days())

    def test_expected_date_missing_or_no_earlier_day_rejected(self):
        # 退行: 対象日が営業日リストに無い・それより前の営業日が無いのに前営業日照合を素通しすると赤
        days = self.days()
        for bad in ([d for d in days if d != DAY],
                    [d for d in days if d >= DAY]):
            with self.subTest(n=len(bad)), self.assertRaises(ValueError):
                validate_desk_state(self.state(), DAY, trading_days=bad)

    def test_malformed_trading_days_rejected(self):
        # 退行: 重複・逆順・datetime・文字列・空・非シーケンスの営業日リストで前営業日を決めて通すと赤
        days = self.days()
        dt_days = [datetime.combine(d, time(0)) for d in days]
        cases = (
            [],
            days + [days[-1]],                                  # 重複
            sorted(days + [date(2026, 12, 11)]),                # 前営業日の重複
            list(reversed(days)),                               # 逆順
            [days[1], days[0]] + days[2:],                      # 一部入れ替え
            dt_days,                                            # datetime
            [datetime(2026, 12, 11) if d == date(2026, 12, 11) else d
             for d in days],                                    # 前営業日だけ datetime
            [d.isoformat() for d in days],                      # 文字列
            "2026-12-11",
            set(days),
            0,
        )
        for bad in cases:
            with self.subTest(bad=repr(bad)[:40]), self.assertRaises(ValueError):
                validate_desk_state(self.state(), DAY, trading_days=bad)


class TestPrevCloseExtraction(unittest.TestCase):
    PREV = date(2026, 12, 11)
    ROWS = [{"Date": "2026-12-11", "Code": "11110", "C": 1234.5},
            {"Date": "2026-12-11", "Code": "22220", "C": None},
            {"Date": "2026-12-11", "Code": "33330", "C": 9800},
            {"Date": "2026-12-11", "Code": "99990", "C": 1}]

    def test_complete_rows_and_halt_symbol(self):
        # 退行: Pmax超の終値までここで弾く／終値なし (C=None) 銘柄で
        # 日自体を止める／対象外行を混入させると赤
        self.assertEqual(
            extract_prev_closes(["11110", "22220", "33330"], self.ROWS, self.PREV),
            {"11110": Decimal("1234.5"), "33330": Decimal("9800")})

    def test_missing_row_is_not_published(self):
        # 退行: 前営業日日足が一部銘柄だけ未公開の応答で対象を黙って
        # 縮めたまま凍結すると赤
        with self.assertRaises(DeskDataNotPublished):
            extract_prev_closes(["11110", "44440"], self.ROWS, self.PREV)
        with self.assertRaises(DeskDataNotPublished):
            extract_prev_closes(["11110"], [], self.PREV)

    def test_hard_inconsistencies_fail_closed(self):
        # 退行: 重複行の無言上書き・数値異常な終値を「再試行」扱いや
        # 無言通過にして不整合データで対象を決めると赤
        cases = (
            (["11110", "11110"], self.ROWS),
            (["11110"], self.ROWS + [{"Date": "2026-12-11", "Code": "11110", "C": 1}]),
            (["11110"], [{"Date": "2026-12-11", "Code": "11110", "C": 0}]),
            (["11110"], [{"Date": "2026-12-11", "Code": "11110", "C": -5}]),
            (["11110"], [{"Date": "2026-12-11", "Code": "11110", "C": True}]),
            (["11110"], [{"Date": "2026-12-11", "Code": "11110", "C": "abc"}]),
            (["11110"], [{"Date": "2026-12-11", "Code": "11110", "C": float("nan")}]),
            (["11110"], [{"Date": "2026-12-11", "Code": "11110", "C": [1000]}]),
            # 不整合は同時に未公開の銘柄があっても優先して止める
            (["11110", "44440"], [{"Date": "2026-12-11", "Code": "11110", "C": 0}]),
        )
        for args in cases:
            with self.subTest(args=args), self.assertRaises(ValueError):
                extract_prev_closes(*args, self.PREV)


    def test_malformed_daily_rows_shape_fails_closed(self):
        # 退行: list＋全行Mappingでない日足応答がTypeError／AttributeErrorや未公開扱いになると赤
        for bad in (None, {"Code": "11110"}, "x", [None], [["x"]], {}, "", 0, False):
            with self.subTest(bad=repr(bad)), self.assertRaises(ValueError):
                extract_prev_closes(["11110"], bad, self.PREV)
        # 正規の空listは形の不正ではなく未公開のまま
        with self.assertRaises(DeskDataNotPublished):
            extract_prev_closes(["11110"], [], self.PREV)

    def test_wrong_or_missing_daily_date_rejected(self):
        # 退行: 取り違えた日足キャッシュの別日終値を前営業日終値にすると赤
        for row in ({"Date": "2026-12-10", "Code": "11110", "C": 1000},
                    {"Code": "11110", "C": 1000},
                    {"Date": "20261211", "Code": "11110", "C": 1000}):
            with self.subTest(row=row), self.assertRaises(ValueError):
                extract_prev_closes(["11110"], [row], self.PREV)


class TestDeskTradingDays(unittest.TestCase):
    def rows(self):
        # 2026-12-05/06・12/13 が週末 (実キャッシュでも 05/06 は HolDiv=0)
        return [{"Date": date(2026, 12, d).isoformat(),
                 "HolDiv": "0" if d in (5, 6, 12, 13) else "1"}
                for d in range(1, 19)]

    def test_complete_calendar(self):
        # 退行: 週末を営業日に含める／初日の前営業日 (12-11) を落とすと赤
        days = desk_trading_days(self.rows())
        self.assertEqual(max(d for d in days if d < DAY), date(2026, 12, 11))
        self.assertEqual(days[-5:], [date(2026, 12, d) for d in (14, 15, 16, 17, 18)])
        self.assertNotIn(date(2026, 12, 12), days)

    def test_missing_or_extra_rows_fail_closed(self):
        # 退行: 前営業日の行が欠けた一部応答で前営業日が古い日へ
        # 黙ってずれる／範囲外の行を混入させると赤
        rows = self.rows()
        cases = (
            [r for r in rows if r["Date"] != "2026-12-11"],
            [r for r in rows if r["Date"] != "2026-12-12"],  # 週末欠落も不完全
            rows + [{"Date": "2026-12-19", "HolDiv": "0"}],
            [],
        )
        for bad in cases:
            with self.subTest(n=len(bad)), self.assertRaises(ValueError):
                desk_trading_days(bad)

    def test_malformed_rows_and_non_trading_desk_date_rejected(self):
        # 退行: 重複日・未知 HolDiv・不正日付を読み飛ばす／机上テスト日が
        # 非営業日でも黙って進めると赤
        rows = self.rows()
        def changed(day, **kw):
            return [{**r, **kw} if r["Date"] == day else r for r in rows]
        cases = (
            rows + [rows[0]],
            changed("2026-12-11", HolDiv="9"),
            changed("2026-12-11", HolDiv=None),
            changed("2026-12-14", HolDiv="0"),
            changed("2026-12-14", HolDiv="3"),
            [{"Date": "2026-12-32", "HolDiv": "1"}] + rows[1:],
            ["2026-12-01"] + rows[1:],
        )
        for bad in cases:
            with self.subTest(bad=bad[:2]), self.assertRaises(ValueError):
                desk_trading_days(bad)


class TestDeskCalendarFreeze(unittest.TestCase):
    def rows(self):
        return TestDeskTradingDays.rows(self)

    def changed(self, day, **kw):
        return [{**r, **kw} if r["Date"] == day else r for r in self.rows()]

    def test_identical_calendar_passes(self):
        # 退行: 同一カレンダーの再取得 (冪等な再実行) まで拒否する／営業日を返さないと赤
        self.assertEqual(check_desk_calendar_unchanged(self.rows(), self.rows()),
                         desk_trading_days(self.rows()))

    def test_no_saved_calendar_passes(self):
        # 退行: calendar.json の無い初回実行を拒否すると赤
        self.assertEqual(check_desk_calendar_unchanged(None, self.rows()),
                         desk_trading_days(self.rows()))

    def test_prev_trading_day_shift_refused(self):
        # 退行: 12-11 が非営業日へ反転し 12-14 の前営業日が動く取得で保存済みを置き換えると赤
        fresh = self.changed("2026-12-11", HolDiv="0")
        desk_trading_days(fresh)  # 単独では通る応答であること
        with self.assertRaisesRegex(ValueError, "2026-12-11"):
            check_desk_calendar_unchanged(self.rows(), fresh)

    def test_malformed_saved_calendar_refused(self):
        # 退行: 読めない保存済みカレンダーを黙って新しい取得で置き換えると赤
        for bad in ({"rows": self.rows()}, "[]", [],
                    self.rows()[1:], self.changed("2026-12-11", HolDiv="9")):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(ValueError):
                check_desk_calendar_unchanged(bad, self.rows())

    def test_saved_calendar_json_null_refused(self):
        # 退行: 存在する calendar.json が JSON null だと「保存済みなし」扱いで黙って上書きされると赤
        self.assertIsNone(parse_saved_desk_calendar(None))
        self.assertEqual(parse_saved_desk_calendar(json.dumps(self.rows())), self.rows())
        for text in ("null", " null\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_saved_desk_calendar(text)

    def test_malformed_fresh_calendar_refused(self):
        # 退行: 一部欠落・不正な新規取得を保存済みとの照合前に通すと赤
        for saved in (None, self.rows()):
            for bad in (self.rows()[1:], self.changed("2026-12-14", HolDiv="0"),
                        {"rows": self.rows()}):
                with self.subTest(saved=saved is None, bad=str(bad)[:40]), \
                        self.assertRaises(ValueError):
                    check_desk_calendar_unchanged(saved, bad)


    def test_first_call_freezes_calendar_and_returns_days(self):
        # 退行: calendar.json の無い初回に凍結しない／営業日を返さないと赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "calendar.json"
            self.assertEqual(load_or_freeze_desk_calendar(self.rows(), path),
                             desk_trading_days(self.rows()))
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), self.rows())

    def test_matching_trading_days_never_rewrite_frozen_bytes(self):
        # 退行: 営業日が同じでも非営業日行・追加フィールドの違う取得で凍結済み暦を書き直すと赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "calendar.json"
            load_or_freeze_desk_calendar(self.rows(), path)
            original = path.read_bytes()
            fresh = [{**r, "HolDiv": "3", "Note": "x"} if r["Date"] == "2026-12-12" else r
                     for r in self.rows()]
            self.assertEqual(load_or_freeze_desk_calendar(fresh, path),
                             desk_trading_days(self.rows()))
            self.assertEqual(path.read_bytes(), original)

    def test_changed_trading_day_refused_bytes_untouched(self):
        # 退行: 営業日が動く取得を通す／拒否時に凍結済み暦を上書きすると赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "calendar.json"
            load_or_freeze_desk_calendar(self.rows(), path)
            original = path.read_bytes()
            with self.assertRaises(ValueError):
                load_or_freeze_desk_calendar(
                    self.changed("2026-12-11", HolDiv="0"), path)
            self.assertEqual(path.read_bytes(), original)

    def test_existing_json_null_refused_bytes_untouched(self):
        # 退行: 存在する JSON null を初回扱いして上書きすると赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "calendar.json"
            path.write_bytes(b"null\n")
            with self.assertRaises(ValueError):
                load_or_freeze_desk_calendar(self.rows(), path)
            self.assertEqual(path.read_bytes(), b"null\n")

    def test_script_trading_days_uses_freeze_helper_only(self):
        # 退行: trading_days が検証後の無条件 write_json_atomic へ戻ると赤
        script = (Path(__file__).resolve().parents[1] / "hidden_files"
                  / "desk_test_20261214_18" / "run_desk_test.py").read_text(
                      encoding="utf-8")
        body = script.split("def trading_days", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("load_or_freeze_desk_calendar(", body)
        self.assertNotIn("write_json_atomic", body)

    def test_saved_calendar_reuse_valid_bytes_unchanged(self):
        # 退行: 状態再利用で有効な保存暦を読めない／読み込みで書き直すと赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "calendar.json"
            path.write_text(json.dumps(self.rows()), encoding="utf-8")
            original = path.read_bytes()
            self.assertEqual(load_saved_desk_calendar(path),
                             desk_trading_days(self.rows()))
            self.assertEqual(path.read_bytes(), original)

    def test_saved_calendar_reuse_json_null_is_value_error(self):
        # 退行: 保存暦の JSON null が素の json.loads 経由で TypeError になると赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "calendar.json"
            path.write_bytes(b"null\n")
            with self.assertRaises(ValueError):
                load_saved_desk_calendar(path)
            self.assertEqual(path.read_bytes(), b"null\n")

    def test_saved_calendar_reuse_non_list_refused(self):
        # 退行: 保存暦の dict・文字列が list 限定規則を通らず誤読されると赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "calendar.json"
            for bad in ({"rows": self.rows()}, "[]", 1):
                path.write_text(json.dumps(bad), encoding="utf-8")
                with self.subTest(bad=str(bad)[:40]), self.assertRaises(ValueError):
                    load_saved_desk_calendar(path)

    def test_saved_calendar_reuse_missing_or_invalid_refused(self):
        # 退行: 状態があるのに保存暦が無い／行が不整合でも再利用を通すと赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "calendar.json"
            with self.assertRaises(ValueError):
                load_saved_desk_calendar(path)
            path.write_text(json.dumps(self.rows()[1:]), encoding="utf-8")
            with self.assertRaises(ValueError):
                load_saved_desk_calendar(path)

    def test_script_reuse_uses_saved_calendar_helper(self):
        # 退行: ensure_day 再利用経路が素の json.loads で暦を読む形へ戻ると赤
        script = (Path(__file__).resolve().parents[1] / "hidden_files"
                  / "desk_test_20261214_18" / "run_desk_test.py").read_text(
                      encoding="utf-8")
        body = script.split("def ensure_day", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("load_saved_desk_calendar(", body)
        self.assertNotIn('json.loads(calendar_path', body)


class TestDeskUniverseExtraction(unittest.TestCase):
    def document(self):
        selected = [{"code": f"{1000 + i}0", "code_local": str(1000 + i),
                     "name": f"銘柄{i}"} for i in range(100)]
        return {"rolls": [
            {"roll_date": "2026-11-02", "asof": "2026-10-30", "selected": []},
            {"roll_date": "2026-12-01", "asof": "2026-11-30",
             "selected": selected},
            # 後続ロールが増えても固定ロールが選ばれること
            {"roll_date": "2027-01-04", "asof": "2026-12-30", "selected": []},
        ]}

    def test_fixed_roll_selected_not_last(self):
        # 退行: rolls[-1] を信用して後続ロール追加でユニバースが
        # 黙って変わる／100銘柄の順序が崩れると赤
        result = extract_desk_universe(self.document())
        self.assertEqual(len(result), 100)
        self.assertEqual(result[0]["code"], "10000")
        self.assertEqual(result[-1]["code_local"], "1099")

    def test_missing_duplicate_or_wrong_roll_rejected(self):
        # 退行: 固定ロール欠落・二重・asof違い・銘柄数違いを
        # 無言通過して別ユニバースで実行すると赤
        doc = self.document()
        roll = doc["rolls"][1]
        cases = (
            {"rolls": doc["rolls"][:1]},
            {"rolls": doc["rolls"] + [roll]},
            {"rolls": [{**roll, "asof": "2026-11-27"}]},
            {"rolls": [{**roll, "selected": roll["selected"][:-1]}]},
            {"rolls": "x"},
            [],
        )
        for bad in cases:
            with self.subTest(bad=str(bad)[:80]), self.assertRaises(ValueError):
                extract_desk_universe(bad)

    def test_malformed_duplicate_or_blacklisted_entry_rejected(self):
        # 退行: 重複銘柄の無言上書き・code対応違い・禁止銘柄混入を
        # ユニバース入口で通すと赤
        doc = self.document()
        roll = doc["rolls"][1]
        def with_first(entry):
            return {"rolls": [{**roll,
                               "selected": [entry] + roll["selected"][1:]}]}
        cases = (
            with_first(roll["selected"][1]),
            with_first({"code": "10000", "code_local": "9999", "name": "x"}),
            with_first({"code": "10000", "code_local": "1000", "name": " "}),
            with_first({"code": "99840", "code_local": "9984", "name": "x"}),
            with_first("10000"),
        )
        for bad in cases:
            with self.subTest(bad=str(bad)[:80]), self.assertRaises(ValueError):
                extract_desk_universe(bad)


class TestDeskUniverseFreeze(unittest.TestCase):
    def universe(self):
        return [{"code": f"{1000 + i}0", "code_local": str(1000 + i),
                 "name": f"銘柄{i}"} for i in range(100)]

    def test_identical_universe_passes_despite_extra_fields(self):
        # 退行: 付随フィールド (売買代金・終値) の再生成差だけで同一ユニバースを拒否する／fresh の形を崩すと赤
        fresh = [{**e, "avg_trading_value_yen": "1", "close_asof_raw": "2"}
                 for e in self.universe()]
        saved = desk_universe_snapshot(self.universe())
        self.assertEqual(saved, self.universe())
        self.assertEqual(check_desk_universe_unchanged(saved, fresh), fresh)

    def test_no_saved_universe_passes(self):
        # 退行: universe.json の無い初回使用を拒否すると赤
        self.assertEqual(check_desk_universe_unchanged(None, self.universe()),
                         self.universe())

    def test_replaced_symbol_refused(self):
        # 退行: 再生成で1銘柄が差し替わった100銘柄へ黙って乗り換えると赤
        fresh = self.universe()
        fresh[50] = {"code": "20000", "code_local": "2000", "name": "別銘柄"}
        extract_desk_universe({"rolls": [{"roll_date": "2026-12-01",
                                          "asof": "2026-11-30",
                                          "selected": fresh}]})  # 単独では通ること
        with self.assertRaisesRegex(ValueError, "#50"):
            check_desk_universe_unchanged(self.universe(), fresh)

    def test_reordered_symbols_refused(self):
        # 退行: 同じ銘柄集合の並び替え (相対順序の変化) を通すと赤
        fresh = self.universe()
        fresh[0], fresh[1] = fresh[1], fresh[0]
        with self.assertRaises(ValueError):
            check_desk_universe_unchanged(self.universe(), fresh)

    def test_renamed_symbol_refused(self):
        # 退行: 銘柄名だけが変わった再生成を同一ユニバース扱いすると赤
        fresh = self.universe()
        fresh[3] = {**fresh[3], "name": "改名"}
        with self.assertRaises(ValueError):
            check_desk_universe_unchanged(self.universe(), fresh)

    def test_malformed_saved_universe_refused(self):
        # 退行: 読めない保存済み universe.json を黙って新しい取り出しで置き換えると赤
        u = self.universe()
        for bad in ({"selected": u}, "[]", [], u[:-1], u + u[:1],
                    [{**u[0], "code_local": "9999"}] + u[1:],
                    [{**u[0], "name": " "}] + u[1:],
                    [{"code": "99840", "code_local": "9984", "name": "x"}] + u[1:],
                    ["10000"] + u[1:]):
            with self.subTest(bad=str(bad)[:40]), self.assertRaises(ValueError):
                check_desk_universe_unchanged(bad, self.universe())
        self.assertIsNone(parse_saved_desk_universe(None))
        for text in ("null", " null\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_saved_desk_universe(text)

    def test_malformed_fresh_universe_refused(self):
        # 退行: 不正な新規取り出しを保存済みとの照合前に通すと赤
        u = self.universe()
        for saved in (None, self.universe()):
            for bad in (u[:-1], [u[1]] + u[1:], {"selected": u},
                        [{**u[0], "code": "10001"}] + u[1:]):
                with self.subTest(saved=saved is None, bad=str(bad)[:40]), \
                        self.assertRaises(ValueError):
                    check_desk_universe_unchanged(saved, bad)


class TestDeskResultsOverwriteGuard(unittest.TestCase):
    D = tuple(date(2026, 12, d) for d in (14, 15, 16, 17, 18))

    @staticmethod
    def existing(n, **over):
        r = {"kind": "desk_forward_test_gate_excluded",
             "completed_dates": [date(2026, 12, d).isoformat()
                                 for d in (14, 15, 16, 17, 18)[:n]]}
        r.update(over)
        return r

    def test_no_existing_results_allowed(self):
        # 退行: 結果ファイルが無い初回実行まで拒否して初日が走れなくなると赤
        check_desk_results_overwrite(None, self.D[:1])

    def test_same_or_shorter_existing_allowed(self):
        # 退行: 同じ日の冪等な再実行や通常の日次前進 (既存が短い) を拒否すると赤
        for n_old, n_new in ((1, 1), (3, 3), (5, 5), (1, 2), (2, 5)):
            with self.subTest(n_old=n_old, n_new=n_new):
                check_desk_results_overwrite(self.existing(n_old), self.D[:n_new])

    def test_real_summarize_output_accepted(self):
        # 退行: summarize の kind／completed_dates 形式とガードの期待がずれ、正規の結果ファイルで毎回止まると赤
        out = summarize(run_desk_replay([DayInput(
            trading_date=DAY, bars_by_code={}, prev_closes={})]), [DAY])
        check_desk_results_overwrite(json.loads(json.dumps(out)), self.D[:1])

    def test_longer_existing_refused(self):
        # 退行: 12-18 まで完了後に 12-14 等で再実行し、全期間の結果を短い結果で黙って上書きすると赤
        for n_old, n_new in ((5, 1), (5, 4), (2, 1)):
            with self.subTest(n_old=n_old, n_new=n_new), self.assertRaises(ValueError):
                check_desk_results_overwrite(self.existing(n_old), self.D[:n_new])

    def test_new_completed_must_be_prefix(self):
        # 退行: 新しい完了区間の先頭区間検証が外れ、飛び日・窓外の区間で上書き判定を通すと赤
        for completed in ((), (self.D[1],), (self.D[0], self.D[2])):
            with self.subTest(completed=completed), self.assertRaises(ValueError):
                check_desk_results_overwrite(None, completed)

    def test_saved_results_json_null_refused(self):
        # 退行: 存在する results.json が JSON null だと「結果なし」扱いで退行チェックを素通りし黙って上書きされると赤
        for text in ("null", " null\n"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                parse_saved_desk_results(text)

    def test_saved_results_missing_file_stays_first_run(self):
        # 退行: ファイルなしまで拒否して初回実行が走れなくなると赤
        self.assertIsNone(parse_saved_desk_results(None))
        check_desk_results_overwrite(parse_saved_desk_results(None), self.D[:1])

    def test_saved_results_other_values_pass_through_unchanged(self):
        # 退行: null 以外の値まで変換・拒否し、形／kind／退行の判定が既存ガードからずれると赤
        for value in (self.existing(2), [], "x", 0, False):
            with self.subTest(value=value):
                self.assertEqual(parse_saved_desk_results(json.dumps(value)), value)
        # 素通りした値は既存ガードが判定する (不正な形も長い既存も拒否)
        for value, completed in (([], self.D[:5]), (self.existing(5), self.D[:1])):
            with self.subTest(value=value), self.assertRaises(ValueError):
                check_desk_results_overwrite(
                    parse_saved_desk_results(json.dumps(value)), completed)

    def test_malformed_existing_refused(self):
        # 退行: 種別違い・先頭区間でない・非正規表記・欠落の読めない結果ファイルを黙って上書きすると赤
        cases = (
            [], "x",
            self.existing(1, kind="other"),
            {"completed_dates": ["2026-12-14"]},
            self.existing(1, completed_dates=None),
            {"kind": "desk_forward_test_gate_excluded"},
            self.existing(1, completed_dates="2026-12-14"),
            self.existing(1, completed_dates=[]),
            self.existing(1, completed_dates=["2026-12-15"]),
            self.existing(1, completed_dates=["2026-12-14", "2026-12-16"]),
            self.existing(1, completed_dates=["2026-12-14", "2026-12-14"]),
            self.existing(1, completed_dates=["2026-12-07"]),
            self.existing(1, completed_dates=["20261214"]),
            self.existing(1, completed_dates=["2026-12-14T00:00:00"]),
            self.existing(1, completed_dates=[None]),
        )
        for bad in cases:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                check_desk_results_overwrite(bad, self.D[:5])


class TestDeskAtomicJson(unittest.TestCase):
    def test_creates_parent_and_replaces_existing(self):
        # 退行: 一時ファイル経由でなくなり新規作成・置換や
        # 一時ファイルの後始末が崩れると赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state" / "2026-12-14.json"
            write_json_atomic(path, {"a": 1}, indent=1)
            write_json_atomic(path, {"a": 2}, indent=1)
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), {"a": 2})
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_serialization_failure_keeps_existing_file(self):
        # 退行: 直列化失敗で既存の正常な状態ファイルを切り詰めたり
        # 一時ファイルを残したりすると赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state.json"
            write_json_atomic(path, {"ok": True})
            with self.assertRaises(TypeError):
                write_json_atomic(path, {"bad": object()})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             {"ok": True})
            self.assertEqual(list(path.parent.iterdir()), [path])

    def test_fsyncs_file_before_replace_and_directory_after(self):
        # 退行: fsync なしの os.replace だけに戻ると、電源断後に
        # 完了印の状態ファイルが空・旧内容で残りうるため赤
        events = []
        real_replace = os.replace

        def recording_replace(src, dst):
            events.append("replace")
            return real_replace(src, dst)

        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "state" / "2026-12-14.json"
            with mock.patch("daytrade_bot.desk_forward_test.os.fsync",
                            side_effect=lambda fd: events.append("fsync")), \
                    mock.patch("daytrade_bot.desk_forward_test.os.replace",
                               side_effect=recording_replace):
                write_json_atomic(path, {"a": 1})
            self.assertEqual(events, ["fsync", "replace", "fsync"])
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")),
                             {"a": 1})


class TestDeskMinuteCounts(unittest.TestCase):
    @staticmethod
    def state(counts=None):
        s = {"eligible": [{"code": "285A0"}, {"code": "11110"}],
             "minute_counts": {"285A0": 327, "11110": 0}}
        if counts is not None:
            s["minute_counts"] = counts
        return s

    def test_exact_counts_including_zero_bar_accepted(self):
        # 退行: 公開検証済みの終日停止 (0バー) や最大327本を拒否すると赤
        self.assertIsNone(check_desk_minute_counts(
            self.state(), {"285A0": 327, "11110": 0}))

    def test_truncated_or_replaced_cache_rejected(self):
        # 退行: 作成後に切り詰め・空化・別本数へ差し替えられた分足を通すと赤
        for actual in ({"285A0": 326, "11110": 0}, {"285A0": 0, "11110": 0},
                       {"285A0": 327, "11110": 10}):
            with self.subTest(actual=actual), self.assertRaises(ValueError):
                check_desk_minute_counts(self.state(), actual)

    def test_missing_field_or_code_coverage_rejected(self):
        # 退行: minute_counts 欠落・銘柄の欠け／余分 (code_local 含む) を通すと赤
        s = self.state()
        del s["minute_counts"]
        cases = [(s, {"285A0": 327, "11110": 0}),
                 (self.state({"285A0": 327}), {"285A0": 327, "11110": 0}),
                 (self.state(), {"285A0": 327}),
                 (self.state(), {"285A0": 327, "11110": 0, "22220": 1}),
                 (self.state({"285A": 327, "1111": 0}), {"285A0": 327, "11110": 0})]
        for state, actual in cases:
            with self.subTest(state=state, actual=actual), \
                    self.assertRaises(ValueError):
                check_desk_minute_counts(state, actual)

    def test_malformed_count_values_rejected(self):
        # 退行: bool・float・str・負数・328本超の記録／実本数を通すと赤
        for bad in (True, 327.0, "327", -1, 328):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    check_desk_minute_counts(
                        self.state({"285A0": bad, "11110": 0}),
                        {"285A0": 327, "11110": 0})
                with self.assertRaises(ValueError):
                    check_desk_minute_counts(
                        self.state(), {"285A0": bad, "11110": 0})


class TestDeskMinuteDigests(unittest.TestCase):
    A="a"*64; B="0123456789abcdef"*4
    @classmethod
    def state(cls, digests=None):
        s={"eligible":[{"code":"285A0"},{"code":"11110"}],
           "minute_sha256":{"285A0":cls.A,"11110":cls.B}}
        if digests is not None: s["minute_sha256"]=digests
        return s
    def test_exact_digests_accepted(self):
        # 退行: 作成時と同一の分足ファイルを拒否すると赤
        self.assertIsNone(check_desk_minute_digests(self.state(),{"285A0":self.A,"11110":self.B}))
    def test_same_count_replacement_rejected(self):
        # 退行: 本数が同じでも内容の違う分足への差し替えを通すと赤
        with self.assertRaises(ValueError):
            check_desk_minute_digests(self.state(),{"285A0":"b"*64,"11110":self.B})
    def test_missing_field_or_coverage_rejected(self):
        # 退行: minute_sha256欠落・銘柄の欠け／余分を通すと赤
        s=self.state(); del s["minute_sha256"]
        for state,actual in [(s,{"285A0":self.A,"11110":self.B}),
            (self.state({"285A0":self.A}),{"285A0":self.A,"11110":self.B}),
            (self.state(),{"285A0":self.A}),
            (self.state(),{"285A0":self.A,"11110":self.B,"22220":self.A})]:
            with self.subTest(state=state), self.assertRaises(ValueError):
                check_desk_minute_digests(state,actual)
    def test_malformed_digests_rejected(self):
        # 退行: 大文字・短い・非hex・非文字列のsha256を通すと赤
        for bad in ("A"*64,"a"*63,"g"*64,123,None):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    check_desk_minute_digests(self.state({"285A0":bad,"11110":self.B}),{"285A0":self.A,"11110":self.B})
                with self.assertRaises(ValueError):
                    check_desk_minute_digests(self.state(),{"285A0":bad,"11110":self.B})


class TestDeskRunLock(unittest.TestCase):
    def test_retake_after_clean_release(self):
        # 退行: 正常終了後もロックが残り次回実行を止めると赤
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/".run.lock"
            with desk_run_lock(path): pass
            with desk_run_lock(path): pass
            self.assertTrue(path.exists())  # 削除による別inode競合を戻さない
    def test_second_acquisition_refused(self):
        # 退行: 同時実行の2プロセス目が取得・書き込みへ進むと赤
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/".run.lock"
            with desk_run_lock(path):
                with self.assertRaises(ValueError):
                    with desk_run_lock(path): pass
    def test_released_on_exception_and_system_exit(self):
        # 退行: 例外・未公開SystemExit(3)でロックが残り再実行不能になると赤
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/".run.lock"
            for exc in (RuntimeError("x"), SystemExit(3)):
                with self.assertRaises(type(exc)):
                    with desk_run_lock(path): raise exc
                with desk_run_lock(path): pass
    def test_stale_file_does_not_block(self):
        # 退行: 途中終了で残ったロックファイル自体が後続を止めると赤
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/".run.lock"; path.write_text("stale")
            with desk_run_lock(path): pass
    def test_missing_parents_created(self):
        # 退行: 親ディレクトリ未作成の初回実行がロックで落ちると赤
        with tempfile.TemporaryDirectory() as d:
            path=Path(d)/"a"/"b"/".run.lock"
            with desk_run_lock(path): pass
            self.assertTrue(path.exists())



class TestDeskPrematureRun(unittest.TestCase):
    def test_future_and_same_day_before_1700_gated(self):
        # 退行: 未公開日の早すぎる実行が取得・凍結へ進むと赤
        now = datetime(2026, 12, 14, 16, 59, tzinfo=JST)
        self.assertTrue(desk_premature_run(date(2026, 12, 15), now, False))
        self.assertTrue(desk_premature_run(DAY, now, False))

    def test_at_1700_and_past_day_not_gated(self):
        # 退行: 公開時刻到達後・過去日の本実行まで止めると赤
        self.assertFalse(desk_premature_run(
            DAY, datetime(2026, 12, 14, 17, 0, tzinfo=JST), False))
        self.assertFalse(desk_premature_run(
            DAY, datetime(2026, 12, 15, 0, 0, tzinfo=JST), False))

    def test_existing_state_never_gated_and_naive_now_rejected(self):
        # 退行: 完了済み日が時刻で読めなくなる／tzなし時刻をJSTと誤認すると赤
        self.assertFalse(desk_premature_run(
            DAY, datetime(2026, 12, 14, 9, 0, tzinfo=JST), True))
        with self.assertRaises(ValueError):
            desk_premature_run(DAY, datetime(2026, 12, 14, 17, 0), False)

    def test_script_gates_before_universe_freeze(self):
        # 退行: ensure_day が時刻ゲートより先に universe() を呼び、
        # 早すぎる実行がユニバースを凍結する順序へ戻ると赤
        script = (Path(__file__).resolve().parents[1] / "hidden_files"
                  / "desk_test_20261214_18" / "run_desk_test.py").read_text(
                      encoding="utf-8")
        body = script.split("def ensure_day", 1)[1].split("\ndef ", 1)[0]
        self.assertLess(body.index("desk_premature_run("),
                        body.index("sel = universe()"))


class TestDeskFreshMinuteFetch(unittest.TestCase):
    DAY = date(2026, 12, 14)
    def test_fetches_every_eligible_code_exactly_once(self):
        # 退行: 既存キャッシュのある銘柄を取得から飛ばすと赤
        calls = []
        fresh = {"11110": [{"code": "11110", "ts": "2026-12-14T09:00:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}], "22220": []}
        def fetch_one(code):
            calls.append(code)
            return fresh[code]
        self.assertEqual(fetch_fresh_desk_minutes(["11110", "22220"], fetch_one, self.DAY), fresh)
        self.assertEqual(calls, ["11110", "22220"])

    def test_duplicate_codes_and_non_list_rejected(self):
        # 退行: 重複対象や形の違う応答が本数照合まで素通りすると赤
        with self.assertRaises(ValueError):
            fetch_fresh_desk_minutes(["11110", "11110"], lambda c: [], self.DAY)
        with self.assertRaises(ValueError):
            fetch_fresh_desk_minutes(["11110"], lambda c: None, self.DAY)

    def test_malformed_or_duplicate_records_rejected_before_return(self):
        # 退行: 非Mapping／ts欠落／ts非文字列／ts重複の応答が本数照合を
        # 通り、銘柄ごとの逐次書き込み途中で初めて落ちる形へ戻ると赤
        for records in ([None], [{}], [{"code": "11110", "ts": 1}],
                        [{"code": "11110", "ts": "2026-12-14T09:00:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"},
                         {"code": "11110", "ts": "2026-12-14T09:00:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}]):
            with self.subTest(records=records):
                with self.assertRaises(ValueError):
                    fetch_fresh_desk_minutes(["11110"], lambda c: records, self.DAY)
        # 後続銘柄の不整合も、全銘柄分を返す前に検知する
        fresh = {"11110": [{"code": "11110", "ts": "2026-12-14T09:00:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}],
                 "22220": [{"code": "22220", "ts": "2026-12-14T09:01:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"},
                           {"code": "22220", "ts": "2026-12-14T09:01:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}]}
        with self.assertRaises(ValueError):
            fetch_fresh_desk_minutes(["11110", "22220"], lambda c: fresh[c], self.DAY)
        # 正規の空・一意な ts は従来どおり通る
        valid = {"11110": [],
                 "22220": [{"code": "22220", "ts": "2026-12-14T09:00:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"},
                           {"code": "22220", "ts": "2026-12-14T09:01:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}]}
        self.assertEqual(
            fetch_fresh_desk_minutes(["11110", "22220"], lambda c: valid[c], self.DAY),
            valid)

    def test_missing_or_mismatched_record_code_rejected_before_return(self):
        # 退行: code欠落／要求と違う銘柄のレコードが本数照合を通り、
        # 銘柄ごとの逐次書き込み途中で初めて落ちて先行銘柄だけ
        # 上書き済みになる形へ戻ると赤
        with self.assertRaises(ValueError):
            fetch_fresh_desk_minutes(["11110"], lambda c: [{"ts": "2026-12-14T09:00:00+09:00"}], self.DAY)
        fresh = {"11110": [{"code": "11110", "ts": "2026-12-14T09:00:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}],
                 "22220": [{"code": "99990", "ts": "2026-12-14T09:01:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}]}
        with self.assertRaises(ValueError):
            fetch_fresh_desk_minutes(["11110", "22220"], lambda c: fresh[c], self.DAY)

    def test_other_day_record_rejected_before_return(self):
        # 退行: 別日 ts のレコードが本数照合を通り、銘柄ごとの逐次
        # 書き込み途中で初めて落ちて先行銘柄だけ上書き済みになる
        # 形へ戻ると赤
        fresh = {"11110": [{"code": "11110", "ts": "2026-12-14T09:00:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}],
                 "22220": [{"code": "22220", "ts": "2026-12-11T09:00:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}]}
        with self.assertRaises(ValueError):
            fetch_fresh_desk_minutes(["11110", "22220"], lambda c: fresh[c], self.DAY)
        with self.assertRaises(ValueError):
            fetch_fresh_desk_minutes(["11110"], lambda c: [], "2026-12-14")

    def test_noncanonical_ts_rejected_before_return(self):
        # 退行: 対象日で始まるだけの不正／naive／別TZ／非正規 ts が
        # write_day を通って凍結され、load_day で初めて落ちる形へ戻ると赤
        for ts in ("2026-12-14garbage", "2026-12-14T09:00:00",
                   "2026-12-14T09:00:00+00:00", "2026-12-14 09:00:00+09:00"):
            with self.subTest(ts=ts):
                with self.assertRaises(ValueError):
                    fetch_fresh_desk_minutes(
                        ["11110"], lambda c: [{"code": c, "ts": ts, "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}], self.DAY)

    def test_out_of_session_or_subminute_ts_rejected_before_return(self):
        # 退行: 立会外 (昼休み・15:25・寄付き前) や秒付き ts が本数照合と
        # write_day を通って凍結され、load_day で初めて落ちる形へ戻ると赤
        for ts in ("2026-12-14T12:00:00+09:00", "2026-12-14T15:25:00+09:00",
                   "2026-12-14T08:59:00+09:00", "2026-12-14T09:00:30+09:00"):
            with self.subTest(ts=ts):
                with self.assertRaises(ValueError):
                    fetch_fresh_desk_minutes(
                        ["11110"], lambda c: [{"code": c, "ts": ts, "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}], self.DAY)
        # 前引け・大引けの境界バーは従来どおり通る
        valid = [{"code": "11110", "ts": "2026-12-14T11:30:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"},
                 {"code": "11110", "ts": "2026-12-14T15:30:00+09:00", "open": "100", "high": "101", "low": "99", "close": "100", "volume": 1000, "turnover": "100000"}]
        self.assertEqual(
            fetch_fresh_desk_minutes(["11110"], lambda c: valid, self.DAY),
            {"11110": valid})

    def test_price_schema_rejected_before_return(self):
        # 退行: 価格欠落／OHLC不整合／出来高0のレコードが本数照合と
        # write_day を通って凍結され、load_day で初めて落ちる形へ戻ると赤
        base = {"code": "11110", "ts": "2026-12-14T09:00:00+09:00",
                "open": "100", "high": "101", "low": "99", "close": "100",
                "volume": 1000, "turnover": "100000"}
        for bad in ({k: v for k, v in base.items() if k != "close"},
                    {**base, "high": "90"}, {**base, "volume": 0},
                    {**base, "open": "NaN"}):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    fetch_fresh_desk_minutes(["11110"], lambda c: [bad], self.DAY)
        self.assertEqual(
            fetch_fresh_desk_minutes(["11110"], lambda c: [base], self.DAY),
            {"11110": [base]})

    def test_script_state_absent_path_never_reads_minute_cache(self):
        # 退行: ensure_day が状態未作成時に既存分足を load_day で
        # 数え直し、由来不明のバー列を完了日へ凍結する形へ戻ると赤
        script = (Path(__file__).resolve().parents[1] / "hidden_files"
                  / "desk_test_20261214_18" / "run_desk_test.py").read_text(
                      encoding="utf-8")
        body = script.split("def ensure_day", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("fetch_fresh_desk_minutes(", body)
        self.assertNotIn("load_day(MINUTE_CACHE", body)


class TestDeskFreshDailyFetch(unittest.TestCase):
    PREV = date(2026, 12, 11)

    def test_existing_valid_cache_not_used_fresh_rows_written(self):
        # 退行: 状態未作成時に由来不明の既存日足終値を採用・凍結すると赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "2026-12-11.json"
            path.write_text(json.dumps(
                [{"Date": "2026-12-11", "Code": "11110", "C": 999}]), encoding="utf-8")
            fresh = [{"Date": "2026-12-11", "Code": "11110", "C": 1234},
                     {"Date": "2026-12-11", "Code": "99990", "C": 1}]
            self.assertEqual(
                fetch_fresh_prev_closes(["11110"], self.PREV, lambda: fresh, path),
                {"11110": Decimal("1234")})
            self.assertEqual(json.loads(path.read_text(encoding="utf-8")), fresh[:1])

    def test_incomplete_fresh_response_leaves_cache_bytes_untouched(self):
        # 退行: 一部公開の新規応答で既存キャッシュを上書き・凍結すると赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "2026-12-11.json"
            original = b'[{"Date": "2026-12-11", "Code": "11110", "C": 999}]'
            path.write_bytes(original)
            with self.assertRaises(DeskDataNotPublished):
                fetch_fresh_prev_closes(["11110", "22220"], self.PREV,
                                        lambda: [{"Date": "2026-12-11",
                                                  "Code": "11110", "C": 1234}], path)
            self.assertEqual(path.read_bytes(), original)

    def test_script_daily_closes_always_fetches_fresh(self):
        # 退行: daily_closes が既存キャッシュ読みへ戻ると赤
        script = (Path(__file__).resolve().parents[1] / "hidden_files"
                  / "desk_test_20261214_18" / "run_desk_test.py").read_text(
                      encoding="utf-8")
        body = script.split("def daily_closes", 1)[1].split("\ndef ", 1)[0]
        self.assertIn("fetch_fresh_prev_closes(", body)
        self.assertNotIn("path.exists()", body)
        self.assertNotIn("read_text", body)


class TestDeskDiagnostics(unittest.TestCase):
    def _range(self, high=1005, low=995, v=10000):
        base = datetime.combine(DAY, time(9, 0), tzinfo=JST)
        return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                          high=Decimal(str(high)), low=Decimal(str(low)),
                          close=Decimal("1000"), volume=v) for i in range(15)]

    def test_per_symbol_no_trade_reasons_and_no_pnl_change(self):
        # 退行: 取引なしの理由 (ブレイクなし／出来高未達／シグナル棄却／
        # レンジ不成立) が銘柄ごとに出なくなる、または診断追加で損益・
        # results.json 検証が壊れると赤
        bars = {
            "1111": self._range() + [bar(9, 15, 1004, 1009, 1003, 1008, v=20000),
                                     bar(9, 16, 1008, 1012, 1006, 1010),
                                     bar(15, 20, 1020, 1022, 1018, 1020)],
            "2222": self._range() + [bar(9, 15, 1000, 1004, 998, 1002, v=30000)],
            "3333": self._range() + [bar(9, 15, 1004, 1009, 1003, 1008, v=12000),
                                     bar(9, 16, 1008, 1010, 1006, 1009, v=14000)],
            # レンジ幅200円: シグナルは立つが1単元想定損失がR1,500円を大幅超過
            "4444": self._range(high=1100, low=900) + [
                bar(9, 15, 1095, 1110, 1090, 1108, v=20000)],
            "5555": self._range()[:5],
        }
        day = DayInput(trading_date=DAY, bars_by_code=bars,
                       prev_closes={c: Decimal("1000") for c in bars})
        before = run_desk_replay([day])
        diag = diagnose_desk_days([day], {"1111": "合成"})
        after = run_desk_replay([day])
        self.assertEqual((before.trades, before.net_profit, before.rejected_counts),
                         (after.trades, after.net_profit, after.rejected_counts))
        self.assertEqual(len(diag), 1)
        by = {s["code"]: s for s in diag[0]["symbols"]}
        self.assertEqual(by["1111"]["status"], "traded")
        self.assertEqual(by["2222"]["status"], "no_breakout")
        self.assertEqual(by["3333"]["status"], "breakout_volume_below")
        self.assertEqual(by["3333"]["breakout_bars"], 2)
        self.assertEqual(by["3333"]["max_breakout_volume_ratio"], "1.4000")
        self.assertEqual(by["4444"]["status"], "signal_no_trade")
        self.assertIsNotNone(by["4444"]["first_signal_time"])
        self.assertEqual(by["4444"]["rejected_counts"],
                         {"risk_over_r_trade": 1})
        rejection = by["4444"]["rejections"][0]
        self.assertEqual(rejection["signal_bar_time"],
                         by["4444"]["first_signal_time"])
        self.assertEqual(Decimal(rejection["reference_price"]), Decimal("1108"))
        self.assertEqual(Decimal(rejection["stop_price"]), Decimal("1000"))
        self.assertEqual(Decimal(rejection["stop_width_per_share_yen"]),
                         Decimal("108"))
        self.assertGreater(Decimal(rejection["estimated_lot_loss_yen"]),
                           Decimal("1500"))
        self.assertEqual(Decimal(rejection["r_trade_yen"]), Decimal("1500"))
        self.assertEqual(by["2222"]["rejected_counts"], {})
        self.assertEqual(before.rejection_records, ())
        observed = run_desk_replay([day], collect_rejection_records=True)
        self.assertEqual(
            (observed.trades, observed.net_profit, observed.rejected_counts),
            (before.trades, before.net_profit, before.rejected_counts))
        self.assertEqual(len(observed.rejection_records),
                         sum(before.rejected_counts.values()))
        self.assertEqual(by["5555"]["status"], "range_unavailable")
        self.assertTrue(diag[0]["day_rejected_counts"])
        self.assertEqual(diag[0]["rejected_counts_scope"], "day_aggregate")
        out = summarize(before, [DAY])
        out["diagnostics"] = diag
        check_desk_results_overwrite(
            parse_saved_desk_results(json.dumps(out, ensure_ascii=False)), [DAY])

    def test_script_wires_diagnostics_into_results_and_stdout(self):
        # 退行: 翌日ジョブの通常実行で診断が得られなくなると赤
        script = (Path(__file__).resolve().parents[1] / "hidden_files"
                  / "desk_test_20261214_18" / "run_desk_test.py").read_text(
                      encoding="utf-8")
        self.assertIn('result["diagnostics"] = diagnose_desk_days(', script)
        self.assertIn('"diagnostics_today"', script)

    def test_weekly_after_tax_goal_is_cumulative_not_daily(self):
        # 退行: 日次プラスを目標に戻す／損失にも課税する／途中日で
        # 週間達成を確定する／固定費を無断で混ぜると赤
        days = [date(2026, 12, d) for d in (14, 15, 16, 17, 18)]
        interim = desk_weekly_goal(days[:1], Decimal("10000"))
        self.assertEqual(interim["status"], "in_progress")
        self.assertTrue(interim["currently_positive"])
        self.assertIsNone(interim["target_amount_yen"])
        self.assertEqual(Decimal(interim["estimated_tax_yen"]), Decimal("2031.50000"))
        self.assertEqual(Decimal(interim["after_tax_pnl_yen"]), Decimal("7968.50000"))
        self.assertFalse(interim["fixed_data_cost_included"])
        loss = desk_weekly_goal(days, Decimal("-1000"))
        self.assertEqual(loss["status"], "not_achieved")
        self.assertEqual(Decimal(loss["estimated_tax_yen"]), Decimal("0"))
        self.assertEqual(desk_weekly_goal(days, Decimal("1"))["status"], "achieved")
        self.assertEqual(desk_weekly_goal(days, Decimal("0"))["status"], "not_achieved")

    def test_script_wires_weekly_goal_into_stdout(self):
        # 退行: 日次ジョブの通常実行で週間税引後の進捗が得られなくなると赤
        script = (Path(__file__).resolve().parents[1] / "hidden_files"
                  / "desk_test_20261214_18" / "run_desk_test.py").read_text(
                      encoding="utf-8")
        self.assertIn('"weekly_goal": result["weekly_goal"]', script)


if __name__ == "__main__":
    unittest.main()
