"""SP-3: 日次損益系列への定常ブートストラップ診断 (合否非接続・診断専用)。

範囲:
  本モジュールは計算と結果の型だけを提供し、判定は持たない。src 内で本
  モジュールを import するのは g1_runner と sp6_futility だけである。
  sp6_futility (SP-6 Stage 1.5 futility) が使うのは、SP-6 専用の統計関数
  compute_futility_upper_bounds・その結果型 FutilityUpperBounds・片側95%
  分位点 FUTILITY_UPPER_Q・規律定数、および入力検証の非公開ヘルパー
  (_validate_days / _validated_trade) に限る。棄却/継続の判定と閾値は
  sp6_futility 側にあり、本モジュールには無い。
  g1_runner が import するのは結果型 StationaryBootstrapReport・
  規律定数・CI 分位点定数 (CI95_Q_LOW / CI95_Q_HIGH)・計算関数
  compute_stationary_bootstrap に限る。計算関数を呼ぶのは g1_runner の
  次の3関数だけで、いずれも規律定数の既定値で計算する:
    - 実 OOS ランナー open_and_run_oos_full_with_sp3 /
      open_and_run_oos_full_with_diagnostics: 確定済みOOS窓と完全一致した
      営業日列と通常コストの同じ ReplayResult の trades から計算し、
      evaluate_g1 へ添付できる診断として返す。
    - G1 合格候補の全期間事後診断 run_full_span_posthoc_diagnostic:
      split_layers の全層を通した営業日列と、全層を資金通しで1回回した
      通常コストのリプレイ結果の trades から計算する (開封・試行計上を
      せず、evaluate_g1 / G1Report には接続しない)。
  G1/G2/G3 の合否ゲート
  (G1Report.passed / has_unevaluated を含む)・候補選択・ブラックリスト
  には一切接続しない。
  結果に合否・判定フィールドは持たせない (role="diagnostic_only")。

役割分担:
  V-2追補2 の luck_band (v2_luck_band.py) は日次中心化した i.i.d. 日次
  復元抽出による検出力診断で、本モジュールとは別物として併存する。
  SP-3 は日次系列の系列相関・同日集中を保つブロック再標本化により、
  期待値bps・PF の CI、日次系列最大DDの分布、実証 DEFF を出す。

禁止事項 (PLAN SP-3):
  単純トレード単位ブートストラップ、およびトレード単位シャッフルによる
  最大DD算出は行わない。i.i.d. トレード単位は DEFF の分母となる
  標準誤差の解析式 (標本標準偏差/sqrt(N)) にのみ使い、再標本化はしない。

入力:
  trading_days  ノートレード日を含む営業日列。空でない・重複なし・厳密に
                昇順・date 型 (datetime 不可)。
  trades        ReplayTrade の Iterable (ジェネレータ可。内部で一度だけ tuple
                化してから読む)。trading_date が trading_days 外なら ValueError。
                net_pnl / entry_ref は有限 Decimal、entry_ref>0、qty は bool で
                ない正 int。
  initial_capital 有限正の Decimal。
  不正入力はすべて fail-closed に ValueError。

規律定数:
  MEAN_BLOCK_LENGTH=5 (営業日)、DEFAULT_ITERATIONS=2000、DEFAULT_SEED 固定。
  引数 mean_block_length / iterations / seed の上書きはテスト用であり、
  正式評価の調整手段ではない (正式評価は既定値のみ)。不正値 (bool、
  非 int、0 以下) は ValueError。

定常ブートストラップ (Politis-Romano):
  営業日系列を円環とみなし、開始位置を一様に選ぶ。以後の各ステップで
  確率 p=1/L で一様な新規開始位置へ飛び、それ以外は翌営業日 (円環) へ
  進む。1リサンプルは元の営業日数と同じ長さ。日を単位に、その日の全
  トレードを丸ごと運ぶ (同日トレードを分散させない)。期待値・PF・最大DD
  は同一のリサンプル列から算出する。

指標:
  期待値bps   1トレードあたり net_pnl/(entry_ref*qty)*10000。リサンプルでは
              運ばれた全トレードのプール平均。トレード0件のリサンプルは
              未定義として件数を数え、CI 母数から除外する。
  PF          トレード単位の総利益/総損失絶対値 (net_pnl)。既存 PF 規約
              (replay / g1_runner) に合わせ、損失0・利益>0 は +∞
              (Decimal("Infinity"))、真の 0/0 (トレード0件、またはトレードは
              あるが総利益=総損失=0) は未定義とする。点推定も同じ規約で、+∞ は
              Decimal("Infinity")、未定義は None。リサンプルは未定義件数
              (profit_factor_undefined_resamples) と +∞ 件数
              (profit_factor_infinite_resamples) を分けて数え、CI 母数は
              m = iterations - 未定義 (有限 + +∞)。+∞ は有限値の上位に順位付け
              し (除外しない)、最近順位が有限件数を超えた端だけ
              Decimal("Infinity")、超えなければ有限値の該当順位を返す。m=0 なら
              両端 None。float の inf をソートに混ぜず、件数と順位で明示的に
              決める。
  最大DD      日次 net_pnl を initial_capital 起点で累積した資産系列
              (起点を含む) のランニングピークからの最大下落率を「比率」で
              表す (0.2 = 20%)。フィールド名は *_ratio で統一。ピークは
              起点 (正) 以上なので常に正であり、資産が0以下になってもクリップ
              や打ち切りはせず定義どおり (peak-equity)/peak を出す
              (この場合 1.0 以上になる)。
  実証DEFF    (ブロック期待値bps の標準誤差 / i.i.d. トレード単位標準誤差)^2。
              i.i.d. SE = トレードbps の標本標準偏差 (ddof=1)/sqrt(N)。
              ブロック SE = 定義できたリサンプル平均の標本標準偏差 (ddof=1)。
              N<2、i.i.d. 分散0、ブロック側の定義済みリサンプル<2 の場合は None。

パーセンタイル:
  最近順位法 (nearest-rank) に固定: 昇順 n 件の rank=max(1, ceil(q*n)) 番目。
  q は有理数で厳密計算する (浮動小数の端数で順位がずれない)。
  CI は 2.5%/97.5% 点、最大DD は 50/90/95% 点。
  SP-6 の片側95%上限は FUTILITY_UPPER_Q=95/100 点 (97.5% 点は流用しない)。

SP-6 専用統計 compute_futility_upper_bounds:
  引数は営業日列・通常コストのトレード・コスト2倍トレードだけで、反復数・
  シード・L・分位点の上書き口は持たない (規律定数の既定値のみ)。入力検証は
  上と同じ (_validate_days / _validated_trade)。日ごとの集計は Decimal で
  合算してから float へ1回だけ変換する (トレードの入力順に依存しない)。
  通常とコスト2倍は compute_stationary_bootstrap と共通の経路ヘルパー
  _stationary_path が作る同じ1本の位置列で同時に集計する。
    PF 上限       通常コストの PF (規約は上の PF と同じ) の 95% 点。
                  母数 m=0 なら None。
    コスト2倍上限  再標本日列 (元と同じ n 日) 全体の日次純損益総和 (円)
                  の 95% 点。常に定義できる。
  出力は上と同じ6桁丸め。判定・閾値は持たない。

数値:
  リサンプル計算は float、点推定は Decimal で行い、有限の出力はすべて
  小数点以下6桁 (ROUND_HALF_EVEN) の Decimal に丸める。PF の +∞ だけは
  Decimal("Infinity") のまま出す (to_dict では "Infinity")。NaN・-∞ は
  黙って通さず ValueError。
  トレード0件は status="not_evaluated" とし、数値は捏造せず None
  (営業日数等の構造情報のみ返す)。
"""

