"""G1検証ランナー (g1_runner.py) のテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.g1_runner import (  # noqa: E402
    LAYER_OOS, LAYER_TRAIN, LAYER_VALIDATION, G1Check, G1Report, LayerMetrics,
    OosOpenLimitExceeded, OosVault, compute_metrics, cost2x_config,
    evaluate_g1 as _evaluate_g1_impl,
    evaluate_stage2_sensitivity, open_and_run_oos, open_and_run_oos_full,
    sensitivity_variants, split_layers,
)
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, ReplayResult, ReplayTrade, ExitReason,
)
from daytrade_bot.strategy_orb import OrbParams  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402
from datetime import datetime, time  # noqa: E402
from zoneinfo import ZoneInfo  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")

# EIN-4 で evaluate_g1 の digest 三つ組が必須になったため、本ファイルの
# 合否テストは固定の合成三つ組を補うラッパー経由で呼ぶ (必須化自体の
# 検証は test_ein4_g1_report_wiring.py が本番関数を直接呼んで行う)。
from daytrade_bot.ein4_digest_gate import EvaluationDigests  # noqa: E402

_TEST_DIGESTS = EvaluationDigests("a" * 64, "b" * 64, "c" * 64)
DIGEST_A, DIGEST_B = "a" * 64, "d" * 64
_DIGEST_KW = dict(aux_dataset_digest="b" * 64, rolls_digest="c" * 64)
# EIN-5①: OosVault._open は試行キー3欄を既定値なしで必須にした。
_OPEN_KW = dict(_DIGEST_KW, evaluator_hash="e", rule_spec_hash="r",
                candidate_id=None)


def evaluate_g1(**kw):
    kw.setdefault("dataset_digest", _TEST_DIGESTS.dataset_digest)
    kw.setdefault("aux_dataset_digest", _TEST_DIGESTS.aux_dataset_digest)
    kw.setdefault("rolls_digest", _TEST_DIGESTS.rolls_digest)
    # 既存の合否テストが開封番号で意図を示す場合は、同じ三つ組・番号・
    # 試行キーの合成金庫記録へ変換する。記録なし／不一致の拒否は専用
    # テストが本番関数を直接呼んで検証する。
    if "oos_open_record" in kw or (
            "oos_open_index_total" in kw or "oos_open_index_family" in kw):
        kw.setdefault("evaluator_hash", "e")
        kw.setdefault("rule_spec_hash", "r")
    if "oos_open_record" not in kw and (
            "oos_open_index_total" in kw or "oos_open_index_family" in kw):
        kw["oos_open_record"] = {
            "kind": "oos_unseal", "strategy_family": "orb",
            "open_index_total": kw.get("oos_open_index_total"),
            "open_index_family": kw.get("oos_open_index_family"),
            "opened_at": "2026-12-16T00:00:00+09:00",
            "dataset_digest": kw["dataset_digest"],
            "aux_dataset_digest": kw["aux_dataset_digest"],
            "rolls_digest": kw["rolls_digest"],
            "evaluator_hash": kw["evaluator_hash"],
            "rule_spec_hash": kw["rule_spec_hash"],
            "candidate_id": kw.get("candidate_id"),
        }
    return _evaluate_g1_impl(**kw)


def months_dates(n_months: int, start: date = date(2024, 12, 2)) -> list[date]:
    out = []
    y, m = start.year, start.month
    for i in range(n_months):
        out.append(date(y, m, 15))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def trade(code: str, day: date, pnl: str, ambiguity=AmbiguityFlag.NONE) -> ReplayTrade:
    t = datetime.combine(day, time(10, 0), tzinfo=JST)
    return ReplayTrade(
        code=code, trading_date=day, qty=100, entry_time=t, exit_time=t,
        entry_ref=Decimal("1000"), exit_ref=Decimal("1000"),
        entry_exec_price=Decimal("1000"), exit_exec_price=Decimal("1000"),
        net_pnl=Decimal(pnl), exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=ambiguity)


def result_of(trades) -> ReplayResult:
    gross_profit = sum((t.net_pnl for t in trades if t.net_pnl > 0), Decimal("0"))
    gross_loss = -sum((t.net_pnl for t in trades if t.net_pnl < 0), Decimal("0"))
    if gross_loss > 0:
        pf = gross_profit / gross_loss
    elif gross_profit > 0:
        pf = Decimal("Infinity")
    else:
        pf = None
    equity = peak = max_dd = Decimal("0")
    for t in trades:
        equity += t.net_pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    amb = sum(1 for t in trades if t.ambiguity != AmbiguityFlag.NONE)
    return ReplayResult(
        trades=tuple(trades), rejected_counts={}, events=(),
        subuniverse_shortage_days=(), eod_leak_days=(),
        ambiguous_ratio=(Decimal(amb) / Decimal(len(trades))) if trades else Decimal("0"),
        net_profit=sum((t.net_pnl for t in trades), Decimal("0")),
        profit_factor=pf, max_drawdown=max_dd)


def metrics(**kw) -> LayerMetrics:
    base = dict(round_trips=200, net_profit=Decimal("10000"),
                profit_factor=Decimal("1.5"), max_drawdown=Decimal("1000"),
                win_rate=Decimal("0.5"), ambiguous_ratio=Decimal("0.05"),
                trimmed_net_profit=Decimal("5000"),
                top_symbol_contribution=Decimal("0.2"),
                net_excluding_top3_days=Decimal("3000"))
    base.update(kw)
    return LayerMetrics(**base)


class TestSplitLayers(unittest.TestCase):
    def test_24_months_split_12_6_6(self):
        # 退行: 層の月数配分 (12/6/残り) が崩れると赤
        layers = split_layers(months_dates(24))
        self.assertEqual(len(layers[LAYER_TRAIN]), 12)
        self.assertEqual(len(layers[LAYER_VALIDATION]), 6)
        self.assertEqual(len(layers[LAYER_OOS]), 6)

    def test_oos_is_latest_months(self):
        # 退行: OOS に古い月が混ざる (未来参照・順序逆転) と赤
        ds = months_dates(24)
        layers = split_layers(ds)
        self.assertEqual(layers[LAYER_OOS][0], ds[18])
        self.assertEqual(layers[LAYER_TRAIN][-1], ds[11])

    def test_too_few_months_fails_closed(self):
        # 退行: OOS が空のまま分割を返すと赤
        with self.assertRaises(ValueError):
            split_layers(months_dates(18))

    def test_duplicate_and_unsorted_dates_normalized(self):
        # 退行: 重複・未ソート入力で層が二重計上されると赤
        ds = months_dates(24)
        layers = split_layers(list(reversed(ds)) + ds[:3])
        total = sum(len(v) for v in layers.values())
        self.assertEqual(total, 24)


class TestComputeMetrics(unittest.TestCase):
    def test_concentration_and_top3(self):
        # 退行: 単一銘柄寄与や上位3日除外の集計がずれると赤
        d1, d2, d3, d4 = (date(2026, 1, i) for i in (5, 6, 7, 8))
        trades = [trade("11111", d1, "600"), trade("22222", d2, "200"),
                  trade("33333", d3, "150"), trade("44444", d4, "50"),
                  trade("11111", d1, "-100")]
        m = compute_metrics(result_of(trades), CAP)
        self.assertEqual(m.net_profit, Decimal("900"))
        # 銘柄別: 11111=500, 22222=200, 33333=150, 44444=50 → 500/900
        self.assertEqual(m.top_symbol_contribution, Decimal("500") / Decimal("900"))
        # 日別: d1=500, d2=200, d3=150, d4=50 → 上位3日除外で 50
        self.assertEqual(m.net_excluding_top3_days, Decimal("50"))

    def test_trimmed_excludes_top5pct(self):
        # 退行: トリムで上位トレードが除外されず外れ値依存を見逃すと赤
        trades = [trade("11111", date(2026, 1, 5), "100") for _ in range(19)]
        trades.append(trade("11111", date(2026, 1, 5), "10000"))
        m = compute_metrics(result_of(trades), CAP)
        # 20件中上位5%=1件 (10000) を除外 → 1900
        self.assertEqual(m.trimmed_net_profit, Decimal("1900"))

    def test_net_mismatch_with_engine_raises(self):
        # 退行: エンジン集計との乖離を黙認すると赤
        res = result_of([trade("11111", date(2026, 1, 5), "100")])
        bad = ReplayResult(trades=res.trades, rejected_counts={}, events=(),
                           subuniverse_shortage_days=(), eod_leak_days=(),
                           ambiguous_ratio=res.ambiguous_ratio,
                           net_profit=Decimal("999"), profit_factor=res.profit_factor,
                           max_drawdown=res.max_drawdown)
        with self.assertRaises(ValueError):
            compute_metrics(bad, CAP)


class TestSensitivityVariants(unittest.TestCase):
    def test_full_grid_27_with_center(self):
        # 退行: ±20% 全組合せ (27通り) から欠落すると赤
        vs = sensitivity_variants(OrbParams())
        self.assertEqual(len(vs), 27)
        self.assertIn(OrbParams(), vs)

    def test_range_minutes_pm20(self):
        # 退行: range_minutes の ±20% (15→12/18) が崩れると赤
        rms = sorted({v.range_minutes for v in sensitivity_variants(OrbParams())})
        self.assertEqual(rms, [12, 15, 18])

    def test_stop_fraction_capped_at_1(self):
        # 退行: stop_fraction が 1 を超えて OrbParams 検証で落ちる/不正値になると赤
        vs = sensitivity_variants(OrbParams(stop_fraction=Decimal("0.9")))
        self.assertTrue(all(v.stop_fraction <= Decimal("1") for v in vs))


class TestOosVault(unittest.TestCase):
    def test_family_limit_2_and_total_limit_4(self):
        # 退行: OOS開封上限 (系統2回/全体4回) を超えて開封できると赤
        with tempfile.TemporaryDirectory() as td:
            vault = OosVault(Path(td) / "ledger.jsonl")
            vault._open(DIGEST_A, "orb", **_OPEN_KW)
            vault._open(DIGEST_A, "orb", **_OPEN_KW)
            with self.assertRaises(OosOpenLimitExceeded):
                vault._open(DIGEST_A, "orb", **_OPEN_KW)
            vault._open(DIGEST_A, "vwap", **_OPEN_KW)
            vault._open(DIGEST_A, "vwap", **_OPEN_KW)
            with self.assertRaises(OosOpenLimitExceeded):
                vault._open(DIGEST_A, "panic", **_OPEN_KW)

    def test_open_is_append_only_recorded_before_return(self):
        # 退行: 開封記録が台帳に残らない (不可逆ログ漏れ) と赤
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "ledger.jsonl"
            vault = OosVault(path)
            rec = vault._open(DIGEST_A, "orb", **_OPEN_KW)
            self.assertEqual(rec["open_index_total"], 1)
            self.assertEqual(OosVault(path).open_count(DIGEST_A), 1)
            self.assertEqual(OosVault(path).open_count(DIGEST_A, "orb"), 1)
            self.assertEqual(OosVault(path).open_count(DIGEST_B), 0)

    def test_empty_digest_rejected(self):
        # 退行: digest なしで開封できると赤 (開封規律の素通り)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                OosVault(Path(td) / "l.jsonl")._open("", "orb", **_OPEN_KW)


class TestEvaluateG1(unittest.TestCase):
    def test_all_pass(self):
        # 退行: 基準を満たす指標でも不合格になると赤
        sens = [(p, metrics(net_profit=Decimal("100"), profit_factor=Decimal("1.2")))
                for p in sensitivity_variants(OrbParams())]
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(
            net_profit=Decimal("8000"), profit_factor=Decimal("1.2")),
            sensitivity=sens, sensitivity_base=OrbParams(),
            oos_open_index_total=1, oos_open_index_family=1)
        self.assertTrue(rep.passed)
        self.assertFalse(rep.has_unevaluated)

    def test_pf_below_threshold_fails(self):
        # 退行: PF 1.25 未満の OOS を合格にすると赤
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(profit_factor=Decimal("1.1")),
                          oos_cost2x=metrics(), sensitivity=[])
        self.assertFalse(rep.passed)

    def test_unevaluated_oos_is_not_pass(self):
        # 退行: OOS 未評価を黙って合格扱いにすると赤
        rep = evaluate_g1(capital_c2=CAP, oos=None, oos_cost2x=None, sensitivity=None)
        self.assertFalse(rep.passed)
        self.assertTrue(rep.has_unevaluated)
        d = rep.to_dict()
        self.assertEqual(d["checks"][0]["passed"], None)

    def test_drawdown_uses_capital_ratio(self):
        # 退行: 最大DD の判定が C2 比 8% でなく絶対額になると赤
        rep = evaluate_g1(capital_c2=CAP,
                          oos=metrics(max_drawdown=Decimal("80000")),
                          oos_cost2x=metrics(), sensitivity=[])
        dd = [c for c in rep.checks if c.name == "oos_drawdown"][0]
        self.assertFalse(dd.passed)  # 80000 は 8% (=80000) と等しく「未満」を満たさない

    def test_sensitivity_failure_detected(self):
        # 退行: 感度パターンの不合格を見逃すと赤
        sens = [(p, metrics()) for p in sensitivity_variants(OrbParams())]
        sens[0] = (sens[0][0], metrics(net_profit=Decimal("-1")))
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                          sensitivity=sens, sensitivity_base=OrbParams(),
                          oos_open_index_total=1, oos_open_index_family=1)
        s = [c for c in rep.checks if c.name == "parameter_sensitivity_pm20"][0]
        self.assertFalse(s.passed)


class TestRunLayerIntegration(unittest.TestCase):
    def test_train_layer_runs_through_engine(self):
        # 退行: ランナー経由でエンジンが回らず層別指標が取れなくなると赤
        from daytrade_bot.g1_runner import filter_days, run_layer
        from daytrade_bot.replay import DayInput, G1MathConfig, LockedSizingParams
        from daytrade_bot.strategy_orb import MinuteBar

        def day_bars(day: date):
            base = datetime.combine(day, time(9, 0), tzinfo=JST)
            bars = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                              high=Decimal("1010"), low=Decimal("990"),
                              close=Decimal("1000"), volume=100) for i in range(15)]
            bars.append(MinuteBar(ts=base + timedelta(minutes=15), open=Decimal("1015"),
                                  high=Decimal("1025"), low=Decimal("1012"),
                                  close=Decimal("1020"), volume=200))
            bars.append(MinuteBar(ts=base + timedelta(minutes=16), open=Decimal("1030"),
                                  high=Decimal("1035"), low=Decimal("1028"),
                                  close=Decimal("1032"), volume=100))
            bars.append(MinuteBar(ts=datetime.combine(day, time(15, 20), tzinfo=JST),
                                  open=Decimal("1040"), high=Decimal("1042"),
                                  low=Decimal("1038"), close=Decimal("1040"), volume=100))
            return bars

        days = []
        for d in months_dates(24):
            days.append(DayInput(trading_date=d, bars_by_code={"11111": day_bars(d)},
                                 prev_closes={"11111": Decimal("1000")}))
        layers = split_layers([d.trading_date for d in days])
        train_days = filter_days(days, layers[LAYER_TRAIN])
        self.assertEqual(len(train_days), 12)
        math_cfg = G1MathConfig(capital_c2=CAP, loss_streak_k=6, min_subuniverse_size=1)
        locked = LockedSizingParams(r_trade=Decimal("2500"),
                                    alpha_stop_p75=Decimal("0.02"),
                                    p_max=Decimal("1250"))
        from daytrade_bot.replay import EngineConfig
        m = run_layer(train_days, math_cfg=math_cfg, locked=locked,
                      engine_cfg=EngineConfig(volume_participation_rate=None))
        self.assertEqual(m.round_trips, 12)  # 各営業日1往復


class TestReviewFixes20261208(unittest.TestCase):
    """agy レビュー (g1runner-review) BLOCKER2/MAJOR3/MINOR の回帰テスト。"""

    def test_empty_sensitivity_is_unevaluated_not_pass(self):
        # 退行: sensitivity=[] が「全パターン合格」に化けると赤 (BLOCKER-1)
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                          sensitivity=[], oos_open_index_total=1,
                          oos_open_index_family=1)
        s = [c for c in rep.checks if c.name == "parameter_sensitivity_pm20"][0]
        self.assertIsNone(s.passed)
        self.assertEqual(s.kind, "diagnostic")
        self.assertTrue(rep.has_unevaluated_diagnostics)

    def test_sensitivity_variant_set_mismatch_fails(self):
        # 退行: 中心1件だけの感度結果で網羅性チェックを素通りすると赤 (BLOCKER-1)
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                          sensitivity=[(OrbParams(), metrics())],
                          sensitivity_base=OrbParams(), oos_open_index_total=1)
        s = [c for c in rep.checks if c.name == "parameter_sensitivity_pm20"][0]
        self.assertFalse(s.passed)

    def test_oos_without_vault_record_fails(self):
        # 退行: 台帳記録なしの OOS 指標で G1 合格になると赤 (BLOCKER-2)
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                          sensitivity=[(OrbParams(), metrics())])
        c = [x for x in rep.checks if x.name == "oos_open_recorded"][0]
        self.assertFalse(c.passed)
        self.assertFalse(rep.passed)

    def test_oos_open_index_over_limit_fails(self):
        # 退行: 全体5回目相当の開封インデックスを合格にすると赤 (BLOCKER-2)
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                          sensitivity=[(OrbParams(), metrics())],
                          oos_open_index_total=5)
        c = [x for x in rep.checks if x.name == "oos_open_recorded"][0]
        self.assertFalse(c.passed)

    def test_all_winning_pf_is_infinity_and_passes(self):
        # 退行: 全勝 (損失ゼロ) で PF=None となり必ず不合格に戻ると赤 (MAJOR-3)
        trades = [trade("11111", date(2026, 1, 5), "100"),
                  trade("22222", date(2026, 1, 6), "50")]
        m = compute_metrics(result_of(trades), CAP)
        self.assertEqual(m.profit_factor, Decimal("Infinity"))
        sens = [(p, metrics(profit_factor=Decimal("Infinity")))
                for p in sensitivity_variants(OrbParams())]
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(
            profit_factor=Decimal("Infinity")), oos_cost2x=metrics(
            profit_factor=Decimal("Infinity")),
            sensitivity=sens, sensitivity_base=OrbParams(),
            oos_open_index_total=1, oos_open_index_family=1)
        self.assertTrue(rep.passed)

    def test_zero_profit_zero_loss_pf_is_none(self):
        # 退行: 損益ゼロ (取引なし相当) を PF=Infinity と誤認すると赤 (MAJOR-3)
        m = compute_metrics(result_of([]), CAP)
        self.assertIsNone(m.profit_factor)

    def test_vault_rejects_whitespace_only_keys(self):
        # 退行: 空白のみの digest/family で開封記録が作れると赤 (MAJOR-4)
        with tempfile.TemporaryDirectory() as td:
            vault = OosVault(Path(td) / "l.jsonl")
            with self.assertRaises(ValueError):
                vault._open("   ", "orb", **_OPEN_KW)
            with self.assertRaises(ValueError):
                vault._open(DIGEST_A, "  ", **_OPEN_KW)

    def test_vault_ignores_non_unseal_records_in_count(self):
        # 退行: 別種レコード混入で開封カウントが膨らみ誤遮断すると赤 (MAJOR-4)
        import json as _json
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "l.jsonl"
            path.write_text(_json.dumps({"kind": "note", "dataset_digest": DIGEST_A}) + "\n",
                            encoding="utf-8")
            vault = OosVault(path)
            self.assertEqual(vault.open_count(DIGEST_A), 0)
            rec = vault._open(DIGEST_A, "orb", **_OPEN_KW)
            self.assertEqual(rec["open_index_total"], 1)

    def test_empty_checks_report_is_not_passed(self):
        # 退行: checks 空のレポートが vacuous truth で合格になると赤 (MINOR-6)
        self.assertFalse(G1Report(checks=(), evaluation_digests=_TEST_DIGESTS).passed)

    def test_nonpositive_capital_rejected(self):
        # 退行: capital_c2<=0 で DD 判定が無効化されると赤 (MINOR-6)
        with self.assertRaises(ValueError):
            evaluate_g1(capital_c2=Decimal("0"), oos=None, oos_cost2x=None,
                        sensitivity=None)

    def test_negative_ambiguous_ratio_fails(self):
        # 退行: 負の曖昧比率 (異常入力) が合格側に倒れると赤 (MINOR-6)
        rep = evaluate_g1(capital_c2=CAP,
                          oos=metrics(ambiguous_ratio=Decimal("-0.1")),
                          oos_cost2x=metrics(),
                          sensitivity=[(OrbParams(), metrics())],
                          oos_open_index_total=1)
        c = [x for x in rep.checks if x.name == "oos_ambiguous_ratio"][0]
        self.assertFalse(c.passed)

    def test_cost2x_config_doubles_multiplier(self):
        # 退行: コスト2倍ヘルパーが倍率2を返さなくなると赤 (MINOR-8)
        self.assertEqual(cost2x_config(CostConfig()).cost_multiplier, Decimal("2"))
        base = CostConfig(slippage_ticks=3)
        doubled = cost2x_config(base)
        self.assertEqual(doubled.slippage_ticks, 3)
        self.assertEqual(base.cost_multiplier, Decimal("1"))


class TestFixReview20261208(unittest.TestCase):
    """agy レビュー (g1runner-fix-review) MAJOR3/MINOR2 の回帰テスト。"""

    def _check(self, rep, name):
        return [c for c in rep.checks if c.name == name][0]

    def test_sensitivity_without_base_fails(self):
        # 退行: sensitivity_base 省略で網羅性検証がスキップされ合格になると赤 (MAJOR-1)
        sens = [(p, metrics()) for p in sensitivity_variants(OrbParams())]
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                          sensitivity=sens,
                          oos_open_index_total=1, oos_open_index_family=1)
        self.assertFalse(self._check(rep, "parameter_sensitivity_pm20").passed)

    def test_sensitivity_duplicate_variant_fails(self):
        # 退行: 全パターン＋重複1件が集合比較だけで合格になると赤 (MAJOR-1)
        sens = [(p, metrics()) for p in sensitivity_variants(OrbParams())]
        sens.append(sens[0])
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                          sensitivity=sens, sensitivity_base=OrbParams(),
                          oos_open_index_total=1, oos_open_index_family=1)
        self.assertFalse(self._check(rep, "parameter_sensitivity_pm20").passed)

    def test_family_index_required(self):
        # 退行: oos_open_index_family 省略で系統別上限チェックが素通りすると赤 (MAJOR-2)
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                          sensitivity=[], oos_open_index_total=1)
        self.assertFalse(self._check(rep, "oos_open_recorded").passed)

    def test_family_index_inconsistent_or_bool_fails(self):
        # 退行: family>total の不整合や bool インデックスが合格になると赤 (MAJOR-2)
        for total, fam in [(1, 2), (True, 1), (2, True)]:
            rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                              sensitivity=[], oos_open_index_total=total,
                              oos_open_index_family=fam)
            self.assertFalse(self._check(rep, "oos_open_recorded").passed,
                             f"total={total}, family={fam}")

    def test_report_carries_family_index(self):
        # 退行: G1Report/to_dict に系統別開封インデックスが残らなくなると赤 (MAJOR-2)
        rep = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                          sensitivity=[], oos_open_index_total=2,
                          oos_open_index_family=1)
        self.assertEqual(rep.oos_open_index_family, 1)
        self.assertEqual(rep.to_dict()["oos_open_index_family"], 1)

    def test_vault_rejects_whitespace_padded_keys(self):
        # 退行: 前後空白付きキーで別キー集計となり開封上限を回避できると赤 (MAJOR-3)
        with tempfile.TemporaryDirectory() as td:
            vault = OosVault(Path(td) / "l.jsonl")
            with self.assertRaises(ValueError):
                vault._open(DIGEST_A + " ", "orb", **_OPEN_KW)
            with self.assertRaises(ValueError):
                vault._open(DIGEST_A, " orb", **_OPEN_KW)
            with self.assertRaises(ValueError):
                vault.open_count(" " + DIGEST_A)

    def test_negative_drawdown_and_contribution_fail(self):
        # 退行: 負の最大DD・銘柄寄与率 (異常入力) が合格側に倒れると赤 (MINOR-4)
        rep = evaluate_g1(capital_c2=CAP,
                          oos=metrics(max_drawdown=Decimal("-1")),
                          oos_cost2x=metrics(), sensitivity=[],
                          oos_open_index_total=1, oos_open_index_family=1)
        self.assertFalse(self._check(rep, "oos_drawdown").passed)
        rep = evaluate_g1(capital_c2=CAP,
                          oos=metrics(top_symbol_contribution=Decimal("-0.1")),
                          oos_cost2x=metrics(), sensitivity=[],
                          oos_open_index_total=1, oos_open_index_family=1)
        self.assertFalse(self._check(rep, "oos_symbol_concentration").passed)

    def test_infinite_capital_rejected(self):
        # 退行: capital_c2=Infinity で DD 判定が常時合格になると赤 (MINOR-4)
        with self.assertRaises(ValueError):
            evaluate_g1(capital_c2=Decimal("Infinity"), oos=None,
                        oos_cost2x=None, sensitivity=None)

    def test_derived_oos_metrics_without_oos_require_record(self):
        # 退行: oos=None でコスト2倍だけ渡すと開封記録チェックが未評価になると赤 (MINOR-4)
        rep = evaluate_g1(capital_c2=CAP, oos=None, oos_cost2x=metrics(),
                          sensitivity=None)
        c = self._check(rep, "oos_open_recorded")
        self.assertIsNotNone(c.passed)
        self.assertFalse(c.passed)

    def test_cost2x_double_application_rejected(self):
        # 退行: 倍率2の設定へ cost2x を再適用し黙って上書きすると赤 (MINOR-5)
        with self.assertRaises(ValueError):
            cost2x_config(CostConfig(cost_multiplier=Decimal("2")))


def _seed_sp12_candidate(ledger, **kw):
    # SP-12/SP-13 L1: OOS受入可能なISは 1 -> 1.5(detail付き) -> 2(validation_ok単独＋gate_codes=[stage2_gate_ok])
    ledger.record("candidate_eval", stage=1, outcome="completed", **kw)
    ledger.record("candidate_eval", stage=1.5, outcome="completed",
                  futility_detail={"passed": True}, **kw)
    rec = ledger.record(
        "candidate_eval", stage=2, outcome="completed",
        stage2_detail={"validation_codes": ["validation_ok"],
                       "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1",
                       "sharpe_observations": 20,
                       "gate_codes": ["stage2_gate_ok"]}, **kw)
    # SP-15 L1: OOS受入(e) のため正規の集合ゲート行も書く (迂回口なし)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from sp15_gate_helper import gate_after_seed
    gate_after_seed(ledger, kw)
    return rec


class TestFix2Review20261208(unittest.TestCase):
    """agy レビュー (g1runner-fix2-review) MINOR3件の回帰テスト。"""

    def _days(self):
        from daytrade_bot.replay import DayInput
        from daytrade_bot.strategy_orb import MinuteBar

        def day_bars(day: date):
            base = datetime.combine(day, time(9, 0), tzinfo=JST)
            bars = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                              high=Decimal("1010"), low=Decimal("990"),
                              close=Decimal("1000"), volume=100) for i in range(15)]
            bars.append(MinuteBar(ts=base + timedelta(minutes=15), open=Decimal("1015"),
                                  high=Decimal("1025"), low=Decimal("1012"),
                                  close=Decimal("1020"), volume=200))
            bars.append(MinuteBar(ts=base + timedelta(minutes=16), open=Decimal("1030"),
                                  high=Decimal("1035"), low=Decimal("1028"),
                                  close=Decimal("1032"), volume=100))
            bars.append(MinuteBar(ts=datetime.combine(day, time(15, 20), tzinfo=JST),
                                  open=Decimal("1040"), high=Decimal("1042"),
                                  low=Decimal("1038"), close=Decimal("1040"), volume=100))
            return bars

        return [DayInput(trading_date=d, bars_by_code={"11111": day_bars(d)},
                         prev_closes={"11111": Decimal("1000")})
                for d in (date(2026, 11, 2), date(2026, 11, 4))]

    def _run_kwargs(self, td):
        from daytrade_bot.replay import EngineConfig, G1MathConfig, LockedSizingParams
        ledger = TrialLedger(Path(td) / "trial.jsonl")
        _seed_sp12_candidate(ledger, dataset_digest=DIGEST_A,
                             evaluator_hash="e", rule_spec_hash="r",
                             strategy_family="orb", **_DIGEST_KW)
        return dict(
            trial_ledger=ledger, evaluator_hash="e", rule_spec_hash="r",
            math_cfg=G1MathConfig(capital_c2=CAP, loss_streak_k=6,
                                  min_subuniverse_size=1),
            locked=LockedSizingParams(r_trade=Decimal("2500"),
                                      alpha_stop_p75=Decimal("0.02"),
                                      p_max=Decimal("1250")),
            engine_cfg=EngineConfig(volume_participation_rate=None), **_DIGEST_KW)

    def test_full_consumes_exactly_one_slot_and_feeds_evaluate_g1(self):
        # 退行: full 実行で開封枠を複数回消費する／戻り値が evaluate_g1 に
        # 通らなくなると赤 (MINOR-2)
        with tempfile.TemporaryDirectory() as td:
            vault = OosVault(Path(td) / "l.jsonl")
            record, m, m2x, sens = open_and_run_oos_full(
                vault, DIGEST_A, "orb", self._days(), **self._run_kwargs(td))
            self.assertEqual(vault.open_count(DIGEST_A), 1)
            self.assertEqual(record["open_index_total"], 1)
            self.assertEqual(record["open_index_family"], 1)
            self.assertEqual(len(sens), len(sensitivity_variants(OrbParams())))
            rep = evaluate_g1(
                capital_c2=CAP, oos=m, oos_cost2x=m2x, sensitivity=sens,
                sensitivity_base=OrbParams(),
                oos_open_record=record)
            c = [x for x in rep.checks if x.name == "oos_open_recorded"][0]
            self.assertTrue(c.passed)

    def test_full_rejects_cost_multiplier_2_without_consuming_slot(self):
        # 退行: cost_multiplier!=1 の異常入力で開封してから例外になると
        # 不可逆な開封枠を浪費して赤 (MINOR-1)
        with tempfile.TemporaryDirectory() as td:
            vault = OosVault(Path(td) / "l.jsonl")
            with self.assertRaises(ValueError):
                open_and_run_oos_full(
                    vault, DIGEST_A, "orb", self._days(),
                    cost_cfg=CostConfig(cost_multiplier=Decimal("2")),
                    **self._run_kwargs(td))
            self.assertEqual(vault.open_count(DIGEST_A), 0)

    def test_full_rejects_empty_days_without_consuming_slot(self):
        # 退行: days 空で開封してから失敗し開封枠を浪費すると赤 (MINOR-1)
        with tempfile.TemporaryDirectory() as td:
            vault = OosVault(Path(td) / "l.jsonl")
            with self.assertRaises(ValueError):
                open_and_run_oos_full(vault, DIGEST_A, "orb", [],
                                      **self._run_kwargs(td))
            self.assertEqual(vault.open_count(DIGEST_A), 0)

    def test_single_rejects_empty_days_without_consuming_slot(self):
        # 退行: open_and_run_oos でも days 空で開封枠を浪費すると赤 (MINOR-1)
        with tempfile.TemporaryDirectory() as td:
            vault = OosVault(Path(td) / "l.jsonl")
            with self.assertRaises(ValueError):
                open_and_run_oos(vault, DIGEST_A, "orb", [], **self._run_kwargs(td))
            self.assertEqual(vault.open_count(DIGEST_A), 0)

    def test_vault_rejects_non_string_keys(self):
        # 退行: 非文字列キーが AttributeError で落ち fail-closed にならないと赤 (MINOR-3)
        with tempfile.TemporaryDirectory() as td:
            vault = OosVault(Path(td) / "l.jsonl")
            with self.assertRaises(ValueError):
                vault._open(123, "orb", **_OPEN_KW)  # type: ignore[arg-type]
            with self.assertRaises(ValueError):
                vault.open_count(123)  # type: ignore[arg-type]

    def test_threshold_strings_consistent_between_branches(self):
        # 退行: oos=None 分岐と非None分岐で threshold 表示が食い違うと赤 (MINOR-3)
        rep_none = evaluate_g1(capital_c2=CAP, oos=None, oos_cost2x=None,
                               sensitivity=None)
        rep_some = evaluate_g1(capital_c2=CAP, oos=metrics(), oos_cost2x=metrics(),
                               sensitivity=[], oos_open_index_total=1,
                               oos_open_index_family=1)
        for name in ("oos_drawdown", "oos_ex_top3_days", "oos_ambiguous_ratio",
                     "oos_trimmed_profit", "oos_symbol_concentration"):
            t_none = [c.threshold for c in rep_none.checks if c.name == name][0]
            t_some = [c.threshold for c in rep_some.checks if c.name == name][0]
            self.assertEqual(t_none, t_some, name)


class TestSp2GateDiagnosticSplit(unittest.TestCase):
    """SP-2: G1 合否ゲート6項目 (+前提) と診断3項目の分離・新指標・Stage2感度ゲートのテスト。"""

    def _check(self, rep: G1Report, name: str) -> G1Check:
        return [c for c in rep.checks if c.name == name][0]

    def _passing_sens(self) -> list[tuple[OrbParams, LayerMetrics]]:
        return [
            (p, metrics(net_profit=Decimal("100"), profit_factor=Decimal("1.10")))
            for p in sensitivity_variants(OrbParams())
        ]

    def test_all_three_diagnostics_failing_still_passes_g1(self):
        # 退行: 診断3項目 (トリム・銘柄集中・OOS感度) の不合格が G1 合否を落とすと赤
        sens = self._passing_sens()
        sens[0] = (sens[0][0], metrics(net_profit=Decimal("-10"),
                                       profit_factor=Decimal("0.95")))
        oos = metrics(
            trimmed_net_profit=Decimal("-500"),
            top_symbol_contribution=Decimal("0.85"),
            top_symbol_gross_profit_contribution=Decimal("0.60"),
            symbol_net_hhi=Decimal("0.55"),
        )
        rep = evaluate_g1(
            capital_c2=CAP,
            oos=oos,
            oos_cost2x=metrics(net_profit=Decimal("5000"), profit_factor=Decimal("1.10")),
            sensitivity=sens,
            sensitivity_base=OrbParams(),
            oos_open_index_total=1,
            oos_open_index_family=1,
        )
        self.assertTrue(rep.passed)
        self.assertFalse(rep.has_unevaluated)
        # SP-3 診断を添付していないため True (診断3項目自体が評価済みであることは
        # 下のループの passed is False で確認する。SP-3 併記は test_sp3_g1_wiring.py)
        self.assertTrue(rep.has_unevaluated_diagnostics)

        diag_names = (
            "oos_trimmed_profit",
            "oos_symbol_concentration",
            "parameter_sensitivity_pm20",
        )
        for name in diag_names:
            c = self._check(rep, name)
            self.assertEqual(c.kind, "diagnostic", name)
            self.assertIs(c.passed, False, name)

        conc = self._check(rep, "oos_symbol_concentration")
        self.assertIn("top_symbol=0.85", conc.value)
        self.assertIn("top_symbol_gp=0.60", conc.value)
        self.assertIn("symbol_net_hhi=0.55", conc.value)

        d = rep.to_dict()
        self.assertTrue(d["passed"])
        by_name = {c["name"]: c for c in d["checks"]}
        for name in diag_names:
            self.assertEqual(by_name[name]["kind"], "diagnostic")
            self.assertIs(by_name[name]["passed"], False)

    def test_unevaluated_diagnostics_tracked_separately_from_gates(self):
        # 退行: 診断未評価 (sensitivity=None/[]) で G1 不合格や has_unevaluated=True になると赤
        for sens in (None, []):
            with self.subTest(sensitivity=sens):
                rep = evaluate_g1(
                    capital_c2=CAP,
                    oos=metrics(),
                    oos_cost2x=metrics(net_profit=Decimal("5000"),
                                       profit_factor=Decimal("1.10")),
                    sensitivity=sens,
                    oos_open_index_total=1,
                    oos_open_index_family=1,
                )
                self.assertTrue(rep.passed)
                self.assertFalse(rep.has_unevaluated)
                self.assertTrue(rep.has_unevaluated_diagnostics)
                s = self._check(rep, "parameter_sensitivity_pm20")
                self.assertIsNone(s.passed)
                self.assertEqual(s.kind, "diagnostic")
                d = rep.to_dict()
                self.assertFalse(d["has_unevaluated"])
                self.assertTrue(d["has_unevaluated_diagnostics"])

    def test_each_of_six_gates_individually_fails_g1(self):
        # 退行: 合否ゲート6項目のいずれか1つでも合否判定から外れると赤
        sens = self._passing_sens()
        base_cost2x = metrics(net_profit=Decimal("5000"), profit_factor=Decimal("1.10"))
        cases = [
            ("oos_sample_size",
             dict(oos=metrics(round_trips=149), oos_cost2x=base_cost2x)),
            ("oos_profitability",
             dict(oos=metrics(profit_factor=Decimal("1.24")), oos_cost2x=base_cost2x)),
            ("oos_profitability",
             dict(oos=metrics(net_profit=Decimal("-1"), profit_factor=Decimal("1.30")),
                  oos_cost2x=base_cost2x)),
            ("oos_cost2x_resistance",
             dict(oos=metrics(), oos_cost2x=metrics(profit_factor=Decimal("1.09")))),
            ("oos_cost2x_resistance",
             dict(oos=metrics(),
                  oos_cost2x=metrics(net_profit=Decimal("-1"),
                                     profit_factor=Decimal("1.20")))),
            ("oos_drawdown",
             dict(oos=metrics(max_drawdown=Decimal("80000")), oos_cost2x=base_cost2x)),
            ("oos_ex_top3_days",
             dict(oos=metrics(net_excluding_top3_days=Decimal("0")),
                  oos_cost2x=base_cost2x)),
            ("oos_ambiguous_ratio",
             dict(oos=metrics(ambiguous_ratio=Decimal("0.1501")),
                  oos_cost2x=base_cost2x)),
        ]
        for expected_failed_gate, overrides in cases:
            with self.subTest(gate=expected_failed_gate, overrides=overrides):
                rep = evaluate_g1(
                    capital_c2=CAP,
                    sensitivity=sens,
                    sensitivity_base=OrbParams(),
                    oos_open_index_total=1,
                    oos_open_index_family=1,
                    **overrides,
                )
                self.assertFalse(rep.passed)
                gates = [c for c in rep.checks if c.kind == "gate"]
                self.assertEqual(len(gates), 7)  # 前提1 + 定量ゲート6
                failed = [c.name for c in gates if c.passed is not True]
                self.assertEqual(failed, [expected_failed_gate])

    def test_gross_profit_contribution_and_symbol_net_hhi_hand_calculated(self):
        # 退行: 総利益比・銘柄純益HHIの手計算値または算出不能時の None 返却が崩れると赤
        # 銘柄1111: +100, -40 => 純益 +60, 総利益 +100
        # 銘柄2222: +40       => 純益 +40, 総利益 +40
        # 銘柄3333: +60, -110 => 純益 -50, 総利益 +60
        # 全体純益 = +50, 全体総利益 = +200, 勝ち銘柄純益合計 = 60 + 40 = 100
        # 純益寄与 = 60 / 50 = 1.2
        # 総利益比 = 100 / 200 = 0.5
        # 勝ち銘柄純益HHI = (60/100)^2 + (40/100)^2 = 0.36 + 0.16 = 0.52
        trades = [
            trade("1111", date(2026, 1, 5), "100"),
            trade("1111", date(2026, 1, 6), "-40"),
            trade("2222", date(2026, 1, 7), "40"),
            trade("3333", date(2026, 1, 8), "60"),
            trade("3333", date(2026, 1, 9), "-110"),
        ]
        m = compute_metrics(result_of(trades), CAP)
        self.assertEqual(m.top_symbol_contribution, Decimal("1.2"))
        self.assertEqual(m.top_symbol_gross_profit_contribution, Decimal("0.5"))
        self.assertEqual(m.symbol_net_hhi, Decimal("0.52"))

        # 全敗: 総利益=0・勝ち銘柄なし => 3指標とも None
        loss_only = compute_metrics(
            result_of([trade("1111", date(2026, 1, 5), "-50")]), CAP)
        self.assertIsNone(loss_only.top_symbol_contribution)
        self.assertIsNone(loss_only.top_symbol_gross_profit_contribution)
        self.assertIsNone(loss_only.symbol_net_hhi)

        # 勝ちトレードあり (総利益=50) だが銘柄純益は -30 <= 0 => 総利益比のみ 1、他は None
        net_neg_with_win = compute_metrics(
            result_of([
                trade("1111", date(2026, 1, 5), "50"),
                trade("1111", date(2026, 1, 6), "-80"),
            ]),
            CAP,
        )
        self.assertIsNone(net_neg_with_win.top_symbol_contribution)
        self.assertEqual(net_neg_with_win.top_symbol_gross_profit_contribution, Decimal("1"))
        self.assertIsNone(net_neg_with_win.symbol_net_hhi)

    def test_stage2_sensitivity_gate(self):
        # 退行: Stage2 感度ハードゲートが27通り網羅・PF>=1.10・未入力fail-closedを検証しないと赤
        base = OrbParams()
        sens_ok = self._passing_sens()
        ok = evaluate_stage2_sensitivity(sens_ok, sensitivity_base=base)
        self.assertEqual(ok.kind, "gate")
        self.assertIs(ok.passed, True)

        # 1パターンでも PF < 1.10 または net <= 0 なら不合格
        sens_low_pf = list(sens_ok)
        sens_low_pf[0] = (sens_low_pf[0][0],
                          metrics(net_profit=Decimal("100"), profit_factor=Decimal("1.09")))
        self.assertIs(
            evaluate_stage2_sensitivity(sens_low_pf, sensitivity_base=base).passed, False)

        sens_neg_net = list(sens_ok)
        sens_neg_net[0] = (sens_neg_net[0][0],
                           metrics(net_profit=Decimal("0"), profit_factor=Decimal("1.50")))
        self.assertIs(
            evaluate_stage2_sensitivity(sens_neg_net, sensitivity_base=base).passed, False)

        # 空リスト・None・base欠落・欠損・重複はいずれも passed=False (None ではなく fail-closed)
        self.assertIs(evaluate_stage2_sensitivity(None, sensitivity_base=base).passed, False)
        self.assertIs(evaluate_stage2_sensitivity([], sensitivity_base=base).passed, False)
        self.assertIs(evaluate_stage2_sensitivity(sens_ok, sensitivity_base=None).passed, False)
        self.assertIs(
            evaluate_stage2_sensitivity(sens_ok[:-1], sensitivity_base=base).passed, False)
        self.assertIs(
            evaluate_stage2_sensitivity(sens_ok + [sens_ok[0]], sensitivity_base=base).passed,
            False)

    def test_diagnostic_only_report_and_invalid_kind_fail_closed(self):
        # 退行: gate 0件の G1Report が vacuous truth で合格になったり不正 kind が通ると赤
        rep = G1Report(checks=(G1Check("d", True, "1", "1", kind="diagnostic"),),
                       evaluation_digests=_TEST_DIGESTS)
        self.assertFalse(rep.passed)
        with self.assertRaises(ValueError):
            G1Check("bad", True, "1", "1", kind="typo")


if __name__ == "__main__":
    unittest.main()
