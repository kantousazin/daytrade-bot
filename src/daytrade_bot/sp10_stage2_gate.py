"""SP-10 Loop 3: Stage 1.5 futility を必須とする Stage 2 の実データ専用入口。

裁定: SP-10 技術裁定 Loop 3 (ゲート本体)、SP-11 Loop 3 (Stage 2 記録の配線)、
SP-13 L3 (Stage 2 通過ゲートの配線と K-1 記録単位、2026-12-17 確定。全文
daytrade-bot-sp13-k1-20261217/response.md §3・§5)。

素の g1_runner.run_stage2 は変更しない。実データで Stage 2 を回す入口は
run_stage2_with_futility_gate だけとし、src 内で run_stage2 を参照する
モジュールが定義元 g1_runner と本モジュールだけであることを AST テストで
固定する。主張範囲はそこまでで、run_stage2 の直接呼び出し自体をコードで
防げるとは主張しない。

run_stage2_with_futility_gate の順序 (11 までで止まれば Stage 2 は呼ばない):
  1. (SP-19 N5) NONORB 試行の拒否 (reject_nonorb_trial): 台帳の型確認・
     evaluator_hash 照合・台帳の読み取りより前に、NONORB 属性の試行を
     ValueError で拒否する (futility 行は書かない)。続けて (SP-16 P4)
     NATR の属性・engine・登録の一致検査 (validate_natr_consistency) と
     IMP-1 有効の engine_cfg の拒否 (reject_imp1_engine) を同じく台帳に
     触れる前に行う。NATR 試行は登録 (natr_filter.binding_for) と完全一致
     する場合だけ通し、非 NATR 試行への NATR 有効 engine は検査の内側で
     拒否する (旧 SP-16 P1／SP-18 S6 の一律拒否は P4 で置き換えた。直接
     呼び出し用の reject_natr_trial／reject_natr_engine は残置)。続いて
     引数検証 (ledger 型・days は空でない Sequence・expected 型)。
  2. compute_stage2_evaluator_hash() を計算し expected_evaluator_hash と照合。
     不一致はリプレイ前に停止。以降の台帳キーは計算値を使う。
  3. 台帳の事前確認 (読み取りのみ)。同じ試行キーの candidate_eval が
     - どこかの段階で rejected 記録済み
     - final_stage >= 2
     - 1.5 の return_series があり、それで Stage 2 Sharpe が定義できない
       (sp11.require_stage2_sharpe_defined: 件数2未満・標準偏差0等。SP-14 ①)
     - 既存の EIN-4 digest 三つ組と不一致 (check_trial_evaluation_digests)
     ならリプレイ前に (この順で) 停止。candidate_eval が全く無い新規試行は
     進める (check_trial_evaluation_digests は記録なしでも拒否するため、試行の
     存在を trial_states で先に見てから呼ぶ)。
  4. sp6.run_futility_from_days (倍率1以外は sp6 の既存拒否がそのまま効く)。
  5. sp6.record_futility_judgement (detail 常時付与)。例外はそのまま伝える。
     再実行は毎回 futility を再計算・再記録する (同一内容は counted=False で
     冪等、食い違いは台帳の衝突検査で ValueError)。
  6. 棄却なら通過ゲート・Stage 2・記録のどれも呼ばず stage2=None・
     stage2_record=None で返す (+0 行も書かない)。
  7. (SP-14 ①) 継続なら台帳を _find_trial で読み直し、記録済み
     stage_return_series["1.5"] に sp11.require_stage2_sharpe_defined をかける
     (記録時の Sharpe 計算と同じ判定)。定義できなければ ValueError を上げ、
     通過ゲート・+0 行・Stage 2・Stage 2 行のどれも呼ばない (futility 行 5 は
     残る)。Stage 2 リプレイ後に record_stage2_result の Sharpe 計算で落ちる
     無駄な実行を防ぐための事前遮断で、区間の外で行う。
  8. sp13.evaluate_stage2_gates を futility と同じ引数オブジェクトで
     transaction 区間の外・Stage 2 の前に1回呼ぶ (台帳を読まない純粋計算)。
     例外は包まずそのまま上げ、+0 行・Stage 2・Stage 2 行のどれも残さない。
     不合格は例外にせず、合否コードとして 13 の Stage 2 行へ渡す。
  9. 計算に成功したら sp11.record_stage2_gate_runs で +0 行2本
     (stress_sensitivity → control_repeat、counted=False、中心試行の試行キー・
     digest 三つ組・属性、数値・detail なし) を区間の外で追記する (record ごとに
     個別ロック)。例外はそのまま上げ、Stage 2 は呼ばない。
  10. ledger.transaction() 区間に入り、区間内で次の 11-13 をこの順に
     1回ずつ行う (futility の記録 5・Sharpe 定義確認 7・ゲート計算 8・
     +0 行 9 は区間の外)。
  11. 台帳を読み直して require_futility_gate (台帳を正とする)。拒否なら
     Stage 2 も記録も呼ばない。
  12. run_stage2 を futility と同じ引数オブジェクトで呼ぶ。例外なら記録しない。
  13. sp11.record_stage2_result で Stage 2 結果を台帳へ1行追記する
     (capital_c2 は math_cfg.capital_c2、gate_result は 8 の結果、試行キーは
     計算済み evaluator_hash)。detail は gate_codes 付き4キー形式。
     例外 (ValueError・OSError 等) は包まずそのまま上げ、Stage 2 結果は返さない。
     成功時は戻り値を stage2_record としてそのまま返す。
閾値・シード・層・倍率の上書き口は持たない。

transaction 区間と再開の限界:
  - 区間は同じ台帳への他の照合・追記を直列化するだけで、巻き戻しはしない
    (台帳は append-only)。区間前に追記した futility 記録は残る。区間は
    Stage 2 リプレイの間も排他ロックを保持するため、その間は同じ台帳への
    他スレッド・他プロセスからのアクセスが待たされる。
  - 記録 (13) 前に障害 (Stage 2 の例外・記録の例外・プロセス停止) が起きると
    Stage 2 行は残らない。同じ引数での再開は 3 の事前確認を通って futility
    再計算・同一内容の冪等再記録を経て Stage 2 を再実行しうる。これは
    決定論リプレイ (同じ入力で同じ結果) を前提とした扱いで、再実行の結果が
    前回と同じであることはここでは検証しない。Stage 2 行は記録成功時の1件だけ。
  - 再開のたびにゲート計算 (8) も再実行され、futility の重複行 (+0) と
    +0 行2本 (9) が再追記される。増えるのは counted=False の行だけで、
    N_IS・n_f・Var[SR_IS]・K_OOS は変わらない。増加は再実行の回数分に限られる
    (Stage 2 記録後は 3 で止まる)。ゲート計算中の例外・プロセス停止で中断した
    計算は痕跡を残さない。+0 行2本のうち1本だけ書けて落ちた場合、その回の
    行は1本だけ残る (再実行で次の組が追記される)。
  - 記録後の再呼び出しは 3 の事前確認 (final_stage >= 2) で futility の前に
    止まる。
  - 7 (Sharpe 定義確認) で止まった試行は 1.5 completed の futility 行1本
    (counted=True) を残したまま Stage 2 へ進めない。同じ引数での再開は 3 の
    事前確認で futility 再計算の前に止まり、台帳は変わらない (系列は台帳を
    正とするため、再実行しても結果は同じ)。7 の確認は区間の外で行うため、
    7 と 11 の間の台帳変化は 7 では検知しない (11 の読み直しと 13 の
    Sharpe 計算・段階確認が最終的に拒否する)。
  - stage2_record の outcome=completed は IS-Validation 判定コードが
    validation_ok かつ単一候補3ゲート (±20%感度・V-1 対照・M3) が合格だった
    ことを意味する。候補集合が要るゲート (SP-15)・ORB 3パラメータ以外の感度
    (SP-16) の合格は意味しない。ゲート結果は Stage 2 行の gate_codes だけに
    残り、台帳の値から再判定はできない (再現は同じ引数での再実行に限る)。
  - +0 行は手書きの行と区別できず、出所は保証しない。
  - run_stage2・record_stage2_result・record_stage2_gate_runs・
    evaluate_stage2_gates の直接呼び出しはコードでは防げない。

evaluator_hash の対象 (evaluator_source_files):
  本モジュールから daytrade_bot パッケージ内の静的な相対 import (関数内の
  import を含む) を AST でたどった推移閉包 (本モジュール自身を含む)。
  ファイルはパスとして読むだけで import しない。パッケージ外へ出る相対
  import・サブモジュール形式・閉包内の絶対 import (daytrade_bot.*) は追跡
  できないため ValueError で拒否する。
  SP-13 L3 で sp13_stage2_gate とその import 先 (cost_stress 等) が閉包に
  加わり、ハッシュは L3 前と変わる (実データの記録はまだ無い)。
  SP-19 N5 で nonorb_preregistry (標準ライブラリのみ import) が加わる。
  SP-16 P1 で natr_filter (import 先 strategy_orb・trial_ledger は収載済み) が加わる。
  限界: 動的 import (importlib 等)、パッケージ __init__.py、外部ライブラリ
  と Python 本体の版、設定ファイル・データは含まれない。
"""
from __future__ import annotations

