"""SP-6 Stage 1.5 futility (Loop A / Loop B) の単体テスト。合成データ・一時台帳のみ。

各テストは「どの退行で赤になるか」をコメントに明記する。
裁定 (d) のテスト一覧との対応はクラス docstring に書く (8 は TestLoopB)。
"""
import ast
import dataclasses
import inspect
import itertools
import json
import random as _stdlib_random
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.g1_runner import cost2x_config, run_stage2  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    AmbiguityFlag, DayInput, EngineConfig, ExitReason, G1MathConfig,
    LockedSizingParams, ReplayTrade,
)
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot import sp3_stationary_bootstrap as sp3  # noqa: E402
from daytrade_bot import sp6_futility as sp6  # noqa: E402
from daytrade_bot.sp6_futility import (  # noqa: E402
    DECISION_CONTINUE_TO_STAGE2, DECISION_REJECT, FutilityJudgement,
    REASON_COST2X_NET_UPPER95_NONPOSITIVE, REASON_N_BELOW_MIN,
    REASON_PF_UPPER95_BELOW_MIN, REASON_PF_UPPER95_UNDEFINED,
    judge_futility, record_futility_judgement, require_futility_cleared,
    run_futility_from_days,
)
from daytrade_bot.trial_ledger import (  # noqa: E402
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_1, STAGE_2, STAGE_3,
    STAGE_FUTILITY, TrialLedger,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("1000000")
B = sp3.DEFAULT_ITERATIONS
INF = Decimal("Infinity")
SP6_PATH = ROOT / "src" / "daytrade_bot" / "sp6_futility.py"

D = "a" * 64
AUX = "b" * 64
ROLLS = "c" * 64
E = "eval-1"

_SEQ = itertools.count()


def _trade(d: date, net, entry=1000, qty=100):
    # entry_time をマイクロ秒ずらし、同値トレードを「別トレード」にする
    k = next(_SEQ)
    t0 = datetime(d.year, d.month, d.day, 9, 0, tzinfo=JST) + timedelta(microseconds=k)
    net = Decimal(str(net))
    exit_ = Decimal(str(entry)) + Decimal(int(net / qty))
    return ReplayTrade(
        code="AAAA", trading_date=d, qty=qty,
        entry_time=t0, exit_time=t0 + timedelta(hours=6),
        entry_ref=Decimal(str(entry)), exit_ref=exit_,
        entry_exec_price=Decimal(str(entry)), exit_exec_price=exit_,
        net_pnl=net, exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE,
    )


def _months(n=12, y=2025, m=1):
    out = []
    for k in range(n):
        dy, mm = divmod((m - 1) + k, 12)
        out.append((y + dy, mm + 1))
    return out


def _days_for(months, per_month=1):
    days = []
    for y, m in months:
        d, got = date(y, m, 1), 0
        while got < per_month:
            if d.weekday() < 5:
                days.append(d)
                got += 1
            d += timedelta(days=1)
    return days


def _days12():
    return _days_for(_months(12))


def _case(spec, filler=0):
    """spec: {日位置: (通常 net 列, コスト2倍 net 列)}。filler は日11の損益0の通常トレード数。"""
    days = _days12()
    trades, c2 = [], []
    for i, (nets, nets2) in spec.items():
        trades += [_trade(days[i], x) for x in nets]
        c2 += [_trade(days[i], x) for x in nets2]
    trades += [_trade(days[11], 0) for _ in range(filler)]
    return days, trades, c2


def _uniform(net, net2, per_day=20):
    """12日 x per_day 件、全トレード同じ net / コスト2倍 net2。"""
    days = _days12()
    trades = [_trade(d, net) for d in days for _ in range(per_day)]
    c2 = [_trade(d, net2) for d in days for _ in range(per_day)]
    return days, trades, c2


class _AlwaysJumpRandom:
    """random() は常に 0.0 (=毎ステップ新規開始へジャンプ)、randrange は台本どおり。

    これで各リサンプルの日位置列を完全に指定できる。過不足消費を検出する。
    """

    def __init__(self, picks, n):
        self._picks = iter(picks)
        self.n = n
        self.randrange_calls = 0
        self.random_calls = 0

    def randrange(self, *args):
        if args != (self.n,):
            raise AssertionError(f"unexpected randrange args {args!r}")
        self.randrange_calls += 1
        try:
            return next(self._picks)
        except StopIteration:
            raise AssertionError("randrange called more than scripted") from None

    def random(self):
        self.random_calls += 1
        return 0.0


def _no_bootstrap_factory(*args, **kwargs):
    raise AssertionError("bootstrap must not run")


class ScriptedCase(unittest.TestCase):
    def run_scripted(self, n, day_choices, call):
        """各リサンプルを「day_choices[r] の日を n 回」に固定して call() を実行する。"""
        self.assertEqual(len(day_choices), B)
        picks = [d for d in day_choices for _ in range(n)]
        created = []

        def factory(*args, **kwargs):
            self.assertEqual(kwargs, {})
            self.assertEqual(args, (sp3.DEFAULT_SEED,))
            rng = _AlwaysJumpRandom(picks, n)
            created.append(rng)
            return rng

        with mock.patch.object(sp3, "random", SimpleNamespace(Random=factory)):
            out = call()
        self.assertEqual(len(created), 1)
        rng = created[0]
        self.assertEqual(rng.randrange_calls, B * n)
        self.assertEqual(rng.random_calls, B * (n - 1))
        self.assertIsNone(next(rng._picks, None))
        return out

    def judge_scripted(self, data, day_choices):
        days, trades, c2 = data
        return self.run_scripted(
            len(days), day_choices, lambda: judge_futility(days, trades, c2, CAP))


class TestRoundTripGate(unittest.TestCase):
    """(d)1: N=199 棄却 / N=200 で判定へ / N=0 棄却。"""

    def _data(self, n):
        days = _days12()
        trades = [_trade(days[i % 12], 100) for i in range(n)]
        c2 = [_trade(days[i % 12], 1) for i in range(300)]
        return days, trades, c2

    def test_n199_rejected_without_bootstrap(self):
        # 退行: 往復数条件の境界が <=199 以外にずれる、N をコスト2倍件数で数える、N<200 でもブートストラップを回す/統計値を出すと赤
        days, trades, c2 = self._data(199)
        with mock.patch.object(sp3, "random",
                               SimpleNamespace(Random=_no_bootstrap_factory)):
            j = judge_futility(days, trades, c2, CAP)
        self.assertEqual(j.decision, DECISION_REJECT)
        self.assertEqual(j.reasons, (REASON_N_BELOW_MIN,))
        self.assertEqual((j.round_trips, j.cost2x_round_trips), (199, 300))
        self.assertFalse(j.stage2_full_is_evaluation_required)
        for v in (j.profit_factor_upper95, j.profit_factor_undefined_resamples,
                  j.profit_factor_infinite_resamples, j.cost2x_net_pnl_upper95):
            self.assertIsNone(v)

    def test_n200_proceeds_to_bootstrap(self):
        # 退行: N=200 を往復数条件で棄却する (境界 <200 を <=200 にする) と赤
        days, trades, c2 = self._data(200)
        j = judge_futility(days, trades, c2, CAP)
        self.assertEqual(j.round_trips, 200)
        self.assertEqual(j.decision, DECISION_CONTINUE_TO_STAGE2)
        self.assertEqual(j.reasons, ())
        self.assertEqual(j.profit_factor_upper95, INF)
        self.assertEqual(j.cost2x_net_pnl_upper95, Decimal("300.000000"))

    def test_n0_rejected_without_exception(self):
        # 退行: トレード0件で例外にする、または棄却以外を返すと赤
        days = _days12()
        with mock.patch.object(sp3, "random",
                               SimpleNamespace(Random=_no_bootstrap_factory)):
            j = judge_futility(days, [], [], CAP)
        self.assertEqual((j.decision, j.reasons), (DECISION_REJECT, (REASON_N_BELOW_MIN,)))
        self.assertEqual(j.return_series, (Decimal("0.000000"),) * 12)


def _pf_data(day0_normal):
    # 日0: 可変 PF、日1: PF 0.01。コスト2倍は両日 +50 (再標本総和 600)。N>=200 は日11の損益0で埋める
    return _case({0: (day0_normal, [50]), 1: ([1, -100], [50])}, filler=198)


class TestPfBoundary(ScriptedCase):
    """(d)2: PF 上限ちょうど 1.25 で継続、1.249999 で棄却 (偽乱数で上限値を固定)。"""

    def test_exactly_1_25_continues(self):
        # 退行: PF 条件を <=1.25 で棄却する、または同日トレードを丸ごと運ばない (日0の PF が 1.25 にならない) と赤
        j = self.judge_scripted(_pf_data([125, -100]), [1] * 1899 + [0] * 101)
        self.assertEqual(j.profit_factor_upper95, Decimal("1.250000"))
        self.assertEqual(j.decision, DECISION_CONTINUE_TO_STAGE2)
        self.assertEqual(j.reasons, ())
        self.assertTrue(j.stage2_full_is_evaluation_required)

    def test_1_249999_rejected(self):
        # 退行: PF の比較を丸め前の float や閾値1.2等で行い 1.249999 を通すと赤
        j = self.judge_scripted(_pf_data([1249999, -1000000]), [1] * 1899 + [0] * 101)
        self.assertEqual(j.profit_factor_upper95, Decimal("1.249999"))
        self.assertEqual(j.decision, DECISION_REJECT)
        self.assertEqual(j.reasons, (REASON_PF_UPPER95_BELOW_MIN,))
        self.assertEqual(j.cost2x_net_pnl_upper95, Decimal("600.000000"))

    def test_raw_1_2499996_rounds_to_1_25_and_continues(self):
        # 退行: PF を6桁丸め前の生値 (float 1.2499996) で比較して棄却する、または丸めを切り捨て/桁数違いにすると赤
        # 日0: 利益 12x12499996=149999952 / 損失 12x10000000=120000000 = 1.2499996 (順位1900)
        j = self.judge_scripted(_pf_data([12499996, -10000000]), [1] * 1899 + [0] * 101)
        self.assertEqual(str(j.profit_factor_upper95), "1.250000")
        self.assertEqual(j.decision, DECISION_CONTINUE_TO_STAGE2)
        self.assertEqual(j.reasons, ())
        self.assertEqual(j.cost2x_net_pnl_upper95, Decimal("600.000000"))


class TestQuantileIs95(ScriptedCase):
    """(d)6: 97.5%点なら継続・95%点なら棄却の構成で 95%点側になる。順位 1900 を両側から固定。"""

    def test_95_point_rejects_where_975_would_continue(self):
        # 退行: SP-3 の 97.5%点 (順位1950) や 95%超の順位を流用すると上限が 2.0 になり継続して赤
        j = self.judge_scripted(_pf_data([200, -100]), [1] * 1900 + [0] * 100)
        self.assertEqual(j.profit_factor_upper95, Decimal("0.010000"))
        self.assertEqual(j.decision, DECISION_REJECT)
        self.assertEqual(j.reasons, (REASON_PF_UPPER95_BELOW_MIN,))
        self.assertEqual(j.upper_quantile, Fraction(95, 100))

    def test_rank_not_below_1900(self):
        # 退行: 分位点を 95% 未満 (順位<=1899) にずらすと上限が 0.01 になり棄却されて赤
        j = self.judge_scripted(_pf_data([200, -100]), [1] * 1899 + [0] * 101)
        self.assertEqual(j.profit_factor_upper95, Decimal("2.000000"))
        self.assertEqual(j.decision, DECISION_CONTINUE_TO_STAGE2)


def _c2_data(day0_cost2x):
    # 両日とも通常 PF 3。コスト2倍は日0が可変、日1が -5 (再標本総和 -60)
    return _case({0: ([300, -100], day0_cost2x), 1: ([300, -100], [-5])}, filler=198)


class TestCost2xBoundary(ScriptedCase):
    """(d)3: コスト2倍上限ちょうど0で棄却、正で継続。"""

    def test_exactly_zero_rejected(self):
        # 退行: コスト2倍条件を <0 にする (0 を通す) と赤
        j = self.judge_scripted(_c2_data([10, -10]), [1] * 1899 + [0] * 101)
        self.assertEqual(j.cost2x_net_pnl_upper95, Decimal("0.000000"))
        self.assertEqual(j.profit_factor_upper95, Decimal("3.000000"))
        self.assertEqual(j.decision, DECISION_REJECT)
        self.assertEqual(j.reasons, (REASON_COST2X_NET_UPPER95_NONPOSITIVE,))

    def test_positive_continues(self):
        # 退行: 量を日次総和以外 (1往復平均・日次平均の別閾値等) にする、または正値を棄却すると赤
        j = self.judge_scripted(_c2_data([11, -10]), [1] * 1899 + [0] * 101)
        self.assertEqual(j.cost2x_net_pnl_upper95, Decimal("12.000000"))
        self.assertEqual(j.decision, DECISION_CONTINUE_TO_STAGE2)
        self.assertEqual(j.reasons, ())

    def test_cost2x_95_point_rejects_where_975_would_continue(self):
        # 退行: コスト2倍側の分位点を 97.5%点 (順位1950) や 95%超の順位にずらすと上限が +12 になり継続して赤
        # 再標本総和: 1900 x -60 (日1), 100 x +12 (日0)。順位1900 は -60、順位1901-2000 は +12
        j = self.judge_scripted(_c2_data([11, -10]), [1] * 1900 + [0] * 100)
        self.assertEqual(j.cost2x_net_pnl_upper95, Decimal("-60.000000"))
        self.assertEqual(j.profit_factor_upper95, Decimal("3.000000"))
        self.assertEqual(j.decision, DECISION_REJECT)
        self.assertEqual(j.reasons, (REASON_COST2X_NET_UPPER95_NONPOSITIVE,))

    def test_raw_positive_below_half_ulp_rounds_to_zero_and_rejected(self):
        # 退行: コスト2倍上限を6桁丸め前の生値 (float 約 +3.6e-7 > 0) で比較して継続する、または丸めを切り上げにすると赤
        # 日0 のコスト2倍は 3E-8 円の1件 (net_pnl は有限 Decimal なら受理)。順位1900 = 12 x 3E-8 ≒ 3.6E-7 -> 0.000000
        j = self.judge_scripted(_c2_data([Decimal("0.00000003")]), [1] * 1899 + [0] * 101)
        self.assertEqual(str(j.cost2x_net_pnl_upper95), "0.000000")
        self.assertEqual(j.profit_factor_upper95, Decimal("3.000000"))
        self.assertEqual(j.decision, DECISION_REJECT)
        self.assertEqual(j.reasons, (REASON_COST2X_NET_UPPER95_NONPOSITIVE,))


class TestPfSpecialCases(unittest.TestCase):
    """(d)4: 全勝 (+∞)・損失のみ・全損益0 (m=0)。"""

    def test_all_wins_not_rejected_by_pf_but_by_cost2x(self):
        # 退行: PF +∞ を PF 条件で棄却する、または +∞ のときコスト2倍条件を評価しないと赤
        j = judge_futility(*_uniform(100, -1), CAP)
        self.assertEqual(j.profit_factor_upper95, INF)
        self.assertEqual(j.profit_factor_infinite_resamples, B)
        self.assertEqual(j.profit_factor_undefined_resamples, 0)
        self.assertEqual(j.reasons, (REASON_COST2X_NET_UPPER95_NONPOSITIVE,))
        j2 = judge_futility(*_uniform(100, 1), CAP)
        self.assertEqual(j2.profit_factor_upper95, INF)
        self.assertEqual(j2.decision, DECISION_CONTINUE_TO_STAGE2)

    def test_losses_only_rejected(self):
        # 退行: 損失のみの PF を未定義/除外扱いにして PF 条件を外すと赤
        j = judge_futility(*_uniform(-100, 1), CAP)
        self.assertEqual(j.profit_factor_upper95, Decimal("0.000000"))
        self.assertEqual(j.reasons, (REASON_PF_UPPER95_BELOW_MIN,))

    def test_all_zero_pnl_undefined_rejected(self):
        # 退行: 母数 m=0 (全再標本 0/0) を継続扱いにする、または例外にすると赤
        j = judge_futility(*_uniform(0, 1), CAP)
        self.assertIsNone(j.profit_factor_upper95)
        self.assertEqual(j.profit_factor_undefined_resamples, B)
        self.assertEqual(j.decision, DECISION_REJECT)
        self.assertEqual(j.reasons, (REASON_PF_UPPER95_UNDEFINED,))


class TestLogicalOr(unittest.TestCase):
    """(d)5: 2条件は論理和で、理由は全列挙 (片方だけの棄却は (d)2-4 で固定済み)。"""

    def test_both_reasons_listed(self):
        # 退行: 最初に該当した条件で打ち切って理由を1つしか出さない、または論理積にすると赤
        j = judge_futility(*_uniform(-100, -1), CAP)
        self.assertEqual(j.reasons, (REASON_PF_UPPER95_BELOW_MIN,
                                     REASON_COST2X_NET_UPPER95_NONPOSITIVE))
        j2 = judge_futility(*_uniform(0, -1), CAP)
        self.assertEqual(j2.reasons, (REASON_PF_UPPER95_UNDEFINED,
                                      REASON_COST2X_NET_UPPER95_NONPOSITIVE))
        self.assertEqual({j.decision, j2.decision}, {DECISION_REJECT})


class TestInputValidation(unittest.TestCase):
    """(d)7: OOS 範囲外の注入・営業日列の不正・同一トレード重複を ValueError で拒否。"""

    def test_invalid_inputs_rejected_before_round_trip_gate(self):
        # 退行: いずれかの検証が欠ける、または N<200 の早期棄却が検証より先に走って不正入力を棄却結果として通すと赤
        days = _days12()
        good = [_trade(days[0], 100)]
        good2 = [_trade(days[0], 90)]
        t = _trade(days[1], 100)
        t2 = _trade(days[1], 90)
        gap = _months(13)
        del gap[6]
        cases = {
            "normal trade in month 13": (days, [_trade(date(2026, 1, 5), 100)], good2, CAP),
            "cost2x trade in month 13": (days, good, [_trade(date(2026, 1, 5), 90)], CAP),
            "normal trade off the day list": (days, [_trade(date(2025, 1, 20), 100)], good2, CAP),
            "cost2x trade before window": (days, good, [_trade(date(2024, 12, 2), 90)], CAP),
            "13 months": (_days_for(_months(13)), good, good2, CAP),
            "11 months": (_days_for(_months(11)), good, good2, CAP),
            "non-consecutive 12 months": (_days_for(gap), good, good2, CAP),
            "empty days": ([], good, good2, CAP),
            "duplicate day": ([days[0]] + days, good, good2, CAP),
            "descending": (list(reversed(days)), good, good2, CAP),
            "datetime day": ([datetime(2025, 1, 1)] + days[1:], [t], [t2], CAP),
            "same normal trade twice": (days, [t, t], good2, CAP),
            "equal normal trade copy": (days, [t, ReplayTrade(**t.__dict__)], good2, CAP),
            "same cost2x trade twice": (days, good, [t2, t2], CAP),
            "capital zero": (days, good, good2, Decimal("0")),
            "capital negative": (days, good, good2, Decimal("-1")),
            "capital NaN": (days, good, good2, Decimal("NaN")),
            "capital Inf": (days, good, good2, Decimal("Infinity")),
            "capital int": (days, good, good2, 1000000),
            "capital float": (days, good, good2, 1e6),
            "normal NaN pnl": (days, [ReplayTrade(**{**t.__dict__, "net_pnl": Decimal("NaN")})], good2, CAP),
            "cost2x qty 0": (days, good, [ReplayTrade(**{**t2.__dict__, "qty": 0})], CAP),
            "cost2x entry_ref 0": (days, good, [ReplayTrade(**{**t2.__dict__, "entry_ref": Decimal("0")})], CAP),
            "non ReplayTrade": (days, [object()], good2, CAP),
        }
        with mock.patch.object(sp3, "random",
                               SimpleNamespace(Random=_no_bootstrap_factory)):
            for name, (td, tr, c2, cap) in cases.items():
                with self.subTest(name), self.assertRaises(ValueError):
                    judge_futility(td, tr, c2, cap)

    def test_year_wrap_12_months_accepted(self):
        # 退行: 暦月の連続判定が年またぎ (12月->1月) を不連続と誤判定すると赤
        days = _days_for(_months(12, y=2025, m=10))
        j = judge_futility(days, [_trade(days[0], 100)], [], CAP)
        self.assertEqual(j.reasons, (REASON_N_BELOW_MIN,))
        self.assertEqual(j.days, 12)


class TestReturnSeries(unittest.TestCase):
    """(d)10 の return_series 規約: 通常コスト・全営業日・日次純損益/capital_c2・6桁偶数丸め。"""

    def test_daily_net_over_capital_6dp(self):
        # 退行: コスト2倍側やトレード日だけの系列にする、capital で割らない、丸めを偶数丸め以外にすると赤
        data = _case({0: ([125, -100], [-999999]), 1: ([1, -100], []),
                      2: ([1], []), 3: ([Decimal("0.5")], []),
                      4: ([Decimal("1.5")], [])})
        j = judge_futility(*data, CAP)
        expected = ["0.000025", "-0.000099", "0.000001", "0.000000", "0.000002"] + ["0.000000"] * 7
        self.assertEqual([str(x) for x in j.return_series], expected)


class TestSamePathAndConcentration(ScriptedCase):
    """(d)11: 同日トレードをまとめて運ぶ・通常とコスト2倍が同じ日経路・同日相関で上限が広がる。"""

    def test_normal_and_cost2x_share_one_path(self):
        # 退行: コスト2倍を別の乱数列/別の位置列で集計すると偽乱数の過不足消費か値の不一致で赤
        data = _case({0: ([300, -100], [10]), 1: ([100, -200], [-10])}, filler=198)
        j = self.judge_scripted(data, [1] * 101 + [0] * 1899)
        # 通常: 101 x PF0.5, 1899 x PF3 -> 順位1900 は 3。コスト2倍: 101 x -120, 1899 x +120
        self.assertEqual(j.profit_factor_upper95, Decimal("3.000000"))
        self.assertEqual(j.cost2x_net_pnl_upper95, Decimal("120.000000"))

    def test_same_day_concentration_widens_upper(self):
        # 退行: 日単位でなくトレード単位で再標本化 (同日集中を崩す) すると集中型と分散型の上限が並んで赤
        days = _days12()
        signs = "++-+--+-++--"
        conc, conc2, dec, dec2 = [], [], [], []
        for d, s in zip(days, signs):
            win = s == "+"
            conc += [_trade(d, 1000 if win else -1000) for _ in range(20)]
            conc2 += [_trade(d, 990 if win else -1010) for _ in range(20)]
            dec += [_trade(d, 1000) for _ in range(10)] + [_trade(d, -1000) for _ in range(10)]
            dec2 += [_trade(d, 990) for _ in range(10)] + [_trade(d, -1010) for _ in range(10)]
        jc = judge_futility(days, conc, conc2, CAP)
        jd = judge_futility(days, dec, dec2, CAP)
        # 同じトレード損益の多重集合で、分散型は全再標本が PF1・総和-2400 に固定される
        self.assertEqual(jd.profit_factor_upper95, Decimal("1.000000"))
        self.assertEqual(jd.cost2x_net_pnl_upper95, Decimal("-2400.000000"))
        self.assertGreater(jc.profit_factor_upper95, jd.profit_factor_upper95)
        self.assertGreater(jc.cost2x_net_pnl_upper95, Decimal("0"))


class TestReproducibility(unittest.TestCase):
    """(d)12: 同一入力で完全一致・トレード入力順に不変 (Decimal 日次集計)。"""

    def test_same_input_identical(self):
        # 退行: グローバル乱数や非固定シードを使って再実行で結果が変わると赤
        data = _uniform(100, 1)
        days, trades, c2 = data
        trades = trades[:-1] + [_trade(days[0], -900)]
        self.assertEqual(judge_futility(days, trades, c2, CAP),
                         judge_futility(days, trades, c2, CAP))

    def test_trade_order_invariant(self):
        # 退行: 日次集計をトレードごとの float 加算に戻すと 1e16+1-1e16 の桁落ちが入力順で変わり上限が12以外になって赤
        days = _days12()
        big = 10 ** 16
        trades = [_trade(d, x) for d in days for x in (big, 1, -big)]
        c2 = [_trade(d, x) for d in days for x in (big, 1, -big)]
        orders = [(trades, c2), (trades[::-1], c2[::-1])]
        for seed in (1, 2, 3):
            a, b = list(trades), list(c2)
            _stdlib_random.Random(seed).shuffle(a)
            _stdlib_random.Random(seed + 10).shuffle(b)
            orders.append((a, b))
        results = [sp3.compute_futility_upper_bounds(days, a, b) for a, b in orders]
        for r in results:
            self.assertEqual(r, results[0])
        self.assertEqual(results[0].cost2x_net_pnl_sum_upper95, Decimal("12.000000"))

    def test_judgement_order_invariant(self):
        # 退行: 判定 (return_series を含む) がトレード入力順で変わると赤
        days, trades, c2 = _uniform(100, 1)
        trades = trades + [_trade(days[3], -700), _trade(days[5], -300)]
        a, b = list(trades), list(c2)
        _stdlib_random.Random(7).shuffle(a)
        _stdlib_random.Random(8).shuffle(b)
        self.assertEqual(judge_futility(days, trades, c2, CAP),
                         judge_futility(days, a, b, CAP))


class TestNoOverride(unittest.TestCase):
    """(d)13: 閾値・統計規律の上書き口が無いこと、使用した定数を記録すること。"""

    def test_signatures_fixed(self):
        # 退行: 統計関数/判定関数に反復数・シード・L・分位点・閾値の引数を足すと赤
        self.assertEqual(
            list(inspect.signature(sp3.compute_futility_upper_bounds).parameters),
            ["trading_days", "trades", "cost2x_trades"])
        self.assertEqual(
            list(inspect.signature(judge_futility).parameters),
            ["trading_days", "trades", "cost2x_trades", "capital_c2"])
        for fn in (sp3.compute_futility_upper_bounds, judge_futility):
            for p in inspect.signature(fn).parameters.values():
                self.assertIs(p.default, inspect.Parameter.empty, p.name)

    def test_sp3_called_once_positionally(self):
        # 退行: sp6 が sp3 統計関数をキーワード/可変長引数付きで呼ぶ、または judge_futility 以外から呼ぶと赤
        tree = ast.parse(SP6_PATH.read_text(encoding="utf-8"))
        calls = []
        for fn in tree.body:
            for node in ast.walk(fn):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                        and node.func.id == "compute_futility_upper_bounds"):
                    calls.append((getattr(fn, "name", None), node))
        self.assertEqual([name for name, _ in calls], ["judge_futility"])
        node = calls[0][1]
        self.assertEqual(node.keywords, [])
        self.assertEqual(len(node.args), 3)
        self.assertFalse(any(isinstance(a, ast.Starred) for a in node.args))

    def test_sp6_package_imports_fixed(self):
        # 退行: sp6 が机上テスト・他の合否モジュールを import する、または config/g1_runner/replay/strategy_orb/sp3/trial_ledger から想定外の名前 (OOS 開封系・run_stage2 等) を取り込むと赤
        tree = ast.parse(SP6_PATH.read_text(encoding="utf-8"))
        local = {}
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level >= 1:
                    local.setdefault(node.module, set()).update(a.name for a in node.names)
                else:
                    self.assertFalse((node.module or "").startswith("daytrade_bot"))
            elif isinstance(node, ast.Import):
                self.assertFalse(any(a.name.startswith("daytrade_bot") for a in node.names))
        self.assertEqual(local, {
            "config": {"CostConfig"},
            "g1_runner": {"LAYER_TRAIN", "TRAIN_MONTHS", "cost2x_config",
                          "filter_days", "split_layers"},
            "replay": {"DayInput", "G1MathConfig", "LockedSizingParams",
                       "run_historical_replay"},
            "strategy_orb": {"OrbParams"},
            "sp3_stationary_bootstrap": {
                "DEFAULT_ITERATIONS", "DEFAULT_SEED", "FUTILITY_UPPER_Q",
                "MEAN_BLOCK_LENGTH", "_validate_days", "_validated_trade",
                "compute_futility_upper_bounds"},
            "trial_ledger": {
                "KIND_CANDIDATE_EVAL", "OUTCOME_COMPLETED", "OUTCOME_REJECTED",
                "STAGE_FUTILITY", "TrialLedger"},
        })

    def test_constants_and_recorded_constants(self):
        # 退行: 事前登録の定数 (200 / 1.25 / 0 / q=95/100 / L=5 / B=2000 / 固定シード) が変わる、または判定結果に記録されないと赤
        self.assertEqual((type(sp6.N_ROUND_TRIPS_MIN), sp6.N_ROUND_TRIPS_MIN), (int, 200))
        self.assertEqual(str(sp6.PF_UPPER95_MIN), "1.25")
        self.assertEqual(str(sp6.COST2X_NET_UPPER95_REJECT_AT_OR_BELOW), "0")
        self.assertEqual(sp3.FUTILITY_UPPER_Q, Fraction(95, 100))
        self.assertNotEqual(sp3.FUTILITY_UPPER_Q, sp3.CI95_Q_HIGH)
        j = judge_futility(*_uniform(100, 1), CAP)
        self.assertEqual(
            (j.n_round_trips_min, j.pf_upper95_min,
             j.cost2x_net_upper95_reject_at_or_below, j.upper_quantile,
             j.iterations, j.seed, j.mean_block_length),
            (200, Decimal("1.25"), Decimal("0"), Fraction(95, 100),
             2000, sp3.DEFAULT_SEED, 5))


class LedgerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.reject_j = judge_futility(_days12(), [], [], CAP)
        cls.continue_j = judge_futility(*_uniform(100, 1), CAP)
        assert cls.reject_j.decision == DECISION_REJECT
        assert cls.continue_j.decision == DECISION_CONTINUE_TO_STAGE2

    def setUp(self):
        self._td = tempfile.TemporaryDirectory()
        self.led = TrialLedger(Path(self._td.name) / "trial_ledger.jsonl")

    def tearDown(self):
        self._td.cleanup()

    KEY = dict(dataset_digest=D, aux_dataset_digest=AUX, rolls_digest=ROLLS,
               evaluator_hash=E, strategy_family="orb",
               candidate_id="CAND1-E0", exit_variant="E0")

    def rec(self, j, rule):
        return record_futility_judgement(self.led, j, rule_spec_hash=rule, **self.KEY)

    def raw(self, kind, rule, stage, outcome=None, **kw):
        return self.led.record(kind, rule_spec_hash=rule, stage=stage,
                               outcome=outcome, **self.KEY, **kw)

    def require(self, rule):
        require_futility_cleared(self.led, dataset_digest=D, evaluator_hash=E,
                                 rule_spec_hash=rule)


class TestNoEarlyPass(LedgerCase):
    """(d)9: pass 系の欄なし・1.5 completed だけでは開封不可・Stage 2 completed 後にだけ開封可。"""

    def test_no_pass_fields_and_two_valued_decision(self):
        # 退行: 判定型に合格/pass 系の欄を足す、decision に第3の値を出す、継続時の Stage 2 必須欄を落とすと赤
        names = [f.name for f in dataclasses.fields(FutilityJudgement)]
        for n in names:
            for bad in ("pass", "accept", "success", "qualif", "approv", "clear", "verdict"):
                self.assertNotIn(bad, n)
        self.assertIn("stage2_full_is_evaluation_required", names)
        self.assertEqual({DECISION_REJECT, DECISION_CONTINUE_TO_STAGE2},
                         {"reject", "continue_to_stage2"})
        self.assertTrue(self.continue_j.stage2_full_is_evaluation_required)
        self.assertFalse(self.reject_j.stage2_full_is_evaluation_required)

    def test_futility_completed_alone_cannot_unseal_oos(self):
        # 退行: 1.5 completed を合格扱いにして OOS 開封を許す、または通過確認が 1.5 completed を拒否すると赤
        r = self.rec(self.continue_j, "r_cont")
        self.assertEqual((r["stage"], r["outcome"]), (STAGE_FUTILITY, OUTCOME_COMPLETED))
        self.require("r_cont")
        with self.assertRaises(ValueError):
            self.raw("oos_unseal", "r_cont", STAGE_3)
        # SP-12/SP-13 L1: 開封可能なStage 2はvalidation_ok単独＋gate_codes=[stage2_gate_ok]のdetail付き
        self.raw("candidate_eval", "r_cont", STAGE_2, OUTCOME_COMPLETED,
                 stage2_detail={"validation_codes": ["validation_ok"],
                                "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1",
                                "sharpe_observations": 12,
                                "gate_codes": ["stage2_gate_ok"]})
        self.require("r_cont")
        # SP-15 L1: 受入(e) の正規集合ゲート行
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from sp15_gate_helper import write_set_gate
        write_set_gate(self.led, dataset_digest=D, evaluator_hash=E,
                       aux_dataset_digest=AUX, rolls_digest=ROLLS,
                       selected=["r_cont"])
        self.assertTrue(self.raw("oos_unseal", "r_cont", STAGE_3)["counted"])


