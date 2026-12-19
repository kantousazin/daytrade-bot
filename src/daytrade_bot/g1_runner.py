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
    NATR14 候補の Stage2 感度判定 (SP-16 P2) は、ORB 近傍 × θ_atr 3水準
    (natr_sensitivity_variants) を evaluate_stage2_sensitivity の
    theta_base で判定する (natr_filter は import しない)。
  - OOS開封規律 (K-2): 同一 dataset_digest で全体最大4回・同一戦略
    系統あたり最大2回。開封は OosVault が append-only の JSONL 台帳へ
    不可逆に記録してからでないと実行できない。上限超過は例外で遮断。
    ランナー経由の開封では trial_ledger が必須で、そちらの開封件数でも
    上限を強制し開封を記録する (K_OOS の単一真実源との整合)。
  - 情報遮断 (K-2): Stage2 (run_stage2) の標準出力は IS-Train のみ
    個別明細を含み、IS-Validation は集計指標と判定コードのみを返す。
    規約の正は REPLAY_DESIGN.md「追補: 情報遮断規約 (K-2)」。
  - G1判定: 評価可能な項目だけ数値判定し、未評価項目は
    not_evaluated + 理由を明示する (黙って合格にしない)。
  - SP-3 診断併記: 定常ブートストラップ診断 (sp3_stationary_bootstrap) の
    結果型を受け取り、規律定数・内部整合を検証したうえで G1Report に
    診断として併記する。合否 (passed / has_unevaluated) には接続せず、
    閾値も持たない。evaluate_g1 / G1Report は計算せず、添付報告の検証と
    保持だけを行う。SP-3 の計算を呼ぶのは実OOSランナー
    open_and_run_oos_full_with_sp3 と open_and_run_oos_full_with_diagnostics
    だけで、確定済みOOS窓との営業日列完全一致を開封前に照合し、通常
    コストのリプレイ結果1回分から規律定数の既定値で計算して返す
    (診断専用のまま)。
  - SP-4 診断併記: 対照超過診断 (sp4_control_excess) の結果型 Sp4Diagnostic
    を受け取り、規律定数 (REQUIRED_ROUND_TRIPS / MIN_MAX_POSITIONS /
    v1_control.DEFAULT_ITERATIONS)・内部整合を検証したうえで G1Report に
    診断として併記する。合否 (passed / has_unevaluated) には接続せず、
    閾値も G1Check も持たない (150往復ゲートは既存 oos_sample_size が担う)。
    evaluate_g1 / G1Report は計算せず、添付報告の検証と保持だけを行う。
    V-1 対照 (UCAP-2 母集合ラッパー
    ucap2_v1_control.run_control_test_within_mother 経由。v1_control の
    run_control_test は直接呼ばない) と SP-4 計算 (compute_sp4_diagnostic) を
    呼ぶのは実OOSランナー open_and_run_oos_full_with_diagnostics だけで、
    SP-3 版と同じ開封前検証に max_positions_npos の検証を加え、本体
    (通常・コスト2倍・感度) を先に完了させてから、通常コストのリプレイ
    結果1回分から SP-3 → V-1 (既定の iterations / seed) → SP-4 を計算し、
    SP-4 の集計診断だけを返す (V-1 の分布・picks 明細は返さない。
    診断専用のまま)。診断計算の例外は本体4結果を保持した
    OosDiagnosticError (stage 付き) で送出し、開封枠だけが無言で消える
    ことを防ぐ (診断値は捏造せず未計算のまま)。
  - 開封後例外 (SP-7): 4つの実OOSランナー (open_and_run_oos /
    open_and_run_oos_full / open_and_run_oos_full_with_sp3 /
    open_and_run_oos_full_with_diagnostics) は、開封後の本体段階
    (normal / cost2x / sensitivity) の Exception を、開封記録と完了済み
    段階の結果 (未完了は None) を保持した OosPostOpenError で送出し、元の
    例外を __cause__ に連鎖させる (後段は実行せず、リプレイの再実行も
    再開封もしない)。診断段階は従来どおりサブクラス OosDiagnosticError。
    開封前の検証と _open_oos_record 自体の例外、BaseException
    (KeyboardInterrupt 等) は包まない。
  - 全期間事後診断 (SP-4残件裁定2): run_full_span_posthoc_diagnostic は
    G1 合格済み・開封記録が金庫に実在する候補に限り、split_layers の全層
    (IS-Train + IS-Validation + Locked OOS) を通した区間で通常コストの
    リプレイを1回だけ実行し、SP-3 の compute_stationary_bootstrap を規律
    定数の既定値で呼んで FullSpanPosthocReport (diagnostic_only) を返す。
    PLAN の「24ヶ月」は設計上の名目で、ちょうど24暦月は要求せず実暦月数を
    層別に併記する。開封・金庫/試行台帳への書込み・試行計上はせず、
    evaluate_g1 / G1Report には接続しない (合否・再選抜に使わない)。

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
from .ein4_digest_gate import (
    EvaluationDigests, count_oos_unseals, digests_from_record,
)
from .replay import (
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams, ReplayResult,
    run_historical_replay,
)
from .strategy_orb import OrbParams
# SP-3: 診断併記のため結果型と、添付報告の検証に使う規律定数・CI 分位点
# 定数を import する (定数は数値を複写しない)。計算関数
# compute_stationary_bootstrap は実OOSランナー
# open_and_run_oos_full_with_sp3 / open_and_run_oos_full_with_diagnostics
# と、合格候補の全期間事後診断 run_full_span_posthoc_diagnostic
# だけが規律定数の既定値で呼ぶ
# (evaluate_g1 / G1Report の検証経路は計算しない)。
# sp3_stationary_bootstrap は replay だけを import し g1_runner を参照
# しないため循環 import にならない。
from .sp3_stationary_bootstrap import (
    CI95_Q_HIGH, CI95_Q_LOW, DEFAULT_ITERATIONS, DEFAULT_SEED,
    MEAN_BLOCK_LENGTH, StationaryBootstrapReport,
    compute_stationary_bootstrap,
)
# SP-4: 診断併記のため結果型と、添付報告の検証に使う規律定数を import する
# (定数は数値を複写しない)。計算関数 compute_sp4_diagnostic と V-1 対照
# (UCAP-2 母集合ラッパー run_control_test_within_mother) は実OOSランナー
# open_and_run_oos_full_with_diagnostics だけが呼ぶ (evaluate_g1 /
# G1Report の検証経路は計算しない。V-1 の iterations / seed は既定値のまま
# 渡さない)。v1_control.run_control_test は直接 import／呼び出ししない
# (置換候補の母集合統一はラッパーだけが担う)。sp4_control_excess は
# replay / v1_control だけを、v1_control は replay / stage_diagnostics /
# strategy_orb だけを、ucap2_v1_control は replay / strategy_orb /
# subuniverse_selector / ucap2_mother_set / v1_control だけを import し
# g1_runner を参照しないため循環 import にならない (selection の検証を
# 持つ sp13_stage2_gate は g1_runner を import するため参照しない)。
# v1_control.DEFAULT_ITERATIONS は SP-3 の DEFAULT_ITERATIONS と
# 名前が衝突するため別名で受ける (添付報告の検証で使う)。
from .sp4_control_excess import (
    MIN_MAX_POSITIONS as SP4_MIN_MAX_POSITIONS,
    REQUIRED_ROUND_TRIPS as SP4_REQUIRED_ROUND_TRIPS,
    ROLE as SP4_ROLE,
    Sp4Diagnostic,
    compute_sp4_diagnostic,
)
from .subuniverse_selector import SubuniverseSelection
from .ucap2_v1_control import run_control_test_within_mother
from .v1_control import DEFAULT_ITERATIONS as V1_DEFAULT_ITERATIONS
# trial_ledger は ein4_digest_gate（標準ライブラリのみ）だけを import し、
# g1_runner を参照しないため循環 import にならない。
from .trial_ledger import TrialLedger

JST = ZoneInfo("Asia/Tokyo")

LAYER_TRAIN = "is_train"
LAYER_VALIDATION = "is_validation"
LAYER_OOS = "locked_oos"

TRAIN_MONTHS = 12
VALIDATION_MONTHS = 6
MIN_MONTHS = TRAIN_MONTHS + VALIDATION_MONTHS + 1  # OOS が最低1暦月は必要

OOS_OPEN_TOTAL_LIMIT = 4
OOS_OPEN_FAMILY_LIMIT = 2

# EIN-5②（先行整備）: OOS金庫の正規記録先。試行台帳の
# TRIAL_LEDGER_RELATIVE_PATH と同じく、プロジェクト直下からの相対パスを
# コードで固定し、実行場所ごとに金庫が分散して開封上限が割れるのを防ぐ。
OOS_VAULT_RELATIVE_PATH = Path("data/oos_vault.jsonl")


def default_oos_vault_path(project_root: Path) -> Path:
    """プロジェクト直下を基準に正規のOOS金庫パスを返す。"""
    if project_root is None or not str(project_root).strip():
        raise ValueError("project_root must not be empty")
    return Path(project_root) / OOS_VAULT_RELATIVE_PATH


class OosOpenLimitExceeded(RuntimeError):
    """OOS開封上限 (全体4回／同一系統2回) を超える開封試行。"""


# SP-7: 開封後の段階名。本体は normal → cost2x → sensitivity の順に進み、
# 診断 (sp3 → v1_control → sp4) は本体3段階の完了後にだけ走る。
OOS_MAIN_STAGES = ("normal", "cost2x", "sensitivity")
OOS_DIAGNOSTIC_STAGES = ("sp3", "v1_control", "sp4")
OOS_POST_OPEN_STAGES = OOS_MAIN_STAGES + OOS_DIAGNOSTIC_STAGES

# stage ごとの (metrics, metrics2x, sensitivity) の完了状態 (True=完了・
# None 不可 / False=未完了・None 必須)。失敗段階とその後段は None。
_POST_OPEN_COMPLETED = {
    "normal": (False, False, False),
    "cost2x": (True, False, False),
    "sensitivity": (True, True, False),
    "sp3": (True, True, True),
    "v1_control": (True, True, True),
    "sp4": (True, True, True),
}


class OosPostOpenError(RuntimeError):
    """開封済み実OOSの開封後の段階が失敗したことを示す例外 (SP-7)。

    4つの実OOSランナーが、``_open_oos_record`` による不可逆な開封の後の
    段階で Exception を受けたときに送出する。開封枠は既に消費済みのため、
    開封記録 ``record`` (``_open_oos_record`` の戻り値そのまま: digest・
    ハッシュ・開封番号のみで明細なし) と、失敗した段階より前に完了した
    結果だけを属性に保持する。元の例外は ``__cause__`` に連鎖する。

    stage と保持する結果の対応 (未完了の段階は呼び出し側が None を明示):
      - "normal" (リプレイと compute_metrics の集計照合を含む):
        metrics / metrics2x / sensitivity すべて None
      - "cost2x": metrics のみ完了、metrics2x / sensitivity は None
      - "sensitivity": metrics / metrics2x 完了、sensitivity は None
        (感度の途中結果は完全な結果と誤認されないよう保持しない)
      - "sp3" / "v1_control" / "sp4": 4結果すべて完了
        (サブクラス OosDiagnosticError が担う)
    stage が上記6値以外、または None の並びが表と矛盾すれば ValueError
    (``-O`` で消えないよう assert は使わない)。完了済みの metrics /
    metrics2x が LayerMetrics でない、完了済みの sensitivity が list でない・
    空・要素が (OrbParams, LayerMetrics) の2要素 tuple でない場合も
    ValueError (SP-9。文言に値の repr は出さない)。

    pickle 往復・copy.copy / copy.deepcopy は ``__reduce__`` で属性5つと型
    (サブクラス OosDiagnosticError を含む) を保ったまま復元し、復元時も
    ``__init__`` の検証を通る (SP-9)。``__cause__`` 等の連鎖は Python の
    既定どおり復元されない。

    属性は stage / record / metrics / metrics2x / sensitivity の5つだけ。
    ReplayResult・ReplayTrade・トレード列・V-1 の ControlReport・分布・
    picks などの OOS 明細は持たせない。メッセージにも指標の数値は書かない
    (ログ出力で OOS の成績が漏れないようにする)。ただしトレースバックの
    フレーム局所変数からは明細に到達しうるため、例外をログや永続化に流す
    側はフレームの局所変数を出力しないこと (SP-4 再レビュー MINOR-B)。
    """

    def __init__(self, stage: str, *, record: dict, metrics, metrics2x,
                 sensitivity):
        _check_post_open_fields(stage, record, metrics, metrics2x, sensitivity)
        self.stage = stage
        self.record = record
        self.metrics = metrics
        self.metrics2x = metrics2x
        self.sensitivity = sensitivity
        super().__init__(self._message(stage))

    def __reduce__(self):
        # SP-9 (SP-7 再レビュー MINOR-1): 既定の BaseException.__reduce__ は
        # cls(*args) = cls(文言) で復元しようとし、キーワード専用・既定値なしの
        # __init__ で TypeError になる (pickle 往復・copy.copy が失敗し、別
        # プロセスから record と完了済み結果を回収できない)。復元は
        # _rebuild_post_open_error 経由で必ず __init__ (= stage と完了状態・型
        # の検証) を通す。__cause__ / __context__ / __traceback__ は Python の
        # 既定どおり復元されない (pickle で運べるのは属性5つと文言だけ)。
        return (_rebuild_post_open_error,
                (type(self), self.stage, self.record, self.metrics,
                 self.metrics2x, self.sensitivity))

    @staticmethod
    def _message(stage: str) -> str:
        return (f"OOS post-open stage {stage!r} failed: OOS は開封済みで、"
                "開封記録 record と完了済みの段階の結果をこの例外に保持して"
                "いる (未計算の段階は None; 元の例外は __cause__)")


def _check_post_open_fields(stage, record, metrics, metrics2x,
                            sensitivity) -> None:
    """OosPostOpenError の stage と完了状態の整合を ValueError で検証する。

    メッセージには値の repr を入れない (指標の数値を例外文言へ出さない)。
    """
    if not isinstance(stage, str) or stage not in _POST_OPEN_COMPLETED:
        raise ValueError(
            "OOS post-open stage must be one of "
            f"{OOS_POST_OPEN_STAGES}")
    if not isinstance(record, dict):
        raise ValueError(
            "OOS post-open error requires the open record (dict) "
            "returned by _open_oos_record")
    for name, value, completed in zip(
            ("metrics", "metrics2x", "sensitivity"),
            (metrics, metrics2x, sensitivity),
            _POST_OPEN_COMPLETED[stage]):
        if completed and value is None:
            raise ValueError(
                f"stage {stage!r}: {name} is completed and must not be None")
        if not completed and value is not None:
            raise ValueError(
                f"stage {stage!r}: {name} is not completed and must be None")
    # SP-9 (SP-7 再レビュー MINOR-2): 完了済みの結果は型まで検証する。
    # LayerMetrics / OrbParams はこの関数の呼び出し時にモジュール名前空間
    # から解決される (LayerMetrics はクラス定義が後方にあるが、例外の構築は
    # モジュール読込完了後にしか起きない)。
    completed_metrics, completed_metrics2x, completed_sens = \
        _POST_OPEN_COMPLETED[stage]
    if completed_metrics and not isinstance(metrics, LayerMetrics):
        raise ValueError(
            f"stage {stage!r}: completed metrics must be LayerMetrics")
    if completed_metrics2x and not isinstance(metrics2x, LayerMetrics):
        raise ValueError(
            f"stage {stage!r}: completed metrics2x must be LayerMetrics")
    if completed_sens:
        if not isinstance(sensitivity, list):
            raise ValueError(
                f"stage {stage!r}: completed sensitivity must be a list of "
                "(OrbParams, LayerMetrics)")
        # run_sensitivity は sensitivity_variants(base) (中心 base を必ず含む)
        # の全要素を返すため、完了済みの感度が空になることはない。空は
        # 「全パターン合格」等と誤読されうるので拒否する。
        if not sensitivity:
            raise ValueError(
                f"stage {stage!r}: completed sensitivity must not be empty")
        for item in sensitivity:
            if not (isinstance(item, tuple) and len(item) == 2
                    and isinstance(item[0], OrbParams)
                    and isinstance(item[1], LayerMetrics)):
                raise ValueError(
                    f"stage {stage!r}: each sensitivity item must be a "
                    "2-tuple (OrbParams, LayerMetrics)")