from __future__ import annotations

import math
import random
import statistics
from dataclasses import dataclass
from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext
from fractions import Fraction
from typing import Iterable, Sequence

from .replay import ReplayTrade

MEAN_BLOCK_LENGTH = 5
DEFAULT_ITERATIONS = 2_000
DEFAULT_SEED = 20261216

_QUANT = Decimal("0.000001")
_BPS = Decimal("10000")
# CI の分位点 (2.5% / 97.5%)。g1_runner は SP-3 添付報告の PF CI 順位検証で
# これを import して使う (値を二重定義しない)。
CI95_Q_LOW = Fraction(25, 1000)
CI95_Q_HIGH = Fraction(975, 1000)
_Q_DD = (Fraction(1, 2), Fraction(9, 10), Fraction(95, 100))
# SP-6 futility の片側95%上限の分位点 (_Q_DD とは独立に固定する)。
FUTILITY_UPPER_Q = Fraction(95, 100)
_INF = Decimal("Infinity")


def _q(x: float | Decimal | None) -> Decimal | None:
    """出力丸め (小数点以下6桁・偶数丸め) を一箇所に固定する。

    Decimal の +∞ (PF の規約値) だけはそのまま返す。それ以外の非有限
    (NaN・-∞・float の inf/nan) は黙って通さず ValueError。
    """
    if x is None:
        return None
    if isinstance(x, Decimal):
        if x.is_infinite() and not x.is_signed():
            return _INF
        d = x
    else:
        if not math.isfinite(x):
            raise ValueError(f"non-finite float output {x!r}")
        d = Decimal(repr(float(x)))
    if not d.is_finite():
        raise ValueError(f"non-finite Decimal output {d!r}")
    with localcontext() as ctx:
        ctx.prec = 60
        return d.quantize(_QUANT, rounding=ROUND_HALF_EVEN)


