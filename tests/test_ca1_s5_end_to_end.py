"""CA-1 S5: 合成エンドツーエンド因果監査 (EIN-2 -> DayInput -> replay)。

合成在庫と合成日付列のみ (data/・実データは読まない)。EIN-2 合成在庫は
2024-12 のみのため、④ fitted 窓は裁定どおり日付列だけの合成 (20暦月、
評価日を含む) で、両者は SC-1 報告から作った locked サイジングで接続する
(同一データセットであることは主張しない。それは S6/S7 の正式経路の責務)。
監査の出力は件数のみで、損益・シグナル値は出さない。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ca1_s4_ein2_audit import A, B, C, D, _day  # noqa: E402
from test_ein2_evaluation_inputs import (  # noqa: E402
    _build_synthetic_inventory,
    _make_builder,
)
from daytrade_bot.ca1_causal_audit import (  # noqa: E402
    CausalAuditViolation,
    assert_cut_consistency_causal,
    audit_alpha_stop_fitted_window,
    audit_bar_usage,
    audit_dayinput_against_ein2,
    audit_locked_sizing,
)
from daytrade_bot.ein2_evaluation_inputs import (  # noqa: E402
    CausalTimestamp,
    audit_day_inputs_availability,
)
from daytrade_bot.evaluation_window import EvaluationWindow  # noqa: E402
from daytrade_bot.g1_runner import split_layers  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    EngineConfig,
    G1MathConfig,
    LockedSizingParams,
    ReplayEvent,
    ReplayResult,
    run_historical_replay,
)
from daytrade_bot.sc1_alpha_stop import (  # noqa: E402
    StopRatioObservation,
    alpha_stop_stability_report,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

_JST = timezone(timedelta(hours=9))
_CFG = G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6)
# 20暦月 (2024-01〜2025-08) の各月15日 + 評価日 D。Train=2024年、
# Validation=2025-01〜06、Locked OOS=2025-07〜08。
_WINDOW_DAYS = tuple(sorted(
    [date(2024 + (m - 1) // 12, (m - 1) % 12 + 1, 15) for m in range(1, 21)]
    + [D]))


def _jst(h, m, day=D):
    return datetime(day.year, day.month, day.day, h, m, tzinfo=_JST)


def _bar(day, h, m, o=1000, hg=1010, lo=990, c=1005, v=100000):
    return MinuteBar(ts=_jst(h, m, day), open=Decimal(str(o)),
                     high=Decimal(str(hg)), low=Decimal(str(lo)),
                     close=Decimal(str(c)), volume=v)


def _bars(code, day):
    if day != D:  # RVOL 過去分母は低出来高
        return tuple(_bar(day, 9, i, v=10000) for i in range(16))
    if code == C:
        return ()  # 当日0バー
    base = [_bar(day, 9, i) for i in range(15)]
    if code == A:  # レンジ確定後にブレイクして1往復する
        return tuple(base + [
            _bar(day, 9, 15, 1015, 1025, 1012, 1020),
            _bar(day, 9, 16, 1030, 1035, 1028, 1032),
            _bar(day, 9, 30, 1025, 1026, 1020, 1022),
            _bar(day, 15, 20, 1040, 1042, 1038, 1040)])
    return tuple(base + [_bar(day, 9, 15),
                         _bar(day, 15, 20, 1000, 1005, 995, 1000)])


def _window():
    return EvaluationWindow(
        start=_WINDOW_DAYS[0], end=_WINDOW_DAYS[-1], days=_WINDOW_DAYS,
        codes=(A, B, C), dataset_digest="synthetic-s5",
        ruling_reference="synthetic",
        pair_count=len(_WINDOW_DAYS) * 3, zero_bar_days=0)


def _layers():
    return {d: layer for layer, ds in split_layers(_WINDOW_DAYS).items()
            for d in ds}


def _observations():
    def obs(day, ratio):
        entry = Decimal("1000")
        return StopRatioObservation(day, entry, entry * (1 - Decimal(ratio)))
    # alpha_lock = max(p75 Train=0.005, p75 Validation=0.02) = 0.02
    return [obs(_WINDOW_DAYS[0], "0.005")] * 12 + [obs(date(2025, 1, 15), "0.02")]


class _Context:
    def __init__(self, root):
        self.observations = _observations()
        self.layers = _layers()
        self.report = alpha_stop_stability_report(
            self.observations, self.layers, _CFG)
        self.locked = LockedSizingParams(
            _CFG.r_trade, self.report.alpha_lock, self.report.p_max)
        manifest = _build_synthetic_inventory(root)
        builder = _make_builder(root, manifest)
        with patch("daytrade_bot.evaluation_window.load_day",
                   side_effect=lambda _c, code, day: _bars(code, day)):
            self.inputs = builder.build_day(
                D.isoformat(), minute_cache_dir=root, pmax=self.locked.p_max,
                range_minutes=15, rvol_lookback_days=2)
        self.day = _day(self.inputs, bars_fn=_bars)
        # レンジ判断に使うバー = RVOL 確定時刻より前のラベルだけ
        self.used = {
            code: tuple(b.ts for b in bars if b.ts < _jst(9, 15))
            for code, bars in self.day.bars_by_code.items()}

    def runner(self, days):
        return run_historical_replay(
            days, math_cfg=_CFG, locked=self.locked,
            engine_cfg=EngineConfig(
                volume_participation_rate=None, apply_imp1_filter=True,
                apply_ev1_guards=True, apply_topix500_ticks=True))


def _run_audits(ctx, *, day=None, inputs=None, observations=None, layers=None,
                locked=None, used=None, runner=None, cutoffs=(_jst(9, 30),)):
    """S3 -> S4 -> EIN-2可用性 -> S1 -> S2 の全監査。返り値は件数のみ。"""
    day = ctx.day if day is None else day
    inputs = ctx.inputs if inputs is None else inputs
    observations = ctx.observations if observations is None else observations
    layers = ctx.layers if layers is None else layers
    locked = ctx.locked if locked is None else locked
    used = ctx.used if used is None else used
    runner = ctx.runner if runner is None else runner
    audit_alpha_stop_fitted_window(observations, layers, _window())
    audit_locked_sizing(locked, ctx.report, _CFG)
    audit_dayinput_against_ein2(day, inputs)
    audit_day_inputs_availability(
        inputs, CausalTimestamp.intraday(D, time(11, 30)))
    for code, labels in used.items():
        audit_bar_usage(labels, inputs.rvol_available_at[code],
                        label=f"bars[{code}]")
    for cutoff in cutoffs:
        assert_cut_consistency_causal(
            [day], cutoff, runner,
            rvol_available_at_by_day={D: dict(inputs.rvol_available_at)})
    result = runner([day])
    return {"violations": 0, "codes": len(day.bars_by_code),
            "bars": sum(len(v) for v in day.bars_by_code.values()),
            "used_labels": sum(len(v) for v in used.values()),
            "cutoffs": len(cutoffs), "trades": len(result.trades),
            "events": len(result.events)}


def _empty(events=()):
    return ReplayResult(
        trades=(), rejected_counts={}, events=tuple(events),
        subuniverse_shortage_days=(), eod_leak_days=(),
        ambiguous_ratio=Decimal("0"), net_profit=Decimal("0"),
        profit_factor=None, max_drawdown=Decimal("0"))


class TestSyntheticEndToEnd(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.ctx = _Context(Path(self._tmp.name))

    def tearDown(self):
        self._tmp.cleanup()

    def test_clean_synthetic_is_has_zero_violations_all_cutoffs(self):
        # 退行: 正しい EIN-2->DayInput->replay (1往復あり) が S1〜S4 のどれかで誤警報になると赤
        cutoffs = tuple(_jst(9, 0) + timedelta(minutes=i) for i in range(392))
        counts = _run_audits(self.ctx, cutoffs=cutoffs)
        self.assertEqual(counts["violations"], 0)
        self.assertEqual(counts["cutoffs"], 392)
        self.assertGreaterEqual(counts["trades"], 1)
        self.assertEqual(self.ctx.layers[D], "is_train")

    def test_one_minute_and_one_day_bar_leaks_detected(self):
        # 退行: 09:15判断への09:15ラベル (1分先) や翌日バーの混入を通すと赤
        for label in (_jst(9, 15), _jst(9, 0, day=date(2024, 12, 11))):
            with self.subTest(label=label.isoformat()):
                used = {**self.ctx.used, A: self.ctx.used[A] + (label,)}
                with self.assertRaises(CausalAuditViolation):
                    _run_audits(self.ctx, used=used)

    def test_leaky_runner_detected_by_cut_consistency(self):
        # 退行: cutoff ちょうどのバーを朝の判断に使うランナーを通すと赤
        def leaky(days):
            return _empty([ReplayEvent("LEAK", D, A, _jst(9, 20))]
                          if any(b.ts == _jst(9, 30)
                                 for b in days[0].bars_by_code[A]) else [])
        with self.assertRaises(CausalAuditViolation):
            _run_audits(self.ctx, runner=leaky)

    def test_daily_input_and_universe_injections_detected(self):
        # 退行: 当日終値の prev_closes 差し込み・RVOL 1分早偽装・ranked=None のどれかを通すと赤
        ctx = self.ctx
        poisoned = {**ctx.day.prev_closes,
                    A: ctx.day.prev_closes[A] + Decimal("777")}
        early = {**ctx.inputs.rvol_available_at,
                 A: CausalTimestamp.intraday(D, time(9, 14))}
        cases = {
            "same-day close": dict(day=replace(ctx.day, prev_closes=poisoned)),
            "rvol one minute early": dict(
                inputs=replace(ctx.inputs, rvol_available_at=early)),
            "ranked none": dict(day=replace(ctx.day, ranked_codes=None)),
        }
        for name, kwargs in cases.items():
            with self.subTest(name=name):
                with self.assertRaises(CausalAuditViolation):
                    _run_audits(ctx, **kwargs)

    def test_fitted_window_injections_detected(self):
        # 退行: Locked OOS 初日の付け替え観測や p_max 1円改ざんを通すと赤
        ctx = self.ctx
        oos_first = split_layers(_WINDOW_DAYS)["locked_oos"][0]
        layers = {**ctx.layers, oos_first: "is_validation"}
        entry = Decimal("1000")
        obs = ctx.observations + [StopRatioObservation(
            oos_first, entry, entry * Decimal("0.91"))]
        with self.assertRaises(CausalAuditViolation):
            _run_audits(ctx, observations=obs, layers=layers)
        with self.assertRaises(CausalAuditViolation):
            _run_audits(ctx, locked=replace(
                ctx.locked, p_max=ctx.locked.p_max + 1))


if __name__ == "__main__":
    unittest.main()
