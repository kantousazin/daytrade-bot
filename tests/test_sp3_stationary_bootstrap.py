"""SP-3 定常ブートストラップ診断 (非接続) の単体テスト。合成データのみ。

各テストは「どの退行で赤になるか」をコメントに明記する。
"""
import ast
import inspect
import sys
import unittest
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot.replay import AmbiguityFlag, ExitReason, ReplayTrade  # noqa: E402
from daytrade_bot import sp3_stationary_bootstrap as sp3  # noqa: E402
from daytrade_bot.sp3_stationary_bootstrap import (  # noqa: E402
    DEFAULT_ITERATIONS, MEAN_BLOCK_LENGTH, compute_stationary_bootstrap,
)

JST = ZoneInfo("Asia/Tokyo")
CAP = Decimal("10000000")


def _trade(d: date, net, entry=1000, qty=100):
    exit_ = entry + int(Decimal(str(net)) / qty)
    return ReplayTrade(
        code="AAAA", trading_date=d, qty=qty,
        entry_time=datetime(d.year, d.month, d.day, 9, 20, tzinfo=JST),
        exit_time=datetime(d.year, d.month, d.day, 15, 20, tzinfo=JST),
        entry_ref=Decimal(str(entry)), exit_ref=Decimal(str(exit_)),
        entry_exec_price=Decimal(str(entry)), exit_exec_price=Decimal(str(exit_)),
        net_pnl=Decimal(str(net)),
        exit_reason=ExitReason.FORCE_CLOSE_1520,
        ambiguity=AmbiguityFlag.NONE,
    )


def _days(n, start=date(2025, 1, 6)):
    out, d = [], start
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d)
        d += timedelta(days=1)
    return out


# 40 取引日の日次符号 (+20/-20、隣接同符号21/39 でほぼ無相関〜弱い正相関)。
# 交互パターンは負の系列相関でブロック分散を縮めるため避けている。
_SIGNS = "+++--+---+" "+--++--++-" "--+++-+---" "++-++---++"


def _concentrated():
    """50営業日 (5日に1日ノートレード)。取引日は同符号±100bpsを20件ずつ。"""
    assert len(_SIGNS) == 40
    days = _days(50)
    trades, k = [], 0
    for i, d in enumerate(days):
        if i % 5 == 4:
            continue  # ノートレード日
        net = 1000 if _SIGNS[k] == "+" else -1000  # ±100bps (想定元本10万)
        k += 1
        trades.extend(_trade(d, net) for _ in range(20))
    return days, trades


class TestConcentration(unittest.TestCase):
    def test_block_ci_wider_than_iid_and_deff_above_one(self):
        # 退行: 同日トレードを日単位で運ばず分散させる (トレード単位化) と赤
        days, trades = _concentrated()
        rep = compute_stationary_bootstrap(days, trades, CAP)
        self.assertEqual(rep.status, "evaluated")
        self.assertEqual(rep.trade_count, 800)
        width = rep.expectancy_ci95_high_bps - rep.expectancy_ci95_low_bps
        iid_width = 2 * Decimal("1.96") * rep.expectancy_iid_se_bps
        # 同日20件が完全相関のため理論 DEFF は約20 (閾値1に対し大きな余裕)
        self.assertGreater(width, iid_width)
        self.assertGreater(rep.empirical_deff, Decimal("1"))
        self.assertGreater(rep.expectancy_block_se_bps, rep.expectancy_iid_se_bps)


class TestSeriesAndDefaults(unittest.TestCase):
    def test_no_trade_days_remain_in_series(self):
        # 退行: ノートレード日を系列から落とすと (常に取引日だけのリサンプルになり)
        # 未定義リサンプル0件・日数縮小で赤
        days = _days(40)
        rep = compute_stationary_bootstrap(days, [_trade(days[0], -100000)], CAP)
        self.assertEqual(rep.days, 40)
        self.assertEqual(rep.no_trade_days, 39)
        self.assertGreater(rep.expectancy_undefined_resamples, 100)
        self.assertGreater(rep.profit_factor_undefined_resamples, 100)

    def test_defaults_are_discipline_constants(self):
        # 退行: 規律定数 L=5 / B=2000 が変わる、または既定引数がずれると赤
        self.assertEqual(MEAN_BLOCK_LENGTH, 5)
        self.assertEqual(DEFAULT_ITERATIONS, 2000)
        sig = inspect.signature(compute_stationary_bootstrap)
        self.assertEqual(sig.parameters["iterations"].default, 2000)
        self.assertEqual(sig.parameters["mean_block_length"].default, 5)
        self.assertEqual(sig.parameters["seed"].default, sp3.DEFAULT_SEED)
        days, trades = _concentrated()
        rep = compute_stationary_bootstrap(days, trades, CAP)
        self.assertEqual((rep.iterations, rep.mean_block_length, rep.seed),
                         (2000, 5, sp3.DEFAULT_SEED))

    def test_reproducible_with_same_seed(self):
        # 退行: シード固定の再現性が失われる (グローバル乱数の使用等) と赤
        days, trades = _concentrated()
        a = compute_stationary_bootstrap(days, trades, CAP, iterations=300, seed=7)
        b = compute_stationary_bootstrap(days, trades, CAP, iterations=300, seed=7)
        c = compute_stationary_bootstrap(days, trades, CAP, iterations=300, seed=8)
        self.assertEqual(a, b)
        self.assertEqual(a.to_dict(), b.to_dict())
        self.assertNotEqual(a.expectancy_block_se_bps, c.expectancy_block_se_bps)