def _rank(q: Fraction, n: int) -> int:
    """最近順位法の順位 (1 始まり)。q は Fraction で厳密に計算する。"""
    return max(1, math.ceil(q * n))


def _nearest_rank(sorted_vals: Sequence[float], q: Fraction) -> float:
    return sorted_vals[_rank(q, len(sorted_vals)) - 1]


def _pf_ci_end(sorted_finite: Sequence[float], n_inf: int,
               q: Fraction) -> Decimal | None:
    """PF CI の一端。+∞ を有限値の上位に置いた順位で明示的に決める。

    母数 m = 有限件数 + +∞件数 (未定義は含まない)。m=0 なら None。
    rank > 有限件数 なら Decimal("Infinity")、それ以外は有限値の該当順位。
    """
    m = len(sorted_finite) + n_inf
    if m == 0:
        return None
    rank = _rank(q, m)
    if rank > len(sorted_finite):
        return _INF
    return _q(sorted_finite[rank - 1])


def _positive_int(name: str, v) -> int:
    if isinstance(v, bool) or not isinstance(v, int) or v <= 0:
        raise ValueError(f"{name} must be a positive int (not bool)")
    return v


def _finite_decimal(name: str, v) -> Decimal:
    if not isinstance(v, Decimal) or not v.is_finite():
        raise ValueError(f"{name} must be a finite Decimal")
    return v


@dataclass(frozen=True)
class StationaryBootstrapReport:
    status: str  # "evaluated" / "not_evaluated"
    days: int
    no_trade_days: int
    trade_count: int
    iterations: int
    seed: int
    mean_block_length: int
    expectancy_bps: Decimal | None
    expectancy_ci95_low_bps: Decimal | None
    expectancy_ci95_high_bps: Decimal | None
    expectancy_undefined_resamples: int | None
    expectancy_block_se_bps: Decimal | None
    expectancy_iid_se_bps: Decimal | None
    empirical_deff: Decimal | None
    profit_factor: Decimal | None
    profit_factor_ci95_low: Decimal | None
    profit_factor_ci95_high: Decimal | None
    profit_factor_undefined_resamples: int | None
    profit_factor_infinite_resamples: int | None
    max_drawdown_ratio_observed: Decimal | None
    max_drawdown_ratio_p50: Decimal | None
    max_drawdown_ratio_p90: Decimal | None
    max_drawdown_ratio_p95: Decimal | None
    role: str = "diagnostic_only"

    def to_dict(self) -> dict:
        out = {}
        for k, v in self.__dict__.items():
            out[k] = str(v) if isinstance(v, Decimal) else v
        return out


def _validate_days(trading_days: Sequence[date]) -> tuple[date, ...]:
    days = tuple(trading_days)
    if not days:
        raise ValueError("trading_days must not be empty")
    for d in days:
        if not isinstance(d, date) or isinstance(d, datetime):
            raise ValueError("trading_days must be date (not datetime)")
    if len(set(days)) != len(days):
        raise ValueError("trading_days must not contain duplicates")
    for a, b in zip(days, days[1:]):
        if not a < b:
            raise ValueError("trading_days must be strictly ascending")
    return days


