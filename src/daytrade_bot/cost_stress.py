"""CM-3 — 条件付き時刻・裾ストレスモデル M3＋Stage2複数コストモデル
安定性ゲート／ミニマックス選抜 (フェーズ0)。

出典: PLAN.md CM-3 (2026-12-08 日次自己改善・コスト前提レビューで確定)。
  - M1 = 本モデル (CM-1: max(2tick, 5.0bps) × multiplier)
  - M2 = M1 × 2 (cost_multiplier=2)
  - M3 = M1 (multiplier=1) ＋ U字時刻帯の片道 +2.5bps ＋ 裾加算
      * U字時刻帯: 09:00–09:15 / 11:15–11:30 / 15:15–15:30
        (開始含む・終了含まない。約定時刻が帯内の脚にのみ加算)
      * 裾加算: シグナルバーレンジ ≧ 50bps の急伸エントリーの買脚、
        またはストップ決済 (STOP_LOSS) の売脚に、片道 +max(2tick, 5bps)
  - M3 係数は全候補共通の固定ストレス規約であり、候補ごとに
    チューニングしない (DSR 試行回数への計上は 0)。
  - Stage2 安定性ゲート: M3 で PF ≧ 1.10 かつ純期待値 (1トレード平均
    純損益) > 0 を必須とし、未達候補は自動棄却する。
  - ミニマックス選抜: ゲート通過候補の中で min(PF_M1, PF_M2, PF_M3)
    が最大の候補を Stage3 送り出し優先とする。PF_M1 順位とミニマックス
    順位の反転は診断として出力する (合否には使わない)。

評価方式: ReplayTrade の参照価格 (entry_ref / exit_ref) から各モデルで
約定価格を再構成する再価格付け (re-pricing) で、3モデルを同一規約で
比較する。スプレッドは 0 (未注入) とし、手数料は CostConfig の
commission (multiplier は各モデルの定義に従う: M2 のみ 2 倍)。
トレード0件の候補は not_evaluated とし、値を捏造しない。

現物限定・ブラックリストには触れない。実口座接続・実発注のコードは含まない。
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import time
from decimal import Decimal
from typing import Mapping, Sequence

from .backtester import CostModel
from .config import CostConfig, tick_size
from .replay import ExitReason, ReplayTrade
from .stage_diagnostics import StageDiagnostics, compute_stage_diagnostics

# --- M3 固定ストレス規約 (チューニング禁止・全候補共通) -------------------
M3_TIME_BAND_RATE = Decimal("0.00025")        # U字時刻帯の片道加算 = 2.5bps
M3_TAIL_FLOOR_RATE = Decimal("0.0005")        # 裾加算の下限 = 5.0bps
M3_TAIL_TICKS = 2                             # 裾加算 = max(2tick, 5bps)
M3_SURGE_RANGE_BPS = Decimal("50")            # 急伸エントリー判定 (シグナルバーレンジ)
M3_GATE_MIN_PF = Decimal("1.10")              # Stage2 安定性ゲートの M3 PF 下限

# (開始, 終了, ラベル): 開始含む・終了含まない
TIME_BANDS: tuple[tuple[time, time, str], ...] = (
    (time(9, 0), time(9, 15), "band:0915_open"),
    (time(11, 15), time(11, 30), "band:1130_morning_close"),
    (time(15, 15), time(15, 30), "band:1530_close"),
)


def time_band_label(t: time) -> str | None:
    """約定時刻が U字時刻帯に属すればそのラベル、属さなければ None。"""
    for start, end, label in TIME_BANDS:
        if start <= t < end:
            return label
    return None


@dataclass(frozen=True)
class M3TradeMeta:
    """M3 評価用のトレード付随情報 (トレード列と同順・同数で渡す)。"""
    signal_bar_range_bps: Decimal   # シグナルバーの (High-Low)/基準価格 × 10000
    is_topix500: bool = False

    def __post_init__(self) -> None:
        if not isinstance(self.signal_bar_range_bps, Decimal) or not self.signal_bar_range_bps.is_finite():
            raise ValueError("signal_bar_range_bps must be a finite Decimal")
        if self.signal_bar_range_bps < 0:
            raise ValueError("signal_bar_range_bps must be >= 0")
        if not isinstance(self.is_topix500, bool):
            raise ValueError("is_topix500 must be a bool")


def m3_time_surcharge(price: Decimal, at: time) -> Decimal:
    """U字時刻帯内の脚への片道加算 (価格 × 2.5bps)。帯外は 0。"""
    return price * M3_TIME_BAND_RATE if time_band_label(at) is not None else Decimal("0")


def m3_tail_surcharge(price: Decimal, *, is_topix500: bool = False,
                      on_date=None) -> Decimal:
    """裾加算 (片道 +max(2tick, 5bps))。"""
    tick_cost = tick_size(price, is_topix500=is_topix500, on_date=on_date) * M3_TAIL_TICKS
    return max(tick_cost, price * M3_TAIL_FLOOR_RATE)


def m3_leg_cost(base: CostModel, price: Decimal, *, at: time,
                tail: bool, is_topix500: bool = False, on_date=None) -> Decimal:
    """M3 の片道コスト = M1 (base は multiplier=1 のモデル) ＋時刻加算＋裾加算。"""
    if base.config.cost_multiplier != Decimal("1"):
        raise ValueError("M3 base model must have cost_multiplier == 1")
    cost = base.one_way_cost(price, is_topix500=is_topix500, on_date=on_date)
    cost += m3_time_surcharge(price, at)
    if tail:
        cost += m3_tail_surcharge(price, is_topix500=is_topix500, on_date=on_date)
    return cost


def _models(cost_cfg: CostConfig) -> dict[str, CostModel]:
    """M1／M2 の CostModel を構築する (M3 は再価格付け時に都度計算)。"""
    if cost_cfg.cost_multiplier != Decimal("1"):
        raise ValueError("cost_cfg.cost_multiplier must be 1 (M2 is derived internally)")
    m2_cfg = CostConfig(
        slippage_ticks=cost_cfg.slippage_ticks,
        commission_per_order_yen=cost_cfg.commission_per_order_yen,
        cost_multiplier=Decimal("2"),
        one_way_cost_floor_rate=cost_cfg.one_way_cost_floor_rate,
    )
    return {"M1": CostModel(cost_cfg), "M2": CostModel(m2_cfg)}


def reprice_trade(trade: ReplayTrade, meta: M3TradeMeta, model: str,
                  cost_cfg: CostConfig = CostConfig()) -> ReplayTrade:
    """参照価格から指定モデルの約定価格・純損益を再構成したトレードを返す。"""
    models = _models(cost_cfg)
    surge = meta.signal_bar_range_bps >= M3_SURGE_RANGE_BPS
    is_stop = trade.exit_reason == ExitReason.STOP_LOSS
    if model in models:
        cm = models[model]
        entry_cost = cm.one_way_cost(trade.entry_ref, is_topix500=meta.is_topix500,
                                     on_date=trade.trading_date)
        exit_cost = cm.one_way_cost(trade.exit_ref, is_topix500=meta.is_topix500,
                                    on_date=trade.trading_date)
        commission = cm.commission(2)
    elif model == "M3":
        base = models["M1"]
        entry_cost = m3_leg_cost(base, trade.entry_ref, at=trade.entry_time.time(),
                                 tail=surge, is_topix500=meta.is_topix500,
                                 on_date=trade.trading_date)
        exit_cost = m3_leg_cost(base, trade.exit_ref, at=trade.exit_time.time(),
                                tail=is_stop, is_topix500=meta.is_topix500,
                                on_date=trade.trading_date)
        commission = base.commission(2)
    else:
        raise ValueError(f"unknown cost model: {model}")
    entry_exec = trade.entry_ref + entry_cost
    exit_exec = trade.exit_ref - exit_cost
    net = (exit_exec - entry_exec) * trade.qty - commission
    return replace(trade, entry_exec_price=entry_exec, exit_exec_price=exit_exec,
                   net_pnl=net)


@dataclass(frozen=True)
class ModelMetrics:
    model: str
    round_trips: int
    net_profit: Decimal
    profit_factor: Decimal | None    # 損失0かつ利益>0 は Infinity、全0件/損益0は None
    expectancy: Decimal | None       # 1トレード平均純損益 (0件は None)

    def to_dict(self) -> dict:
        def s(v):
            return None if v is None else str(v)
        return {"model": self.model, "round_trips": self.round_trips,
                "net_profit": s(self.net_profit), "profit_factor": s(self.profit_factor),
                "expectancy": s(self.expectancy)}


def _metrics(model: str, trades: Sequence[ReplayTrade]) -> ModelMetrics:
    net = sum((t.net_pnl for t in trades), Decimal("0"))
    if not trades:
        return ModelMetrics(model, 0, net, None, None)
    gp = sum((t.net_pnl for t in trades if t.net_pnl > 0), Decimal("0"))
    gl = -sum((t.net_pnl for t in trades if t.net_pnl < 0), Decimal("0"))
    if gl > 0:
        pf: Decimal | None = gp / gl
    elif gp > 0:
        pf = Decimal("Infinity")
    else:
        pf = None
    return ModelMetrics(model, len(trades), net, pf, net / len(trades))


@dataclass(frozen=True)
class CandidateCostEvaluation:
    key: str
    models: Mapping[str, ModelMetrics]          # "M1" / "M2" / "M3"
    passes_m3_gate: bool
    minimax_pf: Decimal | None                  # min(PF_M1, PF_M2, PF_M3)

    def to_dict(self) -> dict:
        return {"key": self.key,
                "models": {k: v.to_dict() for k, v in self.models.items()},
                "passes_m3_gate": self.passes_m3_gate,
                "minimax_pf": None if self.minimax_pf is None else str(self.minimax_pf)}


@dataclass(frozen=True)
class CostStabilityReport:
    candidates: tuple[CandidateCostEvaluation, ...]
    selected_key: str | None                    # ミニマックス選抜 (通過候補中最大)
    rank_inversions: tuple[str, ...]            # PF_M1 順位とミニマックス順位が反転した候補

    def to_dict(self) -> dict:
        return {"candidates": [c.to_dict() for c in self.candidates],
                "selected_key": self.selected_key,
                "rank_inversions": list(self.rank_inversions)}


def evaluate_candidate_costs(key: str, trades: Sequence[ReplayTrade],
                             metas: Sequence[M3TradeMeta],
                             cost_cfg: CostConfig = CostConfig()) -> CandidateCostEvaluation:
    """1候補を M1／M2／M3 で一括評価し、M3 ゲートとミニマックス値を返す。"""
    if len(trades) != len(metas):
        raise ValueError("trades and metas must have the same length")
    models: dict[str, ModelMetrics] = {}
    for model in ("M1", "M2", "M3"):
        repriced = [reprice_trade(t, m, model, cost_cfg) for t, m in zip(trades, metas)]
        models[model] = _metrics(model, repriced)
    m3 = models["M3"]
    passes = (m3.round_trips > 0 and m3.profit_factor is not None
              and m3.profit_factor >= M3_GATE_MIN_PF
              and m3.expectancy is not None and m3.expectancy > 0)
    pfs = [models[m].profit_factor for m in ("M1", "M2", "M3")]
    minimax = min(pfs) if all(p is not None for p in pfs) else None
    return CandidateCostEvaluation(key=key, models=models,
                                   passes_m3_gate=passes, minimax_pf=minimax)


def evaluate_cost_stability(candidates: Mapping[str, tuple[Sequence[ReplayTrade], Sequence[M3TradeMeta]]],
                            cost_cfg: CostConfig = CostConfig()) -> CostStabilityReport:
    """Stage2 複数コストモデル安定性ゲート＋ミニマックス選抜を一括実行する。

    選抜: M3 ゲート通過候補の中で minimax_pf 最大 (同点はキー昇順で決定論)。
    順位反転: PF_M1 の順位と minimax_pf の順位が異なる候補を診断出力する。
    """
    if not candidates:
        raise ValueError("candidates must not be empty")
    evals = tuple(evaluate_candidate_costs(k, *candidates[k], cost_cfg=cost_cfg)
                  for k in sorted(candidates))
    passed = [e for e in evals if e.passes_m3_gate and e.minimax_pf is not None]
    selected = None
    if passed:
        selected = sorted(passed, key=lambda e: (-e.minimax_pf, e.key))[0].key

    def _rank(order: list[CandidateCostEvaluation]) -> dict[str, int]:
        return {e.key: i for i, e in enumerate(order)}

    scored = [e for e in evals if e.minimax_pf is not None
              and e.models["M1"].profit_factor is not None]
    by_m1 = sorted(scored, key=lambda e: (-e.models["M1"].profit_factor, e.key))
    by_mm = sorted(scored, key=lambda e: (-e.minimax_pf, e.key))
    r_m1, r_mm = _rank(by_m1), _rank(by_mm)
    inversions = tuple(e.key for e in scored if r_m1[e.key] != r_mm[e.key])
    return CostStabilityReport(candidates=evals, selected_key=selected,
                               rank_inversions=inversions)


# ------------------------------------------------- P-2 内訳の拡張 (M3 基準)

@dataclass(frozen=True)
class M3BreakdownRow:
    group: str
    diagnostics: StageDiagnostics   # M3 再価格付け後の分離診断

    def to_dict(self) -> dict:
        d = {"group": self.group}
        d.update(self.diagnostics.to_dict())
        return d


def compute_m3_breakdown(trades: Sequence[ReplayTrade],
                         metas: Sequence[M3TradeMeta],
                         cost_cfg: CostConfig = CostConfig()) -> tuple[M3BreakdownRow, ...]:
    """M3 再価格付け後の P-2 内訳拡張 (時刻帯別・値幅分位別・決済種別別)。

    全行は compute_stage_diagnostics と同一分母規約。0件の群は捏造せず
    round_trips=0・bps=None で返す。
    """
    if len(trades) != len(metas):
        raise ValueError("trades and metas must have the same length")
    repriced = [reprice_trade(t, m, "M3", cost_cfg) for t, m in zip(trades, metas)]
    rows: list[M3BreakdownRow] = [M3BreakdownRow("all", compute_stage_diagnostics(repriced))]
    # 時刻帯別 (エントリー時刻)
    band_groups: dict[str, list[ReplayTrade]] = {}
    for t in repriced:
        label = time_band_label(t.entry_time.time()) or "band:other"
        band_groups.setdefault(label, []).append(t)
    for label in sorted(band_groups):
        rows.append(M3BreakdownRow(label, compute_stage_diagnostics(band_groups[label])))
    # シグナルバー値幅分位別 (順序統計量で決定論分割、P-2追補と同方式)
    if repriced:
        ordered = sorted(m.signal_bar_range_bps for m in metas)
        n = len(ordered)
        def q(p: int) -> Decimal:
            return ordered[min(n - 1, max(0, (n * p) // 100))]
        b1, b2, b3 = q(25), q(50), q(75)
        qgroups: dict[str, list[ReplayTrade]] = {f"range:Q{i}": [] for i in range(1, 5)}
        for t, m in zip(repriced, metas):
            r = m.signal_bar_range_bps
            label = "Q1" if r <= b1 else "Q2" if r <= b2 else "Q3" if r <= b3 else "Q4"
            qgroups[f"range:{label}"].append(t)
        for i in range(1, 5):
            key = f"range:Q{i}"
            rows.append(M3BreakdownRow(key, compute_stage_diagnostics(qgroups[key])))
    # 決済種別別
    exit_groups: dict[str, list[ReplayTrade]] = {}
    for t in repriced:
        exit_groups.setdefault(f"exit:{t.exit_reason}", []).append(t)
    for label in sorted(exit_groups):
        rows.append(M3BreakdownRow(label, compute_stage_diagnostics(exit_groups[label])))
    return tuple(rows)
