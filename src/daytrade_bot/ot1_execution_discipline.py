"""OT-1: 執行バリアント直積禁止・DSR計上境界 (P-2準拠4要件) の事前登録規約化 (凍結)。

規約 (出典 ~/workspace/daytrade-bot-improve/2026-12-08-order-type.md 論点(e)、
agy Carbon High 判定で確定):
  - Stage1/2 では執行方式を既定1種 (M=1) に完全凍結し、候補ID × E0/E4 ×
    執行方式の直積探索 (K x 2 x M) を全面禁止する。既定執行方式は
    「次実在バーopen成行 (SOR想定) + Stop-First成行 + 15:20 (E0) / 11:20 (E4)
    成行強制決済」の1種のみで、バックテストはこの方式だけで評価する。
  - 代替機構を「基盤側の安全装置」として DSR 試行数に数えない整理は、
    厳格4要件を全て満たす場合のみ可能:
      1. バックテスト不変性: IS-Train / IS-Validation / OOS のバックテスト
         コードと損益系列 (Gross_Mid_bps, Exec_Drag_bps) を一切変更しない。
      2. 損益非最適化: 設定値が API 制限・取引所制度・システム異常保護のみ
         から事前に一意決定され、過去データの損益改善を根拠に選択・調整
         されない。
      3. 平常時非介入 (テール限定発火): 平常時の約定選別フィルターとして
         機能せず、異常時のみ発火する (例: ハードキャップ未約定率が事前
         登録した微小異常枠内に収まる)。
      4. A/B比較禁止: 方式間の損益比較で選択した瞬間、安全装置ではなく
         P-2 対象の執行バリアントとして DSR 計上を義務付ける。
    1要件でも欠ければ執行バリアントであり、DSR 計上なしの導入は P-2 違反。
  - 執行方式の変更 (P-2発動) は、Pre-G2差し戻し等で真に必要になった場合に
    限り、選抜済みの最終候補に対してのみ単一の代替執行方式を事前登録して
    評価できる。DSR 総試行数への加算は「実際に評価した代替方式の実数」
    とし、OOS で評価する場合は OOS 開封枠 (全体最大4回・同一系統最大2回)
    も消費する。trial_ledger への記録種別は candidate_eval とする。
  - 本モジュールは台帳へ書かない (分類と検証のみ)。未実行の変更を台帳へ
    実記録してはならない。

本モジュールは規約の凍結台帳と分類・検証だけを持ち、売買ロジック・
実発注には接続しない。台帳ファイル ot1_execution_discipline_registry.json
(プロジェクト直下) は registry_as_dict() の出力と一致しなければならない
(テストで保証)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping, Sequence

DEFAULT_EXECUTION_METHOD_ID = "market_next_real_bar_open_sor"
EXECUTION_METHOD_COMPONENTS: tuple[tuple[str, str], ...] = (
    ("entry", "next_real_bar_open_market"),
    ("stop", "stop_first_market"),
    ("forced_exit_e0", "1520_market"),
    ("forced_exit_e4", "1120_market"),
)
STAGE12_EXECUTION_METHOD_COUNT = 1  # M=1 完全凍結
EXIT_VARIANTS: tuple[str, str] = ("E0", "E4")
OOS_OPEN_MAX_TOTAL = 4
OOS_OPEN_MAX_PER_FAMILY = 2
EXECUTION_CHANGE_LEDGER_KIND = "candidate_eval"

REQUIREMENT_IDS: tuple[str, str, str, str] = (
    "backtest_invariance",
    "no_pnl_tuning",
    "tail_only_activation",
    "no_ab_comparison",
)

CATEGORY_SAFETY_DEVICE = "safety_device_dsr_exempt"
CATEGORY_EXECUTION_VARIANT = "execution_variant_dsr_counted"


def registry_as_dict() -> dict:
    return {
        "default_execution_method": {
            "method_id": DEFAULT_EXECUTION_METHOD_ID,
            "components": dict(EXECUTION_METHOD_COMPONENTS),
        },
        "stage12_rule": {
            "execution_method_count": STAGE12_EXECUTION_METHOD_COUNT,
            "cartesian_product_forbidden": True,
            "trial_formula": "K x 2 x M (M=1 frozen during Stage1/2)",
            "exit_variants": list(EXIT_VARIANTS),
        },
        "safety_device_exemption": {
            "requirements": list(REQUIREMENT_IDS),
            "all_required": True,
            "dsr_trials_added": 0,
        },
        "execution_change_accounting": {
            "scope": "final_selected_candidates_only",
            "alternatives_preregistered_single": True,
            "dsr_addition": "number_of_alternatives_actually_evaluated",
            "ledger_kind": EXECUTION_CHANGE_LEDGER_KIND,
            "oos_open_max_total": OOS_OPEN_MAX_TOTAL,
            "oos_open_max_per_family": OOS_OPEN_MAX_PER_FAMILY,
            "oos_evaluation_consumes_open_quota": True,
        },
    }


def _require_exact(actual, expected, what: str) -> None:
    if actual != expected:
        raise ValueError(f"OT-1 registry mismatch for {what}: {actual!r} != {expected!r}")


def validate_registry(data: Mapping) -> dict:
    """台帳データが凍結規約と完全一致することを fail-closed で検証する。"""
    if not isinstance(data, Mapping):
        raise ValueError("OT-1 registry must be a mapping")
    expected = registry_as_dict()
    if set(data.keys()) != set(expected.keys()):
        raise ValueError(
            f"OT-1 registry top-level keys mismatch: {sorted(data.keys())} "
            f"!= {sorted(expected.keys())}")
    for key, exp in expected.items():
        _require_exact(data[key], exp, key)
    return expected


@dataclass(frozen=True)
class ChangeClassification:
    category: str  # CATEGORY_SAFETY_DEVICE | CATEGORY_EXECUTION_VARIANT
    missing_requirements: tuple[str, ...]
    dsr_exempt: bool


def _require_bool(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise TypeError(f"{name} must be bool, got {type(value).__name__}")
    return value


def classify_execution_change(*, backtest_invariant: bool,
                              derived_without_pnl_tuning: bool,
                              tail_only_activation: bool,
                              ab_compared: bool) -> ChangeClassification:
    """執行機構の変更を安全装置 (DSR非計上) か執行バリアント (DSR計上) か分類する。

    厳格4要件を全て満たす場合のみ safety_device_dsr_exempt。
    A/B比較で選択した場合は他の要件を満たしても執行バリアントになる。
    """
    checks = {
        "backtest_invariance": _require_bool(backtest_invariant, "backtest_invariant"),
        "no_pnl_tuning": _require_bool(
            derived_without_pnl_tuning, "derived_without_pnl_tuning"),
        "tail_only_activation": _require_bool(tail_only_activation, "tail_only_activation"),
        "no_ab_comparison": not _require_bool(ab_compared, "ab_compared"),
    }
    missing = tuple(r for r in REQUIREMENT_IDS if not checks[r])
    if missing:
        return ChangeClassification(CATEGORY_EXECUTION_VARIANT, missing, False)
    return ChangeClassification(CATEGORY_SAFETY_DEVICE, (), True)


def validate_stage_execution_plan(execution_method_ids: Sequence[str]) -> str:
    """Stage1/2 の実行計画が執行方式1種固定 (既定方式のみ) であることを検証する。

    候補ID x E0/E4 x 執行方式の直積探索は、方式が2種以上ある時点で構造的に
    禁止する。既定方式以外の単独方式への差し替えも Stage1/2 では許可しない
    (変更は OT-1 の執行方式変更規約 = 最終候補のみ・事前登録・DSR計上)。
    """
    if isinstance(execution_method_ids, (str, bytes)):
        raise TypeError("execution_method_ids must be a sequence of method ids")
    ids = list(execution_method_ids)
    if len(ids) != STAGE12_EXECUTION_METHOD_COUNT:
        raise ValueError(
            f"Stage1/2 execution methods must be exactly 1 (M=1 frozen), got {len(ids)}")
    if ids[0] != DEFAULT_EXECUTION_METHOD_ID:
        raise ValueError(
            f"Stage1/2 execution method must be {DEFAULT_EXECUTION_METHOD_ID!r}, "
            f"got {ids[0]!r}")
    return ids[0]


def dsr_trials_for_execution_change(evaluated_alternatives: int) -> int:
    """執行方式変更で DSR 総試行数へ加算する実数を返す。

    実際に評価した代替方式の実数 (>=1) をそのまま加算する。評価したのに
    0 と申告すること (非計上化) は P-2 違反として構造的に禁止する。
    """
    if isinstance(evaluated_alternatives, bool) or not isinstance(evaluated_alternatives, int):
        raise TypeError("evaluated_alternatives must be int")
    if evaluated_alternatives < 1:
        raise ValueError(
            "an evaluated execution change must add >=1 DSR trial; "
            "zero-counting an evaluated change violates P-2")
    return evaluated_alternatives


def oos_consumption_for_execution_change(*, evaluates_on_oos: bool) -> dict:
    """執行方式変更の評価が OOS 開封枠を消費するかを返す (台帳へは書かない)。"""
    _require_bool(evaluates_on_oos, "evaluates_on_oos")
    return {
        "consumes_oos_open": bool(evaluates_on_oos),
        "max_total": OOS_OPEN_MAX_TOTAL,
        "max_per_family": OOS_OPEN_MAX_PER_FAMILY,
    }