def _validated_trade(t, index: dict) -> tuple[int, Decimal, Decimal]:
    """トレード1件を検証し (営業日位置, net_pnl, entry_ref) を返す。"""
    if not isinstance(t, ReplayTrade):
        raise ValueError("trades must be ReplayTrade")
    i = index.get(t.trading_date)
    if i is None or isinstance(t.trading_date, datetime):
        raise ValueError(f"trade date {t.trading_date!r} outside trading_days")
    net = _finite_decimal("net_pnl", t.net_pnl)
    entry = _finite_decimal("entry_ref", t.entry_ref)
    if entry <= 0:
        raise ValueError("entry_ref must be positive")
    if isinstance(t.qty, bool) or not isinstance(t.qty, int) or t.qty <= 0:
        raise ValueError("qty must be a positive int (not bool)")
    return i, net, entry


def _stationary_path(rng, n: int, p_jump: float) -> list[int]:
    """1リサンプル分の営業日位置列 (Politis-Romano、円環)。

    乱数の消費順: 開始の randrange(n)、以後の各ステップで random() を1回、
    ジャンプ時だけ randrange(n) を追加で1回。
    """
    pos = rng.randrange(n)
    path = [pos]
    for _ in range(1, n):
        if rng.random() < p_jump:
            pos = rng.randrange(n)
        else:
            pos = (pos + 1) % n
        path.append(pos)
    return path


def _max_dd_ratio_float(capital: float, pnls: Sequence[float]) -> float:
    equity = peak = capital
    worst = 0.0
    for p in pnls:
        equity += p
        if equity > peak:
            peak = equity
        dd = (peak - equity) / peak
        if dd > worst:
            worst = dd
    return worst


def _max_dd_ratio_decimal(capital: Decimal, pnls: Sequence[Decimal]) -> Decimal:
    equity = peak = capital
    worst = Decimal("0")
    with localcontext() as ctx:
        ctx.prec = 60
        for p in pnls:
            equity += p
            if equity > peak:
                peak = equity
            dd = (peak - equity) / peak
            if dd > worst:
                worst = dd
    return worst