class TestLedgerRecording(LedgerCase):
    """(d)10: 棄却が残る・K の数え方・Stage1 rejected 後拒否・冪等・手作り拒否・記録失敗時の通過拒否。"""

    def test_rejection_recorded_and_counted(self):
        # 退行: 棄却を台帳に残さない、K に数えない、stage/outcome/return_series/is_sharpe の記録規約がずれると赤
        r = self.rec(self.reject_j, "r_rej")
        self.assertTrue(r["counted"])
        self.assertEqual((r["kind"], r["stage"], r["outcome"], r["is_sharpe"]),
                         ("candidate_eval", STAGE_FUTILITY, OUTCOME_REJECTED, None))
        self.assertEqual(r["return_series"], ["0.000000"] * 12)
        s = self.led.summary(D)
        self.assertEqual((s["n_is"], s["n_by_outcome"], s["return_series_count"]),
                         (1, {"rejected": 1}, 1))
        st = self.led.trial_states(D)[0]
        self.assertEqual(st["stage_outcomes"], {"1.5": OUTCOME_REJECTED})
        with self.assertRaises(ValueError):
            self.require("r_rej")

    def test_after_stage1_completed_not_double_counted(self):
        # 退行: Stage1 completed の後の 1.5 記録で K を二重計上すると赤
        self.raw("candidate_eval", "r_s1", STAGE_1, OUTCOME_COMPLETED)
        r = self.rec(self.continue_j, "r_s1")
        self.assertFalse(r["counted"])
        s = self.led.summary(D)
        self.assertEqual((s["n_is"], s["n_by_outcome"]), (1, {"completed": 1}))

    def test_after_stage1_rejected_refused(self):
        # 退行: Stage1 rejected の候補に 1.5 を記録できる (棄却後の復活) と赤
        self.raw("candidate_eval", "r_dead", STAGE_1, OUTCOME_REJECTED)
        for j in (self.reject_j, self.continue_j):
            with self.assertRaises(ValueError):
                self.rec(j, "r_dead")
        with self.assertRaises(ValueError):
            self.require("r_dead")

    def test_rerun_idempotent(self):
        # 退行: 同一判定の再記録を拒否する、または再計上して K を増やすと赤
        self.rec(self.reject_j, "r_rerun")
        r2 = self.rec(judge_futility(_days12(), [], [], CAP), "r_rerun")
        self.assertFalse(r2["counted"])
        s = self.led.summary(D)
        self.assertEqual((s["n_is"], s["n_by_outcome"]), (1, {"rejected": 1}))

    def test_handmade_inconsistent_judgement_refused(self):
        # 退行: 記録時の再判定を省いて手作りの「継続」や定数・統計の書き換えを台帳へ通すと赤
        rep = dataclasses.replace
        cj, rj = self.continue_j, self.reject_j
        bad = {
            "reject flipped to continue": rep(
                rj, decision=DECISION_CONTINUE_TO_STAGE2, reasons=(),
                stage2_full_is_evaluation_required=True),
            "pf below but continue": rep(cj, profit_factor_upper95=Decimal("1.249999")),
            "cost2x zero but continue": rep(cj, cost2x_net_pnl_upper95=Decimal("0.000000")),
            "threshold lowered": rep(cj, pf_upper95_min=Decimal("1.0")),
            "quantile 97.5": rep(cj, upper_quantile=Fraction(975, 1000)),
            "iterations changed": rep(cj, iterations=100),
            "N below with stats": rep(
                rj, profit_factor_upper95=Decimal("2.000000"),
                profit_factor_undefined_resamples=0, profit_factor_infinite_resamples=0,
                cost2x_net_pnl_upper95=Decimal("1.000000")),
            "N forged to 200 without stats": rep(rj, round_trips=200),
            "stage2 flag dropped": rep(cj, stage2_full_is_evaluation_required=False),
            "reasons dropped on reject": rep(rj, reasons=()),
            "unrounded pf": rep(cj, profit_factor_upper95=Decimal("1.3")),
            "series too short": rep(cj, return_series=cj.return_series[:-1]),
            "not a judgement": {"decision": DECISION_CONTINUE_TO_STAGE2},
        }
        for name, j in bad.items():
            with self.subTest(name), self.assertRaises(ValueError):
                self.rec(j, "r_bad")
        self.assertEqual(self.led.summary(D)["n_is"], 0)
        # 記録に失敗した試行は通過確認で Stage 2 へ進めない
        with self.assertRaises(ValueError):
            self.require("r_bad")