import ast
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from .config import CostConfig
from .g1_runner import Stage2Report, run_stage2
from .natr_filter import DERIVED_FAMILY as NATR_DERIVED_FAMILY
from .natr_filter import REGISTRY as NATR_REGISTRY
from .natr_filter import binding_for as _natr_binding_for
from .nonorb_preregistry import NONORB_REGISTRY
from .replay import DayInput, G1MathConfig, LockedSizingParams
from .sp11_stage2_record import (
    record_stage2_gate_runs, record_stage2_result, require_stage2_sharpe_defined,
)
from .sp13_stage2_gate import evaluate_stage2_gates
from .sp6_futility import (
    DECISION_CONTINUE_TO_STAGE2, DECISION_REJECT, decision_from_detail,
    record_futility_judgement, run_futility_from_days,
)
from .strategy_orb import OrbParams
from .trial_ledger import (
    OUTCOME_COMPLETED, OUTCOME_REJECTED, STAGE_2, STAGE_FUTILITY, TrialLedger,
    compute_evaluator_hash,
)

_PACKAGE_DIR = Path(__file__).resolve().parent
_ENTRY_MODULE = Path(__file__).stem
_FUTILITY_KEY = str(STAGE_FUTILITY)


# ---------------------------------------------------------------- evaluator 閉包

