"""SP-4 残件裁定1 (2026-12-17) の最小仕様: 同時保有制約・現金制約で減った
有効往復数が 150 往復ゲート (evaluate_g1 の oos_sample_size) まで正しく届く
ことと、同刻決済を含む厳密な占有数を、合成データだけで固定する。

src は一切変更しない (replay.py / g1_runner.py / sp4_control_excess.py を
そのまま呼ぶ)。実データ・data/ 配下は読まない。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。

合成データの前提 (test_imp1_filter / test_replay と同じ価格帯の慣習):
  - 日付は月〜金の連続営業日 (2026-01-05 月曜起点)。replay は渡された
    DayInput を順にそのまま処理し、曜日・祝日で暗黙に除外しない
    (run_historical_replay に曜日判定は無い)。ここでは土日を最初から
    生成しないことで「営業日として扱われる日付列」とし、全日が処理された
    ことを subuniverse_diagnostics の日付列で確認する。
  - 全日付は 2027-03-01 (呼値新制度・tick_size が ValueError) より前。
  - DayInput.sector_map は空 → 全銘柄が UNKNOWN:<code> の独立業種となり
    PH-3 の業種上限は掛からない。
  - SUBUNIVERSE_SHORTAGE イベント (銘柄数 < min_subuniverse_size=20) は
    毎日記録されるが、これはイベントのみで約定・棄却件数には影響しない。
"""
from __future__ import annotations

import sys
import unittest
from collections import Counter
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.g1_runner import (  # noqa: E402
    LayerMetrics, compute_metrics, evaluate_g1, sensitivity_variants,
)
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, run_historical_replay,
)
from daytrade_bot.sp4_control_excess import compute_sp4_diagnostic  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot.v1_control import DEFAULT_ITERATIONS, ControlReport  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
START = date(2026, 1, 5)            # 月曜
TICK_REGIME_SWITCH = date(2027, 3, 1)
CODES3 = ("11111", "22222", "33333")

# evaluate_g1 の正規の組み立て (test_sp4_g1_wiring と同型。import すると
# 既存テストの変更に巻き込まれるため、同じ値をここに置く)
D, AUX, ROLLS = "a" * 64, "b" * 64, "c" * 64
DIGESTS = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS)


# ---------------------------------------------------------------- 補助関数

def business_days(n: int) -> list[date]:
    """START から土日を除いた連続 n 営業日 (祝日は replay が扱わないため考慮しない)。"""
    out: list[date] = []
    d = START
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def window_bars(day: date, *, o, h, l, c, v: int = 100) -> list[MinuteBar]:
    """09:00〜09:14 の15本 (RW-1 の窓 [09:00, 09:15))。avg_volume = v。"""
    return [bar(day, 9, i, o, h, l, c, v) for i in range(15)]


def t1_bars(day: date) -> list[MinuteBar]:
    """test_imp1_filter.trade_bars と同型 (H=1010/L=990/stop=1000)。"""
    return window_bars(day, o=1000, h=1010, l=990, c=1000) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),   # ブレイク確定足
        bar(day, 9, 16, 1030, 1035, 1028, 1032),        # 約定足
        bar(day, 15, 20, 1040, 1042, 1038, 1040),       # 強制決済足
    ]


def day_input(day: date, bars_by_code, prev_close: str) -> DayInput:
    return DayInput(trading_date=day, bars_by_code=bars_by_code,
                    prev_closes={c: Decimal(prev_close) for c in bars_by_code})


def default_engine(**kw) -> EngineConfig:
    """既定エンジン (IMP-1 無効・E0) で出来高キャップのみ無効化。"""
    kw.setdefault("volume_participation_rate", None)
    cfg = EngineConfig(**kw)
    assert cfg.apply_imp1_filter is False
    return cfg


def not_evaluated_control() -> ControlReport:
    # test_sp4_g1_wiring.test_not_evaluated_sp4_marks_unevaluated と同形
    return ControlReport("not_evaluated", None, None, None, None,
                         DEFAULT_ITERATIONS, 0, (), ())