# ---------------------------------------------------------------- Loop B

LB_MATH = G1MathConfig(capital_c2=CAP, loss_streak_k=6, min_subuniverse_size=1)
LB_LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                               alpha_stop_p75=Decimal("0.02"),
                               p_max=Decimal("1250"))
NO_VOLCAP = EngineConfig(volume_participation_rate=None)


class _TouchedOutsideTrain(Exception):
    pass


class _OutOfTrainDay:
    """Validation/OOS の DayInput 相当: trading_date 以外の属性アクセスで例外。"""

    def __init__(self, d):
        object.__setattr__(self, "_d", d)

    def __getattribute__(self, name):
        if name == "trading_date":
            return object.__getattribute__(self, "_d")
        raise _TouchedOutsideTrain(name)


def _lb_dates(n=20):
    # test_g1_runner の実リプレイ経路と同じ毎月15日 (2024-12 起点)
    return [date(y, m, 15) for y, m in _months(n, y=2024, m=12)]


def _bar_day(d: date) -> DayInput:
    # test_g1_runner (run_layer の実リプレイ) と同じ構成: 1日1往復が成立する
    base = datetime.combine(d, time(9, 0), tzinfo=JST)
    bars = [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(15)]
    bars.append(MinuteBar(ts=base + timedelta(minutes=15), open=Decimal("1015"),
                          high=Decimal("1025"), low=Decimal("1012"),
                          close=Decimal("1020"), volume=200))
    bars.append(MinuteBar(ts=base + timedelta(minutes=16), open=Decimal("1030"),
                          high=Decimal("1035"), low=Decimal("1028"),
                          close=Decimal("1032"), volume=100))
    bars.append(MinuteBar(ts=datetime.combine(d, time(15, 20), tzinfo=JST),
                          open=Decimal("1040"), high=Decimal("1042"),
                          low=Decimal("1038"), close=Decimal("1040"), volume=100))
    return DayInput(trading_date=d, bars_by_code={"11111": bars},
                    prev_closes={"11111": Decimal("1000")})