def _rebuild_post_open_error(cls, stage, record, metrics, metrics2x,
                             sensitivity):
    """OosPostOpenError.__reduce__ の復元関数 (SP-9 / MINOR-1)。

    cls が OosPostOpenError 系のクラスであることを確かめ、通常の構築
    (``__init__`` の検証込み) で作り直す。検証を迂回する復元経路は持たない。
    """
    if not (isinstance(cls, type) and issubclass(cls, OosPostOpenError)):
        raise ValueError(
            "_rebuild_post_open_error requires an OosPostOpenError subclass")
    return cls(stage, record=record, metrics=metrics, metrics2x=metrics2x,
               sensitivity=sensitivity)


class OosDiagnosticError(OosPostOpenError):
    """開封済み実OOSの診断計算 (SP-3 / V-1 / SP-4) が失敗したことを示す例外。

    OosPostOpenError (SP-7) のサブクラス。open_and_run_oos_full_with_diagnostics
    と open_and_run_oos_full_with_sp3 が、本体 (通常・コスト2倍・感度)
    を完了した後の診断計算で Exception を受けたときに送出する (SP-4
    レビュー MINOR-3、SP-3 単独経路は SP-7)。開封枠は既に消費済みのため、
    本体の4結果 (record / metrics / metrics2x / sensitivity、いずれも None
    不可) を属性に保持し、呼び出し側が開封記録と本体指標を失わないように
    する。診断値は捏造せず未計算のまま (not_evaluated に包まない)。元の
    例外は ``__cause__`` に連鎖する。

    stage は失敗した診断段階 ("sp3" / "v1_control" / "sp4") だけを受け付け、
    本体の stage は ValueError。OOS 明細の情報遮断のため、V-1 の
    ControlReport・分布・picks・トレード明細は属性に持たせない (属性は
    基底と同じ5つだけ)。
    """

    def __init__(self, stage: str, *, record: dict, metrics: LayerMetrics,
                 metrics2x: LayerMetrics,
                 sensitivity: list[tuple[OrbParams, LayerMetrics]]):
        if not isinstance(stage, str) or stage not in OOS_DIAGNOSTIC_STAGES:
            raise ValueError(
                "OosDiagnosticError stage must be one of "
                f"{OOS_DIAGNOSTIC_STAGES}")
        super().__init__(stage, record=record, metrics=metrics,
                         metrics2x=metrics2x, sensitivity=sensitivity)

    @staticmethod
    def _message(stage: str) -> str:
        return (f"OOS diagnostic stage {stage!r} failed: OOS は開封済みで、"
                "本体結果 (record / metrics / metrics2x / sensitivity) を"
                "この例外に保持している (診断は未計算; 元の例外は __cause__)")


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
    top_symbol_gross_profit_contribution: Decimal | None = None  # 単一銘柄の総利益寄与 (総利益>0 の時のみ)
    symbol_net_hhi: Decimal | None = None  # 勝ち銘柄 (銘柄純益>0) の純益シェア HHI (勝ち銘柄ありの時のみ)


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

    # 銘柄別集計:
    # - top_symbol_contribution: max_s(net_s) / net (全体純益 net > 0 の時のみ定義)
    # - top_symbol_gross_profit_contribution: max_s(GP_s) / gross_profit
    #   (GP_s は銘柄 s の勝ちトレード合計。gross_profit > 0 の時のみ定義、値域 (0, 1])
    # - symbol_net_hhi: 勝ち銘柄 (net_s > 0) の純益シェア w_s = net_s / sum_{net_k>0} net_k
    #   の二乗和 sum(w_s^2) (勝ち銘柄が1件以上ある時のみ定義、値域 (0, 1])
    per_symbol: dict[str, Decimal] = {}
    per_symbol_gp: dict[str, Decimal] = {}
    for t in trades:
        per_symbol[t.code] = per_symbol.get(t.code, Decimal("0")) + t.net_pnl
        if t.net_pnl > 0:
            per_symbol_gp[t.code] = per_symbol_gp.get(t.code, Decimal("0")) + t.net_pnl

    top_contrib: Decimal | None = (
        max(per_symbol.values()) / net if (net > 0 and per_symbol) else None
    )
    top_gp_contrib: Decimal | None = (
        max(per_symbol_gp.values()) / gross_profit
        if (gross_profit > 0 and per_symbol_gp) else None
    )
    pos_symbol_nets = [v for v in per_symbol.values() if v > 0]
    pos_symbol_sum = sum(pos_symbol_nets, Decimal("0"))
    symbol_net_hhi: Decimal | None = (
        sum(((v / pos_symbol_sum) ** 2 for v in pos_symbol_nets), Decimal("0"))
        if pos_symbol_sum > 0 else None
    )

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
        net_excluding_top3_days=net_ex_top3,
        top_symbol_gross_profit_contribution=top_gp_contrib,
        symbol_net_hhi=symbol_net_hhi)

def _run_layer_result(days: Sequence[DayInput], *, orb_params: OrbParams,
                      cost_cfg: CostConfig, math_cfg: G1MathConfig,
                      locked: LockedSizingParams, engine_cfg,
                      external_intents=None) -> ReplayResult:
    """run_layer の内部: リプレイを1回実行し ReplayResult をそのまま返す。

    同じ結果から LayerMetrics と SP-3 診断の両方を作る経路
    (open_and_run_oos_full_with_sp3) のために切り出した。
    external_intents (SP-19 N5): None なら渡さない (従来どおり)。与えた場合は
    そのまま run_historical_replay へ渡す (sp15 が直接呼ぶプラグイン経路の口)。
    """
    kw = {}
    if engine_cfg is not None:
        kw["engine_cfg"] = engine_cfg
    if external_intents is not None:
        kw["external_intents"] = external_intents
    return run_historical_replay(days, orb_params=orb_params, cost_cfg=cost_cfg,
                                 math_cfg=math_cfg, locked=locked, **kw)


def run_layer(days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
              cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
              locked: LockedSizingParams,
              engine_cfg=None) -> LayerMetrics:
    result = _run_layer_result(days, orb_params=orb_params, cost_cfg=cost_cfg,
                               math_cfg=math_cfg, locked=locked,
                               engine_cfg=engine_cfg)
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


_NATR_THETA_QUANTUM = Decimal("0.0001")


def natr_theta_levels(theta_base: Decimal) -> tuple[Decimal, Decimal, Decimal]:
    """NATR14 候補の θ_atr ±20% 感度水準 (lo, 中心, hi) を返す (SP-16 P2)。

    sensitivity_variants の Decimal 規約と同一: 近傍は ×0.8 / ×1.2 を
    quantize(0.0001)、中心は量子化しない。登録値 0.010 では
    (0.0080, 0.010, 0.0120) となり natr_filter.sensitivity_thetas() と数値
    一致する (g1_runner は natr_filter を import しない。一致はテストで固定)。

    theta_base が Decimal でない・非有限・<=0 は ValueError。量子化で近傍が
    0 以下になる・中心に潰れる・順序が崩れる退化も、黙って重複排除せず
    ValueError (3水準が揃わない感度を正規の感度として扱わない)。
    """
    if isinstance(theta_base, bool) or not isinstance(theta_base, Decimal):
        raise ValueError(
            f"theta_base must be Decimal, got {type(theta_base).__name__}")
    if not theta_base.is_finite():
        raise ValueError(f"theta_base must be finite, got {theta_base!r}")
    if theta_base <= 0:
        raise ValueError(f"theta_base must be positive, got {theta_base!r}")
    try:
        lo = (theta_base * Decimal("0.8")).quantize(_NATR_THETA_QUANTUM)
        hi = (theta_base * Decimal("1.2")).quantize(_NATR_THETA_QUANTUM)
    except ArithmeticError as exc:  # decimal.InvalidOperation 等 (桁あふれ)
        raise ValueError(
            f"theta_base cannot be quantized to {_NATR_THETA_QUANTUM}: "
            f"{theta_base!r}") from exc
    if (lo <= 0 or hi <= 0 or lo == theta_base or hi == theta_base
            or lo >= theta_base or theta_base >= hi):
        raise ValueError(
            "theta_base ±20% levels degenerate after quantize"
            f"({_NATR_THETA_QUANTUM}): lo={lo}, center={theta_base}, hi={hi}")
    return lo, theta_base, hi


def natr_sensitivity_variants(base: OrbParams, theta_base: Decimal
                              ) -> list[tuple[OrbParams, Decimal]]:
    """ORB 3パラメータの ±20% 変種 × θ_atr 3水準の直積 (SP-16 P2)。

    sensitivity_variants(base) の各 p (外側) と natr_theta_levels(theta_base)
    の各 θ (内側) の順に列挙する。既定 base・θ=0.010 では 27×3=81 件。
    件数自体は強制しない (判定側の期待集合も本関数から作るため列挙と判定は
    常に一致する)。θ の退化は natr_theta_levels が ValueError にする。
    """
    if not isinstance(base, OrbParams):
        raise ValueError(f"base must be OrbParams, got {type(base).__name__}")
    thetas = natr_theta_levels(theta_base)
    return [(p, theta) for p in sensitivity_variants(base) for theta in thetas]


def run_sensitivity(days: Sequence[DayInput], base: OrbParams, *,
                     cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
                     locked: LockedSizingParams,
                     engine_cfg=None) -> list[tuple[OrbParams, LayerMetrics]]:
    return [(p, run_layer(days, orb_params=p, cost_cfg=cost_cfg,
                           math_cfg=math_cfg, locked=locked, engine_cfg=engine_cfg))
            for p in sensitivity_variants(base)]


def run_stage2_sensitivity(days: Sequence[DayInput], base: OrbParams, *,
                           cost_cfg: CostConfig = CostConfig(),
                           math_cfg: G1MathConfig,
                           locked: LockedSizingParams,
                           engine_cfg=None):
    """Stage2 専用の感度実行 (SP-16 P3)。OOS 用 run_sensitivity とは分ける。

    - engine_cfg が EngineConfig でない (None は除く) 場合は ValueError。
    - IMP-1 有効 (apply_imp1_filter が True) は RVOL 閾値の感度が未定義
      (SP-16 裁定) のため、リプレイ前に ValueError で fail-closed に拒否する。
    - NATR 有効 (apply_natr_filter が True) は natr_sensitivity_variants の
      81 変種 (ORB 27 × θ 3水準) を、変種ごとに
      replace(engine_cfg, natr_theta=θ) した engine で実行し、
      ((OrbParams, θ), LayerMetrics) の列を返す。判定は
      evaluate_stage2_sensitivity(..., theta_base=engine_cfg.natr_theta)。
    - それ以外は従来の run_sensitivity と完全に同一 (engine_cfg は
      None のまま素通しする)。
    """
    if engine_cfg is not None and not isinstance(engine_cfg, EngineConfig):
        raise ValueError("engine_cfg must be EngineConfig or None")
    effective = engine_cfg if engine_cfg is not None else EngineConfig()
    if effective.apply_imp1_filter:
        raise ValueError(
            "stage2 sensitivity is undefined for IMP-1 candidates "
            "(RVOL threshold sensitivity is not registered)")
    if not effective.apply_natr_filter:
        return run_sensitivity(days, base, cost_cfg=cost_cfg,
                                math_cfg=math_cfg, locked=locked,
                                engine_cfg=engine_cfg)
    theta_base = effective.natr_theta
    return [((p, theta), run_layer(
        days, orb_params=p, cost_cfg=cost_cfg, math_cfg=math_cfg,
        locked=locked, engine_cfg=replace(effective, natr_theta=theta)))
        for p, theta in natr_sensitivity_variants(base, theta_base)]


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

# EIN-5①: 金庫記録と evaluate_g1 の照合に使う試行キー欄。
_TRIAL_IDENTITY_FIELDS = ("evaluator_hash", "rule_spec_hash", "candidate_id")


def _check_trial_identity_value(value, name: str, *, allow_none: bool,
                                source: str = "") -> None:
    """試行キー1欄の型・文字列条件を fail-closed で検証する (EIN-5①)。

    evaluator_hash／rule_spec_hash は空でない・前後空白のない文字列、
    candidate_id は None または同条件の文字列 (allow_none=True)。
    正規化はしない (前後空白付きを別試行として扱える余地を残さない)。
    """
    if value is None:
        if allow_none:
            return
        raise ValueError(f"{source}{name} is required")
    if (not isinstance(value, str) or not value or not value.strip()
            or value != value.strip()):
        raise ValueError(
            f"{source}{name} must be a non-empty string "
            "without surrounding whitespace"
            + (" or None" if allow_none else ""))


