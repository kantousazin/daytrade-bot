"""SP-4: 対照超過リターン診断と有効往復数監査 (合否非接続・診断専用・G1 診断併記と実OOSランナー呼び出しのみ配線)。

出典: PLAN.md SP-4。V-1 の時点未ブレイク銘柄置換対照 (M=1,000) の分布から、
同日地合いを差し引いた対照超過リターン (control variate) を OOS 診断として
算出する。V-1 Stage3 は診断出力のみという既存確定を維持し、OOS 合否ゲート化は
しない。

今回の範囲 (SP-4 の完了を主張しない):
  本モジュールは合否非接続の計算関数と結果型だけを提供する。
  G1 レポートへは診断併記のみ配線済み: g1_runner.evaluate_g1(
  sp4_control_excess=...) / G1Report が結果型を受け取り、規律定数と内部
  整合を検証して保持・出力する (計算はしない。合否・has_unevaluated に
  接続しない)。実 OOS ランナーからの呼び出しは
  g1_runner.open_and_run_oos_full_with_diagnostics だけが行う (通常コスト
  のリプレイ結果1回分から V-1 対照を既定の iterations / seed で作り、
  compute_sp4_diagnostic の集計診断だけを返す。V-1 の分布・picks 明細は
  返さない。合否には接続しない)。
  OOS 合格候補の全層通算 (PLAN 名目「24ヶ月」) の区間推定は本モジュール
  ではなく g1_runner.run_full_span_posthoc_diagnostic が担う (SP-3 の定常
  ブートストラップを既定値で再利用する再選抜不可の事後診断。実暦月数を
  層別に併記し、ちょうど24暦月は要求しない。本モジュールの計算は呼ばない)。
  src 内で本モジュールを参照するのは g1_runner.py (結果型・規律定数と、
  上記ランナーだけが呼ぶ compute_sp4_diagnostic の import) だけ (テストで
  固定)。
  G1/G2/G3 の合否・候補選択・ブラックリストには一切接続しない。
  結果に合否・判定フィールド (passed / meets_150 等) は持たせない
  (role="diagnostic_only")。

入口:
  compute_sp4_diagnostic(control, trades, *, max_positions)
    control        v1_control.ControlReport
    trades         ReplayTrade の Iterable (ジェネレータ可。一度だけ tuple 化)
    max_positions  同時保有上限 (bool でない int、2 以上)

対照超過 (control.status == "evaluated" のときのみ):
  control_mean_bps     有効反復の Gross_Mid_bps (distribution) の算術平均
  control_median_bps   中央値 (偶数件は中央2値の平均)
  excess_vs_mean_bps   actual_gross_mid_bps - control_mean_bps
  excess_vs_median_bps actual_gross_mid_bps - control_median_bps
  percentile95_bps / p_hat / iterations_requested / iterations_valid は
  ControlReport の値をそのまま併記する (再計算しない)。
  M=1,000 規律: evaluated 報告で iterations_requested が
  v1_control.DEFAULT_ITERATIONS と一致しなければ ValueError。
  distribution 長と iterations_valid の不一致、空分布、非 Decimal・非有限値、
  actual / percentile95 / p_hat の欠落は fail-closed に ValueError。
  not_evaluated のときは数値を捏造せず超過系・平均・中央値は None
  (分布が空・iterations_valid=0 であることは検査する)。この場合も
  有効往復数監査は実施して返す。

有効往復数監査:
  effective_round_trips = len(trades)。前提: ReplayTrade は replay が生成する
  完結した往復 (エントリーと決済の対) のみであり、未約定・棄却は含まれない。
  N>=150 の判定フラグは作らない (合否接続回避)。件数と定数
  REQUIRED_ROUND_TRIPS=150 を併記するまでに留める。
  同時保有は [entry_time, exit_time) の半開区間で数える (同刻の決済と新規は
  重ならない。同刻では決済を新規より先に処理する)。max_concurrent_positions
  を出し、max_positions 超過、exit_time < entry_time、naive/aware 混在は
  ValueError。
  同刻決済 (exit_time == entry_time) は受理し、有効往復数に数える。replay は
  エントリー足でのストップ (ENTRY_BAR_STOP_HIT) や E4 強制決済のギャップ
  ストップで、この形の往復を正規に生成する。

  限界 (同刻決済の過小評価): 長さ0の区間 [t, t) は半開区間では同時保有へ
  寄与0になる。しかし replay は同じ足でエントリー約定 (step2) を決済
  (step3) より先に処理するため、長さ0の玉は同刻に入った別の玉と実際には
  同時に枠を占めている。したがって本監査の max_concurrent_positions は
  同刻決済を含む場合に実際の同時保有を過小評価しうる (甘い側)。

未証明事項 (結果 notes にも記載):
  フェーズ2の現物余力・優先順位そのものはトレード列だけでは証明できない。
  本監査が確認するのは同時保有上限との整合のみであり、入力トレード列が
  replay の生成列であることの証明でもない。

現物限定。実データを読まない。実口座接続・実発注のコードは含まない。
"""
from __future__ import annotations