class TestPointEstimates(unittest.TestCase):
    def test_observed_max_drawdown_hand_calc(self):
        # 退行: 起点を含まない累積・ピーク基準の取り違え・%/比率の混同で赤
        days = _days(5)
        cap = Decimal("1000000")
        trades = [_trade(days[0], 100000), _trade(days[2], -220000),
                  _trade(days[3], 50000), _trade(days[4], -30000)]
        rep = compute_stationary_bootstrap(days, trades, cap, iterations=50)
        # 資産: 1.0M,1.1M,1.1M(ノートレード),0.88M,0.93M,0.90M -> (1.1-0.88)/1.1 = 0.2
        self.assertEqual(rep.max_drawdown_ratio_observed, Decimal("0.200000"))
        # PF = (100000+50000)/(220000+30000) = 0.6
        self.assertEqual(rep.profit_factor, Decimal("0.600000"))
        self.assertLessEqual(rep.max_drawdown_ratio_p50, rep.max_drawdown_ratio_p90)
        self.assertLessEqual(rep.max_drawdown_ratio_p90, rep.max_drawdown_ratio_p95)

    def test_drawdown_below_zero_equity_not_clipped(self):
        # 退行: 資産0以下で下落率をクリップ/捏造すると赤 (定義どおり 1 超)
        days = _days(2)
        cap = Decimal("100000")
        rep = compute_stationary_bootstrap(
            days, [_trade(days[1], -150000)], cap, iterations=20)
        self.assertEqual(rep.max_drawdown_ratio_observed, Decimal("1.500000"))

    def test_all_wins_pf_infinite(self):
        # 退行: 損失0・利益>0 の PF を未定義 (None/除外) に戻す、+∞件数を未定義に混ぜる、または to_dict が "Infinity" を出さないと赤
        days = _days(10)
        trades = [_trade(d, 500) for d in days]
        rep = compute_stationary_bootstrap(days, trades, CAP, iterations=200)
        self.assertEqual(rep.status, "evaluated")
        inf = Decimal("Infinity")
        self.assertEqual(rep.profit_factor, inf)
        self.assertEqual(rep.profit_factor_ci95_low, inf)
        self.assertEqual(rep.profit_factor_ci95_high, inf)
        self.assertEqual(rep.profit_factor_infinite_resamples, 200)
        self.assertEqual(rep.profit_factor_undefined_resamples, 0)
        self.assertIsNotNone(rep.expectancy_bps)
        # 全トレード同値で i.i.d. 分散0 -> DEFF は捏造せず None
        self.assertIsNone(rep.empirical_deff)
        d = rep.to_dict()
        self.assertEqual(d["profit_factor"], "Infinity")
        self.assertEqual(d["profit_factor_ci95_low"], "Infinity")
        self.assertEqual(d["profit_factor_ci95_high"], "Infinity")
        self.assertEqual(d["profit_factor_infinite_resamples"], 200)
        self.assertIsInstance(d["expectancy_bps"], str)

    def test_all_zero_pnl_pf_truly_undefined(self):
        # 退行: 真の 0/0 (総利益=総損失=0) を +∞ や 0 として数える／点推定・CI を捏造すると赤
        days = _days(5)
        trades = [_trade(d, 0) for d in days]
        rep = compute_stationary_bootstrap(days, trades, CAP, iterations=50)
        self.assertEqual(rep.status, "evaluated")
        self.assertIsNone(rep.profit_factor)
        self.assertIsNone(rep.profit_factor_ci95_low)
        self.assertIsNone(rep.profit_factor_ci95_high)
        self.assertEqual(rep.profit_factor_undefined_resamples, 50)
        self.assertEqual(rep.profit_factor_infinite_resamples, 0)
        d = rep.to_dict()
        self.assertIsNone(d["profit_factor"])
        self.assertIsNone(d["profit_factor_ci95_high"])

    def test_zero_trades_not_evaluated(self):
        # 退行: トレード0件で数値を捏造すると赤
        days = _days(5)
        rep = compute_stationary_bootstrap(days, [], CAP)
        self.assertEqual(rep.status, "not_evaluated")
        self.assertEqual(rep.days, 5)
        self.assertEqual(rep.no_trade_days, 5)
        for name in ("expectancy_bps", "expectancy_ci95_low_bps", "empirical_deff",
                     "profit_factor", "profit_factor_undefined_resamples",
                     "profit_factor_infinite_resamples",
                     "max_drawdown_ratio_observed", "max_drawdown_ratio_p95"):
            self.assertIsNone(getattr(rep, name), name)