def closed_interval_max_occupancy(trades) -> int:
    """閉区間 [entry_time, exit_time] で数えた最大同時占有数。

    区間の交わりの最大は必ずいずれかの entry_time で達成されるため、
    各 entry_time t について entry <= t <= exit の玉を数える。
    """
    best = 0
    for t in (tr.entry_time for tr in trades):
        best = max(best, sum(1 for tr in trades if tr.entry_time <= t <= tr.exit_time))
    return best


def synthetic_metrics(**kw) -> LayerMetrics:
    base = dict(round_trips=200, net_profit=Decimal("10000"),
                profit_factor=Decimal("1.5"), max_drawdown=Decimal("1000"),
                win_rate=Decimal("0.5"), ambiguous_ratio=Decimal("0.05"),
                trimmed_net_profit=Decimal("5000"),
                top_symbol_contribution=Decimal("0.2"),
                net_excluding_top3_days=Decimal("3000"))
    base.update(kw)
    return LayerMetrics(**base)


def open_record() -> dict:
    return dict(kind="oos_unseal", strategy_family="orb", open_index_total=1,
                open_index_family=1, opened_at="2026-12-16T00:00:00+09:00",
                evaluator_hash="e", rule_spec_hash="r", candidate_id=None,
                **DIGESTS)


def run_g1(oos: LayerMetrics, sp4_diag, capital: Decimal):
    """test_sp4_g1_wiring.run と同じ正規の組み立てで、oos と SP-4 だけ実計算値を渡す。"""
    return evaluate_g1(
        capital_c2=capital, oos=oos,
        oos_cost2x=synthetic_metrics(net_profit=Decimal("5000"),
                                     profit_factor=Decimal("1.10")),
        sensitivity=[(p, synthetic_metrics(net_profit=Decimal("100"),
                                           profit_factor=Decimal("1.10")))
                     for p in sensitivity_variants(OrbParams())],
        sensitivity_base=OrbParams(), oos_open_record=open_record(),
        evaluator_hash="e", rule_spec_hash="r", candidate_id=None,
        sp4_control_excess=sp4_diag, **DIGESTS)


def check_named(report, name: str):
    found = [c for c in report.checks if c.name == name]
    assert len(found) == 1, name
    return found[0]


# ---------------------------------------------------------------- T1

T1_CAPITAL = Decimal("1000000")
T1_MATH = G1MathConfig(capital_c2=T1_CAPITAL, loss_streak_k=6)   # Npos=2 (既定)
T1_LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                               alpha_stop_p75=Decimal("0.02"),
                               p_max=Decimal("1250"))


def run_t1(n_days: int):
    days = business_days(n_days)
    inputs = [day_input(d, {c: t1_bars(d) for c in CODES3}, "1000") for d in days]
    res = run_historical_replay(inputs, math_cfg=T1_MATH, locked=T1_LOCKED,
                                engine_cfg=default_engine())
    return days, res