from dataclasses import dataclass, fields
from datetime import datetime
from decimal import Decimal
from typing import Iterable

from .replay import ReplayTrade
from .v1_control import DEFAULT_ITERATIONS, ControlReport

ROLE = "diagnostic_only"
REQUIRED_ROUND_TRIPS = 150
MIN_MAX_POSITIONS = 2

NOTES: tuple[str, ...] = (
    "diagnostic_only: 合否・候補選択・ブラックリストに接続しない",
    "effective_round_trips は ReplayTrade が完結した往復のみという前提での件数。"
    "150 判定フラグは持たない (件数と required_round_trips の併記のみ)",
    "同時保有は [entry_time, exit_time) 半開区間で計数し max_positions との整合のみ確認",
    "同刻決済 (exit_time == entry_time) は受理し往復数に数えるが、長さ0区間は"
    "同時保有へ寄与0。replay は同じ足でエントリー約定を決済より先に処理するため、"
    "同刻に入った別の玉と実際には同時に枠を占めており、同時保有は過小評価"
    "(甘い側) になりうる",
    "フェーズ2現物余力・優先順位そのものはトレード列だけでは証明できず、"
    "入力が replay 生成列であることの証明でもない",
    "G1 レポートへは診断併記のみ配線済み (合否非接続)。"
    "実 OOS ランナー呼び出しは g1_runner.open_and_run_oos_full_with_diagnostics "
    "のみ (OOS 窓1回分)。全層通算 (名目24ヶ月) の区間推定は本診断ではなく "
    "g1_runner.run_full_span_posthoc_diagnostic (SP-3 再利用の事後診断) が担う",
)


@dataclass(frozen=True)
class Sp4Diagnostic:
    role: str                                  # 常に "diagnostic_only"
    status: str                                # "evaluated" | "not_evaluated"
    actual_gross_mid_bps: Decimal | None
    control_mean_bps: Decimal | None
    control_median_bps: Decimal | None
    excess_vs_mean_bps: Decimal | None
    excess_vs_median_bps: Decimal | None
    percentile95_bps: Decimal | None
    p_hat: Decimal | None
    iterations_requested: int
    iterations_valid: int
    effective_round_trips: int
    required_round_trips: int
    max_positions: int
    max_concurrent_positions: int
    notes: tuple[str, ...]

    def to_dict(self) -> dict:
        out: dict = {}
        for f in fields(self):
            v = getattr(self, f.name)
            if isinstance(v, Decimal):
                out[f.name] = str(v)
            elif isinstance(v, tuple):
                out[f.name] = list(v)
            else:
                out[f.name] = v
        return out


def _is_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _finite_decimal(v, name: str) -> Decimal:
    if not isinstance(v, Decimal):
        raise ValueError(f"sp4: {name} must be Decimal, got {type(v).__name__}")
    if not v.is_finite():
        raise ValueError(f"sp4: {name} must be finite Decimal, got {v}")
    return v


def _median(ordered: list[Decimal]) -> Decimal:
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / Decimal(2)


def _audit_concurrency(trades: tuple, max_positions: int) -> int:
    events: list[tuple[datetime, int]] = []
    aware: bool | None = None
    for i, t in enumerate(trades):
        if not isinstance(t, ReplayTrade):
            raise ValueError(f"sp4: trades[{i}] is not ReplayTrade")
        if not isinstance(t.entry_time, datetime) or not isinstance(t.exit_time, datetime):
            raise ValueError(f"sp4: trades[{i}] entry_time/exit_time must be datetime")
        for ts in (t.entry_time, t.exit_time):
            this_aware = ts.tzinfo is not None and ts.utcoffset() is not None
            if aware is None:
                aware = this_aware
            elif aware != this_aware:
                raise ValueError("sp4: naive and aware datetimes mixed in trades")
        # 同刻決済 (exit == entry) は replay が正規に生成するため受理する
        # (長さ0区間は同時保有へ寄与0。過小評価の限界はモジュール docstring/NOTES)。
        if t.exit_time < t.entry_time:
            raise ValueError(f"sp4: trades[{i}] exit_time < entry_time ({t.code})")
        # 半開区間: 同刻では決済 (-1) を新規 (+1) より先に処理する
        events.append((t.entry_time, 1))
        events.append((t.exit_time, -1))
    events.sort(key=lambda e: (e[0], e[1]))
    current = 0
    peak = 0
    for _, delta in events:
        current += delta
        if current > peak:
            peak = current
    if peak > max_positions:
        raise ValueError(
            f"sp4: concurrent positions {peak} exceed max_positions {max_positions}")
    return peak