class OosVault:
    """Locked OOS の開封を append-only JSONL 台帳で管理する (K-2)。

    開封は台帳への記録が完了して初めて許可される。上限は同一
    dataset_digest で全体最大4回・同一戦略系統あたり最大2回。
    開封の公開口は持たず、試行台帳照合済みのランナー経路だけが記録する。
    """

    def __init__(self, ledger_path: Path):
        self.ledger_path = Path(ledger_path)

    @classmethod
    def for_project(cls, project_root: Path) -> "OosVault":
        """EIN-5② の正規記録先 ``data/oos_vault.jsonl`` を開く (ファイルは作らない)。"""
        return cls(default_oos_vault_path(project_root))

    @staticmethod
    def _read_vault_text(f) -> str:
        """金庫全体を読み、非空なら末尾改行を必須とする。

        有効なJSONでも改行だけ無い最終行は書き込み途中の可能性がある。
        読み取りと追記で検査を分けると、読み取りだけ通った最終行の直後に
        次の記録が連結して以後全て読めなくなるため、入口をここへ一本化する。
        """
        f.seek(0)
        text = f.read()
        if text and not text.endswith("\n"):
            raise ValueError(
                "vault does not end with a newline; refusing to append "
                "to a possibly incomplete final line")
        return text

    @staticmethod
    def _parse_records(text: str) -> list[dict]:
        # 壊れた行は json.JSONDecodeError (ValueError) で fail-closed に落とす。
        out = []
        for line in text.splitlines():
            line = line.strip()
            if line:
                obj = json.loads(line)
                if not isinstance(obj, dict):
                    raise ValueError("vault line must be a JSON object")
                out.append(obj)
        return out

    def _records(self) -> list[dict]:
        if not self.ledger_path.exists():
            return []
        # 並行開封の書き込み途中と重なっても壊れた JSON を読まないよう
        # 共有ロックを取ってから読む (fix2-review MINOR-3)。
        with self.ledger_path.open("r", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                return self._parse_records(self._read_vault_text(f))
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _count(recs: list[dict], dataset_digest: str,
               strategy_family: str | None = None) -> int:
        # 集計規則は試行台帳と共有する単一実装だけを使う (片方だけ変えて
        # 金庫と台帳の上限がずれる形を残さない)。
        return count_oos_unseals(recs, dataset_digest, strategy_family)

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

    def _open(self, dataset_digest: str, strategy_family: str, *,
             aux_dataset_digest: str, rolls_digest: str,
             evaluator_hash: str, rule_spec_hash: str,
             candidate_id: str | None,
             expected_total: int | None = None,
             expected_family: int | None = None) -> dict:
        """ランナー内部専用: 受入照合済みの開封を台帳へ不可逆記録する。

        公開APIではない。試行台帳の受入条件 (同じ試行キーの Stage 2
        completed IS・digest三つ組・属性一致) と上限確認を通した
        ``_open_oos_record`` だけが呼ぶ。直接呼ぶと受入照合を迂回するため、
        OOS実行は ``open_and_run_oos`` / ``open_and_run_oos_full`` /
        ``open_and_run_oos_full_with_sp3`` /
        ``open_and_run_oos_full_with_diagnostics`` を使う。
        上限超過なら例外で遮断する (記録しない)。

        flock で排他ロックを取り、その中で「1回読み込み → 試行台帳件数との
        照合 → 上限判定 → 追記 → flush + fsync」を行う (並行実行での上限突破と、
        異常終了時の『開封したのに未記録』を防ぐ)。ランナー経路は試行台帳の
        取引区間内で読んだ全体・系統件数を expected_* で必ず渡し、過去の
        片側記録で金庫と食い違っていれば新規枠を消費せず fail-closed で止める。

        EIN-5①: 試行キー evaluator_hash／rule_spec_hash／candidate_id は
        既定値なしの必須キーワード引数 (candidate_id は None 可) で、記録と
        戻り値へ常時含める (None は JSON null)。他候補の開封記録の流用と、
        片側記録時の試行特定不能を防ぐためのもので、上限カウンタのキーには
        入れない (全体4回・系統2回は dataset_digest 単独＋系統のまま)。
        不正値は金庫枠を消費する前に ValueError で拒否する。
        """
        self._validate_key(dataset_digest, "dataset_digest")
        self._validate_key(strategy_family, "strategy_family")
        _check_trial_identity_value(evaluator_hash, "evaluator_hash",
                                    allow_none=False)
        _check_trial_identity_value(rule_spec_hash, "rule_spec_hash",
                                    allow_none=False)
        _check_trial_identity_value(candidate_id, "candidate_id",
                                    allow_none=True)
        if (expected_total is None) != (expected_family is None):
            raise ValueError(
                "expected_total and expected_family must be given together")
        if expected_total is not None:
            for name, value in (("expected_total", expected_total),
                                ("expected_family", expected_family)):
                if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                    raise ValueError(f"{name} must be a non-negative integer")
            if expected_family > expected_total:
                raise ValueError("expected_family must not exceed expected_total")
        # EIN-4: digest三つ組は必須。補助digestは記録するが、上限
        # カウンタのキーには入れない。不正形式は枠消費前に拒否する。
        digests = EvaluationDigests(
            dataset_digest=dataset_digest,
            aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a+", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                recs = self._parse_records(self._read_vault_text(f))
                total = self._count(recs, dataset_digest)
                fam = self._count(recs, dataset_digest, strategy_family)
                if expected_total is not None and (
                        total != expected_total or fam != expected_family):
                    raise ValueError(
                        "OOS vault/trial ledger count mismatch: "
                        f"vault total={total} family={fam}, "
                        f"trial ledger total={expected_total} "
                        f"family={expected_family}")
                if total >= OOS_OPEN_TOTAL_LIMIT:
                    raise OosOpenLimitExceeded(
                        f"OOS open limit reached for digest: total {total} >= {OOS_OPEN_TOTAL_LIMIT}")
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
                record["aux_dataset_digest"] = digests.aux_dataset_digest
                record["rolls_digest"] = digests.rolls_digest
                record["evaluator_hash"] = evaluator_hash
                record["rule_spec_hash"] = rule_spec_hash
                record["candidate_id"] = candidate_id
                f.seek(0, os.SEEK_END)
                f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
                f.flush()
                os.fsync(f.fileno())
                return record
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)


def canonical_oos_ledgers(project_root: Path) -> tuple[TrialLedger, OosVault]:
    """正規の (試行台帳, OOS金庫) の組を返す (EIN-5② 先行整備)。

    project_root は絶対パスのみ受け付ける。None・空文字列・相対パス
    (``Path("")``／``Path(".")`` を含む) は、cwd 依存で別の台帳・金庫の
    組を開く余地を残さないよう ValueError で fail-closed に拒否する。
    絶対パスは ``resolve()`` してから ``TrialLedger.for_project`` と
    ``OosVault.for_project`` に渡すため、cwd やパス表記 (``..``・
    シンボリックリンク) が違っても同じ root からは同じ組になる。
    構築だけではファイルもディレクトリも作らない。

    任意パスを受け取る既存コンストラクタ ``TrialLedger(path)``／
    ``OosVault(path)`` はテスト等のために残す。この入口を用意しただけでは
    EIN-5② の完了ではない。実データ用OOS CLIがパス上書き引数を持たず、
    この入口だけを使って台帳・金庫を開く時点で完了となる。
    """
    if project_root is None:
        raise ValueError("project_root must not be None")
    if not isinstance(project_root, (str, os.PathLike)):
        raise ValueError(
            f"project_root must be a str or path-like, "
            f"got {type(project_root).__name__}")
    if isinstance(project_root, str) and not project_root.strip():
        raise ValueError("project_root must not be empty")
    root = Path(project_root)
    if not root.is_absolute():
        raise ValueError(
            f"project_root must be an absolute path: {str(project_root)!r}")
    resolved = root.resolve()
    return TrialLedger.for_project(resolved), OosVault.for_project(resolved)


def _check_trial_ledger_limits(trial_ledger, dataset_digest: str,
                               strategy_family: str, evaluator_hash,
                               rule_spec_hash, aux_dataset_digest: str,
                               rolls_digest: str, candidate_id=None,
                               exit_variant=None) -> tuple[int, int]:
    """trial_ledger 連携時の開封前チェック (K-2)。

    evaluator_hash／rule_spec_hash が揃っていない連携は、開封枠を消費する
    前に ValueError で止める (片方の台帳だけに記録が残る不整合を防ぐ)。
    trial_ledger 側の開封件数が上限 (全体4回／同一系統2回) に達していれば、
    OosVault 側の台帳が空・喪失していても OosOpenLimitExceeded で遮断する。
    取引区間内で読んだ (全体件数, 系統件数) を返し、金庫ロック内での
    片側記録照合に使う。
    """
    if evaluator_hash is None or rule_spec_hash is None:
        raise ValueError(
            "evaluator_hash and rule_spec_hash are required when trial_ledger is given")
    # EIN-4受入照合 (record と同一検証: digest三つ組・同じ試行キーの
    # IS存在・Stage 2 completed・属性一致) を上限判定より先に行い、
    # 不一致・省略・未完了で金庫枠を消費しない。試行キーは昇格元候補の
    # (dataset_digest, evaluator_hash, rule_spec_hash) で、開封枠の
    # 全体4回・系統2回カウントは分足 dataset_digest 単独のまま。
    trial_ledger.check_oos_unseal_digests(
        dataset_digest=dataset_digest, evaluator_hash=evaluator_hash,
        rule_spec_hash=rule_spec_hash, aux_dataset_digest=aux_dataset_digest,
        rolls_digest=rolls_digest, strategy_family=strategy_family,
        candidate_id=candidate_id, exit_variant=exit_variant)
    total = trial_ledger.oos_open_counts(dataset_digest)
    if total >= OOS_OPEN_TOTAL_LIMIT:
        raise OosOpenLimitExceeded(
            f"OOS open limit reached in trial_ledger: total {total} >= {OOS_OPEN_TOTAL_LIMIT}")
    fam = trial_ledger.oos_open_counts(dataset_digest, strategy_family)
    if fam >= OOS_OPEN_FAMILY_LIMIT:
        raise OosOpenLimitExceeded(
            f"OOS open limit reached in trial_ledger for family {strategy_family}: "
            f"{fam} >= {OOS_OPEN_FAMILY_LIMIT}")
    return total, fam


def _record_trial_unseal(trial_ledger, dataset_digest: str, strategy_family: str,
                         evaluator_hash: str, rule_spec_hash: str,
                         aux_dataset_digest: str, rolls_digest: str,
                         candidate_id=None, exit_variant=None) -> None:
    """開封を trial_ledger へも不可逆記録する (K-2: K_OOS の単一真実源と整合)。

    呼び出し側は事前照合・金庫開封・この追記を trial_ledger の取引区間
    内で行う。record 側でも同じ受入条件を再検証する。
    """
    trial_ledger.record("oos_unseal", dataset_digest=dataset_digest,
                        evaluator_hash=evaluator_hash, rule_spec_hash=rule_spec_hash,
                        aux_dataset_digest=aux_dataset_digest,
                        rolls_digest=rolls_digest,
                        strategy_family=strategy_family, stage=3,
                        candidate_id=candidate_id, exit_variant=exit_variant)


def _is_same_ledger_file(a: Path, b: Path) -> bool:
    """試行台帳と金庫が同一ファイルかを判定する (EIN-5 item 4)。

    resolve() の一致は未作成の同一パスを含めて捕捉する。加えて両方が
    存在する場合は inode 同一性 (samefile) も見て、別パスのハードリンクが
    すり抜けて同一ファイルの flock を二重取得し自己デッドロックするのを
    防ぐ。片方でも存在しない・stat できない場合は同一性を主張せず、判定
    自体からは例外を出さない。
    """
    if a.resolve() == b.resolve():
        return True
    try:
        return os.path.samefile(a, b)
    except OSError:
        return False


def _open_oos_record(vault: OosVault, dataset_digest: str,
                     strategy_family: str, *, trial_ledger, evaluator_hash,
                     rule_spec_hash, candidate_id, exit_variant,
                     aux_dataset_digest: str, rolls_digest: str) -> dict:
    """金庫開封を、必須の試行台帳の照合から追記まで1取引区間で行う。

    試行台帳の排他ロック保持中は別スレッド・別プロセスが台帳状態を
    変えられないため、受入照合と上限件数の確認後に金庫枠だけ消費して
    台帳追記が状態変化で拒否される競合窓は無い。ただし2ファイル間の
    巻き戻しや原子性までは主張しない。金庫記録後の入出力障害では、
    金庫側の不可逆記録が残りうるが、次回開封時に金庫ロック内で全体・
    系統件数を試行台帳と照合し、不一致のまま新規枠は消費しない。
    """
    if trial_ledger is None:
        raise ValueError("trial_ledger is required to open OOS")
    if evaluator_hash is None or rule_spec_hash is None:
        raise ValueError(
            "evaluator_hash and rule_spec_hash are required to open OOS")
    if _is_same_ledger_file(Path(trial_ledger.ledger_path), vault.ledger_path):
        raise ValueError("trial ledger and OOS vault must be different files")
    with trial_ledger.transaction():
        expected_total, expected_family = _check_trial_ledger_limits(
            trial_ledger, dataset_digest, strategy_family, evaluator_hash,
            rule_spec_hash, aux_dataset_digest, rolls_digest,
            candidate_id, exit_variant)
        record = vault._open(dataset_digest, strategy_family,
                            aux_dataset_digest=aux_dataset_digest,
                            rolls_digest=rolls_digest,
                            evaluator_hash=evaluator_hash,
                            rule_spec_hash=rule_spec_hash,
                            candidate_id=candidate_id,
                            expected_total=expected_total,
                            expected_family=expected_family)
        _record_trial_unseal(
            trial_ledger, dataset_digest, strategy_family, evaluator_hash,
            rule_spec_hash, aux_dataset_digest, rolls_digest,
            candidate_id, exit_variant)
        return record


def open_and_run_oos(vault: OosVault, dataset_digest: str, strategy_family: str,
                     days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
                     cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
                     locked: LockedSizingParams,
                     engine_cfg=None, trial_ledger, evaluator_hash,
                     rule_spec_hash, candidate_id=None,
                     exit_variant=None, aux_dataset_digest: str,
                     rolls_digest: str) -> tuple[dict, LayerMetrics]:
    """OOS 実行の専用エントリポイント (BLOCKER-2: 台帳記録なしの OOS 実行を構造的に防ぐ)。

    先に金庫へ開封を不可逆記録し (上限超過なら例外で実行自体を
    遮断)、その記録を返す。呼び出し側は記録そのものを
    evaluate_g1(oos_open_record=record, evaluator_hash=..., rule_spec_hash=...,
    candidate_id=...) へ、記録と評価対象の試行キーを合わせて渡すこと
    (EIN-5①。開封番号だけでは oos_open_recorded が不合格になり、試行キー
    不一致は ValueError)。G1 判定に必要な3種 (通常／コスト2倍／
    感度) を1回の開封でまとめて実行する場合は open_and_run_oos_full を使うこと。

    trial_ledger／evaluator_hash／rule_spec_hash は既定値なしの必須である
    (EIN-4)。開封前に同じ試行キーの IS 受入条件と trial_ledger 側の開封
    件数上限を強制し、開封成功後は trial_ledger へも oos_unseal を記録する。
    None は開封前に ValueError で拒否し、台帳なしの実行経路は持たない。

    開封後例外 (SP-7): 開封後の通常コスト実行 (段階 "normal") で Exception
    が出た場合は、開封記録を保持した OosPostOpenError (metrics は None、
    元の例外は ``__cause__``) を送出する。開封前の検証と _open_oos_record
    自体の例外、BaseException は包まない。
    """
    # 異常入力で不可逆な開封枠を消費しないよう、開封前に検証する
    # (fix2-review MINOR-1)。
    if not days:
        raise ValueError("days must not be empty")
    # 開封そのものは包まない (上限超過・受入照合は開封前の拒否、金庫記録後
    # の台帳入出力障害は record が無く EIN5_OOS_RECOVERY_RUNBOOK の扱い)。
    record = _open_oos_record(
        vault, dataset_digest, strategy_family, trial_ledger=trial_ledger,
        evaluator_hash=evaluator_hash, rule_spec_hash=rule_spec_hash,
        candidate_id=candidate_id, exit_variant=exit_variant,
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)
    try:
        metrics = run_layer(days, orb_params=orb_params, cost_cfg=cost_cfg,
                            math_cfg=math_cfg, locked=locked,
                            engine_cfg=engine_cfg)
    except Exception as exc:
        raise OosPostOpenError("normal", record=record, metrics=None,
                               metrics2x=None, sensitivity=None) from exc
    return record, metrics


def open_and_run_oos_full(vault: OosVault, dataset_digest: str, strategy_family: str,
                          days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
                          cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
                          locked: LockedSizingParams,
                          engine_cfg=None, trial_ledger, evaluator_hash,
                          rule_spec_hash, candidate_id=None,
                          exit_variant=None, aux_dataset_digest: str,
                          rolls_digest: str) -> tuple[dict, LayerMetrics, LayerMetrics,
                                                     list[tuple[OrbParams, LayerMetrics]]]:
    """1回の開封で G1 判定に必要な OOS 3種をまとめて実行する (fix-review MINOR-5)。

    通常コスト／コスト2倍／感度±20% を個別に open_and_run_oos で回すと
    開封枠を誤って複数回消費するため、完全な G1 評価はこちらを使う。
    trial_ledger 連携の意味は open_and_run_oos と同じ (K-2)。

    開封後例外 (SP-7): 本体の各段階 (normal → cost2x → sensitivity) の
    Exception は、開封記録と完了済み段階の結果 (失敗段階とその後段は
    None) を保持した OosPostOpenError で送出し、後段は実行しない (元の
    例外は ``__cause__``)。開封前の検証と _open_oos_record 自体の例外、
    BaseException は包まない。
    """
    # 異常入力 (days 空・cost_multiplier!=1) で不可逆な開封枠を消費しない
    # よう、cost2x 設定の生成を含む事前検証を開封前に済ませる
    # (fix2-review MINOR-1)。
    if not days:
        raise ValueError("days must not be empty")
    cost2x_cfg = cost2x_config(cost_cfg)
    record = _open_oos_record(
        vault, dataset_digest, strategy_family, trial_ledger=trial_ledger,
        evaluator_hash=evaluator_hash, rule_spec_hash=rule_spec_hash,
        candidate_id=candidate_id, exit_variant=exit_variant,
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)
    try:
        metrics = run_layer(days, orb_params=orb_params, cost_cfg=cost_cfg,
                            math_cfg=math_cfg, locked=locked,
                            engine_cfg=engine_cfg)
    except Exception as exc:
        raise OosPostOpenError("normal", record=record, metrics=None,
                               metrics2x=None, sensitivity=None) from exc
    try:
        metrics2x = run_layer(days, orb_params=orb_params, cost_cfg=cost2x_cfg,
                              math_cfg=math_cfg, locked=locked,
                              engine_cfg=engine_cfg)
    except Exception as exc:
        raise OosPostOpenError("cost2x", record=record, metrics=metrics,
                               metrics2x=None, sensitivity=None) from exc
    try:
        sens = run_sensitivity(days, orb_params, cost_cfg=cost_cfg,
                               math_cfg=math_cfg, locked=locked,
                               engine_cfg=engine_cfg)
    except Exception as exc:
        raise OosPostOpenError("sensitivity", record=record, metrics=metrics,
                               metrics2x=metrics2x, sensitivity=None) from exc
    return record, metrics, metrics2x, sens


def _check_expected_oos_window(days: Sequence[DayInput],
                               expected_oos_days) -> tuple[date, ...]:
    """SP-3 付き OOS 実行の開封前検証: 営業日列と確定済みOOS窓の完全一致。

    expected_oos_days は非空・全要素 date (datetime 不可)・厳密昇順
    (重複不可)。days の trading_date 列が expected と順序込みで完全一致
    しなければ ValueError。一致した営業日列 (tuple) を返す。
    """
    if expected_oos_days is None:
        raise ValueError("expected_oos_days is required")
    if isinstance(expected_oos_days, (str, bytes)):
        raise ValueError("expected_oos_days must be a sequence of date")
    expected = tuple(expected_oos_days)
    if not expected:
        raise ValueError("expected_oos_days must not be empty")
    for d in expected:
        if not isinstance(d, date) or isinstance(d, datetime):
            raise ValueError(
                f"expected_oos_days must contain date (not datetime), got {d!r}")
    if len(set(expected)) != len(expected):
        raise ValueError("expected_oos_days must not contain duplicates")
    for a, b in zip(expected, expected[1:]):
        if not a < b:
            raise ValueError(
                f"expected_oos_days must be strictly ascending: {a} !< {b}")
    for d in days:
        if not isinstance(d, DayInput):
            raise ValueError(
                f"days must contain DayInput, got {type(d).__name__}")
    actual = tuple(d.trading_date for d in days)
    if actual != expected:
        actual_set, expected_set = set(actual), set(expected)
        missing = sorted(expected_set - actual_set)
        extra = sorted(actual_set - expected_set, key=repr)
        detail = []
        if missing:
            detail.append(f"missing={[str(x) for x in missing[:5]]}")
        if extra:
            detail.append(f"extra={[str(x) for x in extra[:5]]}")
        if len(actual) != len(actual_set):
            detail.append("days has duplicate trading_date")
        if not detail:
            detail.append("order differs")
        raise ValueError(
            "days trading_date sequence does not match expected_oos_days "
            f"({len(actual)} vs {len(expected)} days; {', '.join(detail)})")
    return expected


def open_and_run_oos_full_with_sp3(
        vault: OosVault, dataset_digest: str, strategy_family: str,
        days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
        cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
        locked: LockedSizingParams,
        engine_cfg=None, trial_ledger, evaluator_hash,
        rule_spec_hash, candidate_id=None,
        exit_variant=None, aux_dataset_digest: str,
        rolls_digest: str,
        expected_oos_days: Sequence[date],
) -> tuple[dict, LayerMetrics, LayerMetrics,
           list[tuple[OrbParams, LayerMetrics]], StationaryBootstrapReport]:
    """open_and_run_oos_full に SP-3 定常ブートストラップ診断を加えた実OOS経路。

    引数は open_and_run_oos_full と同じで、加えて既定値なしの必須
    キーワード ``expected_oos_days`` を取る。呼び出し側は
    ``split_layers(...)[LAYER_OOS]`` 等で確定済みの Locked OOS 窓
    (ノートレード日を含む営業日列) を渡すこと。本関数は ``days`` の
    trading_date 列が渡された窓と順序込みで完全一致することを保証する
    だけで、窓の出所自体 (正しい3層分割から来たこと) は証明しない。

    不可逆な開封の前に次を全て検証し、不正は ValueError で開封しない
    (金庫にも試行台帳にも開封記録を残さない): days 非空、
    expected_oos_days 非空・全要素 date (datetime 不可)・厳密昇順
    (重複不可)、days の営業日列と expected の完全一致、
    math_cfg.capital_c2 が有限正の Decimal (SP-3 の初期資本)、
    cost2x_config(cost_cfg) の生成。

    開封は _open_oos_record で1回だけ (trial_ledger 連携の意味は
    open_and_run_oos と同じ)。実行順序は「通常 → コスト2倍 → 感度 →
    SP-3」(SP-7 で diagnostics 版の MINOR-3 と同じ、本体を診断より先に
    完了させる順序へ変更)。通常コストのリプレイは1回だけ実行し、その同じ
    ReplayResult から LayerMetrics (compute_metrics) と、本体3段階の完了後
    に SP-3 診断 (compute_stationary_bootstrap(確定済み営業日列, 通常結果の
    trades, math_cfg.capital_c2)、規律定数 iterations / seed /
    mean_block_length は既定値のまま・本関数からは変更不可) を作る
    (SP-3 用に通常リプレイを再実行しない)。コスト2倍と感度は既存経路で
    実行する。

    開封後例外 (SP-7): 本体の各段階 (normal → cost2x → sensitivity) の
    Exception は、開封記録と完了済み段階の結果 (失敗段階とその後段は
    None) を保持した OosPostOpenError で、SP-3 の Exception は本体4結果を
    保持した OosDiagnosticError (stage "sp3") で送出し、後段は実行しない
    (元の例外は ``__cause__``)。これにより SP-3 再レビュー MINOR-A
    (SP-3 例外で開封枠だけが消費され結果が返らない) を解消する。開封前の
    検証と _open_oos_record 自体の例外、BaseException は包まない。

    戻り値は (record, metrics, metrics2x, sens, stationary_bootstrap)。
    stationary_bootstrap は診断専用で、evaluate_g1(stationary_bootstrap=...)
    へ添付しても合否 (passed / has_unevaluated) は変わらない。同一実行から
    計算したことは本関数の内部経路が担保するが、evaluate_g1 側はそれを
    証明しない (件数一致・内部整合の照合のみ)。
    """
    # 不可逆な開封枠を消費しないよう、窓照合・SP-3 入力・cost2x 生成を
    # 含む事前検証を全て開封前に済ませる。
    if not days:
        raise ValueError("days must not be empty")
    oos_days = _check_expected_oos_window(days, expected_oos_days)
    capital = math_cfg.capital_c2
    if not isinstance(capital, Decimal) or not capital.is_finite() or capital <= 0:
        raise ValueError(
            "math_cfg.capital_c2 must be a finite positive Decimal for SP-3, "
            f"got {capital!r}")
    cost2x_cfg = cost2x_config(cost_cfg)
    record = _open_oos_record(
        vault, dataset_digest, strategy_family, trial_ledger=trial_ledger,
        evaluator_hash=evaluator_hash, rule_spec_hash=rule_spec_hash,
        candidate_id=candidate_id, exit_variant=exit_variant,
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)
    # SP-7: 本体 (通常・コスト2倍・感度) の各段階の Exception は、完了済みの
    # 結果だけを持つ OosPostOpenError にして後段を実行しない
    # (BaseException は捕まえない)。"normal" はリプレイと集計照合を含む。
    try:
        result = _run_layer_result(days, orb_params=orb_params,
                                   cost_cfg=cost_cfg, math_cfg=math_cfg,
                                   locked=locked, engine_cfg=engine_cfg)
        metrics = compute_metrics(result, capital)
    except Exception as exc:
        raise OosPostOpenError("normal", record=record, metrics=None,
                               metrics2x=None, sensitivity=None) from exc
    try:
        metrics2x = run_layer(days, orb_params=orb_params, cost_cfg=cost2x_cfg,
                              math_cfg=math_cfg, locked=locked,
                              engine_cfg=engine_cfg)
    except Exception as exc:
        raise OosPostOpenError("cost2x", record=record, metrics=metrics,
                               metrics2x=None, sensitivity=None) from exc
    try:
        sens = run_sensitivity(days, orb_params, cost_cfg=cost_cfg,
                               math_cfg=math_cfg, locked=locked,
                               engine_cfg=engine_cfg)
    except Exception as exc:
        raise OosPostOpenError("sensitivity", record=record, metrics=metrics,
                               metrics2x=metrics2x, sensitivity=None) from exc
    main = dict(record=record, metrics=metrics, metrics2x=metrics2x,
                sensitivity=sens)
    # SP-3 は本体3段階の完了後に、通常結果と同じ ReplayResult の trades から
    # 計算する (SP-3 用に通常リプレイを再実行しない)。規律定数は既定値のまま。
    try:
        stationary_bootstrap = compute_stationary_bootstrap(
            oos_days, result.trades, capital)
    except Exception as exc:
        raise OosDiagnosticError("sp3", **main) from exc
    return record, metrics, metrics2x, sens, stationary_bootstrap


def _v1_selections_from_diagnostics(result, days) -> dict:
    """通常リプレイが実際に使った日別 selection を days と過不足なく取り出す。

    UCAP-2: V-1 対照の置換候補母集合 (ucap2_v1_control) に渡す
    selections_by_date を作る。sp13_stage2_gate._selections_from_diagnostics
    と同等の fail-closed 検証 (sp13 は g1_runner を import するため、循環を
    避けて import せず本モジュールに持つ)。再計算はしない (selection の
    出所は result.subuniverse_diagnostics だけ)。空・trading_date 重複・
    selection が SubuniverseSelection でない・days の日付集合との不一致
    (欠落・余分) は ValueError。文言には日付・数値を出さない。
    """
    diagnostics = getattr(result, "subuniverse_diagnostics", None)
    if diagnostics is None or len(diagnostics) == 0:
        raise ValueError(
            "replay result has no subuniverse_diagnostics for V-1 control")
    selections: dict[date, SubuniverseSelection] = {}
    for diag in diagnostics:
        trading_date = diag.trading_date
        if trading_date in selections:
            raise ValueError(
                "duplicate trading_date in subuniverse_diagnostics")
        if type(diag.selection) is not SubuniverseSelection:
            raise ValueError(
                "subuniverse_diagnostics selection must be "
                "SubuniverseSelection")
        selections[trading_date] = diag.selection
    if set(selections) != {d.trading_date for d in days}:
        raise ValueError(
            "subuniverse_diagnostics dates must match the OOS days exactly")
    return selections


def open_and_run_oos_full_with_diagnostics(
        vault: OosVault, dataset_digest: str, strategy_family: str,
        days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
        cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
        locked: LockedSizingParams,
        engine_cfg=None, trial_ledger, evaluator_hash,
        rule_spec_hash, candidate_id=None,
        exit_variant=None, aux_dataset_digest: str,
        rolls_digest: str,
        expected_oos_days: Sequence[date],
) -> tuple[dict, LayerMetrics, LayerMetrics,
           list[tuple[OrbParams, LayerMetrics]], StationaryBootstrapReport,
           Sp4Diagnostic]:
    """SP-3 版に SP-4 対照超過診断 (V-1 対照経由) を加えた実OOS経路。

    引数は open_and_run_oos_full_with_sp3 と完全に同じ (既定値なしの必須
    キーワード ``expected_oos_days`` を含む)。既存の open_and_run_oos /
    open_and_run_oos_full / open_and_run_oos_full_with_sp3 のシグネチャと
    戻り値は変更しない (SP-7 で開封後例外の包み方と SP-3 版の実行順序だけ
    を揃えた)。

    不可逆な開封の前に次を全て検証し、不正は ValueError で開封しない
    (金庫にも試行台帳にも開封記録を残さない): SP-3 版と同一の検証
    (days 非空、expected_oos_days との順序込み完全一致、
    math_cfg.capital_c2 が有限正の Decimal、cost2x_config(cost_cfg) の生成)
    に加え、math_cfg.max_positions_npos が bool でない int で
    sp4.MIN_MAX_POSITIONS 以上であること。

    開封は _open_oos_record で1回だけ (trial_ledger 連携の意味は
    open_and_run_oos と同じ)。実行順序は次のとおり (SP-4 レビュー
    MINOR-3 で本体を診断より先に完了させる順序へ変更):
      1. 通常コストのリプレイを1回だけ実行し、LayerMetrics (compute_metrics)
      2. コスト2倍 (既存経路)
      3. 感度 (既存経路)
      4. SP-3 診断 compute_stationary_bootstrap(確定済み営業日列,
         通常結果の trades, math_cfg.capital_c2) (規律定数は既定値のまま)
      5. V-1 対照 (UCAP-2 母集合ラッパー経由)
         run_control_test_within_mother(days, 通常結果の trades, orb_params,
         selections_by_date=...)。selections_by_date は 1 の通常結果の
         subuniverse_diagnostics (そのリプレイが実際に使った日別
         SubuniverseSelection) からだけ作り再計算しない。空・trading_date
         重複・型違い・days の日付集合との不一致は ValueError で、ラッパー
         (と内側の v1_control.run_control_test) を呼ばずに V-1 段階の失敗
         として扱う。置換候補はラッパーが当日の母集合 (new_codes) 内に限定
         する。iterations / seed はラッパー・v1_control の既定値のまま
         (本関数からは変更できず、引数としても公開しない)。
         v1_control.run_control_test は直接呼ばない
      6. SP-4 診断 compute_sp4_diagnostic(V-1 対照, 通常結果の trades,
         max_positions=math_cfg.max_positions_npos)
    診断 (4〜6) は 1 と同じ ReplayResult の trades から作り、診断用に
    通常リプレイを再実行しない。

    戻り値は (record, metrics, metrics2x, sens, stationary_bootstrap,
    sp4_control_excess)。V-1 の ControlReport 自体 (分布・picks 明細) は
    OOS 明細の情報遮断のため返さず、SP-4 の集計診断だけを返す。トレード
    0件でも例外にせず、V-1 / SP-4 の not_evaluated をそのまま返す (数値を
    捏造しない)。SP-3 / SP-4 はいずれも診断専用で、evaluate_g1 へ添付しても
    合否 (passed / has_unevaluated) は変わらない。

    本体例外の扱い (SP-7): 1〜3 の各段階 (stage "normal" / "cost2x" /
    "sensitivity"。"normal" はリプレイと compute_metrics の集計照合を含む)
    で Exception が出た場合、開封記録と完了済み段階の結果 (失敗段階と
    その後段は None、感度の途中結果は保持しない) を保持した
    OosPostOpenError (元の例外は ``__cause__``) を送出し、後段 (本体の残り
    と診断) は実行しない。リプレイの再実行も再開封もしない。

    診断例外の扱い: 4〜6 のいずれかで Exception が出た場合、本体4結果
    (record / metrics / metrics2x / sensitivity) を保持した
    OosDiagnosticError (OosPostOpenError のサブクラス。stage は "sp3" /
    "v1_control" / "sp4"、元の例外は ``__cause__``) を送出し、後段の診断は
    実行しない。これにより診断失敗で開封枠だけが無言で消えることはない。
    失敗した診断を not_evaluated 等に包んで値を捏造することはせず、未計算
    のまま例外で知らせる。KeyboardInterrupt 等の BaseException は (本体・
    診断とも) 包まずそのまま伝播する。開封前の検証と _open_oos_record
    自体の例外も包まない。

    証明しないこと・未実装:
      - 窓の出所 (expected_oos_days が正しい3層分割の Locked OOS である
        こと) は証明しない。保証するのは days との完全一致だけ。
      - 診断が当該 OOS の同一実行由来であることは本関数の内部経路が担保
        するが、evaluate_g1 側はそれを証明しない (件数一致・内部整合の
        照合のみ)。
      - 開封後例外では、失敗した段階とその後段の結果は戻らない (開封枠は
        消費済みのまま。再実行はユーザー判断の新規開封による)。
        BaseException で止まった場合は結果が返らない。
      - 本関数は OOS 窓1回分の診断のみ。全層通算 (PLAN 名目「24ヶ月」) の
        区間推定は合格候補の事後診断 run_full_span_posthoc_diagnostic が
        別経路で担う (本関数からは呼ばない)。
    """
    # 不可逆な開封枠を消費しないよう、SP-3 版と同一の事前検証と SP-4 入力
    # (max_positions_npos) の検証を全て開封前に済ませる。
    if not days:
        raise ValueError("days must not be empty")
    oos_days = _check_expected_oos_window(days, expected_oos_days)
    capital = math_cfg.capital_c2
    if not isinstance(capital, Decimal) or not capital.is_finite() or capital <= 0:
        raise ValueError(
            "math_cfg.capital_c2 must be a finite positive Decimal for SP-3, "
            f"got {capital!r}")
    max_positions = math_cfg.max_positions_npos
    if not _is_plain_int(max_positions) or max_positions < SP4_MIN_MAX_POSITIONS:
        raise ValueError(
            "math_cfg.max_positions_npos must be an int >= "
            f"{SP4_MIN_MAX_POSITIONS} (not bool) for SP-4, got {max_positions!r}")
    cost2x_cfg = cost2x_config(cost_cfg)
    record = _open_oos_record(
        vault, dataset_digest, strategy_family, trial_ledger=trial_ledger,
        evaluator_hash=evaluator_hash, rule_spec_hash=rule_spec_hash,
        candidate_id=candidate_id, exit_variant=exit_variant,
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)
    # 本体 (通常・コスト2倍・感度) を診断より先に完了させる (SP-4 レビュー
    # MINOR-3)。SP-7: 本体の各段階の Exception は、完了済みの結果だけを持つ
    # OosPostOpenError にして後段を実行しない (BaseException は捕まえない)。
    # "normal" はリプレイと集計照合を含む。
    try:
        result = _run_layer_result(days, orb_params=orb_params,
                                   cost_cfg=cost_cfg, math_cfg=math_cfg,
                                   locked=locked, engine_cfg=engine_cfg)
        metrics = compute_metrics(result, capital)
    except Exception as exc:
        raise OosPostOpenError("normal", record=record, metrics=None,
                               metrics2x=None, sensitivity=None) from exc
    try:
        metrics2x = run_layer(days, orb_params=orb_params, cost_cfg=cost2x_cfg,
                              math_cfg=math_cfg, locked=locked,
                              engine_cfg=engine_cfg)
    except Exception as exc:
        raise OosPostOpenError("cost2x", record=record, metrics=metrics,
                               metrics2x=None, sensitivity=None) from exc
    try:
        sens = run_sensitivity(days, orb_params, cost_cfg=cost_cfg,
                               math_cfg=math_cfg, locked=locked,
                               engine_cfg=engine_cfg)
    except Exception as exc:
        raise OosPostOpenError("sensitivity", record=record, metrics=metrics,
                               metrics2x=metrics2x, sensitivity=None) from exc
    main = dict(record=record, metrics=metrics, metrics2x=metrics2x,
                sensitivity=sens)
    # SP-3 / V-1 / SP-4 は同じ ReplayResult の trades から計算する (診断用に
    # 通常リプレイを再実行しない)。規律定数は既定値のまま。各段の Exception
    # は本体結果付きの OosDiagnosticError にして後段を実行しない
    # (BaseException は捕まえない)。
    try:
        stationary_bootstrap = compute_stationary_bootstrap(
            oos_days, result.trades, capital)
    except Exception as exc:
        raise OosDiagnosticError("sp3", **main) from exc
    # V-1 の ControlReport (分布・picks 明細) は戻り値にも OosDiagnosticError
    # の属性にも載せない。ただし finally の del で消えるのは、この外側フレーム
    # の control 変数だけである。例外送出時は、トレースバックのフレーム
    # (__cause__ 側の compute_sp4_diagnostic の control・trades、この
    # ランナー側の result 等) から明細に到達しうる (Python の仕様)。したがって
    # 例外をログや永続化へ流す側は、フレームの局所変数等から明細を出さない
    # 注意が要る (SP-4 再レビュー MINOR-B)。
    # UCAP-2: V-1 は母集合ラッパー経由でだけ呼ぶ。selections_by_date の
    # 構築・検証も V-1 段階に含める (開封後・本体完了後の診断失敗として
    # 本体結果付きの OosDiagnosticError("v1_control") にする。開封前検証へ
    # 移すと通常リプレイ前に判定できないため移さない)。
    try:
        selections_by_date = _v1_selections_from_diagnostics(result, days)
        control = run_control_test_within_mother(
            days, result.trades, orb_params,
            selections_by_date=selections_by_date)
    except Exception as exc:
        raise OosDiagnosticError("v1_control", **main) from exc
    try:
        sp4_control_excess = compute_sp4_diagnostic(
            control, result.trades, max_positions=max_positions)
    except Exception as exc:
        raise OosDiagnosticError("sp4", **main) from exc
    finally:
        del control
    return (record, metrics, metrics2x, sens, stationary_bootstrap,
            sp4_control_excess)


# ---------------------------------------------------------------- Stage2 (K-2 情報遮断)

def _metrics_to_dict(m: LayerMetrics) -> dict:
    """LayerMetrics を JSON 化可能な辞書にする (Decimal は文字列、None は None)。"""
    def s(v):
        return None if v is None else str(v)
    return {
        "round_trips": m.round_trips,
        "net_profit": s(m.net_profit),
        "profit_factor": s(m.profit_factor),
        "max_drawdown": s(m.max_drawdown),
        "win_rate": s(m.win_rate),
        "ambiguous_ratio": s(m.ambiguous_ratio),
        "trimmed_net_profit": s(m.trimmed_net_profit),
        "top_symbol_contribution": s(m.top_symbol_contribution),
        "net_excluding_top3_days": s(m.net_excluding_top3_days),
        "top_symbol_gross_profit_contribution": s(m.top_symbol_gross_profit_contribution),
        "symbol_net_hhi": s(m.symbol_net_hhi),
    }


def _validation_codes(m: LayerMetrics) -> tuple[str, ...]:
    """IS-Validation の判定コードを集計指標だけから機械的に導く (K-2)。

    個別トレードには一切触れない。該当が無ければ ("validation_ok",) のみ。
    """
    codes: list[str] = []
    if m.net_profit <= 0:
        codes.append("validation_net_nonpositive")
    if m.profit_factor is None or m.profit_factor < Decimal("1.25"):
        codes.append("validation_pf_below_1_25")
    if m.ambiguous_ratio > Decimal("0.15"):
        codes.append("validation_ambiguous_ratio_over_15pct")
    return tuple(codes) if codes else ("validation_ok",)


@dataclass(frozen=True)
class Stage2Report:
    """Stage2 の標準出力 (K-2 情報遮断規約の実装)。

    IS-Train は ReplayResult を保持し個別明細の閲覧を許可する。
    IS-Validation は LayerMetrics と判定コードのみで、トレード列は
    保持するフィールド自体が存在しない (構造的に明細を漏らさない)。
    """
    train_result: ReplayResult
    train_metrics: LayerMetrics
    validation_metrics: LayerMetrics
    validation_codes: tuple[str, ...]

    def to_dict(self) -> dict:
        train_trades = [{
            "code": t.code,
            "trading_date": t.trading_date.isoformat(),
            "qty": t.qty,
            "entry_time": t.entry_time.isoformat(),
            "exit_time": t.exit_time.isoformat(),
            "entry_exec_price": str(t.entry_exec_price),
            "exit_exec_price": str(t.exit_exec_price),
            "net_pnl": str(t.net_pnl),
            "exit_reason": str(t.exit_reason),
        } for t in self.train_result.trades]
        return {
            "is_train": {"metrics": _metrics_to_dict(self.train_metrics),
                         "trades": train_trades},
            "is_validation": {"metrics": _metrics_to_dict(self.validation_metrics),
                              "codes": list(self.validation_codes)},
        }


def run_stage2(days: Sequence[DayInput], *, orb_params: OrbParams = OrbParams(),
               cost_cfg: CostConfig = CostConfig(), math_cfg: G1MathConfig,
               locked: LockedSizingParams, engine_cfg=None) -> Stage2Report:
    """Stage2 実行: IS-Train＋IS-Validation を回し、情報遮断済みレポートを返す。

    Locked OOS の日付が入力に含まれていても OOS は実行しない (開封は
    open_and_run_oos 系の専用経路だけが行う)。IS-Validation の
    ReplayResult は metrics 算出後に破棄し、戻り値には含めない。
    """
    if not days:
        raise ValueError("days must not be empty")
    layers = split_layers([d.trading_date for d in days])
    train_days = filter_days(days, layers[LAYER_TRAIN])
    val_days = filter_days(days, layers[LAYER_VALIDATION])
    kw = {}
    if engine_cfg is not None:
        kw["engine_cfg"] = engine_cfg
    train_result = run_historical_replay(
        train_days, orb_params=orb_params, cost_cfg=cost_cfg,
        math_cfg=math_cfg, locked=locked, **kw)
    train_metrics = compute_metrics(train_result, math_cfg.capital_c2)
    val_result = run_historical_replay(
        val_days, orb_params=orb_params, cost_cfg=cost_cfg,
        math_cfg=math_cfg, locked=locked, **kw)
    val_metrics = compute_metrics(val_result, math_cfg.capital_c2)
    del val_result  # 明細は保持しない (K-2 情報遮断)
    return Stage2Report(train_result=train_result, train_metrics=train_metrics,
                        validation_metrics=val_metrics,
                        validation_codes=_validation_codes(val_metrics))


# ---------------------------------------------------------------- G1判定

VALID_CHECK_KINDS = ("gate", "diagnostic")

# evaluate_g1 が常に出す合否ゲート (前提1 + 定量6)。直接構築で任意の
# gate 1件だけを合格にしても G1Report.passed にはしない (EIN-4 MINOR-6)。
REQUIRED_G1_GATE_NAMES = (
    "oos_open_recorded",
    "oos_sample_size",
    "oos_profitability",
    "oos_drawdown",
    "oos_ex_top3_days",
    "oos_ambiguous_ratio",
    "oos_cost2x_resistance",
)


@dataclass(frozen=True)
class G1Check:
    name: str
    passed: bool | None          # None = 未評価
    value: str
    threshold: str
    note: str = ""
    kind: str = "gate"           # "gate" | "diagnostic"

    def __post_init__(self) -> None:
        if self.kind not in VALID_CHECK_KINDS:
            raise ValueError(
                f"G1Check.kind must be one of {VALID_CHECK_KINDS}, got {self.kind!r}")


SP3_VALID_STATUSES = ("evaluated", "not_evaluated")
SP3_ROLE = "diagnostic_only"

# SP-3 添付報告が正式評価で満たすべき規律定数 (sp3 モジュールの定数を参照
# し、数値は複写しない)。テスト用上書きで計算した報告は G1 に添付できない。
_SP3_DISCIPLINE = (
    ("iterations", DEFAULT_ITERATIONS),
    ("mean_block_length", MEAN_BLOCK_LENGTH),
    ("seed", DEFAULT_SEED),
)
_SP3_DD_FIELDS = ("max_drawdown_ratio_observed", "max_drawdown_ratio_p50",
                  "max_drawdown_ratio_p90", "max_drawdown_ratio_p95")
# SE・DEFF は None か有限・非負 (Infinity 不可)。PF 点推定は別扱い
# (None / 有限非負 / Decimal("Infinity"))。
_SP3_OPTIONAL_NONNEG_FIELDS = ("expectancy_block_se_bps",
                               "expectancy_iid_se_bps", "empirical_deff")
_SP3_RESAMPLE_COUNT_FIELDS = ("expectancy_undefined_resamples",
                              "profit_factor_undefined_resamples",
                              "profit_factor_infinite_resamples")
_SP3_NUMERIC_FIELDS = (
    ("expectancy_bps", "expectancy_ci95_low_bps", "expectancy_ci95_high_bps",
     "profit_factor", "profit_factor_ci95_low", "profit_factor_ci95_high")
    + _SP3_OPTIONAL_NONNEG_FIELDS + _SP3_DD_FIELDS)


def _is_plain_int(v) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _is_pos_infinity(v) -> bool:
    # is_infinite / is_signed は NaN でもシグナルを出さない (比較演算は使わない)
    return isinstance(v, Decimal) and v.is_infinite() and not v.is_signed()


def _sp3_nearest_rank(q, m: int) -> int:
    # sp3_stationary_bootstrap._rank の複写 (最近順位法 rank=max(1, ceil(q*m)))。
    # g1_runner は sp3 の計算関数を呼ばない役割分担のため式だけを複写する。
    # 添付報告の PF CI 端が +∞ か有限かは順位で決まるので、sp3 と式が1文字
    # でもずれると正当な報告を拒否する／不正な報告を通すことになる。q は
    # sp3 の Fraction 定数を import して使い、浮動小数で境界をずらさない。
    return max(1, math.ceil(q * m))


def _sp3_finite_decimal(sb, name: str, *, non_negative: bool = False) -> Decimal:
    v = getattr(sb, name)
    if not isinstance(v, Decimal) or not v.is_finite():
        raise ValueError(
            f"stationary_bootstrap.{name} must be a finite Decimal, got {v!r}")
    if non_negative and v < 0:
        raise ValueError(
            f"stationary_bootstrap.{name} must be non-negative, got {v!r}")
    return v


def _sp3_check_ci(sb, label: str, low_name: str, high_name: str,
                  undefined_name: str, *, non_negative: bool) -> None:
    """期待値 CI 両端の有無を未定義件数と照合する (compute の規約どおり)。

    PF CI は +∞ の順位規約があるため _sp3_check_pf_ci で別に検証する。

    未定義件数 < iterations なら両端とも有限 Decimal で low <= high、
    未定義件数 == iterations (定義できたリサンプル0件) なら両端とも None。
    """
    undefined = getattr(sb, undefined_name)
    low, high = getattr(sb, low_name), getattr(sb, high_name)
    if undefined == sb.iterations:
        if low is not None or high is not None:
            raise ValueError(
                f"stationary_bootstrap.{label} CI must be None when "
                f"{undefined_name} == iterations")
        return
    lo = _sp3_finite_decimal(sb, low_name, non_negative=non_negative)
    hi = _sp3_finite_decimal(sb, high_name, non_negative=non_negative)
    if lo > hi:
        raise ValueError(
            f"stationary_bootstrap.{label} CI is inverted: "
            f"{low_name}={lo} > {high_name}={hi}")


def _sp3_check_pf_point(sb) -> None:
    """PF 点推定は None / 有限・非負 Decimal / Decimal("Infinity") のみ。"""
    v = sb.profit_factor
    if v is None or _is_pos_infinity(v):
        return
    if not isinstance(v, Decimal) or not v.is_finite() or v < 0:
        raise ValueError(
            "stationary_bootstrap.profit_factor must be a finite non-negative "
            f"Decimal, Decimal('Infinity') or None, got {v!r}")


def _sp3_check_pf_ci(sb) -> None:
    """PF CI 両端を compute の順位規約と厳密に照合する。

    母数 m = iterations - 未定義件数 (有限 + +∞)、有限件数 = m - +∞件数。
    m=0 なら両端 None。それ以外は各端の最近順位 rank (CI95_Q_LOW /
    CI95_Q_HIGH、Fraction 厳密) について、rank > 有限件数 なら
    Decimal("Infinity") ちょうど、それ以外は有限・非負 Decimal。両端とも
    有限なら low <= high。件数の範囲と和 (<= iterations) は呼び出し前に検証済み。
    """
    undefined = sb.profit_factor_undefined_resamples
    infinite = sb.profit_factor_infinite_resamples
    m = sb.iterations - undefined
    finite = m - infinite
    low, high = sb.profit_factor_ci95_low, sb.profit_factor_ci95_high
    if m == 0:
        if low is not None or high is not None:
            raise ValueError(
                "stationary_bootstrap.profit_factor CI must be None when "
                "profit_factor_undefined_resamples == iterations")
        return
    ends = {}
    for name, q in (("profit_factor_ci95_low", CI95_Q_LOW),
                    ("profit_factor_ci95_high", CI95_Q_HIGH)):
        v = getattr(sb, name)
        rank = _sp3_nearest_rank(q, m)
        if rank > finite:
            if not _is_pos_infinity(v):
                raise ValueError(
                    f"stationary_bootstrap.{name} must be Decimal('Infinity') "
                    f"(nearest rank {rank} > finite resamples {finite}), "
                    f"got {v!r}")
        else:
            if not isinstance(v, Decimal) or not v.is_finite():
                raise ValueError(
                    f"stationary_bootstrap.{name} must be a finite Decimal "
                    f"(nearest rank {rank} <= finite resamples {finite}), "
                    f"got {v!r}")
            if v < 0:
                raise ValueError(
                    f"stationary_bootstrap.{name} must be non-negative, "
                    f"got {v!r}")
        ends[name] = v
    lo, hi = ends["profit_factor_ci95_low"], ends["profit_factor_ci95_high"]
    if lo.is_finite() and hi.is_finite() and lo > hi:
        raise ValueError(
            "stationary_bootstrap.profit_factor CI is inverted: "
            f"profit_factor_ci95_low={lo} > profit_factor_ci95_high={hi}")


def _validate_stationary_bootstrap(sb) -> None:
    """SP-3 診断の添付報告を fail-closed で検証する (None は未添付で可)。

    evaluate_g1 と G1Report 直接構築 (__post_init__) の共通経路。検証内容:
      - 型・status・role。
      - 規律定数: status によらず iterations / mean_block_length / seed が
        sp3 モジュールの DEFAULT_ITERATIONS / MEAN_BLOCK_LENGTH /
        DEFAULT_SEED と完全一致 (bool・非 int・不一致は ValueError)。
        テスト用上書きで計算した報告を正式 G1 へ添付させない。
      - 構造: days は正 int、no_trade_days / trade_count は非負 int
        (いずれも bool 不可)、no_trade_days <= days。
      - status="evaluated": trade_count > 0、no_trade_days < days。
        expectancy_bps と最大DD 4項目は有限 Decimal 必須 (DD は非負で
        p50 <= p90 <= p95)。未定義件数・PF +∞件数は 0..iterations の int で、
        PF の 未定義 + +∞ <= iterations。期待値 CI は未定義件数 < iterations
        なら両端有限 Decimal かつ low <= high、== iterations なら両端 None。
        PF CI は sp3 の順位規約と厳密照合する (_sp3_check_pf_ci: +∞ を
        有限値の上位に置き、最近順位が有限件数を超えた端だけ
        Decimal("Infinity")、それ以外は有限・非負)。PF 点推定は None /
        有限・非負 / Decimal("Infinity")。SE・DEFF は正当に None になり
        うるため、None 以外なら有限・非負の Decimal (Infinity 不可)。
        -Infinity・NaN・非 Decimal はいずれも拒否。
      - status="not_evaluated": compute の規約どおり trade_count == 0、
        no_trade_days == days、数値・件数フィールドは全て None。
    不正はいずれも固有文言の ValueError とし、黙って not_evaluated 扱い
    にはしない。

    これは規律定数と報告内部の整合の検証にすぎず、報告が当該 OOS と
    同一の実行から計算されたこと (数値が正しいこと) の証明ではない。
    合否 (passed / has_unevaluated) には接続しない。OOS 指標との照合
    (孤立拒否・件数一致) は evaluate_g1 側で行う。
    """
    if sb is None:
        return
    if not isinstance(sb, StationaryBootstrapReport):
        raise ValueError(
            "stationary_bootstrap must be StationaryBootstrapReport or None, "
            f"got {type(sb).__name__}")
    if sb.status not in SP3_VALID_STATUSES:
        raise ValueError(
            f"stationary_bootstrap.status must be one of {SP3_VALID_STATUSES}, "
            f"got {sb.status!r}")
    if sb.role != SP3_ROLE:
        raise ValueError(
            f"stationary_bootstrap.role must be {SP3_ROLE!r}, got {sb.role!r}")

    # 規律定数 (status によらず必須)
    for name, expected in _SP3_DISCIPLINE:
        v = getattr(sb, name)
        if not _is_plain_int(v):
            raise ValueError(
                f"stationary_bootstrap.{name} must be an int (not bool), "
                f"got {v!r}")
        if v != expected:
            raise ValueError(
                f"stationary_bootstrap.{name} must equal the SP-3 discipline "
                f"constant {expected}, got {v!r} (test overrides cannot be "
                "attached to G1)")

    # 構造整合
    if not _is_plain_int(sb.days) or sb.days <= 0:
        raise ValueError(
            "stationary_bootstrap.days must be a positive int (not bool), "
            f"got {sb.days!r}")
    for name in ("no_trade_days", "trade_count"):
        v = getattr(sb, name)
        if not _is_plain_int(v) or v < 0:
            raise ValueError(
                f"stationary_bootstrap.{name} must be a non-negative int "
                f"(not bool), got {v!r}")
    if sb.no_trade_days > sb.days:
        raise ValueError(
            "stationary_bootstrap.no_trade_days must not exceed days: "
            f"{sb.no_trade_days} > {sb.days}")

    if sb.status == "not_evaluated":
        if sb.trade_count != 0:
            raise ValueError(
                "stationary_bootstrap not_evaluated requires trade_count == 0, "
                f"got {sb.trade_count}")
        if sb.no_trade_days != sb.days:
            raise ValueError(
                "stationary_bootstrap not_evaluated requires "
                f"no_trade_days == days: {sb.no_trade_days} != {sb.days}")
        for name in _SP3_NUMERIC_FIELDS + _SP3_RESAMPLE_COUNT_FIELDS:
            if getattr(sb, name) is not None:
                raise ValueError(
                    f"stationary_bootstrap not_evaluated must have {name} None, "
                    f"got {getattr(sb, name)!r}")
        return

    # status == "evaluated"
    if sb.trade_count <= 0:
        raise ValueError(
            "stationary_bootstrap evaluated requires trade_count > 0, "
            f"got {sb.trade_count}")
    if sb.no_trade_days >= sb.days:
        raise ValueError(
            "stationary_bootstrap evaluated requires no_trade_days < days: "
            f"{sb.no_trade_days} >= {sb.days}")
    _sp3_finite_decimal(sb, "expectancy_bps")
    _dd_observed, dd50, dd90, dd95 = (
        _sp3_finite_decimal(sb, name, non_negative=True)
        for name in _SP3_DD_FIELDS)
    if not dd50 <= dd90 <= dd95:
        raise ValueError(
            "stationary_bootstrap max_drawdown percentiles must satisfy "
            f"p50 <= p90 <= p95, got {dd50}, {dd90}, {dd95}")
    for name in _SP3_RESAMPLE_COUNT_FIELDS:
        v = getattr(sb, name)
        if not _is_plain_int(v) or not 0 <= v <= sb.iterations:
            raise ValueError(
                f"stationary_bootstrap.{name} must be an int in "
                f"0..iterations (not bool), got {v!r}")
    if (sb.profit_factor_undefined_resamples
            + sb.profit_factor_infinite_resamples > sb.iterations):
        raise ValueError(
            "stationary_bootstrap profit_factor_undefined_resamples + "
            "profit_factor_infinite_resamples must not exceed iterations: "
            f"{sb.profit_factor_undefined_resamples} + "
            f"{sb.profit_factor_infinite_resamples} > {sb.iterations}")
    _sp3_check_ci(sb, "expectancy", "expectancy_ci95_low_bps",
                  "expectancy_ci95_high_bps", "expectancy_undefined_resamples",
                  non_negative=False)
    _sp3_check_pf_ci(sb)
    _sp3_check_pf_point(sb)
    for name in _SP3_OPTIONAL_NONNEG_FIELDS:
        if getattr(sb, name) is not None:
            _sp3_finite_decimal(sb, name, non_negative=True)


SP4_VALID_STATUSES = ("evaluated", "not_evaluated")
# evaluated では全て有限 Decimal 必須、not_evaluated では actual 以外は None 必須
_SP4_DERIVED_FIELDS = ("control_mean_bps", "control_median_bps",
                       "excess_vs_mean_bps", "excess_vs_median_bps",
                       "percentile95_bps", "p_hat")
_SP4_EVALUATED_DECIMAL_FIELDS = ("actual_gross_mid_bps",) + _SP4_DERIVED_FIELDS


def _sp4_finite_decimal(d, name: str) -> Decimal:
    v = getattr(d, name)
    if not isinstance(v, Decimal) or not v.is_finite():
        raise ValueError(
            f"sp4_control_excess.{name} must be a finite Decimal, got {v!r}")
    return v


def _validate_sp4_control_excess(d) -> None:
    """SP-4 診断の添付報告を fail-closed で検証する (None は未添付で可)。

    evaluate_g1 と G1Report 直接構築 (__post_init__) の共通経路。検証内容:
      - 型 (Sp4Diagnostic)・status (evaluated / not_evaluated)・role
        (sp4 の ROLE)。
      - 規律定数: required_round_trips が sp4.REQUIRED_ROUND_TRIPS と完全
        一致する int (bool 不可)。
      - 構造: effective_round_trips は非負 int、max_positions は
        sp4.MIN_MAX_POSITIONS 以上の int、max_concurrent_positions は
        0..max_positions の int、iterations_requested / iterations_valid は
        非負 int で valid <= requested (いずれも bool 不可)。
      - 相互整合: max_concurrent_positions <= effective_round_trips、
        effective_round_trips == 0 なら status="evaluated" は不可 (V-1 は
        往復0件で必ず not_evaluated)。
      - status="evaluated": iterations_requested が
        v1_control.DEFAULT_ITERATIONS (M=1,000) と一致、iterations_valid > 0、
        actual / mean / median / 超過2種 / percentile95 / p_hat が有限
        Decimal、excess_vs_mean == actual - mean かつ
        excess_vs_median == actual - median (許容誤差なし)、0 <= p_hat <= 1。
      - status="not_evaluated": iterations_valid == 0、mean / median /
        超過2種 / percentile95 / p_hat は全て None、actual は None か有限
        Decimal。
    notes の中身は検証しない。不正はいずれも固有文言の ValueError とし、
    黙って not_evaluated 扱いにはしない。

    これは規律定数と報告内部の整合の検証にすぎず、報告が当該 OOS と
    同一の実行から計算されたこと (数値が正しいこと) の証明ではない。
    effective_round_trips が 150 未満でもそれ自体で合否を変えない
    (150往復ゲートは oos_sample_size が担う)。合否 (passed /
    has_unevaluated) には接続しない。OOS 指標との照合 (孤立拒否・件数一致)
    は evaluate_g1 側で行う。
    """
    if d is None:
        return
    if not isinstance(d, Sp4Diagnostic):
        raise ValueError(
            "sp4_control_excess must be Sp4Diagnostic or None, "
            f"got {type(d).__name__}")
    if d.status not in SP4_VALID_STATUSES:
        raise ValueError(
            f"sp4_control_excess.status must be one of {SP4_VALID_STATUSES}, "
            f"got {d.status!r}")
    if d.role != SP4_ROLE:
        raise ValueError(
            f"sp4_control_excess.role must be {SP4_ROLE!r}, got {d.role!r}")

    # 規律定数 (status によらず必須)
    if (not _is_plain_int(d.required_round_trips)
            or d.required_round_trips != SP4_REQUIRED_ROUND_TRIPS):
        raise ValueError(
            "sp4_control_excess.required_round_trips must equal the SP-4 "
            f"constant {SP4_REQUIRED_ROUND_TRIPS} as an int (not bool), "
            f"got {d.required_round_trips!r}")

    # 構造整合
    if not _is_plain_int(d.effective_round_trips) or d.effective_round_trips < 0:
        raise ValueError(
            "sp4_control_excess.effective_round_trips must be a non-negative "
            f"int (not bool), got {d.effective_round_trips!r}")
    if not _is_plain_int(d.max_positions) or d.max_positions < SP4_MIN_MAX_POSITIONS:
        raise ValueError(
            "sp4_control_excess.max_positions must be an int >= "
            f"{SP4_MIN_MAX_POSITIONS} (not bool), got {d.max_positions!r}")
    if (not _is_plain_int(d.max_concurrent_positions)
            or not 0 <= d.max_concurrent_positions <= d.max_positions):
        raise ValueError(
            "sp4_control_excess.max_concurrent_positions must be an int in "
            f"0..max_positions ({d.max_positions}) (not bool), "
            f"got {d.max_concurrent_positions!r}")
    for name in ("iterations_requested", "iterations_valid"):
        v = getattr(d, name)
        if not _is_plain_int(v) or v < 0:
            raise ValueError(
                f"sp4_control_excess.{name} must be a non-negative int "
                f"(not bool), got {v!r}")
    if d.iterations_valid > d.iterations_requested:
        raise ValueError(
            "sp4_control_excess.iterations_valid must not exceed "
            f"iterations_requested: {d.iterations_valid} > "
            f"{d.iterations_requested}")
    # 相互整合 (SP-4 レビュー MINOR-1): 同時保有は往復数を超えられず、
    # V-1 は往復0件で必ず not_evaluated になる。
    if d.max_concurrent_positions > d.effective_round_trips:
        raise ValueError(
            "sp4_control_excess.max_concurrent_positions must not exceed "
            f"effective_round_trips: {d.max_concurrent_positions} > "
            f"{d.effective_round_trips}")
    if d.effective_round_trips == 0 and d.status == "evaluated":
        raise ValueError(
            "sp4_control_excess evaluated requires effective_round_trips > 0 "
            "(V-1 control is always not_evaluated with zero round trips)")

    if d.status == "not_evaluated":
        if d.iterations_valid != 0:
            raise ValueError(
                "sp4_control_excess not_evaluated requires iterations_valid == 0, "
                f"got {d.iterations_valid}")
        for name in _SP4_DERIVED_FIELDS:
            if getattr(d, name) is not None:
                raise ValueError(
                    f"sp4_control_excess not_evaluated must have {name} None, "
                    f"got {getattr(d, name)!r}")
        if d.actual_gross_mid_bps is not None:
            _sp4_finite_decimal(d, "actual_gross_mid_bps")
        return

    # status == "evaluated"
    if d.iterations_requested != V1_DEFAULT_ITERATIONS:
        raise ValueError(
            "sp4_control_excess evaluated requires iterations_requested == "
            f"v1_control.DEFAULT_ITERATIONS ({V1_DEFAULT_ITERATIONS}), "
            f"got {d.iterations_requested}")
    if d.iterations_valid == 0:
        raise ValueError(
            "sp4_control_excess evaluated requires iterations_valid > 0")
    vals = {name: _sp4_finite_decimal(d, name)
            for name in _SP4_EVALUATED_DECIMAL_FIELDS}
    actual = vals["actual_gross_mid_bps"]
    for excess_name, base_name in (("excess_vs_mean_bps", "control_mean_bps"),
                                   ("excess_vs_median_bps", "control_median_bps")):
        expected = actual - vals[base_name]
        if vals[excess_name] != expected:
            raise ValueError(
                f"sp4_control_excess.{excess_name} must equal "
                f"actual_gross_mid_bps - {base_name}: "
                f"{vals[excess_name]} != {expected}")
    if not Decimal(0) <= vals["p_hat"] <= Decimal(1):
        raise ValueError(
            f"sp4_control_excess.p_hat must be in [0, 1], got {vals['p_hat']}")


@dataclass(frozen=True)
class G1Report:
    checks: tuple[G1Check, ...]
    oos_open_index_total: int | None = None
    oos_open_index_family: int | None = None
    trial_summary: Mapping | None = None   # K-1 試行台帳の集計 (None なら出力しない)
    # EIN-4: SP-2評価記録は三つ組なしでは作れない。既定値を持たせず、
    # evaluate_g1 を介さない直接構築でも省略を TypeError で拒否する。
    evaluation_digests: EvaluationDigests = field(kw_only=True)
    # SP-3: 定常ブートストラップ診断の併記 (診断専用・合否に非接続)。
    # None は未添付で、has_unevaluated_diagnostics を True にする。
    stationary_bootstrap: StationaryBootstrapReport | None = field(
        default=None, kw_only=True)
    # SP-4: 対照超過診断の併記 (診断専用・合否に非接続)。
    # None は未添付で、has_unevaluated_diagnostics を True にする。
    sp4_control_excess: Sp4Diagnostic | None = field(
        default=None, kw_only=True)

    def __post_init__(self) -> None:
        if not isinstance(self.evaluation_digests, EvaluationDigests):
            raise ValueError("evaluation_digests must be EvaluationDigests")
        # 直接構築でも型・status・role・規律定数・内部整合の不正は拒否する
        # (OOS 照合は evaluate_g1)。
        _validate_stationary_bootstrap(self.stationary_bootstrap)
        _validate_sp4_control_excess(self.sp4_control_excess)

    @property
    def passed(self) -> bool:
        # 必須 gate 7項目が重複・余分なく揃い全て合格のときだけ合格とする
        # (空・欠落・診断への付け替え・任意 gate の直接構築は fail-closed)。
        # diagnostic 項目はレポートに残すが合否には接続しない (SP-2)。
        gates = [c for c in self.checks if c.kind == "gate"]
        return (len(gates) == len(REQUIRED_G1_GATE_NAMES)
                and {c.name for c in gates} == set(REQUIRED_G1_GATE_NAMES)
                and all(c.passed is True for c in gates))

    @property
    def has_unevaluated(self) -> bool:
        return any(c.passed is None for c in self.checks if c.kind == "gate")

    @property
    def has_unevaluated_diagnostics(self) -> bool:
        # SP-3 / SP-4 診断の未添付・未評価も可視化する (合否 passed には影響しない)。
        if any(c.passed is None for c in self.checks if c.kind == "diagnostic"):
            return True
        sb = self.stationary_bootstrap
        if sb is None or sb.status != "evaluated":
            return True
        sp4 = self.sp4_control_excess
        return sp4 is None or sp4.status != "evaluated"

    def to_dict(self) -> dict:
        d = {
            "passed": self.passed,
            "has_unevaluated": self.has_unevaluated,
            "has_unevaluated_diagnostics": self.has_unevaluated_diagnostics,
            "oos_open_index_total": self.oos_open_index_total,
            "oos_open_index_family": self.oos_open_index_family,
            "checks": [
                {"name": c.name, "passed": c.passed, "value": c.value,
                 "threshold": c.threshold, "note": c.note, "kind": c.kind}
                for c in self.checks],
        }
        d["evaluation_digests"] = self.evaluation_digests.record_fields()
        # SP-3 は常時出力する。未添付は数値を捏造せず not_evaluated だけを示す。
        if self.stationary_bootstrap is not None:
            d["stationary_bootstrap"] = self.stationary_bootstrap.to_dict()
        else:
            d["stationary_bootstrap"] = {"status": "not_evaluated",
                                         "role": SP3_ROLE}
        # SP-4 も常時出力する。未添付は数値を捏造せず not_evaluated だけを示す。
        if self.sp4_control_excess is not None:
            d["sp4_control_excess"] = self.sp4_control_excess.to_dict()
        else:
            d["sp4_control_excess"] = {"status": "not_evaluated",
                                       "role": SP4_ROLE}
        if self.trial_summary is not None:
            ts = self.trial_summary
            d["trial_summary"] = {
                "n_is": ts["n_is"], "n_f": dict(ts["n_f"]), "k_oos": ts["k_oos"],
                "var_sr_is": ts.get("var_sr_is"), "dsr_status": ts["dsr_status"],
                "dsr": ts.get("dsr")}
        return d


def _pf_ok(pf: Decimal | None, threshold: Decimal) -> bool:
    return pf is not None and pf >= threshold


def _evaluate_sensitivity_pm20(
    sensitivity: Sequence[tuple[OrbParams, LayerMetrics]] | None,
    *,
    sensitivity_base: OrbParams | None,
    name: str,
    scope_label: str,
    kind: str,
    empty_passed: bool | None,
    min_pf: Decimal = Decimal("1.10"),
    theta_base: Decimal | None = None,
) -> G1Check:
    # SP-16 P2: theta_base 付きは入力の中身によらず先に θ を検証する
    # (不正・退化は ValueError を伝播。None は従来経路で一切変わらない)。
    if theta_base is not None:
        natr_theta_levels(theta_base)
    threshold = f"all variants: net>0 and PF>={min_pf} ({scope_label})"
    if sensitivity is None or len(sensitivity) == 0:
        # 空リストを「全件合格」と誤認しない (BLOCKER-1)。
        return G1Check(
            name, empty_passed, "n/a", threshold,
            note="sensitivity not evaluated (empty or None)", kind=kind)
    if theta_base is not None:
        return _evaluate_natr_sensitivity_entries(
            sensitivity, sensitivity_base=sensitivity_base,
            theta_base=theta_base, name=name, threshold=threshold,
            kind=kind, min_pf=min_pf)
    bad =[(str(p), m.net_profit, m.profit_factor) for p, m in sensitivity
           if not (m.net_profit > 0 and _pf_ok(m.profit_factor, min_pf))]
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
    return G1Check(
        name, passed_sens,
        f"{len(sensitivity)} variants, failing={len(bad)}",
        threshold, note=note, kind=kind)


def _is_natr_variant_key(key) -> bool:
    """theta_base 付き感度のキー (OrbParams, 有限 Decimal θ) か。"""
    return (isinstance(key, tuple) and len(key) == 2
            and isinstance(key[0], OrbParams)
            and isinstance(key[1], Decimal) and not isinstance(key[1], bool)
            and key[1].is_finite())


def _evaluate_natr_sensitivity_entries(
    sensitivity,
    *,
    sensitivity_base: OrbParams | None,
    theta_base: Decimal,
    name: str,
    threshold: str,
    kind: str,
    min_pf: Decimal,
) -> G1Check:
    """theta_base 付き (SP-16 P2) のエントリ判定。sensitivity は非空・θ 検証済み。

    エントリは ((OrbParams, Decimal θ), LayerMetrics)。形式違い (素の
    OrbParams キー・θ が Decimal でない/非有限・指標が LayerMetrics でない・
    2要素でない) は例外にせず passed=False＋note。網羅は
    natr_sensitivity_variants(sensitivity_base, theta_base) との集合一致
    かつ件数一致 (欠落・重複・余分・θ 取り違えは passed=False)。
    """
    malformed = 0
    valid: list[tuple[tuple[OrbParams, Decimal], LayerMetrics]] = []
    for item in sensitivity:
        try:
            key, m = item
        except (TypeError, ValueError):
            malformed += 1
            continue
        if not _is_natr_variant_key(key) or not isinstance(m, LayerMetrics):
            malformed += 1
            continue
        valid.append((key, m))
    bad = [(f"({p}, theta={theta})", m.net_profit, m.profit_factor)
           for (p, theta), m in valid
           if not (m.net_profit > 0 and _pf_ok(m.profit_factor, min_pf))]
    notes: list[str] = []
    if bad:
        notes.append("failing: " + "; ".join(str(b) for b in bad[:5]))
    passed_sens = not bad
    if malformed:
        passed_sens = False
        notes.append(
            f"malformed entries: {malformed} (each entry must be "
            "((OrbParams, Decimal theta), LayerMetrics) when theta_base is given)")
    if sensitivity_base is None:
        # 網羅性検証の基準なしに感度合格は出さない (fix-review MAJOR-1 と同じ)。
        passed_sens = False
        notes.append("sensitivity_base is required to verify variant coverage")
    else:
        expected = set(natr_sensitivity_variants(sensitivity_base, theta_base))
        provided = {k for k, _ in valid}
        # 集合一致だけでは重複エントリを見落とすため件数も照合する。
        if (malformed or provided != expected
                or len(sensitivity) != len(expected)):
            passed_sens = False
            notes.append(
                f"variant set mismatch: expected {len(expected)} "
                f"(ORB x theta_atr levels), got {len(sensitivity)} entries / "
                f"{len(provided)} unique valid (missing/dup/extra/theta "
                "mismatch present)")
    return G1Check(
        name, passed_sens,
        f"{len(sensitivity)} variants, failing={len(bad)}",
        threshold, note=" ".join(notes), kind=kind)


def evaluate_stage2_sensitivity(
    sensitivity: Sequence[tuple[OrbParams, LayerMetrics]] | None,
    *,
    sensitivity_base: OrbParams | None,
    theta_base: Decimal | None = None,
) -> G1Check:
    """Stage2 (IS全域) 用のパラメータ±20%感度ハードゲート純粋判定関数 (SP-2)。

    sensitivity_base の全27近傍が過不足・重複なく揃い、全パターンで
    net>0 かつ PF>=1.10 (検証規律定数・引数で緩められない) を満たすときのみ passed=True を返す。
    未入力 (None/空) もハードゲートとして fail-closed (passed=False) に倒す。

    SP-16 P2: キーワード専用 theta_base (NATR14 候補の θ_atr 中心) を与えた
    場合は、ORB 27近傍 × θ 3水準 (natr_sensitivity_variants) の全組合せを
    網羅対象とし、エントリは ((OrbParams, Decimal θ), LayerMetrics) とする。
    θ の不正・退化は sensitivity の内容によらず ValueError。形式違い・欠落・
    重複・余分・θ 取り違えは passed=False (例外にしない)。名前・kind・閾値は
    不変。theta_base=None は従来挙動と完全に同一。
    """
    return _evaluate_sensitivity_pm20(
        sensitivity,
        sensitivity_base=sensitivity_base,
        name="stage2_parameter_sensitivity_pm20",
        scope_label="on IS",
        kind="gate",
        empty_passed=False,
        theta_base=theta_base,
    )


def evaluate_g1(*, capital_c2: Decimal,
                oos: LayerMetrics | None,
                oos_cost2x: LayerMetrics | None,
                sensitivity: Sequence[tuple[OrbParams, LayerMetrics]] | None,
                oos_open_index_total: int | None = None,
                oos_open_index_family: int | None = None,
                oos_open_record: Mapping | None = None,
                sensitivity_base: OrbParams | None = None,
                trial_summary: Mapping | None = None,
                dataset_digest: str,
                aux_dataset_digest: str,
                rolls_digest: str,
                evaluator_hash: str | None = None,
                rule_spec_hash: str | None = None,
                candidate_id: str | None = None,
                stationary_bootstrap: StationaryBootstrapReport | None = None,
                sp4_control_excess: Sp4Diagnostic | None = None,
                ) -> G1Report:
    """G1チェックリストの数値項目を判定する。未入力の項目は未評価にする。

    SP-2 により合否ゲート (kind='gate': 前提 oos_open_recorded + 定量6項目) と
    診断項目 (kind='diagnostic': トリム・銘柄集中・OOS ±20%感度) に分離。
    診断項目はレポートへ常時出力するが G1Report.passed / has_unevaluated には接続しない。

    OOS 指標 (診断である OOS 感度を含む) が渡された場合は、金庫が返した
    開封記録そのもの (``oos_open_record``) が必須である。開封番号は記録
    から取り、評価記録の digest 三つ組・明示された開封番号が記録と
    食い違えば ValueError で拒否する。記録なし (番号だけ)・上限超過は
    oos_open_recorded チェックで不合格にする (BLOCKER-2／EIN-4)。
    ただし Mapping の形と整合を見るだけで、金庫ファイルを再読して
    記録の実在まで証明するものではない。

    EIN-5①: ``oos_open_record`` を渡す場合は評価対象の試行キー
    ``evaluator_hash``／``rule_spec_hash`` の明示が必須で、``candidate_id``
    (省略時 None) と合わせて3欄とも記録と完全一致しなければ、どの欄かを
    示して ValueError で拒否する (candidate_id は None 同士のみ一致、
    None 対文字列は不一致)。試行キー欄を持たない旧形式記録も拒否する。
    これは他候補の正規の開封記録を取り違えて流用する事故を防ぐもので、
    同じく Mapping の整合を見るだけであり、試行キーを揃えて手作りした
    Mapping 自体を防げるとは主張しない。試行キー引数は記録の有無に
    関わらず、None 以外の不正な型・文字列を ValueError で拒否する。

    trial_summary (K-1) は trial_ledger.g1_trial_summary() の出力を想定し、
    n_is / n_f / k_oos / dsr_status を必須キーとしてレポートへ添付する
    (判定には影響しない)。必須キー欠落・型不正は ValueError。

    SP-3: ``stationary_bootstrap`` は OOS 日次系列の定常ブートストラップ
    診断 (StationaryBootstrapReport) を診断としてレポートへ併記する。
    合否 (passed / has_unevaluated) には一切接続せず、閾値も G1Check も
    作らない。未添付・status!="evaluated" は has_unevaluated_diagnostics を
    True にする (欠落の可視化のみ)。次を ValueError で拒否する:
    StationaryBootstrapReport 以外 (None は未添付)、oos=None なのに添付
    (孤立した OOS 診断)、trade_count と oos.round_trips の不一致、不正な
    status / role、規律定数 (iterations / mean_block_length / seed) の
    既定値との不一致、報告内部の不整合 (詳細は _validate_stationary_bootstrap)。
    件数一致・内部整合は別実行の診断の取り違えや改変を防ぐための最低限の
    照合であり、同一実行から計算された診断であることの証明ではない。
    添付には oos が必須なので、開封記録なしで添付しても既存の
    oos_open_recorded ゲートが不合格になる (開封規律の抜け道にならない)。

    SP-4: ``sp4_control_excess`` は V-1 対照 (M=1,000) に対する対照超過
    診断と有効往復数監査 (Sp4Diagnostic) を診断としてレポートへ併記する。
    合否 (passed / has_unevaluated) には一切接続せず、閾値も G1Check も
    作らない。effective_round_trips が 150 未満でもそれ自体で合否を変えない
    (150往復ゲートは既存 oos_sample_size が担う)。未添付・
    status!="evaluated" は has_unevaluated_diagnostics を True にする。
    次を ValueError で拒否する: Sp4Diagnostic 以外 (None は未添付)、
    oos=None なのに添付 (孤立した OOS 診断)、effective_round_trips と
    oos.round_trips の不一致、不正な status / role、規律定数
    (required_round_trips / M=1,000 / max_positions 下限) との不一致、
    報告内部の不整合 (詳細は _validate_sp4_control_excess)。
    件数一致は別実行の診断の取り違えを防ぐための最低限の照合であり、
    同一実行から計算された診断であることの証明ではない。添付には oos が
    必須なので、開封記録なしで添付しても既存の oos_open_recorded ゲートが
    不合格になる。evaluate_g1 は SP-4 を計算しない。SP-4 の計算
    (compute_sp4_diagnostic) を呼ぶ実OOSランナー経路は
    open_and_run_oos_full_with_diagnostics のみ実装済み (OOS 窓1回分)。
    全層通算 (PLAN 名目「24ヶ月」) の区間推定は合格候補の事後診断
    run_full_span_posthoc_diagnostic が担い、evaluate_g1 / G1Report には
    接続しない (本関数はそれを呼ばず、結果も受け取らない)。
    """
    # EIN-4: 三つ組は必須引数 (省略は TypeError)。None・短縮・大文字等の
    # 不正 sha256 は EvaluationDigests が fail-closed で拒否する。
    evaluation_digests = EvaluationDigests(
        dataset_digest=dataset_digest,
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)
    # EIN-5①: 試行キー引数は記録の有無に関わらず、渡された値の型・文字列
    # 条件を検証する (None は「未指定」として通し、必須性は記録ありの時だけ)。
    for name, value in (("evaluator_hash", evaluator_hash),
                        ("rule_spec_hash", rule_spec_hash),
                        ("candidate_id", candidate_id)):
        _check_trial_identity_value(value, name, allow_none=True)
    if oos_open_record is not None:
        if not isinstance(oos_open_record, Mapping):
            raise ValueError("oos_open_record must be a Mapping")
        if evaluator_hash is None or rule_spec_hash is None:
            raise ValueError(
                "evaluator_hash and rule_spec_hash must be given explicitly "
                "with oos_open_record (trial identity check)")
        required = ("kind", "strategy_family", "open_index_total",
                    "open_index_family", "opened_at") + _TRIAL_IDENTITY_FIELDS
        missing = [name for name in required if name not in oos_open_record]
        missing_identity = [n for n in _TRIAL_IDENTITY_FIELDS if n in missing]
        if missing_identity:
            raise ValueError(
                "oos_open_record lacks trial identity fields (legacy vault "
                f"record format, trial cannot be identified): {missing_identity}")
        if missing:
            raise ValueError(
                f"oos_open_record is missing required fields: {missing}")
        if oos_open_record["kind"] != "oos_unseal":
            raise ValueError("oos_open_record kind must be 'oos_unseal'")
        for name in ("strategy_family", "opened_at"):
            value = oos_open_record[name]
            if (not isinstance(value, str) or not value
                    or value != value.strip()):
                raise ValueError(
                    f"oos_open_record {name} must be a non-empty string "
                    "without surrounding whitespace")
        for name in _TRIAL_IDENTITY_FIELDS:
            _check_trial_identity_value(
                oos_open_record[name], name,
                allow_none=(name == "candidate_id"),
                source="oos_open_record ")
        if digests_from_record(oos_open_record) != evaluation_digests:
            raise ValueError(
                "evaluation digests do not match oos_open_record")
        # 他候補の開封記録の取り違え流用を、欄ごとの固有文言で拒否する。
        for name, explicit in (("evaluator_hash", evaluator_hash),
                               ("rule_spec_hash", rule_spec_hash),
                               ("candidate_id", candidate_id)):
            if oos_open_record[name] != explicit:
                raise ValueError(
                    f"trial identity mismatch: {name} does not match "
                    "oos_open_record")
        for name, explicit, recorded in (
                ("oos_open_index_total", oos_open_index_total,
                 oos_open_record["open_index_total"]),
                ("oos_open_index_family", oos_open_index_family,
                 oos_open_record["open_index_family"])):
            if explicit is not None and (
                    type(explicit) is not type(recorded)
                    or explicit != recorded):
                raise ValueError(f"{name} does not match oos_open_record")
        oos_open_index_total = oos_open_record["open_index_total"]
        oos_open_index_family = oos_open_record["open_index_family"]
    if trial_summary is not None:
        if not isinstance(trial_summary, Mapping):
            raise ValueError("trial_summary must be a Mapping")
        missing = [k for k in ("n_is", "n_f", "k_oos", "dsr_status")
                   if k not in trial_summary]
        if missing:
            raise ValueError(f"trial_summary missing keys: {missing}")
        for k in ("n_is", "k_oos"):
            v = trial_summary[k]
            if isinstance(v, bool) or not isinstance(v, int) or v < 0:
                raise ValueError(f"trial_summary[{k!r}] must be a non-negative int")
        if not isinstance(trial_summary["n_f"], Mapping):
            raise ValueError("trial_summary['n_f'] must be a Mapping")
        if not isinstance(trial_summary["dsr_status"], str):
            raise ValueError("trial_summary['dsr_status'] must be a string")
        trial_summary = dict(trial_summary)
    if not capital_c2.is_finite() or capital_c2 <= 0:
        raise ValueError("capital_c2 must be positive and finite")
    # SP-3: 診断の型・status・role・規律定数・内部整合を検証し、OOS 指標
    # との対応を照合する (trade_count の型不正は共通検証が先に拒否する)。
    _validate_stationary_bootstrap(stationary_bootstrap)
    if stationary_bootstrap is not None:
        if oos is None:
            raise ValueError(
                "stationary_bootstrap requires oos metrics "
                "(orphan OOS diagnostic rejected)")
        tc = stationary_bootstrap.trade_count
        if (isinstance(tc, bool) or not isinstance(tc, int)
                or tc != oos.round_trips):
            # 件数一致は取り違え防止の最低限の照合で、同一実行の証明ではない。
            raise ValueError(
                "stationary_bootstrap.trade_count does not match "
                f"oos.round_trips: {tc!r} != {oos.round_trips!r}")
    # SP-4: 同じ作法で共通検証 → OOS 指標との対応照合
    # (effective_round_trips の型不正は共通検証が先に拒否する)。
    _validate_sp4_control_excess(sp4_control_excess)
    if sp4_control_excess is not None:
        if oos is None:
            raise ValueError(
                "sp4_control_excess requires oos metrics "
                "(orphan OOS diagnostic rejected)")
        ert = sp4_control_excess.effective_round_trips
        if ert != oos.round_trips:
            # 件数一致は取り違え防止の最低限の照合で、同一実行の証明ではない。
            raise ValueError(
                "sp4_control_excess.effective_round_trips does not match "
                f"oos.round_trips: {ert!r} != {oos.round_trips!r}")
    checks: list[G1Check] = []

    def add(name: str, passed: bool | None, value: str, threshold: str,
            note: str = "", *, kind: str = "gate"):
        checks.append(G1Check(name, passed, value, threshold, note, kind=kind))

    # OOS 本体だけでなく派生指標 (コスト2倍・OOS感度診断) が渡された場合も台帳記録を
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

        open_ok = (oos_open_record is not None
                   and _valid_index(oos_open_index_total, OOS_OPEN_TOTAL_LIMIT)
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
        add("oos_ex_top3_days", None, "n/a", "ex-top3-days>0", "OOS not evaluated")
        add("oos_ambiguous_ratio", None, "n/a", "0<=ratio<=15%", "OOS not evaluated")
        add("oos_trimmed_profit", None, "n/a", "trimmed>0", "OOS not evaluated",
            kind="diagnostic")
        add("oos_symbol_concentration", None, "n/a", "0<top symbol<=30%",
            "OOS not evaluated", kind="diagnostic")
    else:
        add("oos_sample_size", oos.round_trips >= 150, str(oos.round_trips),
            ">=150 round trips")
        add("oos_profitability",
            oos.net_profit > 0 and _pf_ok(oos.profit_factor, Decimal("1.25")),
            f"net={oos.net_profit}, PF={oos.profit_factor}", "net>0 and PF>=1.25")
        add("oos_drawdown",
            Decimal("0") <= oos.max_drawdown < capital_c2 * Decimal("0.08"),
            f"maxDD={oos.max_drawdown}", "0 <= maxDD < 8% of C2")
        add("oos_ex_top3_days",
            oos.net_excluding_top3_days > 0,
            f"ex_top3={oos.net_excluding_top3_days}", "ex-top3-days>0")
        add("oos_ambiguous_ratio",
            Decimal("0") <= oos.ambiguous_ratio <= Decimal("0.15"),
            str(oos.ambiguous_ratio), "0<=ratio<=15%")
        add("oos_trimmed_profit",
            oos.trimmed_net_profit > 0,
            f"trimmed={oos.trimmed_net_profit}", "trimmed>0",
            kind="diagnostic")
        contrib_ok = (oos.top_symbol_contribution is not None
                      and Decimal("0") < oos.top_symbol_contribution <= Decimal("0.30"))
        add("oos_symbol_concentration",
            contrib_ok,
            f"top_symbol={oos.top_symbol_contribution}, "
            f"top_symbol_gp={oos.top_symbol_gross_profit_contribution}, "
            f"symbol_net_hhi={oos.symbol_net_hhi}",
            "0<top symbol<=30%",
            kind="diagnostic")

    if oos_cost2x is None:
        add("oos_cost2x_resistance", None, "n/a", "net>0 and PF>=1.10",
            "cost-2x OOS not evaluated")
    else:
        add("oos_cost2x_resistance",
            oos_cost2x.net_profit > 0 and _pf_ok(oos_cost2x.profit_factor, Decimal("1.10")),
            f"net={oos_cost2x.net_profit}, PF={oos_cost2x.profit_factor}",
            "net>0 and PF>=1.10")

    checks.append(_evaluate_sensitivity_pm20(
        sensitivity,
        sensitivity_base=sensitivity_base,
        name="parameter_sensitivity_pm20",
        scope_label="on OOS",
        kind="diagnostic",
        empty_passed=None,
    ))

    return G1Report(checks=tuple(checks), oos_open_index_total=oos_open_index_total,
                    oos_open_index_family=oos_open_index_family,
                    trial_summary=trial_summary,
                    evaluation_digests=evaluation_digests,
                    stationary_bootstrap=stationary_bootstrap,
                    sp4_control_excess=sp4_control_excess)


# ---------------------------------------------------------------- 全期間事後診断 (SP-4残件裁定2)

FULL_SPAN_POSTHOC_ROLE = "diagnostic_only"
FULL_SPAN_POSTHOC_SCOPE = "all_layers_posthoc"
FULL_SPAN_POSTHOC_NOTES: tuple[str, ...] = (
    "diagnostic_only: 合否・候補選択・ブラックリストに接続しない。"
    "再選抜 (候補・パラメータの選び直し) には使わない",
    "PLAN の「24ヶ月」は設計上の名目 (分足2年=12+6+6) であり、実際の暦月数は"
    "calendar_months_total / _train / _validation / _oos の併記値である",
    "端の月が部分月でも1暦月と数える (split_layers と同じ規約)",
    "全層を資金通しで1回リプレイした結果であり、層ごとに回したリプレイとは"
    "境界での繰越 (資金・連敗等) が異なるため、bootstrap.trade_count を"
    "G1 の oos.round_trips 等と照合しない",
    "同じ候補・同じパラメータでの事後再計算であり、開封・金庫/試行台帳への"
    "書込み・試行計上はしない",
)
_FULL_SPAN_STATUSES = ("evaluated", "not_evaluated")


@dataclass(frozen=True)
class FullSpanPosthocReport:
    """G1 合格候補の全層通算・事後診断 (診断専用・合否非接続)。

    トレード明細・日別明細・OOS 層だけの内訳・ReplayResult は持たない。
    合否・判定フィールド (pass / verdict 等) も持たない。
    """
    role: str
    scope: str
    status: str
    first_date: date
    last_date: date
    calendar_months_total: int
    calendar_months_train: int
    calendar_months_validation: int
    calendar_months_oos: int
    trading_days: int
    evaluator_hash: str
    rule_spec_hash: str
    candidate_id: str | None
    bootstrap: StationaryBootstrapReport
    notes: tuple[str, ...]

    def __post_init__(self) -> None:
        if self.role != FULL_SPAN_POSTHOC_ROLE:
            raise ValueError(
                f"role must be {FULL_SPAN_POSTHOC_ROLE!r}, got {self.role!r}")
        if self.scope != FULL_SPAN_POSTHOC_SCOPE:
            raise ValueError(
                f"scope must be {FULL_SPAN_POSTHOC_SCOPE!r}, got {self.scope!r}")
        if self.status not in _FULL_SPAN_STATUSES:
            raise ValueError(f"status must be one of {_FULL_SPAN_STATUSES}, "
                             f"got {self.status!r}")
        if not isinstance(self.bootstrap, StationaryBootstrapReport):
            raise ValueError("bootstrap must be StationaryBootstrapReport")
        if self.bootstrap.status != self.status:
            raise ValueError("status must equal bootstrap.status")


def run_full_span_posthoc_diagnostic(
        report: G1Report, oos_open_record: Mapping, vault: OosVault,
        all_days: Sequence[DayInput], *,
        expected_oos_days: Sequence[date],
        orb_params: OrbParams,
        cost_cfg: CostConfig,
        math_cfg: G1MathConfig,
        locked: LockedSizingParams,
        engine_cfg=None,
        evaluator_hash: str,
        rule_spec_hash: str,
        candidate_id: str | None = None,
) -> FullSpanPosthocReport:
    """G1 合格候補について、全層を通した区間の SP-3 区間推定を事後診断として返す。

    SP-4残件技術裁定 (2026-12-17) 裁定2の最小仕様。対象は split_layers の
    全層 (IS-Train + IS-Validation + Locked OOS) を通した区間で、ちょうど
    24暦月は要求しない (PLAN の「24ヶ月」は名目。実暦月数を層別に併記)。

    事前検証 (すべてリプレイ前。不正は ValueError でリプレイも計算もしない):
      - 合格候補に限る: report が G1Report、report.passed is True、
        report.has_unevaluated is False。
      - 候補の取り違え防止: oos_open_record が Mapping で kind=="oos_unseal"、
        試行キー3欄 (evaluator_hash / rule_spec_hash / candidate_id) が明示
        引数と完全一致 (candidate_id は None 同士のみ一致)、
        digests_from_record(record) == report.evaluation_digests、開封番号
        open_index_total / open_index_family が report.oos_open_index_total /
        oos_open_index_family と型込みで一致。
      - 実在の確認: vault._records() で金庫を読み直し、記録と完全一致する
        行があること (JSON 正規形で比較し True と 1 等の型違いも区別)。
        _open_oos_record は呼ばず、金庫にも試行台帳にも書き込まない。
      - 窓の確認: all_days は非空・全要素 DayInput・trading_date は date
        (datetime 不可) で重複なしの厳密昇順。split_layers を内部で計算し
        直し、その Locked OOS 層が expected_oos_days と順序込みで完全一致。
      - 資本: math_cfg.capital_c2 が有限正の Decimal。
      - 通常コスト: cost_cfg.cost_multiplier == 1 (コスト2倍設定の誤渡し防止)。

    実行: all_days 全体に通常コストのリプレイを _run_layer_result で1回だけ
    (資金は全層通し) 実行し、compute_stationary_bootstrap(全層の営業日列,
    result.trades, capital) を位置引数3つ・キーワードなし (規律定数
    iterations / seed / mean_block_length は既定値のまま) で呼ぶ。
    コスト2倍・感度・V-1・SP-4 は実行せず、パラメータを変えて回す経路も
    持たない (再選抜を防ぐ担保)。

    戻り値 FullSpanPosthocReport は集計診断だけを持ち、トレード明細・
    日別明細・OOS だけの内訳・ReplayResult は返さない。status は
    bootstrap.status (トレード0件なら not_evaluated)。evaluate_g1 /
    G1Report には接続しない (フィールド追加なし、has_unevaluated_diagnostics
    も不変)。

    証明しないこと: G1Report は直接構築で合格を手作りでき、開封記録も
    Mapping の整合と金庫行の一致しか見ないので捏造は完全には防げない。
    実行パラメータ (orb_params 等) が合格時と同じこと (rule_spec_hash の
    再計算) は検証しない。複数候補の結果を見比べて選ぶことは運用規律に
    依存する。書込みをしないため一度しか実行できない強制もない (決定論的
    計算なので繰り返しても得はない)。
    """
    # --- 合格候補に限る
    if not isinstance(report, G1Report):
        raise ValueError("report must be G1Report")
    if report.passed is not True:
        raise ValueError(
            "full-span posthoc diagnostic requires a passed G1Report "
            "(report.passed is not True)")
    if report.has_unevaluated is not False:
        raise ValueError(
            "full-span posthoc diagnostic requires no unevaluated G1 gates "
            "(report.has_unevaluated is not False)")
    # --- 候補の取り違え防止
    _check_trial_identity_value(evaluator_hash, "evaluator_hash",
                                allow_none=False)
    _check_trial_identity_value(rule_spec_hash, "rule_spec_hash",
                                allow_none=False)
    _check_trial_identity_value(candidate_id, "candidate_id", allow_none=True)
    if not isinstance(oos_open_record, Mapping):
        raise ValueError("oos_open_record must be a Mapping")
    required = ("kind", "open_index_total", "open_index_family") \
        + _TRIAL_IDENTITY_FIELDS
    missing = [name for name in required if name not in oos_open_record]
    if missing:
        raise ValueError(
            f"oos_open_record is missing required fields: {missing}")
    if oos_open_record["kind"] != "oos_unseal":
        raise ValueError("oos_open_record kind must be 'oos_unseal'")
    for name, explicit in (("evaluator_hash", evaluator_hash),
                           ("rule_spec_hash", rule_spec_hash),
                           ("candidate_id", candidate_id)):
        if oos_open_record[name] != explicit:
            raise ValueError(
                f"trial identity mismatch: {name} does not match "
                "oos_open_record")
    if digests_from_record(oos_open_record) != report.evaluation_digests:
        raise ValueError(
            "report.evaluation_digests do not match oos_open_record")
    for name, from_report, recorded in (
            ("oos_open_index_total", report.oos_open_index_total,
             oos_open_record["open_index_total"]),
            ("oos_open_index_family", report.oos_open_index_family,
             oos_open_record["open_index_family"])):
        if (not _is_plain_int(from_report) or not _is_plain_int(recorded)
                or from_report != recorded):
            raise ValueError(f"report.{name} does not match oos_open_record")
    # --- 実在の確認 (読み取りのみ。書込み・開封はしない)
    if not isinstance(vault, OosVault):
        raise ValueError("vault must be OosVault")
    try:
        wanted = json.dumps(dict(oos_open_record), ensure_ascii=False,
                            sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise ValueError(
            "oos_open_record must be JSON-serializable like a vault row") from exc
    if not any(json.dumps(r, ensure_ascii=False, sort_keys=True) == wanted
               for r in vault._records()):
        raise ValueError(
            "oos_open_record does not exactly match any row in the OOS vault")
    # --- 窓の確認
    if all_days is None or isinstance(all_days, (str, bytes)):
        raise ValueError("all_days must be a sequence of DayInput")
    days = list(all_days)
    if not days:
        raise ValueError("all_days must not be empty")
    for d in days:
        if not isinstance(d, DayInput):
            raise ValueError(
                f"all_days must contain DayInput, got {type(d).__name__}")
        td = d.trading_date
        if not isinstance(td, date) or isinstance(td, datetime):
            raise ValueError(
                f"all_days trading_date must be date (not datetime), got {td!r}")
    dates = tuple(d.trading_date for d in days)
    for a, b in zip(dates, dates[1:]):
        if not a < b:
            raise ValueError(
                "all_days trading_date must be strictly ascending without "
                f"duplicates: {a} !< {b}")
    layers = split_layers(dates)
    _check_expected_oos_window(filter_days(days, layers[LAYER_OOS]),
                               expected_oos_days)
    # --- 資本・通常コスト
    capital = math_cfg.capital_c2
    if not isinstance(capital, Decimal) or not capital.is_finite() or capital <= 0:
        raise ValueError(
            "math_cfg.capital_c2 must be a finite positive Decimal for SP-3, "
            f"got {capital!r}")
    if cost_cfg.cost_multiplier != Decimal("1"):
        raise ValueError(
            "cost_cfg.cost_multiplier must be 1 (normal cost only), "
            f"got {cost_cfg.cost_multiplier}")
    months = {name: len({_month_key(d) for d in layer})
              for name, layer in layers.items()}
    # --- 実行: 通常コストのリプレイ1回 (資金は全層通し) → SP-3 既定値
    result = _run_layer_result(days, orb_params=orb_params, cost_cfg=cost_cfg,
                               math_cfg=math_cfg, locked=locked,
                               engine_cfg=engine_cfg)
    bootstrap = compute_stationary_bootstrap(dates, result.trades, capital)
    return FullSpanPosthocReport(
        role=FULL_SPAN_POSTHOC_ROLE,
        scope=FULL_SPAN_POSTHOC_SCOPE,
        status=bootstrap.status,
        first_date=dates[0],
        last_date=dates[-1],
        calendar_months_total=sum(months.values()),
        calendar_months_train=months[LAYER_TRAIN],
        calendar_months_validation=months[LAYER_VALIDATION],
        calendar_months_oos=months[LAYER_OOS],
        trading_days=len(dates),
        evaluator_hash=evaluator_hash,
        rule_spec_hash=rule_spec_hash,
        candidate_id=candidate_id,
        bootstrap=bootstrap,
        notes=FULL_SPAN_POSTHOC_NOTES,
    )