class TestT1MaxPositionsReachesSampleGate(unittest.TestCase):
    """T1: 同時保有上限 (Npos=2) の飽和が 150 往復ゲートまで届く。

    手計算 (1日あたり、3銘柄とも同一バー、既定 CostConfig: 呼値1円×2ティック):
      - レンジ窓 09:00-09:14: H=1010, L=990, avg_volume=1500/15=100, t_end=09:15。
      - t_now=09:16 (バー09:15): close 1020 > 1010 かつ出来高 200 >= 100×1.5
        → 3銘柄とも生シグナル。stop = 1010 - 0.5×20 = 1000。
        CM-2: 必要幅 max(2×(2+2), 1020×0.002) = 8 <= 20 → 通過。
        サイジング: entry_est 1022, stop約定 998 → 1単元損失 2400 <= R=2500
        → lots_by_risk=1, lots_by_cash=1,000,000//102,200=9 → 100株。
      - 候補はすべて出来高倍率2で同値 → コード昇順に割当。
        1件目: PH-3 (独立業種、業種ヒート上限 max(2500, 2500)) 通過、
               PH-1 0+2000 <= H_eff=min(2×2500, min(15000, 7500))=5000 → 発注。
        2件目: 2000+2000=4000 <= 5000 → 発注。
        3件目: 建玉+未約定=2 >= Npos=2 → max_positions_reached (PH-1 より前で棄却)。
      - 09:16 バーで2件約定 (open 1030 > stop)。09:16 バーは出来高100<150 で
        3件目は再シグナルせず、以後 15:20 までバーが無いので追加棄却なし。
      - 15:20 バー open 1040 で強制決済 (FORCE_CLOSE_1520)。純益 +600/件。
      → 1日: 生シグナル3、往復2、max_positions_reached 1、他の棄却0。
    60日: 生180 → 往復120 / 棄却60 → oos_sample_size 不合格 (120 < 150)。
    75日: 生225 → 往復150 / 棄却75 → oos_sample_size 合格 (150 >= 150 の境界)。
    oos_sample_size 以外の G1 項目の合否は主張しない。
    """

    def test_business_days_are_all_processed(self):
        # 退行: 合成日付列に週末が混ざる、または replay が日付を暗黙に除外して件数がずれると赤
        days, res = run_t1(60)
        self.assertEqual(len(days), 60)
        self.assertEqual(len(set(days)), 60)
        self.assertTrue(all(d.weekday() < 5 for d in days))
        self.assertTrue(all(d < TICK_REGIME_SWITCH for d in days))
        self.assertEqual([x.trading_date for x in res.subuniverse_diagnostics], days)
        per_day = Counter(t.trading_date for t in res.trades)
        self.assertEqual(set(per_day), set(days))
        self.assertTrue(all(v == 2 for v in per_day.values()))

    def test_saturation_counts_reach_oos_sample_size_gate(self):
        # 退行: 同時保有上限で棄却された往復が件数に混入する／既定経路で max_positions_reached が出ない／150判定が制約前の件数を使うと赤
        for n_days, expected_trades, expected_pass in ((60, 120, False),
                                                       (75, 150, True)):
            with self.subTest(n_days=n_days):
                _days, res = run_t1(n_days)
                self.assertEqual(dict(res.rejected_counts),
                                 {"max_positions_reached": n_days})
                self.assertEqual(len(res.trades) + res.rejected_counts[
                    "max_positions_reached"], 3 * n_days)   # 生シグナル
                self.assertEqual(len(res.trades), expected_trades)
                self.assertTrue(all(t.exit_reason == ExitReason.FORCE_CLOSE_1520
                                    for t in res.trades))
                self.assertEqual(res.eod_leak_days, ())
                metrics = compute_metrics(res)
                self.assertEqual(metrics.round_trips, expected_trades)

                diag = compute_sp4_diagnostic(not_evaluated_control(), res.trades,
                                              max_positions=T1_MATH.max_positions_npos)
                self.assertEqual(diag.status, "not_evaluated")
                self.assertEqual(diag.effective_round_trips, expected_trades)
                self.assertEqual(diag.max_positions, 2)
                self.assertEqual(diag.max_concurrent_positions, 2)
                self.assertLessEqual(closed_interval_max_occupancy(res.trades), 2)

                rep = run_g1(metrics, diag, T1_CAPITAL)
                size = check_named(rep, "oos_sample_size")
                self.assertIs(size.passed, expected_pass)
                self.assertEqual(size.value, str(expected_trades))
                self.assertEqual(rep.sp4_control_excess.effective_round_trips,
                                 metrics.round_trips)


# ---------------------------------------------------------------- T2

T2_CAPITAL = Decimal("300000")
T2_MATH = G1MathConfig(capital_c2=T2_CAPITAL, loss_streak_k=6, max_positions_npos=3)
# r_trade は G1 数理連立の値 min(0.005×300,000, 15000/6) = 1500 に揃える。
# p_max は前日終値 2000 をサブユニバースに入れるため 2500 と明示する
# (lock_sizing_from_is の式 C2/(100×Npos)=1000 は「Npos 単元を買える」ことを
#  保証する設計なので、現金制約を意図的に効かせるこの合成条件とは両立しない)。
T2_LOCKED = LockedSizingParams(r_trade=T2_MATH.r_trade,
                               alpha_stop_p75=Decimal("0.02"),
                               p_max=Decimal("2500"))


