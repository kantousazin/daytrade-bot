"""TS-1: MFE/MAE・時間帯限界寄与診断 (D1〜D6) の仕様事前登録と非ゲート統制。

規約 (出典 ~/workspace/daytrade-bot-improve/2026-12-08-timestop.md §2-(b)・§3
TS-01、agy Carbon High 判定で確定):
  - D1〜D6 は合否ゲート (Stage1 粗利幅ふるい・Stage2 通常/コスト2倍・感度・
    V-1 対照ゲート) から完全に切り離した診断専用項目として事前登録する。
    本モジュールの診断定義は閾値を一切持たず、ゲート判定関数への入力にも
    ならない (gate_connected は全件 False で凍結)。
  - 実経過分数は昼休み (11:30-12:30) を除外した実取引分で数える。
  - MFE は Stop-First 保守系列 MFE_strict を主指標とし、参考系列
    MFE_optimistic と Stop-First 曖昧フラグ発生率を併記する。
  - 正規化は R 倍数と bps の併記。
  - Stage2 の診断出力は IS-Train (12ヶ月) と IS-Validation (6ヶ月) を
    物理分離 (別ファイル) し、IS-Validation 診断をルール改変の探索材料に
    使ってはならない。
  - 固定タイムストップと MFE 閾値型ノープログレス退出は不採用確定。
    再検討は「E0・E4 双方が Stage2 不合格 かつ IS-Train 診断で初期 MFE
    優位性を確認 かつ 別候補ID+全試行 DSR 計上 かつ 総パラメータ4個以内
    かつ Locked OOS 開封残枠内」の5条件を全て満たす場合のみ。
  - 診断閲覧後にエグジット仕様を変更する場合は、無条件で新規候補ID登録と
    DSR 試行計上を必須とする (本モジュールは台帳へ書かない)。

本モジュールは診断定義の凍結台帳とゲート設定スキーマ検証だけを持ち、
売買ロジック・診断算出 (TS-2/TS-3)・実発注には接続しない。
台帳ファイル ts1_diagnostics_registry.json (プロジェクト直下) は
registry_as_dicts() の出力と一致しなければならない (テストで保証)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

MAX_PARAMS = 4
LUNCH_BREAK = ("11:30", "12:30")
NORMALIZATIONS: tuple[str, str] = ("r_multiple", "bps")
SPLIT_OUTPUTS: tuple[str, str] = ("is_train", "is_validation")

# ゲート設定内に混入を禁止するキー断片 (正規化名への部分一致で判定)。
# 診断をゲート化する閾値 (mfe/mae 系・保有時間系・タイムストップ系) を
# 構造的に遮断するための fail-closed リスト。
FORBIDDEN_GATE_KEY_FRAGMENTS: tuple[str, ...] = (
    "mfe", "mae", "giveback", "holding_minutes", "holding_min",
    "time_stop", "timestop",
)


@dataclass(frozen=True)
class DiagnosticSpec:
    diagnostic_id: str
    name: str
    stage: str  # "stage1_and_stage2" | "stage2_only"
    definition: str
    details: tuple[tuple[str, str], ...]  # 決定的順序の (項目, 値) ペア
    gate_connected: bool = False

    def as_dict(self) -> dict:
        return {
            "diagnostic_id": self.diagnostic_id,
            "name": self.name,
            "stage": self.stage,
            "definition": self.definition,
            "details": dict(self.details),
            "gate_connected": self.gate_connected,
            "has_threshold": False,
            "normalizations": list(NORMALIZATIONS),
        }


REGISTRY: tuple[DiagnosticSpec, ...] = (
    DiagnosticSpec(
        diagnostic_id="D1",
        name="elapsed_time_snapshots",
        stage="stage1_and_stage2",
        definition=(
            "エントリー後 tau 実取引分時点の累積 MFE(tau)・MAE(tau)・"
            "評価損益 r(tau) の四分位 (25/50/75)。"
            "全エントリーコホート (tau 以前に決済された玉は実現損益で固定) と"
            "tau 時点保有継続コホートの2表を並列出力する"),
        details=(
            ("tau_minutes", "5,10,15,30,60"),
            ("quantiles", "25,50,75"),
            ("cohorts", "all_entries,still_holding"),
            ("mfe_series", "mfe_strict_primary"),
        ),
    ),
    DiagnosticSpec(
        diagnostic_id="D2",
        name="mfe_mae_arrival_times",
        stage="stage1_and_stage2",
        definition=(
            "トレード全期間の MFE_total・MAE_total 到達までの実経過分数の"
            "分位点 (p10/p25/p50/p75/p90) と到達順序比率"
            " (MFE先行/MAE先行/同一足内曖昧)"),
        details=(
            ("quantiles", "10,25,50,75,90"),
            ("arrival_order", "mfe_first,mae_first,same_bar_ambiguous"),
            ("mfe_series", "mfe_strict_primary"),
        ),
    ),
    DiagnosticSpec(
        diagnostic_id="D3",
        name="giveback_and_capture",
        stage="stage1_and_stage2",
        definition=(
            "主指標は全トレード対象の差額吐き出し量"
            " G_i = MFE_total_i - 実現粗利_i (R および bps)。"
            "補助指標の実現捕捉率 eta_i = 実現粗利_i / MFE_total_i は"
            " MFE_total_i >= 0.5R のサブセット限定 (ゼロ除算回避)"),
        details=(
            ("primary_metric", "giveback_amount_g"),
            ("secondary_metric", "capture_ratio_eta"),
            ("eta_subset", "mfe_total>=0.5R"),
        ),
    ),
    DiagnosticSpec(
        diagnostic_id="D4",
        name="lunch_break_gap",
        stage="stage2_only",
        definition=(
            "E0 のみ。11:30 跨ぎ玉における後場最初実在バー open -"
            " 前場最終実在バー close の分布、および後場寄付きが P_stop を"
            "下回って約定したストップ貫通頻度と超過損失幅"),
        details=(
            ("exit_variants", "E0"),
            ("gap", "pm_first_open-am_last_close"),
            ("stop_penetration", "frequency,excess_loss"),
        ),
    ),
    DiagnosticSpec(
        diagnostic_id="D5",
        name="heat_bound_opportunity_loss",
        stage="stage2_only",
        definition=(
            "膠着玉 (tau >= 30分 かつ |r(t)| < 0.25R) の保有時間比率、"
            "および膠着玉保有中に同時保有ヒート上限 (H_max 等) 到達が原因で"
            "新規有効 ORB シグナルを見送った回数・比率"),
        details=(
            ("stagnation", "tau>=30min,|r|<0.25R"),
            ("missed_signals", "count,ratio"),
            ("binding_limit", "h_max"),
        ),
    ),
    DiagnosticSpec(
        diagnostic_id="D6",
        name="phase_marginal_contribution",
        stage="stage2_only",
        definition=(
            "E0 の前場エントリー・11:20 生存玉における4区間"
            " (Entry→11:20 / 11:20→後場初値 / 後場初値→14:00 /"
            " 14:00→15:20) の限界損益寄与とエントリー時間帯バケット別成績"
            " (V-2 層別診断へ統合)"),
        details=(
            ("exit_variants", "E0"),
            ("phases", "entry-1120,1120-pm_open,pm_open-1400,1400-1520"),
        ),
    ),
)

TIMESTOP_REJECTION: dict = {
    "fixed_time_stop": "rejected",
    "mfe_threshold_no_progress_exit": "rejected",
    "reconsideration_conditions": [
        "e0_and_e4_both_fail_stage2",
        "initial_mfe_edge_confirmed_on_is_train_only",
        "new_candidate_id_and_all_trials_counted_in_dsr",
        "total_params_within_4",
        "within_locked_oos_opening_quota",
    ],
}

COMMON_CONVENTIONS: dict = {
    "elapsed_minutes": "trading_minutes_excluding_lunch_1130_1230",
    "mfe_primary_series": "mfe_strict_stop_first",
    "mfe_reference_series": "mfe_optimistic",
    "ambiguous_flag_rate_reported": True,
    "normalizations": list(NORMALIZATIONS),
    "split_outputs": list(SPLIT_OUTPUTS),
    "split_outputs_physically_separate_files": True,
    "is_validation_diagnostics_must_not_feed_rule_design": True,
    "gate_connected": False,
    "thresholds_defined": False,
    "dsr_trials_added": 0,
    "new_trading_params_added": 0,
}


def registry_as_dicts() -> list[dict]:
    """台帳 JSON と一致すべき決定的な dict リストを返す。"""
    return [spec.as_dict() for spec in REGISTRY]


def registry_document() -> dict:
    """ts1_diagnostics_registry.json 全体と一致すべき dict を返す。"""
    return {
        "schema": "ts1_diagnostics_registry/v1",
        "common_conventions": COMMON_CONVENTIONS,
        "timestop_rejection": TIMESTOP_REJECTION,
        "diagnostics": registry_as_dicts(),
    }


def validate_registry(specs: tuple[DiagnosticSpec, ...] = REGISTRY) -> None:
    """凍結台帳の構造不変条件を検証する (違反は ValueError で fail-closed)。"""
    ids = [s.diagnostic_id for s in specs]
    if ids != ["D1", "D2", "D3", "D4", "D5", "D6"]:
        raise ValueError(f"diagnostic ids must be exactly D1..D6 in order: {ids}")
    for spec in specs:
        if spec.gate_connected:
            raise ValueError(
                f"{spec.diagnostic_id}: diagnostics must not connect to gates")
        expected_stage = ("stage1_and_stage2"
                          if spec.diagnostic_id in ("D1", "D2", "D3")
                          else "stage2_only")
        if spec.stage != expected_stage:
            raise ValueError(
                f"{spec.diagnostic_id}: stage must be {expected_stage}")
        d = spec.as_dict()
        if d["has_threshold"]:
            raise ValueError(f"{spec.diagnostic_id}: thresholds are forbidden")
        for key in d:
            if key != "has_threshold" and "threshold" in key.lower():
                raise ValueError(
                    f"{spec.diagnostic_id}: threshold key is forbidden: {key}")


def _normalized_key(key: object) -> str:
    return str(key).lower().replace("-", "_").replace(" ", "_")


def _scan_forbidden_keys(node: object, path: str = "") -> None:
    if isinstance(node, Mapping):
        for key, value in node.items():
            normalized = _normalized_key(key)
            for fragment in FORBIDDEN_GATE_KEY_FRAGMENTS:
                if fragment in normalized:
                    raise ValueError(
                        "gate config must not contain diagnostic/time-stop "
                        f"threshold keys: {path}{key!r} matches {fragment!r}")
            _scan_forbidden_keys(value, path=f"{path}{key}.")
    elif isinstance(node, (list, tuple)):
        for i, item in enumerate(node):
            _scan_forbidden_keys(item, path=f"{path}[{i}].")


def validate_gate_config(config: Mapping) -> None:
    """ゲート判定設定のスキーマ検証 (違反は ValueError で fail-closed)。

    - 候補戦略の自由パラメータ数上限バリデータ: "max_params" があれば
      ちょうど MAX_PARAMS (=4) でなければならない。
    - mfe/mae/giveback/holding_minutes 系およびタイムストップ系の閾値キーが
      ゲート設定のどこ (ネスト含む) にあっても拒否する。診断 D1〜D6 は
      ゲート化しないことが TS-1 の凍結規約である。
    """
    if not isinstance(config, Mapping):
        raise ValueError("gate config must be a mapping")
    if "max_params" in config and config["max_params"] != MAX_PARAMS:
        raise ValueError(
            f"max_params must be exactly {MAX_PARAMS}: {config['max_params']!r}")
    _scan_forbidden_keys(config)
