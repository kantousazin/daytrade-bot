"""G1 検証ランナー — IS/OOS 3層分割・感度一括実行・G1判定レポート.

PLAN.md「ゲート定義 G1」の実装。エンジン本体は replay.py の
run_historical_replay で、本モジュールはその上の検証規律だけを担う:

  - データ分割 (3層): 暦月ベースで IS-Train (最初の12暦月) /
    IS-Validation (次の6暦月) / Locked OOS (残り全暦月) に分ける。
    暦月数が 19 未満 (OOS が空になる) なら fail-closed で例外。
  - 層別指標: ReplayResult のトレード列から再集計し、集中度
    (単一銘柄寄与・上位3営業日除外) とトリム (上位5%除外) を加える。
    net_profit / PF / max_drawdown はエンジン集計と一致を検証する。
  - 感度: 主要3パラメータ (range_minutes / volume_multiplier /
    stop_fraction) の ±20% 全組合せ (中心含む最大27通り、同値化した
    パターンは重複排除) を一括実行する。強制決済時刻は対象外 (固定定数)。
  - OOS開封規律 (K-2): 同一 dataset_digest で全体最大4回・同一戦略
    系統あたり最大2回。開封は OosVault が append-only の JSONL 台帳へ
    不可逆に記録してからでないと実行できない。上限超過は例外で遮断。
  - G1判定: 評価可能な項目だけ数値判定し、未評価項目は
    not_evaluated + 理由を明示する (黙って合格にしない)。

現物限定・ブラックリストには触れない (エンジン側の恒常ルールに従う)。
実口座接続・実発注のコードは含まない。
"""
from __future__ import annotations

import fcntl
import json
import math
import os
from dataclasses import dataclass, field, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from .config import CostConfig
from .replay import (
    DayInput, G1MathConfig, LockedSizingParams, ReplayResult,
    run_historical_replay,
)
from .strategy_orb import OrbParams

JST = ZoneInfo("Asia/Tokyo")

LAYER_TRAIN = "is_train"
LAYER_VALIDATION = "is_validation"
LAYER_OOS = "locked_oos"

TRAIN_MONTHS = 12
VALIDATION_MONTHS = 6
MIN_MONTHS = TRAIN_MONTHS + VALIDATION_MONTHS + 1  # OOS が最低1暦月は必要

OOS_OPEN_TOTAL_LIMIT = 4
OOS_OPEN_FAMILY_LIMIT = 2


class OosOpenLimitExceeded(RuntimeError):
    """OOS開封上限 (全体4回／同一系統2回) を超える開封試行。"""


# ---------------------------------------------------------------- 3層分割

def _month_key(d: date) -> tuple[int, int]:
    return (d.year, d.month)


def split_layers(dates: Iterable[date]) -> dict[str, tuple[date, ...]]:
    """営業日列を暦月ベースで IS-Train / IS-Validation / Locked OOS に分ける。

    時点情報のみで決まる決定論的分割 (未来参照なし)。暦月数が
    MIN_MONTHS 未満なら OOS が空になるため fail-closed で例外にする。
    """
    uniq = sorted(set(dates))
    if not uniq:
        raise ValueError("dates must not be empty")
    months: list[tuple[int, int]] = []
    for d in uniq:
        k = _month_key(d)
        if k not in months:
            months.append(k)
    if len(months) < MIN_MONTHS:
        raise ValueError(
            f"need at least {MIN_MONTHS} distinct months for 3-layer split, "
            f"got {len(months)}")
    train_months = set(months[:TRAIN_MONTHS])
    val_months = set(months[TRAIN_MONTHS:TRAIN_MONTHS + VALIDATION_MONTHS])
    layers: dict[str, list[date]] = {LAYER_TRAIN: [], LAYER_VALIDATION: [], LAYER_OOS: []}
    for d in uniq:
        k = _month_key(d)
        if k in train_months:
            layers[LAYER_TRAIN].append(d)
        elif k in val_months:
            layers[LAYER_VALIDATION].append(d)
        else:
            layers[LAYER_OOS].append(d)
    return {k: tuple(v) for k, v in layers.items()}


def filter_days(days: Iterable[DayInput], keep: Iterable[date]) -> list[DayInput]:
    keep_set = set(keep)
    return [d for d in days if d.trading_date in keep_set]


# ---------------------------------------------------------------- 層別指標