def _import_closure(package_dir: Path, entry_module: str) -> tuple[str, ...]:
    """entry_module からの静的相対 import の推移閉包 (ソート済み相対パス)。"""
    package = package_dir.name
    seen: set[str] = set()
    stack = [entry_module]
    while stack:
        mod = stack.pop()
        if mod in seen:
            continue
        path = package_dir / f"{mod}.py"
        if not path.is_file():
            raise ValueError(f"evaluator closure module not found: {mod}")
        seen.add(mod)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    if (node.module or "").split(".")[0] == package:
                        raise ValueError(
                            f"absolute package import in {mod} is not traced")
                    continue
                if node.level != 1:
                    raise ValueError(f"relative import beyond package in {mod}")
                if node.module is None:
                    stack.extend(a.name for a in node.names)
                elif "." in node.module:
                    raise ValueError(f"submodule import in {mod} is not traced")
                else:
                    stack.append(node.module)
            elif isinstance(node, ast.Import):
                if any(a.name.split(".")[0] == package for a in node.names):
                    raise ValueError(
                        f"absolute package import in {mod} is not traced")
    return tuple(sorted(f"{package}/{m}.py" for m in seen))


def _closure_hash(package_dir: Path) -> str:
    texts: list[str] = []
    for rel in _import_closure(package_dir, _ENTRY_MODULE):
        texts.append(rel)
        texts.append((package_dir.parent / rel).read_text(encoding="utf-8"))
    return compute_evaluator_hash(texts)


def evaluator_source_files() -> tuple[str, ...]:
    """evaluator_hash の対象ファイル (src からの相対パス、ソート済み)。"""
    return _import_closure(_PACKAGE_DIR, _ENTRY_MODULE)


def compute_stage2_evaluator_hash() -> str:
    """閉包をファイル名順に「相対パス」「本文」交互で compute_evaluator_hash へ渡す。"""
    return _closure_hash(_PACKAGE_DIR)


# ---------------------------------------------------------------- ゲート