def compute_stationary_bootstrap(
        trading_days: Sequence[date],
        trades: Iterable[ReplayTrade],
        initial_capital: Decimal,
        iterations: int = DEFAULT_ITERATIONS,
        seed: int = DEFAULT_SEED,
        mean_block_length: int = MEAN_BLOCK_LENGTH,
) -> StationaryBootstrapReport:
    """SP-3 診断を計算する。合否には接続しない (モジュール docstring 参照)。"""
    _positive_int("iterations", iterations)
    _positive_int("seed", seed)
    _positive_int("mean_block_length", mean_block_length)
    days = _validate_days(trading_days)
    capital = _finite_decimal("initial_capital", initial_capital)
    if capital <= 0:
        raise ValueError("initial_capital must be positive")
    # trades は検証ループと点推定で2回読むため、一度だけ tuple 化する
    # (ジェネレータ入力で点推定 PF 等が黙って欠けるのを防ぐ)。
    trades = tuple(trades)

    index ={d: i for i, d in enumerate(days)}
    n = len(days)
    trade_bps: list[Decimal] = []
    day_pnl_dec = [Decimal("0")] * n
    day_bps_sum = [0.0] * n
    day_count = [0] * n
    day_profit = [0.0] * n
    day_loss = [0.0] * n
    day_pnl = [0.0] * n
    for t in trades:
        i, net, entry = _validated_trade(t, index)
        bps = net / (entry * t.qty) * _BPS
        trade_bps.append(bps)
        day_pnl_dec[i] += net
        day_bps_sum[i] += float(bps)
        day_count[i] += 1
        if net > 0:
            day_profit[i] += float(net)
        elif net < 0:
            day_loss[i] += float(-net)
        day_pnl[i] += float(net)

    n_trades = len(trade_bps)
    no_trade_days = sum(1 for c in day_count if c == 0)
    if n_trades == 0:
        return StationaryBootstrapReport(
            status="not_evaluated", days=n, no_trade_days=no_trade_days,
            trade_count=0, iterations=iterations, seed=seed,
            mean_block_length=mean_block_length,
            expectancy_bps=None, expectancy_ci95_low_bps=None,
            expectancy_ci95_high_bps=None,
            expectancy_undefined_resamples=None,
            expectancy_block_se_bps=None, expectancy_iid_se_bps=None,
            empirical_deff=None, profit_factor=None,
            profit_factor_ci95_low=None, profit_factor_ci95_high=None,
            profit_factor_undefined_resamples=None,
            profit_factor_infinite_resamples=None,
            max_drawdown_ratio_observed=None, max_drawdown_ratio_p50=None,
            max_drawdown_ratio_p90=None, max_drawdown_ratio_p95=None)

    # 点推定 (Decimal)
    expectancy = sum(trade_bps) / Decimal(n_trades)
    gross_profit = sum((t.net_pnl for t in trades if t.net_pnl > 0), Decimal("0"))
    gross_loss = sum((-t.net_pnl for t in trades if t.net_pnl < 0), Decimal("0"))
    if gross_loss > 0:
        pf_point = gross_profit / gross_loss
    elif gross_profit > 0:
        pf_point = _INF  # 損失0・利益>0 は +∞ (既存 PF 規約)
    else:
        pf_point = None  # 総利益=総損失=0 は未定義
    dd_observed = _max_dd_ratio_decimal(capital, day_pnl_dec)

    if n_trades >= 2:
        iid_sd = statistics.stdev(float(b) for b in trade_bps)
        iid_se = iid_sd / math.sqrt(n_trades)
    else:
        iid_se = None

    # 定常ブートストラップ (Politis-Romano、円環、日単位で丸ごと運ぶ)
    rng = random.Random(seed)
    p_jump = 1.0 / mean_block_length
    cap_f = float(capital)
    means: list[float] = []
    pfs: list[float] = []
    dds: list[float] = []
    exp_undef = 0
    pf_undef = 0
    pf_inf = 0
    for _ in range(iterations):
        s_bps = 0.0
        cnt = 0
        prof = 0.0
        loss = 0.0
        pnls = []
        for pos in _stationary_path(rng, n, p_jump):
            s_bps += day_bps_sum[pos]
            cnt += day_count[pos]
            prof += day_profit[pos]
            loss += day_loss[pos]
            pnls.append(day_pnl[pos])
        if cnt == 0:
            exp_undef += 1
        else:
            means.append(s_bps / cnt)
        # day_profit / day_loss は正値だけの和なので 0.0 は「該当トレード無し」
        if cnt == 0 or (prof == 0.0 and loss == 0.0):
            pf_undef += 1  # 真の 0/0
        elif loss == 0.0:
            pf_inf += 1  # 損失0・利益>0 は +∞ (順位には含める)
        else:
            pfs.append(prof / loss)
        dds.append(_max_dd_ratio_float(cap_f, pnls))

    means.sort()
    pfs.sort()
    dds.sort()
    ci_lo = _nearest_rank(means, CI95_Q_LOW) if means else None
    ci_hi = _nearest_rank(means, CI95_Q_HIGH) if means else None
    pf_lo = _pf_ci_end(pfs, pf_inf, CI95_Q_LOW)
    pf_hi = _pf_ci_end(pfs, pf_inf, CI95_Q_HIGH)
    block_se = statistics.stdev(means) if len(means) >= 2 else None
    if iid_se is None or iid_se == 0.0 or block_se is None:
        deff = None
    else:
        deff = (block_se / iid_se) ** 2
    dd50, dd90, dd95 = (_nearest_rank(dds, q) for q in _Q_DD)

    return StationaryBootstrapReport(
        status="evaluated", days=n, no_trade_days=no_trade_days,
        trade_count=n_trades, iterations=iterations, seed=seed,
        mean_block_length=mean_block_length,
        expectancy_bps=_q(expectancy),
        expectancy_ci95_low_bps=_q(ci_lo),
        expectancy_ci95_high_bps=_q(ci_hi),
        expectancy_undefined_resamples=exp_undef,
        expectancy_block_se_bps=_q(block_se),
        expectancy_iid_se_bps=_q(iid_se),
        empirical_deff=_q(deff),
        profit_factor=_q(pf_point),
        profit_factor_ci95_low=pf_lo,
        profit_factor_ci95_high=pf_hi,
        profit_factor_undefined_resamples=pf_undef,
        profit_factor_infinite_resamples=pf_inf,
        max_drawdown_ratio_observed=_q(dd_observed),
        max_drawdown_ratio_p50=_q(dd50),
        max_drawdown_ratio_p90=_q(dd90),
        max_drawdown_ratio_p95=_q(dd95),
    )


