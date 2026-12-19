"""SP-13 L2: Stage 2 通過ゲート本体 (sp13_stage2_gate) のテスト。

合成値のみを使う (data/・実データ・台帳実物は読まない)。重いリプレイは
g1_runner.run_historical_replay を偽物に差し替えて回さず、本番経路
(_run_layer_result / run_stage2_sensitivity / run_sensitivity / run_layer / compute_metrics /
evaluate_stage2_sensitivity / run_control_test_within_mother /
run_control_test / evaluate_candidate_costs) は実物のまま通す。V-1 の
1,000 反復は対照候補が作れない小さな合成日で実物を回す (反復は軽い) か、
spy で呼び出し引数だけを検知する。偽リプレイは本物の replay と同じく
select_preopen_subuniverse で日別 selection を作り subuniverse_diagnostics
に載せる (UCAP-2 ラッパーの母集合検証を通すため、IS日の銘柄コードは
ucap2_mother_set の形式 [0-9A-Z]{4}0 に合わせる)。
本番コードにテスト専用の上書き口は足していない。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
import dataclasses
import inspect
import itertools
import sys
import unittest
from collections.abc import Mapping
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = ROOT / "src" / "daytrade_bot"
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import cost_stress  # noqa: E402
from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import sp13_stage2_gate as sp13  # noqa: E402
from daytrade_bot import ucap2_v1_control  # noqa: E402
from daytrade_bot import v1_control  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.cost_stress import (  # noqa: E402
    CandidateCostEvaluation, M3TradeMeta, ModelMetrics,
    evaluate_candidate_costs,
)
from daytrade_bot.g1_runner import (  # noqa: E402
    G1Check, LayerMetrics, evaluate_stage2_sensitivity, sensitivity_variants,
)
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DailySubuniverseDiagnostic, DayInput, EngineConfig,
    ExitReason, G1MathConfig, LockedSizingParams, ReplayResult, ReplayTrade,
)
from daytrade_bot.sp13_stage2_gate import (  # noqa: E402
    Stage2GateResult, evaluate_stage2_gates, m3_metas_from_replay,
    stage2_gate_codes,
)
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot.subuniverse_selector import (  # noqa: E402
    select_preopen_subuniverse,
)
from daytrade_bot.trial_ledger import (  # noqa: E402
    STAGE2_GATE_FAILURE_CODES, TrialLedger, validate_stage2_gate_codes,
)
from daytrade_bot.v1_control import ControlReport  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
OK = "stage2_gate_ok"
SENS_F, V1_F, V1_NE, M3_F, M3_NE = STAGE2_GATE_FAILURE_CODES
SRC_TEXT = (SRC_PKG / "sp13_stage2_gate.py").read_text(encoding="utf-8")
SRC_TREE = ast.parse(SRC_TEXT)


def _monthly(n, y=2025, m=1):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        d = date(y + dy, mm + 1, 1)
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(d)
    return out


DATES = _monthly(20)           # 1暦月1営業日 x 20: Train 12 / Validation 6 / OOS 2
TRAIN, VAL, OOS = DATES[:12], DATES[12:18], DATES[18:]
IS_DATES = TRAIN + VAL
CENTER = OrbParams()
MATH = G1MathConfig(capital_c2=Decimal("1000000"))
LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                            alpha_stop_p75=Decimal("0.01"),
                            p_max=Decimal("2500"))
COST = CostConfig()


class OosTouched(AssertionError):
    """Locked OOS の DayInput の中身 (trading_date 以外) に触れた。"""


class _Trap(Mapping):
    """どこに触れても例外になる仕掛け (OOS 日の bars 等に入れる)。"""

    def __getitem__(self, k):
        raise OosTouched("OOS content touched")

    def __iter__(self):
        raise OosTouched("OOS content touched")

    def __len__(self):
        raise OosTouched("OOS content touched")

    def __contains__(self, k):
        raise OosTouched("OOS content touched")


def _bars(d, minutes, *, close="1000", high="1005", low="995", open_="1000"):
    return [MinuteBar(ts=datetime(d.year, d.month, d.day, 9, m, tzinfo=JST),
                      open=Decimal(open_), high=Decimal(high), low=Decimal(low),
                      close=Decimal(close), volume=1000)
            for m in minutes]


# IS日の銘柄コード (ucap2_mother_set の形式 [0-9A-Z]{4}0 に合わせる)
CA, CB = "AAAA0", "BBBB0"


def _is_day(d, topix=frozenset()):
    return DayInput(trading_date=d,
                    bars_by_code={CA: _bars(d, range(10)),
                                  CB: _bars(d, range(10))},
                    prev_closes={CA: Decimal("1000"),
                                 CB: Decimal("1000")},
                    topix500_codes=frozenset(topix))


def _oos_day(d):
    t = _Trap()
    return DayInput(trading_date=d, bars_by_code=t, prev_closes=t,
                    topix500_codes=t, sector_map=t, rvol_by_code=t,
                    adj_factors=t, ranked_codes=t)


def _days():
    return [_is_day(d) for d in IS_DATES] + [_oos_day(d) for d in OOS]


def _trade(d, code, entry, exit_, qty=100, minute=10):
    t0 = datetime(d.year, d.month, d.day, 9, minute, tzinfo=JST)
    entry, exit_ = Decimal(entry), Decimal(exit_)
    return ReplayTrade(code=code, trading_date=d, qty=qty, entry_time=t0,
                       exit_time=t0.replace(hour=15, minute=20),
                       entry_ref=entry, exit_ref=exit_,
                       entry_exec_price=entry, exit_exec_price=exit_,
                       net_pnl=(exit_ - entry) * qty,
                       exit_reason=ExitReason.FORCE_CLOSE_1520,
                       ambiguity=AmbiguityFlag.NONE)


# 通常リプレイ (中心) のトレード: Train 2件 + Validation 1件
CENTER_TRADES = (_trade(TRAIN[0], CA, "1000", "1100"),
                 _trade(TRAIN[1], CA, "1000", "990"),
                 _trade(VAL[0], CB, "1000", "1100"))
# 感度変種のトレード (中心と区別できるよう1件多い)
VARIANT_TRADES = CENTER_TRADES + (_trade(TRAIN[2], CB, "1000", "1050"),)


def _diagnostics(days, locked=LOCKED):
    """本物の replay と同じ引数で日別 selection を作る (持ち越しなし)。"""
    return tuple(
        DailySubuniverseDiagnostic(
            trading_date=d.trading_date,
            selection=select_preopen_subuniverse(
                tuple(d.bars_by_code) if d.ranked_codes is None
                else d.ranked_codes,
                d.prev_closes, locked.p_max),
            zero_bar_registered=())
        for d in days)


def _result(trades, diagnostics=()):
    trades = tuple(trades)
    net = sum((t.net_pnl for t in trades), Decimal("0"))
    gp = sum((t.net_pnl for t in trades if t.net_pnl > 0), Decimal("0"))
    gl = -sum((t.net_pnl for t in trades if t.net_pnl < 0), Decimal("0"))
    pf = gp / gl if gl > 0 else (Decimal("Infinity") if gp > 0 else None)
    eq = peak = dd = Decimal("0")
    for t in trades:
        eq += t.net_pnl
        peak = max(peak, eq)
        dd = max(dd, peak - eq)
    return ReplayResult(trades=trades, rejected_counts={}, events=(),
                        subuniverse_shortage_days=(), eod_leak_days=(),
                        ambiguous_ratio=Decimal("0"), net_profit=net,
                        profit_factor=pf, max_drawdown=dd,
                        subuniverse_diagnostics=tuple(diagnostics))


class FakeReplay:
    """g1_runner.run_historical_replay の差し替え。呼び出しを記録する。"""

    def __init__(self, center=CENTER_TRADES, variant=VARIANT_TRADES,
                 per_params=None, raise_exc=None):
        self.calls = []
        self.center, self.variant = center, variant
        self.per_params = per_params or {}
        self.raise_exc = raise_exc

    def __call__(self, days, *, orb_params, cost_cfg, math_cfg, locked,
                 **kw):
        days = list(days)
        self.calls.append(dict(dates=[d.trading_date for d in days],
                               orb_params=orb_params, cost_cfg=cost_cfg,
                               math_cfg=math_cfg, locked=locked, kw=kw))
        if self.raise_exc is not None:
            raise self.raise_exc
        if orb_params in self.per_params:
            trades = self.per_params[orb_params]
        else:
            trades = self.center if orb_params == CENTER else self.variant
        dates = {d.trading_date for d in days}
        return _result((t for t in trades if t.trading_date in dates),
                       _diagnostics(days, locked))


def _control(status="evaluated", passed=True, iterations=1000, valid=None):
    if valid is None:
        valid = iterations if status == "evaluated" else 0
    num = Decimal("1") if status == "evaluated" else None
    return ControlReport(status, passed, num, num, num, iterations, valid,
                         (), ())


CONTROL_PASS = _control()


def _cost(round_trips=3, passes=True):
    m = ModelMetrics("M3", round_trips, Decimal("1"),
                     Decimal("2") if round_trips else None,
                     Decimal("1") if round_trips else None)
    return CandidateCostEvaluation(key="k", models={"M1": m, "M2": m, "M3": m},
                                   passes_m3_gate=passes, minimax_pf=None)


def _sens(passed):
    return G1Check("stage2_parameter_sensitivity_pm20", passed, "27 variants",
                   "t", note="failing: (Decimal('123.456'))", kind="gate")


def _lm(net="100", pf="1.5"):
    return LayerMetrics(round_trips=3, net_profit=Decimal(net),
                        profit_factor=None if pf is None else Decimal(pf),
                        max_drawdown=Decimal("0"), win_rate=None,
                        ambiguous_ratio=Decimal("0"),
                        trimmed_net_profit=Decimal("0"),
                        top_symbol_contribution=None,
                        net_excluding_top3_days=Decimal("0"))


def _run(fake=None, control=CONTROL_PASS, days=None, **over):
    """偽リプレイと (既定では合格の) V-1 で evaluate_stage2_gates を回す。"""
    fake = fake or FakeReplay()
    kw = dict(orb_params=CENTER, cost_cfg=COST, math_cfg=MATH, locked=LOCKED,
              engine_cfg=EngineConfig())
    kw.update(over)
    with mock.patch.object(g1_runner, "run_historical_replay", fake):
        if control is None:
            return evaluate_stage2_gates(_days() if days is None else days,
                                         **kw), fake
        with mock.patch.object(sp13, "run_control_test_within_mother",
                               return_value=control):
            return evaluate_stage2_gates(_days() if days is None else days,
                                         **kw), fake


# ---------------------------------------------------------------- コード導出表

class CodeDerivationTest(unittest.TestCase):
    def test_all_combinations_canonical_order(self):
        # 退行: ゲートの打ち切り・順序入替・ok 併記・failed/not_evaluated の取り違えで赤
        controls = {"ok": (_control(), None), "failed": (_control(passed=False), V1_F),
                    "ne": (_control("not_evaluated", None), V1_NE)}
        costs = {"ok": (_cost(), None), "failed": (_cost(passes=False), M3_F),
                 "ne": (_cost(0, False), M3_NE)}
        n = 0
        for sens_ok, (ck, (c, ccode)), (mk, (m, mcode)) in itertools.product(
                (True, False), controls.items(), costs.items()):
            with self.subTest(sens=sens_ok, control=ck, cost=mk):
                want = [x for x in ((None if sens_ok else SENS_F), ccode, mcode)
                        if x is not None] or [OK]
                got = stage2_gate_codes(sensitivity=_sens(sens_ok), control=c,
                                        cost=m)
                self.assertIsInstance(got, tuple)
                self.assertEqual(got, tuple(want))
                self.assertEqual(validate_stage2_gate_codes(list(got)), want)
                n += 1
        self.assertEqual(n, 18)

    def test_invalid_inputs_raise(self):
        # 退行: 判定関数以外の入力・不整合な戻り値を黙って合否へ変換すると赤
        bad = [
            dict(sensitivity=G1Check("other", True, "", "")),
            dict(sensitivity=G1Check("stage2_parameter_sensitivity_pm20",
                                     True, "", "", kind="diagnostic")),
            dict(sensitivity=_sens(None)),
            dict(sensitivity="ok"),
            dict(control=_control(iterations=10)),
            dict(control=_control("evaluated", None)),
            dict(control=_control("not_evaluated", False)),
            dict(control=_control("not_evaluated", None, valid=5)),
            dict(control=_control("evaluated", True, valid=0)),
            dict(control=_control("weird", None)),
            dict(control=None),
            dict(cost=_cost(0, True)),
            dict(cost=_cost(passes=1)),
            dict(cost=CandidateCostEvaluation("k", {}, True, None)),
            dict(cost=None),
        ]
        for over in bad:
            kw = dict(sensitivity=_sens(True), control=CONTROL_PASS,
                      cost=_cost())
            kw.update(over)
            with self.subTest(over=list(over)), self.assertRaises(ValueError):
                stage2_gate_codes(**kw)


# ---------------------------------------------------------------- 結果型

class ResultTypeTest(unittest.TestCase):
    def test_only_field_is_gate_codes(self):
        # 退行: 結果に数値・ControlReport・トレード等の欄を足すと赤 (情報遮断)
        self.assertEqual([f.name for f in dataclasses.fields(Stage2GateResult)],
                         ["gate_codes"])
        r, _ = _run()
        self.assertEqual(vars(r), {"gate_codes": (OK,)})
        with self.assertRaises(dataclasses.FrozenInstanceError):
            r.gate_codes = (SENS_F,)

    def test_post_init_uses_ledger_validation(self):
        # 退行: __post_init__ の台帳検証が外れ、不正コード列の結果が作れると赤
        for codes in [(), (OK, SENS_F), ("unknown",), (M3_F, SENS_F),
                      (V1_F, V1_NE), (SENS_F, SENS_F), [OK], "stage2_gate_ok"]:
            with self.subTest(codes=codes), self.assertRaises(ValueError):
                Stage2GateResult(codes)
        self.assertEqual(Stage2GateResult((SENS_F, M3_NE)).gate_codes,
                         (SENS_F, M3_NE))


# ---------------------------------------------------------------- M3 境界

class M3BoundaryTest(unittest.TestCase):
    """既存 evaluate_candidate_costs の境界 (PF>=1.10 かつ 期待値>0) を実物で確認する。

    再価格付けだけを恒等写像に差し替え、M3 の純損益を入力どおりにする。
    """

    def _codes(self, nets):
        trades = [_trade(TRAIN[0], "AAAA", "1000", "1000") for _ in nets]
        trades = [dataclasses.replace(t, net_pnl=Decimal(n))
                  for t, n in zip(trades, nets)]
        metas = [M3TradeMeta(Decimal("0"))] * len(trades)
        with mock.patch.object(cost_stress, "reprice_trade",
                               side_effect=lambda t, m, model, cfg: t):
            cost = evaluate_candidate_costs("k", trades, metas, COST)
        return stage2_gate_codes(sensitivity=_sens(True), control=CONTROL_PASS,
                                 cost=cost)

    def test_pf_exactly_1_10_passes(self):
        # 退行: 境界 PF=1.10 を不合格にする (> に変わる) と赤
        self.assertEqual(self._codes(["110", "-100"]), (OK,))

    def test_pf_just_below_fails(self):
        # 退行: PF<1.10 を通すと赤
        self.assertEqual(self._codes(["109.99", "-100"]), (M3_F,))

    def test_zero_expectancy_fails(self):
        # 退行: 期待値0 (PF 未定義/1.0) を合格または not_evaluated にすると赤
        self.assertEqual(self._codes(["0", "0"]), (M3_F,))
        self.assertEqual(self._codes(["100", "-100"]), (M3_F,))

    def test_zero_trades_not_evaluated(self):
        # 退行: 0件を failed や合格に倒すと赤
        self.assertEqual(self._codes([]), (M3_NE,))


# ---------------------------------------------------------------- 感度

class SensitivityCoverageTest(unittest.TestCase):
    def _codes(self, sensitivity):
        check = evaluate_stage2_sensitivity(sensitivity,
                                            sensitivity_base=CENTER)
        return stage2_gate_codes(sensitivity=check, control=CONTROL_PASS,
                                 cost=_cost())

    def test_full_set_passes(self):
        # 退行: 正しい27変種の全合格を failed にすると赤
        full = [(p, _lm()) for p in sensitivity_variants(CENTER)]
        self.assertEqual(len(full), 27)
        self.assertEqual(self._codes(full), (OK,))

    def test_missing_duplicate_extra_empty_fail(self):
        # 退行: 既存判定の過不足・重複・未入力の検査が素通りすると赤
        full = [(p, _lm()) for p in sensitivity_variants(CENTER)]
        extra = (OrbParams(range_minutes=30), _lm())
        cases = {"missing": full[:-1], "duplicate": full + [full[0]],
                 "dup_replacing": full[:-1] + [full[0]],
                 "extra": full + [extra], "empty": [], "none": None}
        for name, s in cases.items():
            with self.subTest(case=name):
                self.assertEqual(self._codes(s), (SENS_F,))

    def test_threshold_boundaries(self):
        # 退行: 既存閾値 (純益>0 かつ PF>=1.10) が L2 側で変わると赤
        base = [(p, _lm()) for p in sensitivity_variants(CENTER)]
        for (net, pf), want in [(("1", "1.10"), (OK,)),
                                (("1", "1.0999"), (SENS_F,)),
                                (("0", "1.5"), (SENS_F,)),
                                (("1", None), (SENS_F,))]:
            s = base[:-1] + [(base[-1][0], _lm(net, pf))]
            with self.subTest(net=net, pf=pf):
                self.assertEqual(self._codes(s), want)

    def test_truncated_run_sensitivity_fails_in_pipeline(self):
        # 退行: 本体経路で run_stage2_sensitivity の結果が欠けても合格になると赤
        real = g1_runner.run_stage2_sensitivity

        def short(*a, **k):
            return real(*a, **k)[:-1]
        with mock.patch.object(sp13, "run_stage2_sensitivity",
                               side_effect=short):
            r, _ = _run()
        self.assertEqual(r.gate_codes, (SENS_F,))

    def test_one_variant_losing_fails_in_pipeline(self):
        # 退行: 中心以外の変種の不合格を本体が見落とすと赤
        bad = sensitivity_variants(CENTER)[0]
        self.assertNotEqual(bad, CENTER)
        lose = (_trade(TRAIN[0], CA, "1000", "900"),)
        r, _ = _run(FakeReplay(per_params={bad: lose}))
        self.assertEqual(r.gate_codes, (SENS_F,))


# ------------------------------------------------------- SP-16 P3 (NATR/IMP-1)

class Sp16P3GateTest(unittest.TestCase):
    def test_natr_pipeline_runs_81_variants_with_theta_engines(self):
        # 退行: NATR 有効時に27変種のまま判定する／θ を差し替えない／中心 engine の θ が感度へ混ざると赤
        engine = EngineConfig(apply_natr_filter=True,
                              natr_theta=Decimal("0.010"))
        r, fake = _run(engine_cfg=engine)
        self.assertEqual(r.gate_codes, (OK,))
        self.assertEqual(len(fake.calls), 1 + 81)
        self.assertIs(fake.calls[0]["kw"]["engine_cfg"], engine)
        thetas = [c["kw"]["engine_cfg"].natr_theta for c in fake.calls[1:]]
        self.assertEqual(set(thetas), {Decimal("0.0080"), Decimal("0.010"),
                                       Decimal("0.0120")})
        for c in fake.calls[1:]:
            ec = c["kw"]["engine_cfg"]
            self.assertTrue(ec.apply_natr_filter)
            self.assertIsNot(ec, engine)
        keys = {(c["orb_params"], c["kw"]["engine_cfg"].natr_theta)
                for c in fake.calls[1:]}
        self.assertEqual(len(keys), 81)

    def test_natr_one_theta_variant_losing_fails(self):
        # 退行: θ 付き変種の不合格を sp13 が見落とす (theta_base を渡さない等) と赤
        engine = EngineConfig(apply_natr_filter=True,
                              natr_theta=Decimal("0.010"))
        bad_params = sensitivity_variants(CENTER)[0]
        lose = (_trade(TRAIN[0], CA, "1000", "900"),)
        r, _ = _run(FakeReplay(per_params={bad_params: lose}),
                    engine_cfg=engine)
        self.assertEqual(r.gate_codes, (SENS_F,))

    def test_imp1_rejected_before_replay(self):
        # 退行: IMP-1 有効を感度未定義のまま通し、誤った感度で合格になると赤
        engine = EngineConfig(apply_imp1_filter=True)
        fake = FakeReplay()
        with self.assertRaises(ValueError):
            _run(fake, engine_cfg=engine)
        self.assertEqual(fake.calls, [])


# ---------------------------------------------------------------- V-1

class ControlGateTest(unittest.TestCase):
    def test_real_control_no_trades_not_evaluated(self):
        # 退行: トレード0件の V-1 (run_control_test の not_evaluated) を failed にすると赤
        rep = v1_control.run_control_test(_days()[:18], (), CENTER)
        self.assertEqual(rep.status, "not_evaluated")
        self.assertEqual(stage2_gate_codes(sensitivity=_sens(True),
                                           control=rep, cost=_cost()),
                         (V1_NE,))

    def test_real_control_no_valid_iterations_not_evaluated(self):
        # 退行: 対照分布なし (有効反復0) を failed/合格にすると赤
        # 合成日は OR 窓 (15分) のバーが無く置換候補が作れない
        rep = v1_control.run_control_test(_days()[:18], CENTER_TRADES, CENTER)
        self.assertEqual((rep.status, rep.iterations_valid), ("not_evaluated", 0))
        self.assertEqual(stage2_gate_codes(sensitivity=_sens(True),
                                           control=rep, cost=_cost()),
                         (V1_NE,))

    def test_pipeline_failed_and_not_evaluated(self):
        # 退行: V-1 の failed / not_evaluated が本体のコードに反映されないと赤
        r, _ = _run(control=_control(passed=False))
        self.assertEqual(r.gate_codes, (V1_F,))
        r, _ = _run(control=_control("not_evaluated", None))
        self.assertEqual(r.gate_codes, (V1_NE,))

    def test_no_trades_pipeline_with_real_control(self):
        # 退行: 0件時に3ゲートのどれかを打ち切る・合格扱いすると赤 (V-1 は実物)
        r, _ = _run(FakeReplay(center=(), variant=()), control=None)
        self.assertEqual(r.gate_codes, (SENS_F, V1_NE, M3_NE))

    def test_control_called_with_defaults_and_center_trades(self):
        # 退行: V-1 に感度変種のトレード・OOS 日を渡す、iterations/seed を
        # 上書きする、または母集合ラッパーを経由せず run_control_test を
        # 直接呼ぶと赤
        spy = mock.Mock(wraps=ucap2_v1_control.run_control_test_within_mother)
        with mock.patch.object(sp13, "run_control_test_within_mother", spy):
            _run(control=None)
        self.assertEqual(spy.call_count, 1)
        args, kwargs = spy.call_args
        self.assertEqual(list(kwargs), ["selections_by_date"])
        self.assertEqual(len(args), 3)
        self.assertEqual([d.trading_date for d in args[0]], IS_DATES)
        self.assertEqual(tuple(args[1]), CENTER_TRADES)
        self.assertIs(args[2], CENTER)
        self.assertFalse(hasattr(sp13, "run_control_test"))

    def test_ast_v1_only_via_mother_wrapper(self):
        # 退行: sp13 が run_control_test を import／参照して直接呼ぶ、または
        # ラッパーへ iterations/seed 等を渡すと赤 (UCAP-2 母集合統一の迂回防止)
        calls = []
        for node in ast.walk(SRC_TREE):
            if isinstance(node, ast.alias):
                self.assertNotEqual(node.name, "run_control_test")
            elif isinstance(node, ast.Name):
                self.assertNotEqual(node.id, "run_control_test")
            elif isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "run_control_test")
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                    and node.func.id == "run_control_test_within_mother"):
                calls.append(node)
        self.assertEqual(len(calls), 1)
        self.assertEqual(len(calls[0].args), 3)
        self.assertEqual([k.arg for k in calls[0].keywords],
                         ["selections_by_date"])

    def test_selections_passed_are_replay_diagnostics_selections(self):
        # 退行: selections_by_date を通常リプレイの subuniverse_diagnostics 以外
        # (呼び出し側での再計算・感度変種のリプレイ結果等) から作ると赤
        diags = {}

        class TaggingReplay(FakeReplay):
            def __call__(self, days, **kw):
                r = super().__call__(days, **kw)
                if len(self.calls) == 1:   # 最初の1回 = 通常リプレイ (中心)
                    diags["center"] = r.subuniverse_diagnostics
                return r
        spy = mock.Mock(wraps=ucap2_v1_control.run_control_test_within_mother)
        with mock.patch.object(sp13, "run_control_test_within_mother", spy):
            r, _ = _run(TaggingReplay(), control=None)
        self.assertEqual(r.gate_codes, (V1_NE,))
        self.assertEqual(spy.call_count, 1)
        got = spy.call_args.kwargs["selections_by_date"]
        center = diags["center"]
        self.assertEqual(len(center), len(IS_DATES))
        self.assertEqual(list(got), IS_DATES)
        for diag in center:
            # 再計算した等値オブジェクトではなく、診断の selection そのもの
            self.assertIs(got[diag.trading_date], diag.selection)
        # 合成日では両銘柄が母集合 (new_codes) に入る (フィクスチャの前提確認)
        for sel in got.values():
            self.assertEqual(sel.new_codes, (CA, CB))

    def test_bad_diagnostics_raise_before_control(self):
        # 退行: diagnostics の空・日付欠落・余分・重複・型違いを黙って通す、
        # 呼び出し側で selection を再計算して補う、または検証前に V-1 を呼ぶと赤
        def mutate(fn):
            class BadReplay(FakeReplay):
                def __call__(self, days, **kw):
                    r = super().__call__(days, **kw)
                    return dataclasses.replace(
                        r, subuniverse_diagnostics=tuple(
                            fn(list(r.subuniverse_diagnostics))))
            return BadReplay()

        extra_date = OOS[0]
        cases = {
            "empty": lambda ds: [],
            "missing_one": lambda ds: ds[:-1],
            "extra_date": lambda ds: ds + [dataclasses.replace(
                ds[0], trading_date=extra_date)],
            "duplicate": lambda ds: ds + [ds[0]],
            "shifted": lambda ds: [dataclasses.replace(
                ds[0], trading_date=extra_date)] + ds[1:],
            "not_selection": lambda ds: [dataclasses.replace(
                ds[0], selection=(CA, CB))] + ds[1:],
        }
        for name, fn in cases.items():
            spy = mock.Mock(
                wraps=ucap2_v1_control.run_control_test_within_mother)
            inner = mock.Mock(wraps=v1_control.run_control_test)
            with self.subTest(case=name), \
                    mock.patch.object(sp13, "run_control_test_within_mother",
                                      spy), \
                    mock.patch.object(ucap2_v1_control, "run_control_test",
                                      inner), \
                    self.assertRaises(ValueError):
                _run(mutate(fn), control=None)
            self.assertEqual(spy.call_count, 0, name)
            self.assertEqual(inner.call_count, 0, name)

    def test_no_iteration_or_seed_override_in_public_api(self):
        # 退行: 本体に M/seed/閾値/既定値の上書き口を足すと赤
        sig = inspect.signature(evaluate_stage2_gates)
        self.assertEqual(list(sig.parameters),
                         ["days", "orb_params", "cost_cfg", "math_cfg",
                          "locked", "engine_cfg"])
        for name, p in sig.parameters.items():
            self.assertIs(p.default, inspect.Parameter.empty, name)
            if name != "days":
                self.assertIs(p.kind, inspect.Parameter.KEYWORD_ONLY, name)
        sig = inspect.signature(m3_metas_from_replay)
        self.assertIs(sig.parameters["engine_cfg"].default,
                      inspect.Parameter.empty)


# ---------------------------------------------------------------- IS全域の範囲

class IsRangeTest(unittest.TestCase):
    def test_replays_is_only_once_plus_sensitivity(self):
        # 退行: OOS 日への接触・Train/Validation の別リプレイ・呼び出し回数の変化で赤
        sens_spy = mock.Mock(wraps=g1_runner.run_stage2_sensitivity)
        engine = EngineConfig()
        with mock.patch.object(sp13, "run_stage2_sensitivity", sens_spy):
            r, fake = _run(engine_cfg=engine)
        self.assertEqual(r.gate_codes, (OK,))
        variants = sensitivity_variants(CENTER)
        self.assertEqual(len(fake.calls), 1 + len(variants))
        self.assertEqual(len(fake.calls), 28)
        self.assertEqual(sens_spy.call_count, 1)
        self.assertEqual(fake.calls[0]["orb_params"], CENTER)
        self.assertEqual([c["orb_params"] for c in fake.calls[1:]], variants)
        self.assertIn(CENTER, variants)  # 中心の重複リプレイを許容
        for c in fake.calls:
            self.assertEqual(c["dates"], IS_DATES)  # 昇順の連続1本・OOS なし
            self.assertIs(c["cost_cfg"], COST)
            self.assertIs(c["math_cfg"], MATH)
            self.assertIs(c["locked"], LOCKED)
            self.assertIs(c["kw"]["engine_cfg"], engine)

    def test_trap_really_fires(self):
        # 退行: 仕掛けが無効化されると他テストの「OOS 非接触」が空振りになるため赤
        with self.assertRaises(OosTouched):
            _oos_day(OOS[0]).bars_by_code.get("AAAA")

    def test_m3_receives_center_trades_and_is_days(self):
        # 退行: M3 に感度変種のトレードや OOS を含む日を渡すと赤
        spy = mock.Mock(wraps=evaluate_candidate_costs)
        with mock.patch.object(sp13, "evaluate_candidate_costs", spy):
            _run()
        self.assertEqual(spy.call_count, 1)
        args, _ = spy.call_args
        self.assertEqual(tuple(args[1]), CENTER_TRADES)
        self.assertEqual(len(args[2]), len(CENTER_TRADES))
        self.assertIs(args[3], COST)

    def test_engine_cfg_none_passthrough(self):
        # 退行: engine_cfg=None を既定値の別オブジェクトへ差し替えて渡すと赤
        r, fake = _run(engine_cfg=None)
        self.assertEqual(r.gate_codes, (OK,))
        self.assertTrue(all("engine_cfg" not in c["kw"] for c in fake.calls))


# ---------------------------------------------------------------- 事前拒否

class PreRejectTest(unittest.TestCase):
    def test_cost_multiplier_not_one_rejected_before_replay(self):
        # 退行: 倍率≠1 をリプレイ後に拒否・素通し・値を文言へ出すと赤
        spy = mock.Mock(wraps=ucap2_v1_control.run_control_test_within_mother)
        for mult in (Decimal("1.37"), Decimal("2")):
            fake = FakeReplay()
            with self.subTest(mult=mult), \
                    mock.patch.object(sp13, "run_control_test_within_mother",
                                      spy), \
                    self.assertRaises(ValueError) as cm:
                _run(fake, control=None,
                     cost_cfg=CostConfig(cost_multiplier=mult))
            self.assertEqual(fake.calls, [])
            self.assertNotIn("1.37", str(cm.exception))
            self.assertNotIn("Decimal", str(cm.exception))
        self.assertEqual(spy.call_count, 0)

    def test_invalid_days_rejected_before_replay(self):
        # 退行: sp6/sp11 と同じ日付条件 (空・datetime・重複・降順) の検証が外れると赤
        days = _days()
        dt = datetime(2025, 1, 1, tzinfo=JST)
        cases = {
            "empty": [], "tuple_empty": (), "str": "abc",
            "unsorted": [days[1], days[0]] + days[2:],
            "duplicate": [days[0]] + days,
            "datetime": [dataclasses.replace(days[0], trading_date=dt)]
            + days[1:],
            "not_dayinput": [object()] + days[1:],
        }
        for name, d in cases.items():
            fake = FakeReplay()
            with self.subTest(case=name), self.assertRaises(ValueError):
                _run(fake, days=d)
            self.assertEqual(fake.calls, [])

    def test_exceptions_propagate_unwrapped(self):
        # 退行: リプレイ・V-1 の例外を包む／握りつぶして不合格コードにすると赤
        boom = RuntimeError("boom")
        with self.assertRaises(RuntimeError) as cm:
            _run(FakeReplay(raise_exc=boom))
        self.assertIs(cm.exception, boom)
        boom2 = KeyError("v1")
        with mock.patch.object(g1_runner, "run_historical_replay",
                               FakeReplay()), \
                mock.patch.object(sp13, "run_control_test_within_mother",
                                  side_effect=boom2), \
                self.assertRaises(KeyError) as cm2:
            evaluate_stage2_gates(_days(), orb_params=CENTER, cost_cfg=COST,
                                  math_cfg=MATH, locked=LOCKED,
                                  engine_cfg=None)
        self.assertIs(cm2.exception, boom2)


# ---------------------------------------------------------------- 決定論・台帳

class DeterminismAndLedgerTest(unittest.TestCase):
    def test_same_input_same_codes(self):
        # 退行: 非決定的な要素 (seed 未固定等) が入ると赤 (V-1 は実物)
        a, _ = _run(control=None)
        b, _ = _run(control=None)
        self.assertEqual(a, b)
        self.assertEqual(a.gate_codes, (V1_NE,))

    def test_does_not_touch_ledger_at_runtime(self):
        # 退行: 本体が台帳を開く・読む・書くと赤
        trip = mock.Mock(side_effect=AssertionError("ledger touched"))
        with mock.patch.object(TrialLedger, "__init__", trip), \
                mock.patch.object(TrialLedger, "record", trip), \
                mock.patch.object(TrialLedger, "transaction", trip), \
                mock.patch.object(TrialLedger, "trial_states", trip):
            r, _ = _run()
        self.assertEqual(r.gate_codes, (OK,))
        trip.assert_not_called()

    def test_ast_ledger_imports_only_validation(self):
        # 退行: sp13 が台帳クラス・記録関数を import / 参照すると赤
        for node in ast.walk(SRC_TREE):
            if isinstance(node, ast.ImportFrom) and node.module == "trial_ledger":
                self.assertEqual(
                    sorted(a.name for a in node.names),
                    ["STAGE2_GATE_FAILURE_CODES", "STAGE2_GATE_OK",
                     "validate_stage2_gate_codes"])
        names = {n.id for n in ast.walk(SRC_TREE) if isinstance(n, ast.Name)}
        attrs = {n.attr for n in ast.walk(SRC_TREE)
                 if isinstance(n, ast.Attribute)}
        for banned in ("TrialLedger", "open", "print", "logging", "record",
                       "transaction", "write_text", "write"):
            self.assertNotIn(banned, names | attrs, banned)
        for node in ast.walk(SRC_TREE):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                mods = ([a.name for a in node.names]
                        if isinstance(node, ast.Import) else [node.module])
                for m in mods:
                    self.assertNotIn(m, ("logging", "json", "os", "pathlib"))

    def test_ast_no_run_stage2_reference(self):
        # 退行: sp13 が素の run_stage2 を参照すると赤 (SP-10 の AST 固定と整合)
        for node in ast.walk(SRC_TREE):
            if isinstance(node, ast.Name):
                self.assertNotEqual(node.id, "run_stage2")
            elif isinstance(node, ast.Attribute):
                self.assertNotEqual(node.attr, "run_stage2")
            elif isinstance(node, ast.alias):
                self.assertNotEqual(node.name, "run_stage2")

    def test_traceable_by_sp10_evaluator_closure(self):
        # 退行: L3 で evaluator_hash の閉包に入れられない import 形式にすると赤
        from daytrade_bot import sp10_stage2_gate as sp10
        files = sp10._import_closure(SRC_PKG, "sp13_stage2_gate")
        self.assertIn("daytrade_bot/sp13_stage2_gate.py", files)
        self.assertNotIn("daytrade_bot/sp10_stage2_gate.py", files)


# ---------------------------------------------------------------- M3 メタ

class M3MetaTest(unittest.TestCase):
    D = TRAIN[0]

    def _day(self, bars, topix=frozenset(), code="AAAA"):
        return DayInput(trading_date=self.D, bars_by_code={code: bars},
                        prev_closes={}, topix500_codes=frozenset(topix))

    def _meta(self, day, trade=None, engine_cfg=None):
        trade = trade or _trade(self.D, "AAAA", "1000", "1010", minute=5)
        return m3_metas_from_replay({self.D: day}, [trade],
                                    engine_cfg=engine_cfg)[0]

    def test_skips_missing_bars_and_uses_last_before_entry(self):
        # 退行: 欠落分を0埋め・直前分固定・entry 以後のバーを使うと赤
        bars = (_bars(self.D, [0, 1], high="1100", low="900")
                + _bars(self.D, [3], high="1002", low="998")   # 09:02/09:04 欠落
                + _bars(self.D, [5, 6], high="2000", low="500"))  # entry 以後
        self.assertEqual(self._meta(self._day(bars)).signal_bar_range_bps,
                         Decimal("40"))

    def test_unsorted_bars_and_other_code_ignored(self):
        # 退行: バーの並び順に依存する・他銘柄のバーを使うと赤
        bars = (_bars(self.D, [3], high="1002", low="998")
                + _bars(self.D, [1], high="1100", low="900"))
        day = DayInput(trading_date=self.D,
                       bars_by_code={"AAAA": bars,
                                     "ZZZZ": _bars(self.D, [4], high="1500")},
                       prev_closes={})
        self.assertEqual(self._meta(day).signal_bar_range_bps, Decimal("40"))

    def test_close_is_denominator(self):
        # 退行: 分母を open/high/low/entry_ref に変えると赤
        bars = _bars(self.D, [4], open_="950", high="1010", low="940",
                     close="1000")
        # (1010-940)/1000*1e4 = 700 (open 分母なら 736.8...、entry_ref 1000 と区別
        # するため entry_ref を 1200 にする)
        t = _trade(self.D, "AAAA", "1200", "1210", minute=5)
        self.assertEqual(self._meta(self._day(bars), t).signal_bar_range_bps,
                         Decimal("700"))

    def test_topix500_flag(self):
        # 退行: TOPIX500 の判定条件 (apply_topix500_ticks かつ構成銘柄) が崩れると赤
        bars = _bars(self.D, [4])
        on, off = EngineConfig(apply_topix500_ticks=True), EngineConfig()
        cases = [(on, {"AAAA"}, True), (on, {"BBBB"}, False),
                 (off, {"AAAA"}, False), (None, {"AAAA"}, False)]
        for cfg, topix, want in cases:
            with self.subTest(cfg=cfg, topix=topix):
                m = self._meta(self._day(bars, topix), engine_cfg=cfg)
                self.assertIs(m.is_topix500, want)

    def test_missing_signal_bar_raises(self):
        # 退行: シグナルバー欠落を 0bps 等で埋めて棄却コードへ偽装すると赤
        cases = {"only_after": self._day(_bars(self.D, [5, 6])),
                 "no_code": self._day(_bars(self.D, [1]), code="BBBB"),
                 "other_date": self._day(_bars(TRAIN[1], [1]))}
        for name, day in cases.items():
            with self.subTest(case=name), self.assertRaises(ValueError):
                self._meta(day)
        with self.assertRaises(ValueError):  # その日の DayInput が無い
            m3_metas_from_replay({}, [_trade(self.D, "AAAA", "1", "2")],
                                 engine_cfg=None)

    def test_order_and_length_match_trades(self):
        # 退行: メタの並び・件数がトレード列とずれると赤
        day = DayInput(trading_date=self.D,
                       bars_by_code={"AAAA": _bars(self.D, [4], high="1001",
                                                   low="999"),
                                     "BBBB": _bars(self.D, [4], high="1003",
                                                   low="997")},
                       prev_closes={})
        trades = [_trade(self.D, c, "1000", "1001", minute=5)
                  for c in ("BBBB", "AAAA", "BBBB")]
        metas = m3_metas_from_replay({self.D: day}, trades, engine_cfg=None)
        self.assertEqual([m.signal_bar_range_bps for m in metas],
                         [Decimal("60"), Decimal("20"), Decimal("60")])
        self.assertTrue(all(isinstance(m, M3TradeMeta) for m in metas))


if __name__ == "__main__":
    unittest.main()