@dataclass(frozen=True)
class FutilityGatedStage2Result:
    futility_record: dict
    decision: str
    reasons: tuple[str, ...]
    stage2: Stage2Report | None  # 棄却なら None
    stage2_record: dict | None  # 棄却なら None、継続なら record_stage2_result の戻り値


def _find_trial(ledger: TrialLedger, dataset_digest: str, evaluator_hash: str,
                rule_spec_hash: str) -> dict | None:
    triple = (dataset_digest, evaluator_hash, rule_spec_hash)
    for st in ledger.trial_states(dataset_digest):
        if (st["dataset_digest"], st["evaluator_hash"],
                st["rule_spec_hash"]) == triple:
            return st
    return None


def require_futility_gate(ledger: TrialLedger, *, dataset_digest: str,
                          aux_dataset_digest: str, rolls_digest: str,
                          evaluator_hash: str, rule_spec_hash: str,
                          strategy_family: str, candidate_id: str | None,
                          exit_variant: str | None) -> dict:
    """Stage 2 へ進めるだけの Stage 1.5 継続記録が台帳にあるかを確認する。

    読み取り専用。通れば試行状態 (trial_states の1件) を返し、
    満たさなければ ValueError (fail-closed)。
    """
    if not isinstance(ledger, TrialLedger):
        raise ValueError("ledger must be TrialLedger")
    st = _find_trial(ledger, dataset_digest, evaluator_hash, rule_spec_hash)
    if st is None:
        raise ValueError("no candidate_eval record for trial; refusing stage 2")
    if (st["strategy_family"], st["candidate_id"], st["exit_variant"]) != (
            strategy_family, candidate_id, exit_variant):
        raise ValueError(
            "trial attributes (strategy_family/candidate_id/exit_variant) "
            "mismatch; refusing stage 2")
    outcome = st["stage_outcomes"].get(_FUTILITY_KEY)
    if outcome != OUTCOME_COMPLETED:
        raise ValueError("stage 1.5 futility not completed for trial; "
                         "refusing stage 2")
    detail = st["futility_detail"]
    if detail is None:
        raise ValueError("stage 1.5 record has no futility_detail; "
                         "refusing stage 2")
    # 記録 outcome は上で completed と確認済み。再判定が継続でなければ
    # 「継続でない」と「outcome との食い違い」の両方に当たる
    decision, _ = decision_from_detail(detail)
    if decision != DECISION_CONTINUE_TO_STAGE2:
        raise ValueError("futility_detail does not support continuing to "
                         "stage 2; refusing stage 2")
    if st["final_stage"] != STAGE_FUTILITY:
        raise ValueError("trial final stage is not 1.5; refusing stage 2")
    ledger.check_trial_evaluation_digests(
        dataset_digest=dataset_digest, evaluator_hash=evaluator_hash,
        rule_spec_hash=rule_spec_hash, aux_dataset_digest=aux_dataset_digest,
        rolls_digest=rolls_digest)
    series = st["stage_return_series"].get(_FUTILITY_KEY)
    if series is None or len(series) != detail["days"]:
        raise ValueError("stage 1.5 return_series length does not match "
                         "futility_detail days; refusing stage 2")
    return st


def _precheck_ledger(ledger: TrialLedger, *, dataset_digest: str,
                     aux_dataset_digest: str, rolls_digest: str,
                     evaluator_hash: str, rule_spec_hash: str) -> None:
    """リプレイ前の読み取り専用確認。記録の無い新規試行は通す。"""
    st = _find_trial(ledger, dataset_digest, evaluator_hash, rule_spec_hash)
    if st is None:
        return
    if OUTCOME_REJECTED in st["stage_outcomes"].values():
        raise ValueError("trial already rejected; refusing futility/stage 2")
    if st["final_stage"] >= STAGE_2:
        raise ValueError("trial already reached stage 2; refusing futility/stage 2")
    # SP-14 ①: 既存の 1.5 系列で Stage 2 Sharpe が定義できない (標準偏差0等)
    # 試行は、futility の再計算・再記録の前に止める (再開しても同じ系列になる)。
    series = st["stage_return_series"].get(_FUTILITY_KEY)
    if series is not None:
        require_stage2_sharpe_defined(series)
    ledger.check_trial_evaluation_digests(
        dataset_digest=dataset_digest, evaluator_hash=evaluator_hash,
        rule_spec_hash=rule_spec_hash, aux_dataset_digest=aux_dataset_digest,
        rolls_digest=rolls_digest)