def compute_sp4_diagnostic(control: ControlReport, trades: Iterable[ReplayTrade], *,
                           max_positions: int) -> Sp4Diagnostic:
    """SP-4 対照超過診断と有効往復数監査を計算する (合否非接続)。"""
    if not _is_int(max_positions) or max_positions < MIN_MAX_POSITIONS:
        raise ValueError(
            f"sp4: max_positions must be int >= {MIN_MAX_POSITIONS} (not bool), "
            f"got {max_positions!r}")
    if not isinstance(control, ControlReport):
        raise ValueError("sp4: control must be v1_control.ControlReport")
    if trades is None:
        raise ValueError("sp4: trades must be an iterable of ReplayTrade")
    trade_tuple = tuple(trades)
    max_concurrent = _audit_concurrency(trade_tuple, max_positions)

    if not _is_int(control.iterations_requested):
        raise ValueError("sp4: control.iterations_requested must be int")
    if not _is_int(control.iterations_valid) or control.iterations_valid < 0:
        raise ValueError("sp4: control.iterations_valid must be non-negative int")
    if not isinstance(control.distribution, tuple):
        raise ValueError("sp4: control.distribution must be tuple")

    common = dict(
        role=ROLE,
        iterations_requested=control.iterations_requested,
        iterations_valid=control.iterations_valid,
        effective_round_trips=len(trade_tuple),
        required_round_trips=REQUIRED_ROUND_TRIPS,
        max_positions=max_positions,
        max_concurrent_positions=max_concurrent,
        notes=NOTES,
    )

    if control.status == "not_evaluated":
        if control.distribution or control.iterations_valid != 0:
            raise ValueError(
                "sp4: not_evaluated control must have empty distribution and "
                "iterations_valid=0")
        actual = control.actual_gross_mid_bps
        if actual is not None:
            actual = _finite_decimal(actual, "control.actual_gross_mid_bps")
        return Sp4Diagnostic(
            status="not_evaluated", actual_gross_mid_bps=actual,
            control_mean_bps=None, control_median_bps=None,
            excess_vs_mean_bps=None, excess_vs_median_bps=None,
            percentile95_bps=None, p_hat=None, **common)

    if control.status != "evaluated":
        raise ValueError(f"sp4: unknown control.status {control.status!r}")

    if control.iterations_requested != DEFAULT_ITERATIONS:
        raise ValueError(
            f"sp4: evaluated control must use M={DEFAULT_ITERATIONS} iterations, "
            f"got {control.iterations_requested}")
    if not control.distribution:
        raise ValueError("sp4: evaluated control has empty distribution")
    if len(control.distribution) != control.iterations_valid:
        raise ValueError(
            f"sp4: distribution length {len(control.distribution)} != "
            f"iterations_valid {control.iterations_valid}")
    if control.iterations_valid > control.iterations_requested:
        raise ValueError("sp4: iterations_valid exceeds iterations_requested")
    if control.actual_gross_mid_bps is None:
        raise ValueError("sp4: evaluated control missing actual_gross_mid_bps")
    actual = _finite_decimal(control.actual_gross_mid_bps,
                             "control.actual_gross_mid_bps")
    if control.percentile95_bps is None:
        raise ValueError("sp4: evaluated control missing percentile95_bps")
    p95 = _finite_decimal(control.percentile95_bps, "control.percentile95_bps")
    if control.p_hat is None:
        raise ValueError("sp4: evaluated control missing p_hat")
    p_hat = _finite_decimal(control.p_hat, "control.p_hat")
    dist = [_finite_decimal(v, f"control.distribution[{i}]")
            for i, v in enumerate(control.distribution)]

    mean = sum(dist, Decimal(0)) / Decimal(len(dist))
    median = _median(sorted(dist))
    return Sp4Diagnostic(
        status="evaluated", actual_gross_mid_bps=actual,
        control_mean_bps=mean, control_median_bps=median,
        excess_vs_mean_bps=actual - mean, excess_vs_median_bps=actual - median,
        percentile95_bps=p95, p_hat=p_hat, **common)