def t2_bars(day: date) -> list[MinuteBar]:
    return window_bars(day, o=2005, h=2010, l=2000, c=2005) + [
        bar(day, 9, 15, 2011, 2015, 2010, 2014, 200),   # ブレイク確定足
        bar(day, 9, 16, 2016, 2020, 2015, 2018),        # 約定足
        bar(day, 15, 20, 2030, 2032, 2028, 2030),       # 強制決済足
    ]


class TestT2InsufficientCashAtFill(unittest.TestCase):
    """T2: Npos=3・資本1単元分で、2件目以降が約定時に insufficient_cash で落ちる。

    手計算 (2営業日、3銘柄とも同一バー、既定 CostConfig: 呼値1円×2ティック):
      - 窓 H=2010, L=2000, avg_volume=100。stop = 2010 - 0.5×10 = 2005。
      - t_now=09:16 (バー09:15): close 2014 > 2010・出来高 200 >= 150 → 3銘柄シグナル。
        CM-2: 必要幅 max(2×(2+2), 2014×0.002=4.028) = 8 <= 9 → 通過。
        entry_est 2016, stop約定 2003 → 1単元損失 1300 <= R=1500 → lots_by_risk=1。
        lots_by_cash = 300,000 // 201,600 = 1 (現金は約定まで減らないので3件とも1)。
      - 割当 (コード昇順): 新規リスク 100×(2014-2005)=900/件。
        PH-1: H_max=min(3×1500, 2×1500)=3000, D_max=min(0.015×300,000, 3×1500)=4500,
        H_eff=3000。累積 900, 1800, 2700 <= 3000 → 3件とも発注。
        PH-3: 独立業種で件数0 < max(1, 3//2)=1、業種ヒート 900 <= max(1500, 1500)。
        建玉+未約定 0,1,2 < Npos=3 → max_positions_reached なし。
        → 3件とも PH-1 判定 (heat_audit_records) まで到達 = シグナル時点の
          insufficient_cash ではない。
      - t_now=09:17 (バー09:16 open 2016 → 約定 2018): sorted(pending) 順に
        1件目は 201,800 <= 300,000 で約定 (残 98,200)、2・3件目は
        201,800 > 98,200 → 約定時 insufficient_cash (All-or-Nothing, rate=None)。
        09:16 バーは出来高100<150 なので棄却銘柄の再シグナルなし。
      - 15:20 open 2030 → 決済 2028、純益 +1000、現金 301,000。
      - 2日目: lots_by_cash = 301,000//201,600 = 1、1件約定後の残 99,200 < 201,800
        → 同じく 往復1・insufficient_cash 2。
    合計: 往復 2、insufficient_cash 4、PH-1 判定到達 6、他の棄却 0。
    どの銘柄が約定するかは固定しない。
    """

    def test_cash_constraint_drops_later_fills_from_round_trips(self):
        # 退行: 約定時の現金不足で落ちた注文が往復数に入る／現金不足が記録されない／件数ゲートへ現金制約前の件数が渡ると赤
        days = business_days(2)
        inputs = [day_input(d, {c: t2_bars(d) for c in CODES3}, "2000") for d in days]
        res = run_historical_replay(inputs, math_cfg=T2_MATH, locked=T2_LOCKED,
                                    engine_cfg=default_engine())
        self.assertEqual(dict(res.rejected_counts), {"insufficient_cash": 4})
        # 3銘柄×2日すべてが PH-1 判定に到達 (シグナル時点の現金棄却は無い)
        self.assertEqual(len(res.heat_audit_records), 6)
        for d in days:
            self.assertEqual(sorted(r.candidate_code for r in res.heat_audit_records
                                    if r.trading_date == d), list(CODES3))
        self.assertEqual(len(res.trades), 2)
        self.assertEqual(Counter(t.trading_date for t in res.trades),
                         Counter({days[0]: 1, days[1]: 1}))
        self.assertTrue(all(t.qty == 100 for t in res.trades))
        self.assertEqual(compute_metrics(res).round_trips, 2)
        diag = compute_sp4_diagnostic(not_evaluated_control(), res.trades,
                                      max_positions=T2_MATH.max_positions_npos)
        self.assertEqual(diag.effective_round_trips, 2)
        self.assertEqual(diag.max_concurrent_positions, 1)