def reject_nonorb_trial(strategy_family, candidate_id) -> None:
    """(SP-19 N5) NONORB 試行なら ValueError (台帳・リプレイには触れない)。

    NONORB の判定: candidate_id が NONORB 台帳の candidate_id で、かつ
    strategy_family がその spec の entry_system に等しい、または
    strategy_family がいずれかの entry_system に等しい (candidate_id を問わない)。
    ORB の strategy_family (例 "orb") は candidate_id が CAND 系でも拒否しない。

    理由: 本入口のリプレイは ORB 経路だけで、NONORB の正規属性を渡すと ORB の
    リプレイ結果が NONORB 試行として台帳に記録されうる (現状それを防ぐのは
    runbook の運用規律だけ)。SP-16 (プラグイン候補の感度定義) と NONORB の
    V-1 対照定義が閉じるまで、この拒否を維持する。
    """
    entry_systems = {s.entry_system for s in NONORB_REGISTRY}
    if strategy_family in entry_systems or any(
            candidate_id == s.candidate_id and strategy_family == s.entry_system
            for s in NONORB_REGISTRY):
        raise ValueError(
            "NONORB trial refused at sp10 stage 2 entry (ORB replay only; "
            "pending SP-16 sensitivity and NONORB V-1 control definitions)")


def reject_natr_trial(strategy_family, candidate_id) -> None:
    """(SP-16 P1) NATR 試行なら ValueError (台帳・リプレイには触れない)。

    NATR の判定: strategy_family がいずれかの NATR spec の entry_system
    (= DERIVED_FAMILY "ORB-NATR14") に等しい (candidate_id を問わない)、または
    candidate_id が spec の candidate_id で、かつ strategy_family がその spec の
    entry_system に等しい。ORB の strategy_family (例 "orb"／"ORB") は
    candidate_id が NATR 系でも拒否しない (NONORB の拒否と同じ扱い)。

    理由: 本入口のリプレイは NATR フィルターを通さない ORB 経路だけで、
    strategy_family="ORB-NATR14" と NATR の rule_spec_hash を渡すと sp10 を通過し、
    NATR フィルターなしの ORB リプレイ結果が NATR 試行として台帳に記録されうる
    (現状それを防ぐのは runbook の運用規律だけ)。SP-16 P4 で入口の検査は
    validate_natr_consistency へ置き換えた。本関数は直接呼び出し用の述語として残置する。
    """
    entry_systems = {s.entry_system for s in NATR_REGISTRY} | {NATR_DERIVED_FAMILY}
    if strategy_family in entry_systems or any(
            candidate_id == s.candidate_id and strategy_family == s.entry_system
            for s in NATR_REGISTRY):
        raise ValueError(
            "NATR trial refused at sp10 stage 2 entry (ORB replay without NATR "
            "filter; pending SP-18 S4/S6 and SP-16 P3/P4)")


def reject_imp1_engine(engine_cfg) -> None:
    """(SP-16 P1) IMP-1 有効の engine_cfg なら ValueError (台帳・リプレイには触れない)。

    getattr(engine_cfg, "apply_imp1_filter", True) が False でなければ拒否する
    (属性が無い場合も拒否 = fail-closed)。False のときだけ何もしない。

    理由: IMP-1 は未登録 (台帳への登録が無く、中心値が固定されておらず、
    alpha_stop も未実装) で、IMP-1 有効時は RVOL 閾値が感度で動かないため、
    現行の感度経路が誤って通過しうる。IMP-1 が中心値固定と alpha_stop 実装を
    伴って登録されるまでこの拒否を維持する。
    """
    if getattr(engine_cfg, "apply_imp1_filter", True) is not False:
        raise ValueError(
            "IMP-1 engine_cfg refused at sp10 stage 2 entry (IMP-1 unregistered: "
            "no fixed center, alpha_stop unimplemented)")