def _empty_day(d) -> DayInput:
    return DayInput(trading_date=d, bars_by_code={}, prev_closes={})


def _trap_days(make_train=_empty_day):
    dates = _lb_dates()
    return dates, ([make_train(d) for d in dates[:12]]
                   + [_OutOfTrainDay(d) for d in dates[12:]])


def _replay_must_not_run(*args, **kwargs):
    raise AssertionError("replay must not run")


class _RecordingReplay:
    """リプレイ差し替え: 呼び出しを記録し、倍率ごとに区別できる合成トレードを返す。"""

    def __init__(self, per_multiplier=None):
        self.calls = []
        self.per_multiplier = per_multiplier or {}

    def __call__(self, ds, **kw):
        ds = list(ds)
        self.calls.append((ds, kw))
        net, k = self.per_multiplier.get(kw["cost_cfg"].cost_multiplier, (0, 0))
        return SimpleNamespace(trades=tuple(
            _trade(d.trading_date, net) for d in ds for _ in range(k)))


class TestLoopB(unittest.TestCase):
    """(d)8 と Loop B ラッパーの配線: train 限定・2系列の取り違えなし・倍率/日付の fail-closed・engine_cfg・シグネチャ。"""

    def test_out_of_train_days_untouched_and_real_replays_see_train_only(self):
        # 退行: 分割前/後に Validation・OOS の DayInput の trading_date 以外へ触る、それらをリプレイへ渡す、train 以外の日付でリプレイ/判定すると赤
        dates, days = _trap_days(_bar_day)
        with self.assertRaises(_TouchedOutsideTrain):
            days[12].bars_by_code  # 仕掛け自体が効いていることの確認
        real = sp6.run_historical_replay
        seen = []

        def spy(ds, **kw):
            ds = list(ds)
            seen.append(([d.trading_date for d in ds], kw["cost_cfg"].cost_multiplier))
            return real(ds, **kw)

        with mock.patch.object(sp6, "run_historical_replay", spy):
            j = run_futility_from_days(days, math_cfg=LB_MATH, locked=LB_LOCKED,
                                       engine_cfg=NO_VOLCAP)
        self.assertEqual([s[0] for s in seen], [dates[:12], dates[:12]])
        self.assertEqual(sorted(m for _, m in seen), [Decimal("1"), Decimal("2")])
        self.assertEqual((j.days, j.round_trips), (12, 12))
        self.assertEqual((j.decision, j.reasons), (DECISION_REJECT, (REASON_N_BELOW_MIN,)))

    def test_normal_and_cost2x_series_routed_without_swap(self):
        # 退行: 通常/コスト2倍のトレード系列を取り違えて判定へ渡す、コスト2倍設定を cost2x_config 以外で作る (倍率1のまま・他欄を落とす)、2回のリプレイで入力や orb/math/locked を変える、capital_c2 以外で return_series を割ると赤
        dates, days = _trap_days()
        cap = Decimal("4000000")
        math_cfg = G1MathConfig(capital_c2=cap, loss_streak_k=6, min_subuniverse_size=1)
        base = CostConfig(slippage_ticks=3, commission_per_order_yen=Decimal("7"))
        orb = OrbParams(range_minutes=20)
        # 通常: 1日 +100 x 20件 (PF +∞)。コスト2倍: 1日 -1 x 19件 (総和 -228 固定)。
        # 取り違えると PF 0 (PF 条件のみ該当) になり理由・件数が変わる
        fake = _RecordingReplay({Decimal("1"): (100, 20), Decimal("2"): (-1, 19)})
        with mock.patch.object(sp6, "run_historical_replay", fake):
            j = run_futility_from_days(days, orb_params=orb, cost_cfg=base,
                                       math_cfg=math_cfg, locked=LB_LOCKED)
        self.assertEqual(len(fake.calls), 2)
        by_mult = {kw["cost_cfg"].cost_multiplier: (ds, kw) for ds, kw in fake.calls}
        self.assertEqual(by_mult[Decimal("1")][1]["cost_cfg"], base)
        self.assertEqual(by_mult[Decimal("2")][1]["cost_cfg"], cost2x_config(base))
        for ds, kw in fake.calls:
            self.assertEqual(len(ds), 12)
            self.assertTrue(all(a is b for a, b in zip(ds, days[:12])))
            self.assertIs(kw["orb_params"], orb)
            self.assertIs(kw["math_cfg"], math_cfg)
            self.assertIs(kw["locked"], LB_LOCKED)
        self.assertEqual((j.round_trips, j.cost2x_round_trips), (240, 228))
        self.assertEqual(j.profit_factor_upper95, INF)
        self.assertEqual(j.cost2x_net_pnl_upper95, Decimal("-228.000000"))
        self.assertEqual(j.reasons, (REASON_COST2X_NET_UPPER95_NONPOSITIVE,))
        self.assertEqual(j.return_series, (Decimal("0.000500"),) * 12)

    def test_non_unit_cost_multiplier_refused_before_replay(self):
        # 退行: 倍率1以外の cost_cfg をリプレイ後に拒否する、または黙って上書きして 4倍相当のコスト2倍系列を作ると赤
        _, days = _trap_days()
        with mock.patch.object(sp6, "run_historical_replay", _replay_must_not_run):
            for m in ("2", "0.5"):
                with self.subTest(m), self.assertRaises(ValueError):
                    run_futility_from_days(
                        days, cost_cfg=CostConfig(cost_multiplier=Decimal(m)),
                        math_cfg=LB_MATH, locked=LB_LOCKED)

    def test_invalid_trading_dates_refused_before_replay(self):
        # 退行: 空・datetime・重複・逆順の日付列を split_layers の並べ替え/重複除去に任せて黙って受け入れる、またはリプレイ後に拒否すると赤
        dates = _lb_dates()
        good = [_empty_day(d) for d in dates]
        cases = {
            "empty": [],
            "datetime": [_empty_day(datetime(2024, 12, 15))] + good[1:],
            "duplicate": good[:6] + [_empty_day(dates[5])] + good[6:],
            "descending": list(reversed(good)),
        }
        with mock.patch.object(sp6, "run_historical_replay", _replay_must_not_run):
            for name, ds in cases.items():
                with self.subTest(name), self.assertRaises(ValueError):
                    run_futility_from_days(ds, math_cfg=LB_MATH, locked=LB_LOCKED)

    def test_engine_cfg_passed_through_or_omitted(self):
        # 退行: engine_cfg を片方のリプレイにしか渡さない/差し替える、または None のとき engine_cfg=None を渡してリプレイ既定 EngineConfig() を壊すと赤
        _, days = _trap_days()
        fake = _RecordingReplay()
        with mock.patch.object(sp6, "run_historical_replay", fake):
            run_futility_from_days(days, math_cfg=LB_MATH, locked=LB_LOCKED,
                                   engine_cfg=NO_VOLCAP)
        self.assertEqual(len(fake.calls), 2)
        for _, kw in fake.calls:
            self.assertIs(kw["engine_cfg"], NO_VOLCAP)
        fake = _RecordingReplay()
        with mock.patch.object(sp6, "run_historical_replay", fake):
            run_futility_from_days(days, math_cfg=LB_MATH, locked=LB_LOCKED)
        self.assertEqual(len(fake.calls), 2)
        for _, kw in fake.calls:
            self.assertNotIn("engine_cfg", kw)

    def test_wrapper_signature_fixed(self):
        # 退行: ラッパーに閾値・シード・反復数・層・倍率等の上書き口を足す、run_stage2 と引数の形がずれる、既定値が変わると赤。external_intents の素通し口だけは SP-19 N5 裁定で追加が確定した例外 (Train 日へ絞って replay へ渡すのみで、判定条件の上書き口ではない)
        sig = inspect.signature(run_futility_from_days)
        names = ["days", "orb_params", "cost_cfg", "math_cfg", "locked", "engine_cfg"]
        self.assertEqual(list(sig.parameters), names + ["external_intents"])
        self.assertEqual(list(inspect.signature(run_stage2).parameters), names)
        P = inspect.Parameter
        self.assertEqual([p.kind for p in sig.parameters.values()],
                         [P.POSITIONAL_OR_KEYWORD] + [P.KEYWORD_ONLY] * 6)
        d = {k: p.default for k, p in sig.parameters.items()}
        self.assertEqual((d["orb_params"], d["cost_cfg"]), (OrbParams(), CostConfig()))
        self.assertIs(d["engine_cfg"], None)
        self.assertIs(d["external_intents"], None)
        for k in ("days", "math_cfg", "locked"):
            self.assertIs(d[k], P.empty, k)