# ---------------------------------------------------------------- T3

def t3_entry_bar_stop_bars(day: date) -> list[MinuteBar]:
    """t1_bars と同じ窓・ブレイクで、約定足 09:16 の安値が stop=1000 を割る。"""
    return window_bars(day, o=1000, h=1010, l=990, c=1000) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),   # ブレイク確定足
        bar(day, 9, 16, 1030, 1035, 999, 1001),         # 約定足 = 即ストップ足
    ]


class TestT3SameTimeExitOccupancy(unittest.TestCase):
    """T3: 同刻決済を含む厳密な占有数 (SP-4 本体は変更せずテスト側で補完)。

    手計算 (1営業日、Npos=2、T1 と同じ資本・サイジング):
      - 11111 と 22222 が t_now=09:16 (バー09:15) で同時シグナル → T1 と同じ
        計算で2件とも発注 (PH-1 累積 4000 <= 5000)。
      - t_now=09:17 (バー09:16): 両方 open 1030 (> stop 1000) で約定、
        entry_time=09:16。続く step3 で 11111 の 09:16 バー安値 999 <= 1000
        → 同じ足でストップ (exit_ref=1000、ENTRY_BAR_STOP_HIT)、
        exit_time=09:16 = entry_time の長さ0の玉。22222 は安値 1028 で継続し
        15:20 で強制決済。
      - 閉区間 [entry, exit] では 09:16 に2玉が同時に枠を占める → 2。
        SP-4 は半開区間 [entry, exit) で、同刻は決済(-1)を新規(+1)より先に
        数えるため長さ0の玉は寄与0 → max_concurrent_positions = 1。
      → 1 (SP-4) <= 2 (閉区間) <= 2 (Npos)。棄却は0件。
    """

    def test_closed_interval_occupancy_bounds_sp4_audit(self):
        # 退行: 同刻決済の玉が生成されず空虚なケースになる／閉区間占有数が Npos を超える (replay の上限破り)／SP-4 が閉区間より大きい値を出すと赤
        d = business_days(1)[0]
        inputs = [day_input(d, {"11111": t3_entry_bar_stop_bars(d),
                                "22222": t1_bars(d)}, "1000")]
        res = run_historical_replay(inputs, math_cfg=T1_MATH, locked=T1_LOCKED,
                                    engine_cfg=default_engine())
        self.assertEqual(dict(res.rejected_counts), {})
        self.assertEqual(len(res.trades), 2)
        by_code = {t.code: t for t in res.trades}
        zero, other = by_code["11111"], by_code["22222"]
        t916 = datetime.combine(d, time(9, 16), tzinfo=JST)

        # 同刻の担保 (空虚なケースでないこと)
        self.assertEqual(zero.entry_time, t916)
        self.assertEqual(zero.exit_time, zero.entry_time)          # 長さ0の玉
        self.assertEqual(zero.exit_reason, ExitReason.STOP_LOSS)
        self.assertEqual(zero.ambiguity, AmbiguityFlag.ENTRY_BAR_STOP_HIT)
        self.assertEqual(other.entry_time, zero.exit_time)          # 同刻に別玉が入る
        self.assertGreater(other.exit_time, other.entry_time)
        self.assertEqual(other.exit_reason, ExitReason.FORCE_CLOSE_1520)

        npos = T1_MATH.max_positions_npos
        closed = closed_interval_max_occupancy(res.trades)
        diag = compute_sp4_diagnostic(not_evaluated_control(), res.trades,
                                      max_positions=npos)
        self.assertEqual(diag.effective_round_trips, 2)
        self.assertLessEqual(diag.max_concurrent_positions, closed)
        self.assertLessEqual(closed, npos)
        # 手計算どおりの値 (SP-4 の過小評価が実際に起きていること)
        self.assertEqual(diag.max_concurrent_positions, 1)
        self.assertEqual(closed, 2)


if __name__ == "__main__":
    unittest.main()