def reject_natr_engine(engine_cfg) -> None:
    """(SP-18 S6) NATR 有効の engine_cfg なら ValueError (台帳・リプレイには触れない)。

    getattr(engine_cfg, "apply_natr_filter", True) が False でなければ拒否する
    (属性が無い場合も拒否 = fail-closed)。False のときだけ何もしない。

    理由: replay 側の NATR 口 (SP-18 S4) は入ったが、現行の Stage 2 感度
    (sp13) は OrbParams のパラメータしか動かさず θ は感度対象外で、V-1 対照も
    NATR を無視した母集合から置換するため、NATR 有効エンジンを素通しすると
    NATR なし前提の判定が NATR 試行として台帳に記録されうる。SP-16 P4 で
    入口の検査は validate_natr_consistency へ置き換え、本関数はその非 NATR
    側の拒否として使われる (属性による試行拒否とは別に、通常の ORB 試行でも
    engine_cfg 側で塞ぐための拒否)。
    """
    if getattr(engine_cfg, "apply_natr_filter", True) is not False:
        raise ValueError(
            "NATR engine_cfg refused at sp10 stage 2 entry (apply_natr_filter "
            "enabled: theta not covered by stage 2 sensitivity and V-1 control "
            "ignores NATR; pending SP-16 P3/P4)")


def _is_natr_trial(strategy_family, candidate_id) -> bool:
    """NATR 試行の属性判定 (旧 reject_natr_trial と同じ述語)。"""
    entry_systems = {s.entry_system for s in NATR_REGISTRY} | {NATR_DERIVED_FAMILY}
    return strategy_family in entry_systems or any(
        candidate_id == s.candidate_id and strategy_family == s.entry_system
        for s in NATR_REGISTRY)


def validate_natr_consistency(strategy_family, candidate_id, *, exit_variant,
                              orb_params, engine_cfg, rule_spec_hash) -> None:
    """(SP-16 P4) NATR 拒否の解除に伴う属性・engine・登録の一致検査。

    台帳・リプレイには触れない。手順1 (台帳の型確認・evaluator_hash 照合・
    台帳の読み取りより前) で呼ぶ。不一致は全て ValueError (fail-closed) で、
    拒否時に台帳は変わらない。

    - NATR 試行 (属性判定は _is_natr_trial): candidate_id が natr_filter の
      登録 (binding_for) に実在し、strategy_family / exit_variant /
      rule_spec_hash がその spec と完全一致し、engine_cfg は
      apply_natr_filter がちょうど True で natr_theta が登録 θ と一致し、
      orb_params が登録から導かれる OrbParams と一致すること。
    - 非 NATR 試行: engine_cfg の apply_natr_filter はちょうど False で
      あること (旧 reject_natr_engine と同じ規律。属性なし・None も拒否)。
      ORB の strategy_family で candidate_id だけ NATR 系の試行は非 NATR
      として扱う (旧 reject_natr_trial と同じ扱い)。
    """
    if not _is_natr_trial(strategy_family, candidate_id):
        reject_natr_engine(engine_cfg)
        return
    try:
        spec, bound_params, bound_theta = _natr_binding_for(candidate_id)
    except ValueError:
        raise ValueError(
            "NATR trial refused at sp10 stage 2 entry (candidate_id not in "
            f"NATR registry: {candidate_id!r})") from None
    if strategy_family != spec.entry_system:
        raise ValueError(
            "NATR trial refused at sp10 stage 2 entry (strategy_family does "
            "not match NATR registry entry_system)")
    if exit_variant != spec.exit_variant:
        raise ValueError(
            "NATR trial refused at sp10 stage 2 entry (exit_variant does "
            "not match NATR registry)")
    if rule_spec_hash != spec.rule_spec_hash():
        raise ValueError(
            "NATR trial refused at sp10 stage 2 entry (rule_spec_hash does "
            "not match NATR registry)")
    if getattr(engine_cfg, "apply_natr_filter", None) is not True:
        raise ValueError(
            "NATR trial refused at sp10 stage 2 entry (engine_cfg must have "
            "apply_natr_filter=True)")
    if getattr(engine_cfg, "natr_theta", None) != bound_theta:
        raise ValueError(
            "NATR trial refused at sp10 stage 2 entry (engine_cfg natr_theta "
            "does not match NATR registry theta)")
    if orb_params != bound_params:
        raise ValueError(
            "NATR trial refused at sp10 stage 2 entry (orb_params do not "
            "match NATR registry binding)")