@dataclass(frozen=True)
class LayerMetrics:
    round_trips: int
    net_profit: Decimal
    profit_factor: Decimal | None
    max_drawdown: Decimal
    win_rate: Decimal | None
    ambiguous_ratio: Decimal
    trimmed_net_profit: Decimal          # 損益上位5%トレードを除外した純益
    top_symbol_contribution: Decimal | None  # 単一銘柄の純益寄与 (純益>0 の時のみ)
    net_excluding_top3_days: Decimal     # 純益上位3営業日を除外した純益


def compute_metrics(result: ReplayResult, _capital_c2: Decimal | None = None) -> LayerMetrics:
    """ReplayResult のトレード列から G1 用指標を再集計する。

    net_profit / PF / max_drawdown はエンジン側の集計と一致しなければ
    例外 (集計経路の二重化による乖離を fail-closed で検出する)。
    """
    trades = result.trades
    net = sum((t.net_pnl for t in trades), Decimal("0"))
    if net != result.net_profit:
        raise ValueError("net_profit mismatch between runner and engine aggregation")
    gross_profit = sum((t.net_pnl for t in trades if t.net_pnl > 0), Decimal("0"))
    gross_loss = -sum((t.net_pnl for t in trades if t.net_pnl < 0), Decimal("0"))
    # PF の定義は replay.py と一致させる: 全勝 (損失0・利益>0) は +Infinity、
    # 利益も損失もゼロのときだけ None (未定義)。
    if gross_loss > 0:
        pf = gross_profit / gross_loss
    elif gross_profit > 0:
        pf = Decimal("Infinity")
    else:
        pf = None
    if pf != result.profit_factor:
        raise ValueError("profit_factor mismatch between runner and engine aggregation")
    equity = Decimal("0")
    peak = Decimal("0")
    max_dd = Decimal("0")
    for t in trades:
        equity += t.net_pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    if max_dd != result.max_drawdown:
        raise ValueError("max_drawdown mismatch between runner and engine aggregation")

    n = len(trades)
    wins = sum(1 for t in trades if t.net_pnl > 0)
    win_rate = (Decimal(wins) / Decimal(n)) if n else None

    # トリム: 損益上位 ceil(5%) 件を除外 (n>=1 なら ceil で最低1件になる)
    if n:
        drop = math.ceil(Decimal("0.05") * n)
        ordered = sorted((t.net_pnl for t in trades), reverse=True)
        trimmed = sum(ordered[drop:], Decimal("0"))
    else:
        trimmed = Decimal("0")

    # 単一銘柄寄与: 純益>0 のときだけ定義する (分母が正でないと比較不能)
    top_contrib: Decimal | None = None
    if net > 0:
        per_symbol: dict[str, Decimal] = {}
        for t in trades:
            per_symbol[t.code] = per_symbol.get(t.code, Decimal("0")) + t.net_pnl
        top_contrib = max(per_symbol.values()) / net

    # 上位3営業日除外
    per_day: dict[date, Decimal] = {}
    for t in trades:
        per_day[t.trading_date] = per_day.get(t.trading_date, Decimal("0")) + t.net_pnl
    top_days = sorted(per_day.values(), reverse=True)[:3]
    net_ex_top3 = net - sum(top_days, Decimal("0"))

    return LayerMetrics(
        round_trips=n, net_profit=net, profit_factor=pf, max_drawdown=max_dd,
        win_rate=win_rate, ambiguous_ratio=result.ambiguous_ratio,
        trimmed_net_profit=trimmed, top_symbol_contribution=top_contrib,
        net_excluding_top3_days=net_ex_top3)


def run_layer(days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
              cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
              locked: LockedSizingParams,
              engine_cfg=None) -> LayerMetrics:
    kw = {}
    if engine_cfg is not None:
        kw["engine_cfg"] = engine_cfg
    result = run_historical_replay(days, orb_params=orb_params, cost_cfg=cost_cfg,
                                   math_cfg=math_cfg, locked=locked, **kw)
    return compute_metrics(result, math_cfg.capital_c2)


# ---------------------------------------------------------------- 感度展開