@dataclass(frozen=True)
class FutilityUpperBounds:
    """SP-6 専用統計の結果 (判定・閾値は持たない)。"""
    days: int
    trade_count: int
    cost2x_trade_count: int
    iterations: int
    seed: int
    mean_block_length: int
    upper_quantile: Fraction
    profit_factor_upper95: Decimal | None
    profit_factor_undefined_resamples: int
    profit_factor_infinite_resamples: int
    cost2x_net_pnl_sum_upper95: Decimal


def compute_futility_upper_bounds(
        trading_days: Sequence[date],
        trades: Iterable[ReplayTrade],
        cost2x_trades: Iterable[ReplayTrade],
) -> FutilityUpperBounds:
    """SP-6 の片側95%上限を計算する (モジュール docstring 参照)。

    規律定数 (MEAN_BLOCK_LENGTH / DEFAULT_ITERATIONS / DEFAULT_SEED /
    FUTILITY_UPPER_Q) の上書き口は持たない。
    """
    days = _validate_days(trading_days)
    trades = tuple(trades)
    cost2x_trades = tuple(cost2x_trades)
    index = {d: i for i, d in enumerate(days)}
    n = len(days)
    zero = Decimal("0")
    profit_dec = [zero] * n
    loss_dec = [zero] * n
    pnl2_dec = [zero] * n
    with localcontext() as ctx:
        ctx.prec = 60
        for t in trades:
            i, net, _ = _validated_trade(t, index)
            if net > 0:
                profit_dec[i] += net
            elif net < 0:
                loss_dec[i] += -net
        for t in cost2x_trades:
            i, net, _ = _validated_trade(t, index)
            pnl2_dec[i] += net
    # 日次集計は Decimal 合算後に float へ1回だけ変換する。
    day_profit = [float(x) for x in profit_dec]
    day_loss = [float(x) for x in loss_dec]
    day_pnl2 = [float(x) for x in pnl2_dec]

    rng = random.Random(DEFAULT_SEED)
    p_jump = 1.0 / MEAN_BLOCK_LENGTH
    pfs: list[float] = []
    sums2: list[float] = []
    pf_undef = 0
    pf_inf = 0
    for _ in range(DEFAULT_ITERATIONS):
        prof = 0.0
        loss = 0.0
        s2 = 0.0
        # 通常とコスト2倍を同じ1本の位置列で同時に集計する。
        for pos in _stationary_path(rng, n, p_jump):
            prof += day_profit[pos]
            loss += day_loss[pos]
            s2 += day_pnl2[pos]
        if prof == 0.0 and loss == 0.0:
            pf_undef += 1  # 真の 0/0
        elif loss == 0.0:
            pf_inf += 1  # 損失0・利益>0 は +∞ (順位には含める)
        else:
            pfs.append(prof / loss)
        sums2.append(s2)

    pfs.sort()
    sums2.sort()
    return FutilityUpperBounds(
        days=n, trade_count=len(trades), cost2x_trade_count=len(cost2x_trades),
        iterations=DEFAULT_ITERATIONS, seed=DEFAULT_SEED,
        mean_block_length=MEAN_BLOCK_LENGTH, upper_quantile=FUTILITY_UPPER_Q,
        profit_factor_upper95=_pf_ci_end(pfs, pf_inf, FUTILITY_UPPER_Q),
        profit_factor_undefined_resamples=pf_undef,
        profit_factor_infinite_resamples=pf_inf,
        cost2x_net_pnl_sum_upper95=_q(_nearest_rank(sums2, FUTILITY_UPPER_Q)),
    )