class _ScriptedRandom:
    """台本どおりの値を返す偽 RNG。呼び出しを記録し、過不足消費を検出する。"""

    def __init__(self, seed, randranges, randoms):
        self.seed = seed
        self.randranges = list(randranges)
        self.randoms = list(randoms)
        self.randrange_args = []
        self.random_calls = 0

    def randrange(self, *args):
        self.randrange_args.append(args)
        if not self.randranges:
            raise AssertionError("randrange called more than scripted")
        return self.randranges.pop(0)

    def random(self):
        self.random_calls += 1
        if not self.randoms:
            raise AssertionError("random called more than scripted")
        return self.randoms.pop(0)


class TestStationaryMechanism(unittest.TestCase):
    def test_scripted_rng_fixes_politis_romano_path(self):
        # 退行: 毎ステップ一様ジャンプ化・円環外し・p_jump 取り違え・境界の <= 化・
        # seed 不渡しのいずれかで、偽RNGの過不足消費か期待DD不一致により赤
        days = _days(4)
        cap = Decimal("1000000")
        nets = [-100000, 50000, -200000, 100000]
        trades = [_trade(d, n, entry=10000) for d, n in zip(days, nets)]
        created = []

        def factory(*args, **kwargs):
            self.assertEqual(kwargs, {})
            self.assertEqual(len(args), 1)
            rng = _ScriptedRandom(args[0], [3, 1], [0.2, 0.19, 0.9])
            created.append(rng)
            return rng

        with mock.patch.object(sp3, "random", SimpleNamespace(Random=factory)):
            rep = compute_stationary_bootstrap(
                days, trades, cap, iterations=1, seed=4242, mean_block_length=5)
        self.assertEqual(len(created), 1)
        rng = created[0]
        self.assertEqual(rng.seed, 4242)
        # step0: randrange->日3。step1: 0.2 は p=1/5 未満でない->円環で日0。
        # step2: 0.19<0.2 -> randrange->日1。step3: 0.9 -> 日2。
        self.assertEqual(rng.randrange_args, [(4,), (4,)])
        self.assertEqual(rng.random_calls, 3)
        self.assertEqual(rng.randranges, [])
        self.assertEqual(rng.randoms, [])
        # 資産 1.0M -> 1.1M -> 1.0M -> 1.05M -> 0.85M、DD=(1.1-0.85)/1.1
        expected = Decimal("0.227273")
        self.assertEqual(rep.max_drawdown_ratio_p50, expected)
        self.assertEqual(rep.max_drawdown_ratio_p90, expected)
        self.assertEqual(rep.max_drawdown_ratio_p95, expected)

    def test_positive_serial_correlation_widens_block_se(self):
        # 退行: ブロックが日をまたいで連続しない (L に関わらず日単位 i.i.d. 化、
        # 円環・継続ステップの欠落) と L=5 と L=1 の SE が並び赤
        days = _days(100)
        # 10日ごとに符号が替わる (+10日, -10日, ...)、1日1トレード ±100bps
        trades = [_trade(d, 1000 if (i // 10) % 2 == 0 else -1000)
                  for i, d in enumerate(days)]
        rep_l5 = compute_stationary_bootstrap(
            days, trades, CAP, iterations=1000, seed=11, mean_block_length=5)
        rep_l1 = compute_stationary_bootstrap(
            days, trades, CAP, iterations=1000, seed=11, mean_block_length=1)
        self.assertGreater(rep_l5.expectancy_block_se_bps,
                           rep_l1.expectancy_block_se_bps)


class TestPfInfinityRank(unittest.TestCase):
    """PF CI で +∞ (損失0・利益>0) を順位に含める規約 (MINOR-2)。

    2営業日 (日0=+1000、日1=-1000)、L=5 (p_jump=0.2)。各リサンプルは
    randrange で開始 -> random 1回 (0.0 はジャンプして randrange、0.9 は
    円環で翌日へ継続)。台本:
      勝ちのみ = randrange 0, random 0.0, randrange 0 -> 日0,日0 -> PF +∞
      負けのみ = randrange 1, random 0.0, randrange 1 -> 日1,日1 -> PF 0
      混合     = randrange 0, random 0.9 -> 日0,日1 -> PF 1
      混合     = randrange 1, random 0.9 -> 日1,日0 (円環) -> PF 1
    """

    WIN_ONLY = ([0, 0], [0.0])
    LOSS_ONLY = ([1, 1], [0.0])
    MIXED_FROM_0 = ([0], [0.9])
    MIXED_FROM_1 = ([1], [0.9])

    def _run(self, script, iterations):
        days = _days(2)
        trades = [_trade(days[0], 1000), _trade(days[1], -1000)]
        randranges, randoms = [], []
        for rr, rd in script:
            randranges.extend(rr)
            randoms.extend(rd)
        created = []

        def factory(*args, **kwargs):
            rng = _ScriptedRandom(args[0], randranges, randoms)
            created.append(rng)
            return rng

        with mock.patch.object(sp3, "random", SimpleNamespace(Random=factory)):
            rep = compute_stationary_bootstrap(
                days, trades, CAP, iterations=iterations, seed=99,
                mean_block_length=5)
        self.assertEqual(len(created), 1)
        rng = created[0]
        # 偽RNGキューの過不足なし (台本どおりのリサンプルが作られたこと)
        self.assertEqual(rng.randranges, [])
        self.assertEqual(rng.randoms, [])
        self.assertEqual(rng.random_calls, iterations)
        self.assertTrue(all(a == (2,) for a in rng.randrange_args))
        return rep

    def test_infinity_enters_upper_ci_end(self):
        # 退行: +∞ リサンプルを未定義と同じく除外する旧規約に戻ると 97.5% 点が有限 (1.000000) に下振れして赤
        script = [self.WIN_ONLY, self.LOSS_ONLY, self.MIXED_FROM_0,
                  self.MIXED_FROM_1]
        rep = self._run(script, iterations=4)
        self.assertEqual(rep.profit_factor_infinite_resamples, 1)
        self.assertEqual(rep.profit_factor_undefined_resamples, 0)
        # 有限PF=[0,1,1]、m=4: low rank=max(1,ceil(0.1))=1 -> 0、
        # high rank=ceil(3.9)=4 > 有限3件 -> Infinity
        self.assertEqual(rep.profit_factor_ci95_low, Decimal("0.000000"))
        self.assertEqual(rep.profit_factor_ci95_high, Decimal("Infinity"))
        self.assertEqual(rep.to_dict()["profit_factor_ci95_high"], "Infinity")
        # 点推定は元系列 (利益1000/損失1000) で有限
        self.assertEqual(rep.profit_factor, Decimal("1.000000"))

    def test_upper_end_stays_finite_when_rank_within_finite(self):
        # 退行: +∞ が1件でもあれば上端を Infinity にする、または境界の off-by-one (rank>=有限件数で Infinity) で赤
        script = [self.WIN_ONLY]
        for i in range(39):
            script.append(self.MIXED_FROM_0 if i % 2 == 0 else self.MIXED_FROM_1)
        self.assertEqual(len(script), 40)
        rep = self._run(script, iterations=40)
        self.assertEqual(rep.profit_factor_infinite_resamples, 1)
        self.assertEqual(rep.profit_factor_undefined_resamples, 0)
        # m=40、有限39件 (全て1)。high rank=ceil(0.975*40)=39 <= 39 -> 有限の最大値
        self.assertEqual(rep.profit_factor_ci95_high, Decimal("1.000000"))
        self.assertEqual(rep.profit_factor_ci95_low, Decimal("1.000000"))


class TestAllLossesAndIterable(unittest.TestCase):
    def test_all_losses_pf_zero(self):
        # 退行: 全敗の PF を未定義扱い (None/除外) にする、または 0 以外を出すと赤
        days = _days(10)
        trades = [_trade(d, -(500 + 100 * i)) for i, d in enumerate(days)]
        rep = compute_stationary_bootstrap(days, trades, CAP, iterations=200)
        self.assertEqual(rep.status, "evaluated")
        self.assertEqual(rep.profit_factor, Decimal("0.000000"))
        self.assertEqual(rep.profit_factor_ci95_low, Decimal("0.000000"))
        self.assertEqual(rep.profit_factor_ci95_high, Decimal("0.000000"))
        self.assertEqual(rep.profit_factor_undefined_resamples, 0)
        self.assertEqual(rep.profit_factor_infinite_resamples, 0)

    def test_generator_trades_match_list(self):
        # 退行: trades を tuple 化せず2回読むと、ジェネレータ入力で点推定 PF が
        # None に欠けて (リスト入力との不一致で) 赤
        days = _days(5)
        cap = Decimal("1000000")
        trades = [_trade(days[0], 100000), _trade(days[2], -220000),
                  _trade(days[3], 50000), _trade(days[4], -30000)]
        rep_list = compute_stationary_bootstrap(days, trades, cap, iterations=100)
        rep_gen = compute_stationary_bootstrap(
            days, (t for t in trades), cap, iterations=100)
        self.assertEqual(rep_gen, rep_list)
        self.assertEqual(rep_gen.to_dict(), rep_list.to_dict())
        self.assertEqual(rep_gen.profit_factor, Decimal("0.600000"))


class TestValidation(unittest.TestCase):
    def test_invalid_inputs_rejected(self):
        # 退行: 不正入力を fail-closed に拒否しなくなると赤
        days = _days(3)
        good = [_trade(days[0], 100)]
        cases = [
            ([], good, CAP),                                   # 空の営業日
            ([days[0], days[0], days[1]], good, CAP),          # 重複日
            ([days[1], days[0], days[2]], good, CAP),          # 非昇順
            ([datetime(2025, 1, 6)] + days[1:], good, CAP),    # datetime
            (days, [_trade(date(2025, 2, 3), 100)], CAP),      # 窓外トレード
            (days, good, Decimal("0")),                        # 資本0
            (days, good, Decimal("-1")),                       # 資本負
            (days, good, Decimal("NaN")),                      # 資本NaN
            (days, good, Decimal("Infinity")),                 # 資本Inf
            (days, good, 1000000),                             # 資本が非Decimal
        ]
        for td, tr, cap in cases:
            with self.assertRaises(ValueError):
                compute_stationary_bootstrap(td, tr, cap, iterations=10)
        t = good[0]
        for bad in (
            ReplayTrade(**{**t.__dict__, "net_pnl": Decimal("NaN")}),
            ReplayTrade(**{**t.__dict__, "entry_ref": Decimal("0")}),
            ReplayTrade(**{**t.__dict__, "entry_ref": Decimal("Infinity")}),
            ReplayTrade(**{**t.__dict__, "qty": True}),
            ReplayTrade(**{**t.__dict__, "qty": 0}),
            ReplayTrade(**{**t.__dict__, "qty": 1.0}),
        ):
            with self.assertRaises(ValueError):
                compute_stationary_bootstrap(days, [bad], CAP, iterations=10)

    def test_invalid_overrides_rejected(self):
        # 退行: bool/非int/0以下の上書き値を受け入れると赤
        days = _days(3)
        good = [_trade(days[0], 100)]
        for kw in ({"iterations": 0}, {"iterations": True}, {"iterations": 10.0},
                   {"seed": 0}, {"seed": False}, {"seed": "1"},
                   {"mean_block_length": 0}, {"mean_block_length": -5},
                   {"mean_block_length": True}, {"mean_block_length": 5.0}):
            with self.assertRaises(ValueError):
                compute_stationary_bootstrap(days, good, CAP, **kw)


class TestNotConnected(unittest.TestCase):
    def test_only_g1_runner_imports_sp3(self):
        # 退行: g1_runner (G1 レポートへの診断併記) と sp6_futility (SP-6 専用統計) 以外の src から SP-3 を
        # import して合否ゲート等へ接続すると赤 (許可は g1_runner.py と sp6_futility.py だけ)
        offenders = []
        for path in (ROOT / "src" / "daytrade_bot").glob("*.py"):
            if path.name == "sp3_stationary_bootstrap.py":
                continue
            tree = ast.parse(path.read_text(encoding="utf-8"))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [a.name for a in node.names]
                if any("sp3_stationary_bootstrap" in name for name in names):
                    offenders.append(path.name)
        self.assertEqual(sorted(set(offenders)), ["g1_runner.py", "sp6_futility.py"])

    def test_report_has_no_verdict_field(self):
        # 退行: 結果に合否/判定フィールドを足すと赤
        days, trades = _concentrated()
        d = compute_stationary_bootstrap(days, trades, CAP, iterations=50).to_dict()
        self.assertEqual(d["role"], "diagnostic_only")
        for key in d:
            for bad in ("pass", "fail", "verdict", "gate", "accept", "reject"):
                self.assertNotIn(bad, key)


if __name__ == "__main__":
    unittest.main()