def sensitivity_variants(base: OrbParams) -> list[OrbParams]:
    """主要3パラメータの ±20% 全組合せ (中心含む)。同値パターンは重複排除。

    range_minutes は int のため ±20% を四捨五入し、最低1分・中心と
    同値になった場合は隣接値 (±1分) へ寄せて必ず別パターンにする。
    stop_fraction は OrbParams の上限 1 を超えないよう丸める。
    """
    def int_variants(v: int) -> list[int]:
        lo = max(1, round(v * 0.8))
        hi = round(v * 1.2)
        if lo == v:
            lo = v - 1 if v > 1 else v + 1
        if hi == v:
            hi = v + 1
        return sorted({lo, v, hi})

    def dec_variants(v: Decimal) -> list[Decimal]:
        return sorted({(v * Decimal("0.8")).quantize(Decimal("0.0001")),
                       v,
                       (v * Decimal("1.2")).quantize(Decimal("0.0001"))})

    variants: list[OrbParams] = []
    seen: set[OrbParams] = set()
    for rm in int_variants(base.range_minutes):
        for vm in dec_variants(base.volume_multiplier):
            for sf in dec_variants(base.stop_fraction):
                if sf > Decimal("1"):
                    sf = Decimal("1")
                # replace で base の他フィールド (将来追加分を含む) を保持する。
                # 直接再構築すると未指定フィールドが既定値へ黙って戻る。
                p = replace(base, range_minutes=rm, volume_multiplier=vm,
                            stop_fraction=sf)
                if p not in seen:
                    seen.add(p)
                    variants.append(p)
    return variants


def run_sensitivity(days: Sequence[DayInput], base: OrbParams, *,
                     cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
                     locked: LockedSizingParams,
                     engine_cfg=None) -> list[tuple[OrbParams, LayerMetrics]]:
    return [(p, run_layer(days, orb_params=p, cost_cfg=cost_cfg,
                           math_cfg=math_cfg, locked=locked, engine_cfg=engine_cfg))
            for p in sensitivity_variants(base)]


def cost2x_config(cost_cfg: CostConfig = CostConfig()) -> CostConfig:
    """コスト2倍モードの CostConfig を生成する (MINOR-8: 呼び出し側の渡し間違い防止)。

    既に倍率が 1 でない設定への二重適用は黙って上書きせず fail-closed で
    拒否する (fix-review MINOR-5: 2倍設定へ再適用して4倍相当になる事故防止)。
    """
    if cost_cfg.cost_multiplier != Decimal("1"):
        raise ValueError(
            f"cost_multiplier must be 1 before cost2x conversion, "
            f"got {cost_cfg.cost_multiplier}")
    return replace(cost_cfg, cost_multiplier=Decimal("2"))


def run_cost2x_layer(days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
                     cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
                     locked: LockedSizingParams,
                     engine_cfg=None) -> LayerMetrics:
    """OOS のコスト2倍実行は必ずこのヘルパー経由にする (通常コストの誤渡しを防ぐ)。"""
    return run_layer(days, orb_params=orb_params, cost_cfg=cost2x_config(cost_cfg),
                     math_cfg=math_cfg, locked=locked, engine_cfg=engine_cfg)


# ---------------------------------------------------------------- OOS開封台帳