def run_stage2_with_futility_gate(
        days: Sequence[DayInput], *, ledger: TrialLedger, dataset_digest: str,
        aux_dataset_digest: str, rolls_digest: str,
        expected_evaluator_hash: str, rule_spec_hash: str,
        strategy_family: str, candidate_id: str | None,
        exit_variant: str | None, orb_params: OrbParams,
        cost_cfg: CostConfig, math_cfg: G1MathConfig,
        locked: LockedSizingParams, engine_cfg) -> FutilityGatedStage2Result:
    """Stage 1.5 futility を記録・確認してから Stage 2 を回す (docstring 参照)。"""
    # SP-19 N5: 手順1。台帳の型確認・evaluator_hash 照合・台帳の読み書きより
    # 前に NONORB 試行を拒否する (ORB リプレイ結果を NONORB 試行として記録させない)
    reject_nonorb_trial(strategy_family, candidate_id)
    # SP-16 P4: 手順1で NATR の属性・engine・登録の一致検査を行う
    # (旧 P1/S6 の一律拒否は、SP-18 S4〜S7 と SP-16 P3 が揃ったため置き換えた。
    #  非 NATR 試行への NATR 有効 engine の拒否は検査の内側で維持する)
    validate_natr_consistency(
        strategy_family, candidate_id, exit_variant=exit_variant,
        orb_params=orb_params, engine_cfg=engine_cfg,
        rule_spec_hash=rule_spec_hash)
    # SP-16 P1: 同じく手順1で IMP-1 有効の engine_cfg を拒否する
    reject_imp1_engine(engine_cfg)
    if not isinstance(ledger, TrialLedger):
        raise ValueError("ledger must be TrialLedger")
    if (not isinstance(days, Sequence) or isinstance(days, (str, bytes))
            or not days):
        raise ValueError("days must be a non-empty sequence")
    if not isinstance(expected_evaluator_hash, str):
        raise ValueError("expected_evaluator_hash must be a string")
    evaluator_hash = compute_stage2_evaluator_hash()
    if evaluator_hash != expected_evaluator_hash:
        raise ValueError("evaluator_hash mismatch; refusing futility/stage 2")
    key = dict(dataset_digest=dataset_digest,
               aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest,
               evaluator_hash=evaluator_hash, rule_spec_hash=rule_spec_hash)
    _precheck_ledger(ledger, **key)
    replay_kw = dict(orb_params=orb_params, cost_cfg=cost_cfg,
                     math_cfg=math_cfg, locked=locked, engine_cfg=engine_cfg)
    judgement = run_futility_from_days(days, **replay_kw)
    attrs = dict(strategy_family=strategy_family, candidate_id=candidate_id,
                 exit_variant=exit_variant)
    record = record_futility_judgement(ledger, judgement, **key, **attrs)
    if judgement.decision == DECISION_REJECT:
        return FutilityGatedStage2Result(
            futility_record=record, decision=judgement.decision,
            reasons=judgement.reasons, stage2=None, stage2_record=None)
    # SP-14 ①: 台帳を読み直し、記録済み 1.5 系列で Stage 2 Sharpe が定義
    # できない (標準偏差0等) なら、ゲート計算・+0 行・Stage 2・記録のどれも
    # 呼ばずに止める (Stage 2 を回してから記録時に落ちるのを防ぐ)。
    st = _find_trial(ledger, dataset_digest, evaluator_hash, rule_spec_hash)
    if st is None:
        raise ValueError("no candidate_eval record for trial; refusing stage 2")
    require_stage2_sharpe_defined(st["stage_return_series"].get(_FUTILITY_KEY))
    # SP-13 L3: 通過ゲートは区間の外・Stage 2 の前に計算し (例外は包まない)、
    # 成功した計算1回につき +0 行2本を区間の外で記録する。
    gate = evaluate_stage2_gates(days, **replay_kw)
    record_stage2_gate_runs(ledger, gate, **key, **attrs)
    with ledger.transaction():
        require_futility_gate(ledger, **key, **attrs)
        stage2 = run_stage2(days, **replay_kw)
        stage2_record = record_stage2_result(
            ledger, stage2, days, capital_c2=math_cfg.capital_c2,
            gate_result=gate, **key, **attrs)
    return FutilityGatedStage2Result(
        futility_record=record, decision=judgement.decision,
        reasons=judgement.reasons, stage2=stage2, stage2_record=stage2_record)