# ---------------------------------------------------------------- SP-10 Loop 2

DETAIL_KEYS = {
    "decision", "reasons", "days", "round_trips", "cost2x_round_trips",
    "profit_factor_upper95", "profit_factor_undefined_resamples",
    "profit_factor_infinite_resamples", "cost2x_net_pnl_upper95",
    "n_round_trips_min", "pf_upper95_min",
    "cost2x_net_upper95_reject_at_or_below", "upper_quantile", "iterations",
    "seed", "mean_block_length",
}


def _rt(detail):
    # 台帳と同じく JSON 往復させた値で再判定する
    return json.loads(json.dumps(detail, allow_nan=False))


class TestFutilityDetail(LedgerCase):
    """SP-10 Loop 2: futility_detail の生成・JSON往復・再判定・fail-closed・台帳永続化。"""

    def detail(self, j):
        return sp6.futility_detail_from_judgement(j)

    def assert_refused(self, cases):
        for name, d in cases.items():
            with self.subTest(name), self.assertRaises(ValueError):
                sp6.decision_from_detail(d)

    def test_keys_and_json_roundtrip_redecide_continue_and_reject(self):
        # 退行: detail のキーが裁定の一覧からずれる (return_series 重複・stage2 欄や明細の混入・欠落)、JSON 往復で値が変わる、往復後の再判定が元の判定と食い違うと赤
        for j in (self.continue_j, self.reject_j):
            d = self.detail(j)
            self.assertEqual(set(d), DETAIL_KEYS)
            self.assertEqual(_rt(d), d)
            self.assertEqual(sp6.decision_from_detail(_rt(d)), (j.decision, j.reasons))
        self.assertEqual(self.detail(self.continue_j)["decision"], "continue_to_stage2")
        self.assertEqual(self.detail(self.reject_j)["reasons"], ["n12m_below_200"])

    def test_constants_text_form(self):
        # 退行: 定数の保存形が裁定 (q は "95/100"、Decimal は文字列、件数系は int) からずれる、Fraction を約分表記 "19/20" で保存すると赤
        d = self.detail(self.continue_j)
        names = ("n_round_trips_min", "pf_upper95_min",
                 "cost2x_net_upper95_reject_at_or_below", "upper_quantile",
                 "iterations", "seed", "mean_block_length")
        self.assertEqual(
            {k: (type(d[k]), d[k]) for k in names},
            {k: (type(v), v) for k, v in {
             "n_round_trips_min": 200, "pf_upper95_min": "1.25",
             "cost2x_net_upper95_reject_at_or_below": "0",
             "upper_quantile": "95/100", "iterations": 2000,
             "seed": sp3.DEFAULT_SEED, "mean_block_length": 5}.items()})

    def test_all_reasons_recovered_after_roundtrip(self):
        # 退行: detail からの再判定で理由の種類・順序・複合理由が失われる (PF 未定義を None 以外で保存して別理由に化ける等) と赤
        cases = {
            "n below": (self.reject_j, (REASON_N_BELOW_MIN,)),
            "pf undefined": (judge_futility(*_uniform(0, 1), CAP),
                             (REASON_PF_UPPER95_UNDEFINED,)),
            "pf below": (judge_futility(*_uniform(-100, 1), CAP),
                         (REASON_PF_UPPER95_BELOW_MIN,)),
            "cost2x nonpositive": (judge_futility(*_uniform(100, -1), CAP),
                                   (REASON_COST2X_NET_UPPER95_NONPOSITIVE,)),
            "pf below + cost2x": (judge_futility(*_uniform(-100, -1), CAP),
                                  (REASON_PF_UPPER95_BELOW_MIN,
                                   REASON_COST2X_NET_UPPER95_NONPOSITIVE)),
            "pf undefined + cost2x": (judge_futility(*_uniform(0, -1), CAP),
                                      (REASON_PF_UPPER95_UNDEFINED,
                                       REASON_COST2X_NET_UPPER95_NONPOSITIVE)),
        }
        for name, (j, reasons) in cases.items():
            with self.subTest(name):
                self.assertEqual(sp6.decision_from_detail(_rt(self.detail(j))),
                                 (DECISION_REJECT, reasons))

    def test_pf_infinity_none_and_6dp_text(self):
        # 退行: PF +∞ を JSON の非標準 Infinity や数値で保存する、未定義 PF を文字列化する、Decimal を float/正規化 (末尾0落ち) で保存すると赤
        dc = _rt(self.detail(self.continue_j))
        self.assertEqual(dc["profit_factor_upper95"], "Infinity")
        self.assertEqual(dc["cost2x_net_pnl_upper95"], "240.000000")
        du = _rt(self.detail(judge_futility(*_uniform(0, 1), CAP)))
        self.assertIsNone(du["profit_factor_upper95"])
        self.assertEqual(du["profit_factor_undefined_resamples"], B)
        dl = _rt(self.detail(judge_futility(*_uniform(-100, 1), CAP)))
        self.assertEqual(dl["profit_factor_upper95"], "0.000000")
        self.assertIsNone(_rt(self.detail(self.reject_j))["cost2x_net_pnl_upper95"])

    def test_tampered_constants_refused(self):
        # 退行: 再判定で定数7個のいずれか (q を含む) の現行値照合を省く、型違い (文字列の 200・float・約分した q・表記違いの 1.25) を通すと赤
        base = _rt(self.detail(self.continue_j))
        tamper = {
            "n_round_trips_min": [199, "200", 200.0],
            "pf_upper95_min": ["1.0", "1.250", 1.25],
            "cost2x_net_upper95_reject_at_or_below": ["-1", "0.000000", 0],
            "upper_quantile": ["975/1000", "19/20", "0.95"],
            "iterations": [100, True, "2000"],
            "seed": [sp3.DEFAULT_SEED + 1, str(sp3.DEFAULT_SEED)],
            "mean_block_length": [10, 5.0],
        }
        self.assertEqual(len(tamper), 7)
        self.assert_refused({f"{k}={v!r}": {**base, k: v}
                             for k, vs in tamper.items() for v in vs})

    def test_missing_extra_keys_and_bad_types_refused(self):
        # 退行: 欠落/余分キーを黙認する、bool を件数として受ける、非正規の数値文字列・非有限値・tuple の reasons を受けると赤
        base = _rt(self.detail(self.continue_j))
        cases = {f"missing {k}": {kk: v for kk, v in base.items() if kk != k}
                 for k in base}
        cases.update({
            "extra key": {**base, "note": "x"},
            "not a dict": list(base.items()),
            "none": None,
            "days bool": {**base, "days": True},
            "days zero": {**base, "days": 0},
            "round_trips str": {**base, "round_trips": "240"},
            "round_trips float": {**base, "round_trips": 240.0},
            "undefined resamples bool": {**base, "profit_factor_undefined_resamples": False},
            "infinite resamples negative": {**base, "profit_factor_infinite_resamples": -1},
            "pf float": {**base, "profit_factor_upper95": 2.0},
            "pf Decimal object": {**base, "profit_factor_upper95": Decimal("2.000000")},
            "pf not 6dp": {**base, "profit_factor_upper95": "2.0"},
            "pf non canonical": {**base, "profit_factor_upper95": " 2.000000"},
            "pf exponent form": {**base, "profit_factor_upper95": "2000000E-6"},
            "pf NaN": {**base, "profit_factor_upper95": "NaN"},
            "pf -Infinity": {**base, "profit_factor_upper95": "-Infinity"},
            "pf garbage": {**base, "profit_factor_upper95": "abc"},
            "cost2x Infinity": {**base, "cost2x_net_pnl_upper95": "Infinity"},
            "cost2x null above N": {**base, "cost2x_net_pnl_upper95": None},
            "reasons tuple": {**base, "reasons": ()},
            "reasons str": {**_rt(self.detail(self.reject_j)), "reasons": "n12m_below_200"},
            "decision not str": {**base, "decision": 1},
        })
        self.assert_refused(cases)

    def test_statistics_layout_inconsistency_refused(self):
        # 退行: 往復数不足なのに統計値ありの detail や、往復数だけ 200 に書き換えた/199 に下げた detail を再判定に通すと赤
        rj = _rt(self.detail(self.reject_j))
        cj = _rt(self.detail(self.continue_j))
        self.assert_refused({
            "N below with stats": {
                **rj, "profit_factor_upper95": "2.000000",
                "profit_factor_undefined_resamples": 0,
                "profit_factor_infinite_resamples": 0,
                "cost2x_net_pnl_upper95": "1.000000"},
            "N below with one stat": {**rj, "profit_factor_infinite_resamples": 0},
            "N forged to 200 without stats": {**rj, "round_trips": 200},
            "N lowered to 199 with stats": {**cj, "round_trips": 199},
        })

    def test_decision_mismatch_refused(self):
        # 退行: 保存された decision/reasons と再判定の食い違い (手作りの継続・理由の欠落/並べ替え/追加) を通すと赤
        rj = _rt(self.detail(self.reject_j))
        cj = _rt(self.detail(self.continue_j))
        both = _rt(self.detail(judge_futility(*_uniform(-100, -1), CAP)))
        self.assert_refused({
            "reject flipped to continue": {**rj, "decision": DECISION_CONTINUE_TO_STAGE2,
                                           "reasons": []},
            "continue flipped to reject": {**cj, "decision": DECISION_REJECT,
                                           "reasons": [REASON_N_BELOW_MIN]},
            "pf lowered but continue": {**cj, "profit_factor_upper95": "1.249999"},
            "reasons dropped": {**rj, "reasons": []},
            "reasons reordered": {**both, "reasons": both["reasons"][::-1]},
            "reason added": {**cj, "reasons": [REASON_PF_UPPER95_BELOW_MIN]},
        })

    def test_error_messages_do_not_echo_values(self):
        # 退行: 拒否時の文言に detail の値や余分キー名の repr をそのまま出すと赤
        cj = _rt(self.detail(self.continue_j))
        secret = "SECRET-VALUE-7f3a"
        for d in ({**cj, "upper_quantile": secret}, {**cj, secret: 1},
                  {**cj, "decision": secret},
                  {**cj, "profit_factor_upper95": secret}):
            with self.assertRaises(ValueError) as cm:
                sp6.decision_from_detail(d)
            self.assertNotIn(secret, str(cm.exception))

    def test_detail_from_inconsistent_judgement_refused(self):
        # 退行: futility_detail_from_judgement が _verify_judgement 相当の検証を省き、手作りの不整合判定から detail を作れると赤
        rep = dataclasses.replace
        for j in (rep(self.reject_j, decision=DECISION_CONTINUE_TO_STAGE2, reasons=(),
                      stage2_full_is_evaluation_required=True),
                  rep(self.continue_j, upper_quantile=Fraction(975, 1000)),
                  {"decision": DECISION_CONTINUE_TO_STAGE2}):
            with self.assertRaises(ValueError):
                self.detail(j)

    def test_record_persists_detail_and_redecides_after_reread(self):
        # 退行: record_futility_judgement が futility_detail を台帳へ渡さない (継続・棄却のどちらかで落とす)、または台帳の読み直し後に再判定できない形で保存すると赤
        both = judge_futility(*_uniform(0, -1), CAP)
        recs = {"r_cont_d": self.continue_j, "r_rej_d": self.reject_j, "r_both_d": both}
        for rule, j in recs.items():
            r = self.rec(j, rule)
            self.assertEqual(r["futility_detail"], self.detail(j))
        lines = (Path(self._td.name) / "trial_ledger.jsonl").read_text(
            encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        reread = TrialLedger(Path(self._td.name) / "trial_ledger.jsonl")
        states = {st["rule_spec_hash"]: st for st in reread.trial_states(D)}
        for rule, j in recs.items():
            with self.subTest(rule):
                fd = states[rule]["futility_detail"]
                self.assertEqual(sp6.decision_from_detail(fd), (j.decision, j.reasons))
                self.assertNotIn("return_series", fd)
        self.assertEqual(states["r_rej_d"]["stage_outcomes"], {"1.5": OUTCOME_REJECTED})
        self.assertEqual(states["r_both_d"]["futility_detail"]["reasons"],
                         [REASON_PF_UPPER95_UNDEFINED, REASON_COST2X_NET_UPPER95_NONPOSITIVE])


class TestFutilityDetailBoundaryText(ScriptedCase):
    """SP-10 Loop 2: 境界値 (PF 1.250000 / 1.249999、コスト2倍 0.000000) が6桁表記のまま往復し同じ判定になる。"""

    def test_boundary_values_keep_6dp_and_decision(self):
        # 退行: Decimal を正規化 (1.25・0) や float で保存して6桁表記が崩れる、または境界値の再判定が元の判定とずれると赤
        cases = [
            (_pf_data([125, -100]), "profit_factor_upper95", "1.250000",
             (DECISION_CONTINUE_TO_STAGE2, ()), "1.25"),
            (_pf_data([1249999, -1000000]), "profit_factor_upper95", "1.249999",
             (DECISION_REJECT, (REASON_PF_UPPER95_BELOW_MIN,)), "1.2499990"),
            (_c2_data([10, -10]), "cost2x_net_pnl_upper95", "0.000000",
             (DECISION_REJECT, (REASON_COST2X_NET_UPPER95_NONPOSITIVE,)), "0"),
        ]
        for data, key, text, expected, broken in cases:
            with self.subTest(text):
                j = self.judge_scripted(data, [1] * 1899 + [0] * 101)
                d = _rt(sp6.futility_detail_from_judgement(j))
                self.assertEqual(d[key], text)
                self.assertEqual(sp6.decision_from_detail(d), expected)
                with self.assertRaises(ValueError):
                    sp6.decision_from_detail({**d, key: broken})


if __name__ == "__main__":
    unittest.main()