class OosVault:
    """Locked OOS の開封を append-only JSONL 台帳で管理する (K-2)。

    開封は台帳への記録が完了して初めて許可される。上限は同一
    dataset_digest で全体最大4回・同一戦略系統あたり最大2回。
    """

    def __init__(self, ledger_path: Path):
        self.ledger_path = Path(ledger_path)

    @staticmethod
    def _parse_records(text: str) -> list[dict]:
        out = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                out.append(json.loads(line))
        return out

    def _records(self) -> list[dict]:
        if not self.ledger_path.exists():
            return []
        # 並行 open() の書き込み途中と重なっても壊れた JSON を読まないよう
        # 共有ロックを取ってから読む (fix2-review MINOR-3)。
        with self.ledger_path.open("r", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                return self._parse_records(f.read())
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _count(recs: list[dict], dataset_digest: str,
               strategy_family: str | None = None) -> int:
        # kind が oos_unseal のレコードだけを数える (将来の別種レコード混在に備える)
        sel = [r for r in recs
               if r.get("kind") == "oos_unseal"
               and r.get("dataset_digest") == dataset_digest]
        if strategy_family is not None:
            sel = [r for r in sel if r.get("strategy_family") == strategy_family]
        return len(sel)

    @staticmethod
    def _validate_key(value: str, name: str) -> None:
        # 前後空白付きキーは別キーとして集計され上限回避に使えるため、
        # 正規化せず fail-closed で拒否する (fix-review MAJOR-3)。
        # 文字列以外は AttributeError ではなく ValueError で拒否する
        # (fix2-review MINOR-3)。
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
        if not value or not value.strip():
            raise ValueError(f"{name} is required to open OOS")
        if value != value.strip():
            raise ValueError(f"{name} must not have leading/trailing whitespace")

    def open_count(self, dataset_digest: str, strategy_family: str | None = None) -> int:
        self._validate_key(dataset_digest, "dataset_digest")
        if strategy_family is not None:
            self._validate_key(strategy_family, "strategy_family")
        return self._count(self._records(), dataset_digest, strategy_family)

    def open(self, dataset_digest: str, strategy_family: str) -> dict:
        """開封を台帳へ不可逆記録する。上限超過なら例外で遮断 (記録しない)。

        flock で排他ロックを取り、その中で「1回読み込み → 上限判定 →
        追記 → flush + fsync」を原子的に行う (並行実行での上限突破と、
        異常終了時の『開封したのに未記録』を防ぐ)。
        """
        self._validate_key(dataset_digest, "dataset_digest")
        self._validate_key(strategy_family, "strategy_family")
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a+", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                f.seek(0)
                recs = self._parse_records(f.read())
                total = self._count(recs, dataset_digest)
                if total >= OOS_OPEN_TOTAL_LIMIT:
                    raise OosOpenLimitExceeded(
                        f"OOS open limit reached for digest: total {total} >= {OOS_OPEN_TOTAL_LIMIT}")
                fam = self._count(recs, dataset_digest, strategy_family)
                if fam >= OOS_OPEN_FAMILY_LIMIT:
                    raise OosOpenLimitExceeded(
                        f"OOS open limit reached for family {strategy_family}: {fam} >= {OOS_OPEN_FAMILY_LIMIT}")
                record = {
                    "kind": "oos_unseal",
                    "dataset_digest": dataset_digest,
                    "strategy_family": strategy_family,
                    "open_index_total": total + 1,
                    "open_index_family": fam + 1,
                    "opened_at": datetime.now(JST).isoformat(timespec="seconds"),
                }
                f.seek(0, os.SEEK_END)
                f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                f.flush()
                os.fsync(f.fileno())
                return record
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def open_and_run_oos(vault: OosVault, dataset_digest: str, strategy_family: str,
                     days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
                     cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
                     locked: LockedSizingParams,
                     engine_cfg=None) -> tuple[dict, LayerMetrics]:
    """OOS 実行の専用エントリポイント (BLOCKER-2: 台帳記録なしの OOS 実行を構造的に防ぐ)。

    先に OosVault.open() で開封を不可逆記録し (上限超過なら例外で実行自体を
    遮断)、その記録を返す。呼び出し側は record["open_index_total"] と
    record["open_index_family"] の双方を evaluate_g1 へ渡すこと (片方だけでは
    oos_open_recorded が不合格になる)。G1 判定に必要な3種 (通常／コスト2倍／
    感度) を1回の開封でまとめて実行する場合は open_and_run_oos_full を使うこと。
    """
    # 異常入力で不可逆な開封枠を消費しないよう、開封前に検証する
    # (fix2-review MINOR-1)。
    if not days:
        raise ValueError("days must not be empty")
    record = vault.open(dataset_digest, strategy_family)
    metrics = run_layer(days, orb_params=orb_params, cost_cfg=cost_cfg,
                        math_cfg=math_cfg, locked=locked, engine_cfg=engine_cfg)
    return record, metrics


def open_and_run_oos_full(vault: OosVault, dataset_digest: str, strategy_family: str,
                          days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
                          cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
                          locked: LockedSizingParams,
                          engine_cfg=None) -> tuple[dict, LayerMetrics, LayerMetrics,
                                                     list[tuple[OrbParams, LayerMetrics]]]:
    """1回の開封で G1 判定に必要な OOS 3種をまとめて実行する (fix-review MINOR-5)。

    通常コスト／コスト2倍／感度±20% を個別に open_and_run_oos で回すと
    開封枠を誤って複数回消費するため、完全な G1 評価はこちらを使う。
    """
    # 異常入力 (days 空・cost_multiplier!=1) で不可逆な開封枠を消費しない
    # よう、cost2x 設定の生成を含む事前検証を開封前に済ませる
    # (fix2-review MINOR-1)。
    if not days:
        raise ValueError("days must not be empty")
    cost2x_cfg = cost2x_config(cost_cfg)
    record = vault.open(dataset_digest, strategy_family)
    metrics = run_layer(days, orb_params=orb_params, cost_cfg=cost_cfg,
                        math_cfg=math_cfg, locked=locked, engine_cfg=engine_cfg)
    metrics2x = run_layer(days, orb_params=orb_params, cost_cfg=cost2x_cfg,
                          math_cfg=math_cfg, locked=locked, engine_cfg=engine_cfg)
    sens = run_sensitivity(days, orb_params, cost_cfg=cost_cfg,
                           math_cfg=math_cfg, locked=locked, engine_cfg=engine_cfg)
    return record, metrics, metrics2x, sens


# ---------------------------------------------------------------- G1判定

@dataclass(frozen=True)
class G1Check:
    name: str
    passed: bool | None          # None = 未評価
    value: str
    threshold: str
    note: str = ""


@dataclass(frozen=True)
class G1Report:
    checks: tuple[G1Check, ...]
    oos_open_index_total: int | None = None
    oos_open_index_family: int | None = None

    @property
    def passed(self) -> bool:
        # checks が空なら合格ではない (all() の vacuous truth を fail-closed に倒す)
        return bool(self.checks) and all(c.passed is True for c in self.checks)

    @property
    def has_unevaluated(self) -> bool:
        return any(c.passed is None for c in self.checks)

    def to_dict(self) -> dict:
        return {
            "passed": self.passed,
            "has_unevaluated": self.has_unevaluated,
            "oos_open_index_total": self.oos_open_index_total,
            "oos_open_index_family": self.oos_open_index_family,
            "checks": [
                {"name": c.name, "passed": c.passed, "value": c.value,
                 "threshold": c.threshold, "note": c.note}
                for c in self.checks],
        }


def _pf_ok(pf: Decimal | None, threshold: Decimal) -> bool:
    return pf is not None and pf >= threshold


def evaluate_g1(*, capital_c2: Decimal,
                oos: LayerMetrics | None,
                oos_cost2x: LayerMetrics | None,
                sensitivity: Sequence[tuple[OrbParams, LayerMetrics]] | None,
                oos_open_index_total: int | None = None,
                oos_open_index_family: int | None = None,
                sensitivity_base: OrbParams | None = None) -> G1Report:
    """G1チェックリストの数値項目を判定する。未入力の項目は未評価にする。

    OOS 指標が渡された場合は開封台帳の記録 (全体 1..4 回目・系統 1..2 回目)
    が必須で、未記録・上限超過は oos_open_recorded チェックで不合格にする
    (BLOCKER-2: 台帳を経由しない OOS 実行結果での合格を防ぐ)。
    """
    if not capital_c2.is_finite() or capital_c2 <= 0:
        raise ValueError("capital_c2 must be positive and finite")
    checks: list[G1Check] = []

    def add(name: str, passed: bool | None, value: str, threshold: str, note: str = ""):
        checks.append(G1Check(name, passed, value, threshold, note))

    # OOS 本体だけでなく派生指標 (コスト2倍・感度) が渡された場合も台帳記録を
    # 検証対象にする (fix-review MINOR-4: oos=None で派生指標だけ評価される抜け道)。
    needs_open_record = (oos is not None or oos_cost2x is not None
                         or bool(sensitivity))
    if not needs_open_record:
        add("oos_open_recorded", None, "n/a",
            f"total 1..{OOS_OPEN_TOTAL_LIMIT}, family 1..{OOS_OPEN_FAMILY_LIMIT}",
            "OOS not evaluated")
    else:
        # 全体・系統の双方を必須とし、bool (int サブクラス) や family>total の
        # 不整合も fail-closed で不合格にする (fix-review MAJOR-2)。
        def _valid_index(v: int | None, limit: int) -> bool:
            return (v is not None and not isinstance(v, bool)
                    and isinstance(v, int) and 1 <= v <= limit)

        open_ok = (_valid_index(oos_open_index_total, OOS_OPEN_TOTAL_LIMIT)
                   and _valid_index(oos_open_index_family,
                                    min(oos_open_index_total, OOS_OPEN_FAMILY_LIMIT)
                                    if _valid_index(oos_open_index_total,
                                                    OOS_OPEN_TOTAL_LIMIT) else 0))
        add("oos_open_recorded", open_ok,
            f"total={oos_open_index_total}, family={oos_open_index_family}",
            f"total 1..{OOS_OPEN_TOTAL_LIMIT}, family 1..{OOS_OPEN_FAMILY_LIMIT}",
            note="" if open_ok else "OOS metrics without a valid vault open record")

    if oos is None:
        add("oos_sample_size", None, "n/a", ">=150 round trips", "OOS not evaluated")
        add("oos_profitability", None, "n/a", "net>0 and PF>=1.25", "OOS not evaluated")
        add("oos_drawdown", None, "n/a", "0 <= maxDD < 8% of C2", "OOS not evaluated")
        add("oos_trimmed_and_concentration", None, "n/a",
            "trimmed>0, 0<top symbol<=30%, ex-top3-days>0", "OOS not evaluated")
        add("oos_ambiguous_ratio", None, "n/a", "0<=ratio<=15%", "OOS not evaluated")
    else:
        add("oos_sample_size", oos.round_trips >= 150, str(oos.round_trips),
            ">=150 round trips")
        add("oos_profitability",
            oos.net_profit > 0 and _pf_ok(oos.profit_factor, Decimal("1.25")),
            f"net={oos.net_profit}, PF={oos.profit_factor}", "net>0 and PF>=1.25")
        add("oos_drawdown",
            Decimal("0") <= oos.max_drawdown < capital_c2 * Decimal("0.08"),
            f"maxDD={oos.max_drawdown}", "0 <= maxDD < 8% of C2")
        contrib_ok = (oos.top_symbol_contribution is not None
                      and Decimal("0") < oos.top_symbol_contribution <= Decimal("0.30"))
        add("oos_trimmed_and_concentration",
            oos.trimmed_net_profit > 0 and contrib_ok and oos.net_excluding_top3_days > 0,
            f"trimmed={oos.trimmed_net_profit}, top_symbol={oos.top_symbol_contribution}, "
            f"ex_top3={oos.net_excluding_top3_days}",
            "trimmed>0, 0<top symbol<=30%, ex-top3-days>0")
        add("oos_ambiguous_ratio",
            Decimal("0") <= oos.ambiguous_ratio <= Decimal("0.15"),
            str(oos.ambiguous_ratio), "0<=ratio<=15%")

    if oos_cost2x is None:
        add("oos_cost2x_resistance", None, "n/a", "net>0 and PF>=1.10",
            "cost-2x OOS not evaluated")
    else:
        add("oos_cost2x_resistance",
            oos_cost2x.net_profit > 0 and _pf_ok(oos_cost2x.profit_factor, Decimal("1.10")),
            f"net={oos_cost2x.net_profit}, PF={oos_cost2x.profit_factor}",
            "net>0 and PF>=1.10")

    if sensitivity is None or len(sensitivity) == 0:
        # 空リストを「全件合格」と誤認しない (BLOCKER-1)。未評価として明示する。
        add("parameter_sensitivity_pm20", None, "n/a",
            "all variants: net>0 and PF>=1.10 (on OOS)",
            "sensitivity not evaluated (empty or None)")
    else:
        bad = [(str(p), m.net_profit, m.profit_factor) for p, m in sensitivity
               if not (m.net_profit > 0 and _pf_ok(m.profit_factor, Decimal("1.10")))]
        note = ("failing: " + "; ".join(str(b) for b in bad[:5])) if bad else ""
        passed_sens: bool | None = not bad
        if sensitivity_base is None:
            # 網羅性検証の基準なしに感度合格は出さない (fix-review MAJOR-1)。
            passed_sens = False
            note = (note + " " if note else "") + (
                "sensitivity_base is required to verify variant coverage")
        else:
            expected = set(sensitivity_variants(sensitivity_base))
            provided = {p for p, _ in sensitivity}
            # 集合一致だけでは重複エントリを見落とすため件数も照合する。
            if provided != expected or len(sensitivity) != len(expected):
                passed_sens = False
                note = (note + " " if note else "") + (
                    f"variant set mismatch: expected {len(expected)}, "
                    f"got {len(sensitivity)} entries / {len(provided)} unique "
                    f"(missing/dup/extra present)")
        add("parameter_sensitivity_pm20", passed_sens,
            f"{len(sensitivity)} variants, failing={len(bad)}",
            "all variants: net>0 and PF>=1.10 (on OOS)", note=note)

    return G1Report(checks=tuple(checks), oos_open_index_total=oos_open_index_total,
                    oos_open_index_family=oos_open_index_family)
