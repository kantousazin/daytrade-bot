"""SP-15 L3: Stage 2→3 候補集合ゲートの配線 (ランナー)。

正本: PLAN.md SP-15 節 (2026-12-17 20:10 技術裁定＋司令塔是正3点、20:38 L1、
21:03 L2、21:27 凍結分類表)。純粋選抜は sp15_set_gate.stage2_set_codes、
分類は sp15_candidate_classes.classify_trial、台帳行の形式・fingerprint・
members 完全性の追記時検証は trial_ledger (L1) に委ねる。

run_stage2_set_gate(days, *, ledger, dataset_digest, aux_dataset_digest,
                    rolls_digest, expected_evaluator_hash, cost_cfg, math_cfg,
                    locked, engine_cfg, expected_oos_days,
                    external_trades=None,
                    cand1_inputs_by_date=None) -> SetGateRunResult
  順序 (どこで止まっても集合ゲート行は書かない):
    1. 引数検証。compute_stage2_evaluator_hash() と expected_evaluator_hash の
       一致、cost_cfg.cost_multiplier == 1、engine_cfg の候補仕様外の有効化
       (IMP-1 フィルター、固定利確 take_profit_rr) の拒否。engine_cfg に NATR
       フィルター (apply_natr_filter) が付いていても拒否する (SP-18 S7: NATR
       は filter_derived 候補ごとにランナーが付ける。base に付くと ORB
       ベースライン・overlap 相手まで NATR で汚染される)。external_trades は
       None か Mapping[str, Sequence[ReplayTrade]] だけを受け付ける (callable・
       非 Mapping・非 Sequence の値・ReplayTrade 以外の要素・date 以外の
       trading_date は ValueError)。値はここで tuple に固定する。
       days を sp13 と同じ条件で検証し、その Locked OOS 層の営業日列が凍結窓
       expected_oos_days (必須) と完全一致することを g1_runner の
       _check_expected_oos_window で照合する (SP-18。3 の再利用経路でも必須)。
    2. ledger.transaction() 区間で台帳スナップショットを読む (読み取りのみ)。
       集合 = 同じ dataset_digest の計上試行全件 (trial_states)。全件について
       - evaluator_hash が期待値と一致
       - 終端であること: final_outcome == rejected (どの段階でも)、または
         final_stage == 2 かつ completed。1/1.5 completed で停止・outcome
         無し等は非終端として ValueError
       - 凍結分類表に照合 (classify_trial: candidate_id None・未知ID・
         ハッシュ／系統／変種不一致は ValueError)
       - 補助digest対が呼び出しの aux/rolls と一致
         (台帳の公開口 check_trial_evaluation_digests)
       - is_sharpe か stage2_detail を持つ試行は、stage2_detail があり
         その sharpe_basis が sp11 の STAGE2_SHARPE_BASIS
       資格 = final_stage 2・completed・4キー stage2_detail のみ (3キー・
       detail 無し・rejected は ineligible で数値を持ち込まない)。同じ
       candidate_id の資格試行が複数なら、リプレイ前に ValueError。
       再リプレイを実装済みの分類は ORB 系 (baseline_orb・orb_range_variant)
       と filter_derived (SP-18 S7、NATR 有効エンジンでの本番再リプレイ)、
       nonorb_independent (SP-19 N7、NONORB ドライバ＋external_intents での
       本番再リプレイ)。全分類が実装済みのため、資格試行は external_trades
       の有無にかかわらずランナー自身がリプレイする (外部供給は拒否、下記
       の供給規則)。CAND1 資格試行には封印入力 cand1_inputs_by_date が必須で、
       不足はどのリプレイよりも前に拒否する (入口の事前検査)。
       external_trades のキー照合もこの段階で行う (下記の供給規則)。
       資格の無い同分類試行は数値を使わず ineligible として members に入れる。
       あわせて fingerprint・K-2 の開封数・最新の集合ゲート行を同じ
       スナップショットで読む。
    3. 冪等性: 最新の集合ゲート行の set_fingerprint が現在値と一致すれば、
       再計算せずその行のペイロードを reused=True で返す (リプレイ・+0 行・
       追記のどれも行わない。days の検証と OOS 窓照合は 1 で済んでいる)。ただしその行の aux/rolls・
       set_gate_source_hash が今回と違う場合は ValueError (同じ fingerprint
       で選抜の異なる行を書かない)。
    4. days を sp13 と同じ条件で検証し、資格候補ごとに OrbParams と候補別
       engine を1箇所 (_orb_params と _candidate_engine) で決めて、IS-Train を
       1回・IS全域 (Train∪Validation 連続1本) を1回、sp13 と同じ層リプレイ口
       g1_runner._run_layer_result で回す (run_stage2 本体・V-1 対照・感度は
       呼ばない)。Locked OOS の DayInput は trading_date 以外に触れない。
       - ORB 系: 凍結表・事前登録台帳 (preregistry／range_window_candidates)
         の OrbParams、engine = replace(base, exit_variant=エントリの変種)。
       - filter_derived: natr_filter.binding_for(candidate_id) の
         (spec, OrbParams, θ) から導く (spec.exit_variant と分類表エントリの
         exit_variant の一致を検証)。engine = replace(base,
         exit_variant=エントリの変種, apply_natr_filter=True, natr_theta=θ)。
         NATR14 値は days の DayInput.natr_by_code (SP-18 S4/S5) を使い、
         欠落・None・θ未満の銘柄日はエントリーしない (replay 側の規則)。
       - overlap 相手 (ORB 系) は従来どおり NATR を付けずに回す。
       - nonorb_independent: 凍結表の rule_spec_hash から N1 バインディングで
         パラメータを束縛し、ドライバで IS 全域の external_intents を作って
         _run_layer_result(external_intents=…) で Train を1回・IS全域を1回
         回す (SP-19 N7)。CAND3 は DayInput から、CAND1 は封印入力
         cand1_inputs_by_date (IS 日ごとに {code: Cand1TurnoverDayInput})
         から意図を作る。Train リプレイへは Train 日の意図だけを渡す。
    5. Train Sharpe を sp11 と同じ式 (sp11._train_return_series と
       sp11._sharpe_text) で再計算し、台帳 is_sharpe と文字列完全一致しな
       ければ ValueError (外部トレード列の候補も同じ)。
    6. IS全域トレード (外部トレード列を含む) から sp13.m3_metas_from_replay
       で M3 メタを作り (engine_cfg は 4 でその候補のリプレイに使った候補別
       engine と同一。filter_derived なら NATR 有効のもの)、
       cost_stress.evaluate_cost_stability (内部で evaluate_candidate_costs) を
       資格候補全体で1回呼ぶ。候補ごとの M1/M2/M3 評価と順位反転診断を同じ
       計算から取り、二重計算しない。再計算で M3 ゲート不合格なのに台帳が
       stage2_gate_ok (資格) なら ValueError。
    6b. 分類別注入値 (SP-17 L1 sp17_set_inputs): filter_derived 資格候補には
       build_rg3_inputs (IS全域トレード列・検証済み全日付列 (OOS 含む)・
       ledger・dataset_digest・凍結表エントリ・スナップショットの全 state)
       の Rg3Inputs、CAND1-E0／E4 資格候補には build_overlap_inputs (候補列・
       相手列) の OverlapInputs を MemberEval に渡す。相手列は常にランナーが
       ORB リプレイし、資格でない相手は台帳試行 (is_sharpe あり) の Train
       Sharpe 一致で照合する (下記「overlap 相手列」)。CAND3 系
       nonorb_independent と ORB 系には渡さない (sp15_set_gate の規則)。
       DSR 計算のため ledger をこの段階で読み取りのみで参照する (変化は 9 で
       検知する)。
    7. E0/E4 外れ日除外逆転: 同じ分類・同じ系統・同じ候補系 (candidate_id
       から "-<exit_variant>" を除いた部分) の E0/E4 資格ペアについて、IS全域
       トレードで v2_luck_band.compute_pair_diff を判定し、reversal の
       ペアだけを L2 の unresolved_reversal_pairs へ渡す (配分影響時のみ L2 が
       止める、是正(c))。
    8. K-2 残り枠 = g1_runner の上限定数 (全体・系統) − 台帳 oos_open_counts。
       負なら ValueError。選抜は L2 stage2_set_codes に委ねる。
    9. 短い ledger.transaction() 区間で、fingerprint・開封数・最新の集合
       ゲート行が 2 のスナップショットから変わっていないことを確認し
       (変わっていれば何も書かずに ValueError)、資格候補ごとに
       stress_sensitivity の +0 行を1本 (stage=2 の int、中心試行の
       試行キー・digest 三つ組・属性、数値・detail・return_series・outcome
       なし、adopted_as_center=False) 書いてから集合ゲート行を1行追記する。
       追記時の fingerprint 一致・members 完全性は台帳 (L1) が再検証する。

  +0 行の配置と障害時 (SP-13 K-1 裁定の考え方に合わせる):
    リプレイ・照合・L2 のどこで例外が出ても +0 行・集合ゲート行は書かない
    (中断した計算の痕跡は残らない)。+0 行を書いた後に集合ゲート行の追記が
    失敗した場合 (OSError 等) は +0 行だけが残り、再実行で資格候補数ぶん
    再追記される。増えるのは counted=False の行だけで N_IS・Var[SR_IS]・
    K_OOS・fingerprint は変わらず、集合ゲート行が書けた後は 3 の再利用で
    止まるため、増加は失敗した再実行の回数分に bounded。

  戻り値 SetGateRunResult は集合ゲート行のペイロード (合否コード・順位・
  fingerprint・ソースハッシュのみ、数値なし) と再利用有無だけ。PF・往復数・
  損益・Sharpe は戻り値・例外文言に出さない。

外部トレード差し込み口 external_trades (SP-17 L2、SP-19 N7 で供給終了):
  SP-17 の差し込み口だったが、SP-18 S7 で filter_derived が、SP-19 N7 で
  nonorb_independent が本番再リプレイ実装済みになり、全分類がランナー自身
  で再リプレイされるようになった。引数は互換のため残すが、空でないキーは
  全て供給規則違反としてリプレイ前に ValueError で拒否する (None と空
  Mapping は従来どおり無供給として扱う)。
  供給規則 (スナップショット段階で判定し、違反はリプレイ前に ValueError):
    - 資格候補の candidate_id をキーにすれば ValueError (本番リプレイを
      外部列で差し替えない)。
    - filter_derived の candidate_id (集合内の試行の ID、または NATR 事前
      登録台帳の ID) がキーにあれば、資格の有無を問わず ValueError。
    - CAND1-E0／E4 の overlap 相手 (entry.overlap_partner_id、同変種の
      baseline ORB) の列は外部供給を受け付けない。相手IDがキーにあれば、
      相手が資格候補か否かを問わず ValueError (相手列は重複判定を直接
      決めるため、真正性未検証の入力で選抜を決めない。SP-17 独立レビュー
      MAJOR-1)。
    - それ以外のキー (無関係な ID、ORB 系資格候補、ineligible 試行の ID) は
      黙って無視せず ValueError。
  overlap 相手列 (常にランナーが ORB リプレイする):
    - 相手が資格 ORB 候補なら、その IS全域リプレイ結果を再利用する。
    - 相手が資格候補でないなら、同じスナップショット内に相手 candidate_id
      の台帳試行で is_sharpe を持つものがちょうど1件あることを要求し
      (outcome は問わない。無い・複数・ORB 系でなければ、リプレイ前に
      ValueError)、その凍結表エントリから資格 ORB 候補と同じ方法
      (事前登録台帳の OrbParams＋exit_variant 束縛 engine) で Train を回して
      Train Sharpe を再計算し、台帳 is_sharpe と文字列完全一致した場合に
      限り IS全域を回してその列を相手列とする (不一致は ValueError)。
      相手リプレイ分の +0 行は作らない (+0 行は資格候補単位のまま)。
    - CAND1 の空列は build_overlap_inputs の ValueError をそのまま伝播
      させる。
  限界 (SP-19 N7 で NONORB も本番再リプレイになった後の形): NONORB の
  台帳との照合も ORB 系と同じく Train Sharpe の文字列一致と M3 再計算合否
  の一致による間接照合で、Validation 側は照合しない。CAND1 の封印入力が
  Stage 2 実行時と同じであることは直接照合しない (EIN-2 正式経路の供給に
  依存する)。資格でない overlap 相手の照合も Train Sharpe 一致だけで、
  Validation 側は照合しない。
  filter_derived の本番再リプレイも、台帳との照合は ORB 系と同じく Train
  Sharpe 一致と M3 合否一致による間接照合で、days の natr_by_code が
  Stage 2 実行時と同じであることは直接照合しない (EIN-3 正式経路の
  natr_table 供給 (SP-18 S5) に依存する)。natr_by_code が空の days を渡すと
  filter_derived はトレード0件になり、通常は Train Sharpe 不一致で拒否される。

set_gate_source_hash:
  本モジュールからの静的相対 import 閉包 (sp10 と同じ追跡規則
  sp10._import_closure。純粋選抜 sp15_set_gate・分類表 sp15_candidate_classes・
  事前登録台帳を含む) を「相対パス」「本文」交互で compute_evaluator_hash へ
  渡したもの。本モジュールは sp10 の evaluator 閉包には入らない (sp10 は
  本モジュールを import しない)。SP-18 S7 で natr_filter を直接 import
  したが、natr_filter は分類表 sp15_candidate_classes 経由で既に閉包内に
  あり (閉包の件数は変わらない)、natr_filter は本モジュールを import
  しないため import 循環も無い (遅延 import は不要)。

実データ範囲 (変えない): 本ランナーが ORB 系の orb_range_variant や
filter_derived (NATR 本番再リプレイ) も回せることは、実データで Stage 2 に
出してよい範囲を広げない。手順書§10「SP-16 まで実データ Stage 2 は ORB
ベースライン候補に限る」は不変。external_trades の差し込み口があることも
同様に実データ範囲を広げない。

限界:
  - 計算 (4〜8) は transaction の外で行う。その間の台帳変化は 9 で検知して
    中止するだけで、計算のやり直しはしない。
  - engine_cfg が Stage 2 実行時と同じであることは直接照合できず、Train
    Sharpe 一致で間接的に照合するだけ (Validation 側は M3 合否の一致のみ)。
  - +0 行・集合ゲート行は手書き行と区別できず、出所は保証しない。
  - 既に OOS 開封済みの候補を選抜から外す規則は持たない (既存記述に無い)。
  - 例外のトレースバックのフレーム局所変数には IS全域 (Validation を含む)
    トレードが残りうる (SP-4 MINOR-B と同種)。
  - minimax_pf が無限大 (全モデルで損失0) の資格候補は L2 の有限性検査で
    ValueError になる (合格値を捏造しない側に倒す)。
  - 素の関数の直接呼び出しはコードでは防げない。

現物限定・ブラックリストには触れない。実口座接続・実発注のコードは含まない。
実データ置き場 (data 配下) や本番台帳の既定位置を自分で開かず、渡された
ledger だけを使う。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

from . import natr_filter
from . import nonorb_binding
from . import preregistry
from . import range_window_candidates as range_window
from . import sp17_set_inputs
from .ein2_evaluation_inputs import Cand1TurnoverDayInput
from .nonorb_cand1_driver import CAND1_CANDIDATE_IDS, cand1_intents_for_binding
from .nonorb_cand3_driver import cand3_intents_for_binding, to_order_intent
from .session_momentum import SessionMomentumParams
from .strategy_orb import OrbParams
from .vwap_pullback import VwapPullbackParams
from .config import CostConfig
from .cost_stress import evaluate_cost_stability
from .g1_runner import (
    LAYER_OOS, LAYER_TRAIN, LAYER_VALIDATION, OOS_OPEN_FAMILY_LIMIT,
    OOS_OPEN_TOTAL_LIMIT, _check_expected_oos_window, _run_layer_result,
    filter_days, split_layers,
)
from .replay import EngineConfig, G1MathConfig, ReplayTrade
from .sp10_stage2_gate import _import_closure, compute_stage2_evaluator_hash
from .sp11_stage2_record import (
    STAGE2_SHARPE_BASIS, _sharpe_text, _train_return_series,
)
from .sp13_stage2_gate import _validate_days, m3_metas_from_replay
from .sp15_candidate_classes import CandidateClassEntry, classify_trial
from .sp15_set_gate import MemberEval, stage2_set_codes
from .trial_ledger import (
    KIND_STAGE2_SET_GATE, KIND_STRESS_SENSITIVITY, OUTCOME_COMPLETED,
    OUTCOME_REJECTED, STAGE2_GATE_CODES_KEY, STAGE2_GATE_OK, STAGE_2,
    VALIDATION_OK, TrialLedger, compute_evaluator_hash,
)
from .v2_luck_band import compute_pair_diff

_PACKAGE_DIR = Path(__file__).resolve().parent
_ENTRY_MODULE = Path(__file__).stem
# ORB 系分類 (ORB パラメータ＋exit_variant だけで回せるもの。overlap 相手も
# この分類に限る)
ORB_CLASSES = ("baseline_orb", "orb_range_variant")
# NATR 有効エンジンで本番再リプレイする分類 (SP-18 S7)
NATR_CLASS = "filter_derived"
# NONORB ドライバ＋external_intents で本番再リプレイする分類 (SP-19 N7)
NONORB_CLASS = "nonorb_independent"
# ランナー自身が再リプレイする分類 (SP-19 N7 で全分類が実装済みになり、
# external_trades で渡せるキーは無くなった。引数は残し、空でないキーは拒否)
IMPLEMENTED_CLASSES = ORB_CLASSES + (NATR_CLASS, NONORB_CLASS)
_ORB_SPECS = {
    "baseline_orb": {c.candidate_id: c for c in preregistry.REGISTRY},
    "orb_range_variant": {c.candidate_id: c for c in range_window.REGISTRY},
}


@dataclass(frozen=True)
class SetGateRunResult:
    """集合ゲート行のペイロード (数値なし) と、既存行の再利用か否か。"""
    payload: dict
    reused: bool


@dataclass(frozen=True)
class _Member:
    state: dict
    entry: CandidateClassEntry
    eligible: bool


@dataclass(frozen=True)
class _Snapshot:
    fingerprint: str
    members: tuple[_Member, ...]
    open_total: int
    open_by_family: dict
    latest_row: dict | None


# ---------------------------------------------------------------- ソースハッシュ

def set_gate_source_files() -> tuple[str, ...]:
    """set_gate_source_hash の対象 (本モジュールからの相対 import 閉包)。"""
    return _import_closure(_PACKAGE_DIR, _ENTRY_MODULE)


def compute_set_gate_source_hash() -> str:
    texts: list[str] = []
    for rel in set_gate_source_files():
        texts.append(rel)
        texts.append((_PACKAGE_DIR.parent / rel).read_text(encoding="utf-8"))
    return compute_evaluator_hash(texts)


# ---------------------------------------------------------------- 引数検証

def _base_engine(engine_cfg) -> EngineConfig:
    # 候補仕様 (ORB 3パラメータ＋exit_variant) に結び付かない有効化を塞ぐ。
    # IMP-1 フィルターは未登録候補、固定利確は E-1 で不採用 (E1)。
    if engine_cfg is None:
        return EngineConfig()
    if not isinstance(engine_cfg, EngineConfig):
        raise ValueError("engine_cfg must be EngineConfig or None")
    if engine_cfg.apply_imp1_filter is not False:
        raise ValueError(
            "engine_cfg enables the IMP-1 filter, which no registered "
            "candidate specifies; refusing the set gate")
    if engine_cfg.take_profit_rr is not None:
        raise ValueError(
            "engine_cfg enables a fixed take-profit, which no registered "
            "candidate specifies; refusing the set gate")
    if engine_cfg.apply_natr_filter is not False:
        # NATR は filter_derived 候補ごとにランナーが付ける (SP-18 S7)。base に
        # 付いていると ORB ベースライン・overlap 相手まで NATR で汚染される
        raise ValueError(
            "engine_cfg enables the NATR filter, which the runner applies "
            "per filter_derived candidate only; refusing the set gate")
    return engine_cfg


def _check_str(value, name: str) -> None:
    if not isinstance(value, str) or not value:
        raise ValueError(f"{name} must be a non-empty string")


def _normalize_external(external_trades) -> dict[str, tuple] | None:
    """external_trades を {candidate_id: tuple[ReplayTrade, ...]} に固定する。"""
    if external_trades is None:
        return None
    if not isinstance(external_trades, Mapping):
        raise ValueError(
            "external_trades must be a Mapping of candidate_id to a sequence "
            "of ReplayTrade, or None")
    out: dict[str, tuple] = {}
    for cid, trades in external_trades.items():
        if not isinstance(cid, str) or not cid:
            raise ValueError(
                "external_trades keys must be non-empty candidate_id strings")
        if not isinstance(trades, Sequence) or isinstance(trades, (str, bytes)):
            raise ValueError(
                "external_trades values must be sequences of ReplayTrade")
        trades = tuple(trades)
        for t in trades:
            if not isinstance(t, ReplayTrade):
                raise ValueError(
                    "external_trades values must contain only ReplayTrade")
            d = t.trading_date
            if not isinstance(d, date) or isinstance(d, datetime):
                raise ValueError(
                    "external trade trading_date must be date (not datetime)")
        out[cid] = trades
    return out


def _normalize_cand1_inputs(cand1_inputs_by_date) -> dict | None:
    """cand1_inputs_by_date を {date: {code: Cand1TurnoverDayInput}} に固定する。

    SP-19 N7: CAND1 の封印入力 (EIN-2 ビルダー製) の供給口。構造・日付・
    銘柄の対応だけをここで検証し、封印そのものの検証はドライバ側
    (require_official_cand1_turnover_input) に委ねる。
    """
    if cand1_inputs_by_date is None:
        return None
    if not isinstance(cand1_inputs_by_date, Mapping):
        raise ValueError(
            "cand1_inputs_by_date must be a Mapping of date to a Mapping of "
            "code to Cand1TurnoverDayInput, or None")
    out: dict = {}
    for d, per_code in cand1_inputs_by_date.items():
        if not isinstance(d, date) or isinstance(d, datetime):
            raise ValueError(
                "cand1_inputs_by_date keys must be date (not datetime)")
        if not isinstance(per_code, Mapping):
            raise ValueError(
                "cand1_inputs_by_date values must be Mappings of code to "
                "Cand1TurnoverDayInput")
        inner: dict = {}
        for code, inp in per_code.items():
            if not isinstance(code, str) or not code:
                raise ValueError(
                    "cand1_inputs_by_date inner keys must be non-empty "
                    "candidate code strings")
            if not isinstance(inp, Cand1TurnoverDayInput):
                raise ValueError(
                    "cand1_inputs_by_date values must contain only "
                    "Cand1TurnoverDayInput")
            if inp.code != code or inp.evaluation_day != d:
                raise ValueError(
                    "cand1 input code/evaluation_day does not match its "
                    "mapping key; refusing the set gate")
            inner[code] = inp
        out[d] = inner
    return out


def _check_external_dates(external: dict[str, tuple] | None,
                          is_dates: frozenset) -> None:
    if external is None:
        return
    for trades in external.values():
        if any(t.trading_date not in is_dates for t in trades):
            raise ValueError(
                "external trades must lie on IS (Train+Validation) trading "
                "days; refusing the set gate")


# ---------------------------------------------------------------- スナップショット

def _is_terminal(st: dict) -> bool:
    if st["final_outcome"] == OUTCOME_REJECTED:
        return True
    return (type(st["final_stage"]) is int and st["final_stage"] == STAGE_2
            and st["final_outcome"] == OUTCOME_COMPLETED)


def _is_eligible(st: dict) -> bool:
    if not (type(st["final_stage"]) is int and st["final_stage"] == STAGE_2
            and st["final_outcome"] == OUTCOME_COMPLETED):
        return False
    detail = st["stage2_detail"]
    if detail is None or STAGE2_GATE_CODES_KEY not in detail:
        return False  # detail 無し・3キー形式は資格なし
    # 台帳が completed ⇔ validation_ok かつ stage2_gate_ok を強制済み (防御)
    if (detail["validation_codes"] != [VALIDATION_OK]
            or detail[STAGE2_GATE_CODES_KEY] != [STAGE2_GATE_OK]):
        raise ValueError("completed stage 2 trial with failing codes in ledger")
    return True


def _check_external_keys(members, eligible, keys: frozenset) -> None:
    """external_trades のキーが供給規則 (docstring) に合うことを確かめる。"""
    natr_ids = ({m.entry.candidate_id for m in members
                 if m.entry.classification == NATR_CLASS}
                | {c.candidate_id for c in natr_filter.REGISTRY})
    if natr_ids & set(keys):
        # filter_derived は資格の有無を問わずランナーが NATR 有効で再リプレイ
        # する。外部供給で本番リプレイを差し替えない (SP-18 S7)
        raise ValueError(
            "external_trades supplies a filter_derived candidate; "
            "filter_derived trades are always replayed by the runner with "
            "the NATR filter; refusing the set gate")
    # SP-19 N7: 全分類が本番再リプレイ実装済みのため外部供給できる資格候補は
    # 無い (allowed は常に空)。相手 ID の検出だけは全資格候補を対象に残す
    allowed = {m.entry.candidate_id for m in eligible
               if m.entry.classification not in IMPLEMENTED_CLASSES}
    partners = {m.entry.overlap_partner_id for m in eligible
                if m.entry.overlap_partner_id is not None}
    if partners & set(keys):
        # 相手が資格 ORB か否かを問わず、相手列は常にランナーが ORB リプレイする
        raise ValueError(
            "external_trades supplies an overlap partner; overlap partner "
            "trades are always replayed by the runner; refusing the set gate")
    if set(keys) - allowed:
        raise ValueError(
            "external_trades has keys that are not externally computed "
            "eligible candidates; refusing the set gate")


def _read_snapshot(ledger: TrialLedger, *, dataset_digest: str,
                   evaluator_hash: str, aux_dataset_digest: str,
                   rolls_digest: str,
                   external_keys: frozenset | None = None) -> _Snapshot:
    states = ledger.trial_states(dataset_digest)
    if not states:
        raise ValueError("no counted trials for dataset; refusing the set gate")
    members = []
    for st in sorted(states, key=lambda s: s["rule_spec_hash"]):
        if st["evaluator_hash"] != evaluator_hash:
            raise ValueError(
                "counted trial with a different evaluator_hash in the set; "
                "refusing the set gate")
        if not _is_terminal(st):
            raise ValueError(
                "non-terminal trial in the set (not rejected and not stage 2 "
                "completed); refusing the set gate")
        entry = classify_trial(
            candidate_id=st["candidate_id"],
            rule_spec_hash=st["rule_spec_hash"],
            strategy_family=st["strategy_family"],
            exit_variant=st["exit_variant"])
        ledger.check_trial_evaluation_digests(
            dataset_digest=dataset_digest, evaluator_hash=evaluator_hash,
            rule_spec_hash=st["rule_spec_hash"],
            aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)
        detail = st["stage2_detail"]
        if st["is_sharpe"] is not None or detail is not None:
            if detail is None or detail.get("sharpe_basis") != STAGE2_SHARPE_BASIS:
                raise ValueError(
                    "trial is_sharpe/stage2_detail without the fixed "
                    "sharpe_basis; refusing the set gate")
        members.append(_Member(st, entry, _is_eligible(st)))
    eligible = [m for m in members if m.eligible]
    ids = [m.entry.candidate_id for m in eligible]
    if len(set(ids)) != len(ids):
        raise ValueError("multiple completed trials for one candidate_id")
    for m in eligible:
        if m.entry.classification not in IMPLEMENTED_CLASSES:
            if external_keys is None:
                raise ValueError(
                    "eligible candidate of a classification whose set gate "
                    "replay is not implemented (NONORB) and whose trades "
                    "are not supplied; refusing the set gate")
            if m.entry.candidate_id not in external_keys:
                raise ValueError(
                    "eligible candidate of a classification whose replay is "
                    "not implemented and whose trades are not supplied in "
                    "external_trades; refusing the set gate")
        if m.state["is_sharpe"] is None:
            raise ValueError("eligible trial without is_sharpe")
    if external_keys is not None:
        _check_external_keys(members, eligible, external_keys)
    families = sorted({m.entry.strategy_family for m in eligible})
    return _Snapshot(
        fingerprint=ledger.stage2_set_fingerprint(dataset_digest),
        members=tuple(members),
        open_total=ledger.oos_open_counts(dataset_digest),
        open_by_family={f: ledger.oos_open_counts(dataset_digest, f)
                        for f in families},
        latest_row=ledger.latest_stage2_set_gate(dataset_digest,
                                                 evaluator_hash))


def _reuse(snap: _Snapshot, *, aux_dataset_digest: str, rolls_digest: str,
           source_hash: str) -> SetGateRunResult | None:
    row = snap.latest_row
    if row is None:
        return None
    payload = row["stage2_set_gate"]
    if payload["set_fingerprint"] != snap.fingerprint:
        return None  # 失効した行。新たに計算する
    if (row.get("aux_dataset_digest") != aux_dataset_digest
            or row.get("rolls_digest") != rolls_digest):
        raise ValueError(
            "existing set gate row for the current fingerprint has different "
            "evaluation digests; refusing to recompute or reuse")
    if payload["set_gate_source_hash"] != source_hash:
        raise ValueError(
            "existing set gate row for the current fingerprint was computed "
            "by a different set gate source; refusing to recompute or reuse")
    return SetGateRunResult(payload=payload, reused=True)


# ---------------------------------------------------------------- 計算

def _natr_binding(entry: CandidateClassEntry):
    """filter_derived エントリの (spec, OrbParams, θ) を NATR 事前登録台帳から導く。"""
    spec, params, theta = natr_filter.binding_for(entry.candidate_id)
    if spec.exit_variant != entry.exit_variant:
        raise ValueError("registry exit_variant does not match the class table")
    return spec, params, theta


def _orb_params(entry: CandidateClassEntry):
    if entry.classification == NATR_CLASS:
        return _natr_binding(entry)[1]
    specs = _ORB_SPECS.get(entry.classification)
    if specs is None or entry.candidate_id not in specs:
        raise ValueError("no ORB registry spec for the candidate")
    spec = specs[entry.candidate_id]
    if spec.exit_variant != entry.exit_variant:
        raise ValueError("registry exit_variant does not match the class table")
    return spec.orb_params()


def _candidate_engine(entry: CandidateClassEntry,
                      base_engine: EngineConfig) -> EngineConfig:
    """候補ごとの engine をこの1箇所で決める (リプレイと M3 の両方で使う)。

    filter_derived は binding の θ で NATR を有効化し、それ以外 (ORB 系・
    overlap 相手・外部トレード列の候補) は exit_variant だけを差し替える。
    """
    if entry.classification == NATR_CLASS:
        _, _, theta = _natr_binding(entry)
        return replace(base_engine, exit_variant=entry.exit_variant,
                       apply_natr_filter=True, natr_theta=theta)
    return replace(base_engine, exit_variant=entry.exit_variant)


def _reversal_pairs(eligible, is_trades: dict) -> list[tuple[str, str]]:
    groups: dict[tuple, dict[str, str]] = {}
    for m in eligible:
        e = m.entry
        suffix = "-" + e.exit_variant
        if not e.candidate_id.endswith(suffix) or e.candidate_id == suffix:
            raise ValueError("cannot derive the E0/E4 pair from candidate_id")
        key = (e.classification, e.strategy_family,
               e.candidate_id[:-len(suffix)])
        group = groups.setdefault(key, {})
        if e.exit_variant in group:
            raise ValueError("duplicate exit_variant in an E0/E4 pair group")
        group[e.exit_variant] = m.state["rule_spec_hash"]
    pairs: list[tuple[str, str]] = []
    for key in sorted(groups):
        g = groups[key]
        if set(g) != {"E0", "E4"}:
            continue
        rep = compute_pair_diff(is_trades[g["E0"]], is_trades[g["E4"]])
        if rep.status != "evaluated" or type(rep.reversal) is not bool:
            raise ValueError("E0/E4 pair difference could not be evaluated")
        if rep.reversal:
            pairs.append((g["E0"], g["E4"]))
    return pairs


def _remaining(limit: int, used) -> int:
    if type(used) is not int or used < 0:
        raise ValueError("oos open count must be a non-negative int")
    left = limit - used
    if left < 0:
        raise ValueError("OOS open count exceeds the K-2 limit")
    return left


_SHARPE_MISMATCH = ("recomputed IS-Train sharpe does not match the ledger; "
                    "refusing the set gate")
_PARTNER_SHARPE_MISMATCH = (
    "recomputed IS-Train sharpe of the overlap partner does not match its "
    "ledger trial; refusing the set gate")


def _check_train_sharpe(days, train_trades, math_cfg, is_sharpe,
                        message: str) -> None:
    series = _train_return_series(days, train_trades, math_cfg.capital_c2)
    if _sharpe_text(series) != is_sharpe:
        raise ValueError(message)


def _replay_candidate(entry: CandidateClassEntry, is_sharpe, *,
                      engine: EngineConfig, days, train_days, is_days,
                      cost_cfg, math_cfg, locked,
                      mismatch_message: str, external_intents=None,
                      orb_params=None) -> tuple:
    """エントリを Train で回して台帳 is_sharpe と照合し、IS全域列を返す。

    資格 ORB 候補・資格 filter_derived 候補 (NATR 有効 engine) と、資格で
    ない overlap 相手 (台帳試行の is_sharpe と照合) がこの1経路を通る (層
    リプレイ口の呼び出しは Train／IS全域の2箇所)。engine は呼び出し側が
    _candidate_engine で決めたものを受け取る。
    external_intents (SP-19 N7、NONORB 資格候補のみ): IS 全域ぶんの意図を
    受け取り、Train リプレイへは Train 日の部分集合だけを渡す。orb_params
    は外部インテント駆動ではシグナルに使われないため呼び出し側が既定値を
    明示する (None なら凍結表・台帳から引く)。
    """
    replay_kw = dict(
        orb_params=_orb_params(entry) if orb_params is None else orb_params,
        cost_cfg=cost_cfg, math_cfg=math_cfg, locked=locked,
        engine_cfg=engine)
    if external_intents is None:
        train_kw: dict = {}
        is_kw: dict = {}
    else:
        train_dates = frozenset(d.trading_date for d in train_days)
        train_kw = {"external_intents": {
            d: v for d, v in external_intents.items() if d in train_dates}}
        is_kw = {"external_intents": external_intents}
    train_trades = tuple(_run_layer_result(
        train_days, **train_kw, **replay_kw).trades)
    _check_train_sharpe(days, train_trades, math_cfg, is_sharpe,
                        mismatch_message)
    return tuple(_run_layer_result(is_days, **is_kw, **replay_kw).trades)


def _nonorb_intents(entry: CandidateClassEntry, rule_spec_hash: str, *,
                      is_days, cand1_inputs: dict | None) -> dict:
    """NONORB 資格候補の IS 全域 external_intents をドライバで作る (SP-19 N7)。

    パラメータは凍結分類表の rule_spec_hash から N1 バインディングで束縛する。
    CAND3 は DayInput だけから、CAND1 は封印入力 (cand1_inputs_by_date) だけ
    から意図を作る。OOS 日は is_days に含まれないため一切触れない。
    """
    binding = nonorb_binding.binding_for_hash(entry.candidate_id,
                                              rule_spec_hash)
    intents: dict = {}
    if isinstance(binding.params, SessionMomentumParams):
        for day in is_days:
            res = cand3_intents_for_binding(day, binding)
            intents[day.trading_date] = tuple(
                to_order_intent(i) for i in res.intents)
        return intents
    if isinstance(binding.params, VwapPullbackParams):
        if cand1_inputs is None:
            raise ValueError(
                "CAND1 candidate is eligible but cand1_inputs_by_date is "
                "not supplied; refusing the set gate")
        for day in is_days:
            per_code = cand1_inputs.get(day.trading_date)
            if per_code is None:
                raise ValueError(
                    "CAND1 candidate is eligible but cand1_inputs_by_date "
                    "has no entry for an IS trading day; refusing the set "
                    "gate")
            day_intents: list = []
            for code in sorted(per_code):
                day_intents.extend(
                    cand1_intents_for_binding(per_code[code], binding))
            intents[day.trading_date] = tuple(day_intents)
        return intents
    raise ValueError("no NONORB replay binding for the candidate")


def _partner_members(snap: _Snapshot, eligible) -> dict[str, _Member]:
    """資格でない overlap 相手ごとに、照合に使う台帳試行 (is_sharpe あり) を引く。

    相手が資格 ORB 候補ならそのリプレイを再利用するので対象外。資格でない
    相手は同じスナップショット内に is_sharpe を持つ試行がちょうど1件ある
    ことを要求する (outcome は問わない)。リプレイ前に判定する。
    """
    eligible_ids = {m.entry.candidate_id for m in eligible
                    if m.entry.classification in ORB_CLASSES}
    out: dict[str, _Member] = {}
    for m in eligible:
        pid = m.entry.overlap_partner_id
        # overlap 相手を持つのは nonorb_independent (CAND1) だけ。SP-19 N7 で
        # NONORB も IMPLEMENTED_CLASSES に入ったため、分類の実装有無ではなく
        # overlap_partner_id の有無で判定する
        if (m.entry.classification != NONORB_CLASS or pid is None
                or pid in eligible_ids or pid in out):
            continue
        found = [p for p in snap.members if p.entry.candidate_id == pid
                 and p.state["is_sharpe"] is not None]
        if not found:
            raise ValueError(
                "overlap partner has no ledger trial with is_sharpe in the "
                "set to verify its replay against; refusing the set gate")
        if len(found) != 1:
            raise ValueError(
                "overlap partner has several ledger trials with is_sharpe "
                "in the set; refusing the set gate")
        if found[0].entry.classification not in ORB_CLASSES:
            raise ValueError(
                "overlap partner is not an ORB candidate; refusing the set "
                "gate")
        out[pid] = found[0]
    return out


def _compute_payload(days, snap: _Snapshot, *, ledger: TrialLedger,
                     dataset_digest: str, external: dict | None,
                     cand1_inputs: dict | None, cost_cfg,
                     math_cfg, locked, base_engine: EngineConfig,
                     source_hash: str) -> dict:
    dates = _validate_days(days)
    layers = split_layers(dates)
    train_dates = frozenset(layers[LAYER_TRAIN])
    _check_external_dates(external, frozenset(
        layers[LAYER_TRAIN] + layers[LAYER_VALIDATION]))
    train_days = filter_days(days, layers[LAYER_TRAIN])
    is_days = filter_days(days, layers[LAYER_TRAIN] + layers[LAYER_VALIDATION])
    days_by_date = {d.trading_date: d for d in is_days}
    eligible = [m for m in snap.members if m.eligible]
    partner_members = _partner_members(snap, eligible)
    replay_args = dict(days=days, train_days=train_days, is_days=is_days,
                       cost_cfg=cost_cfg, math_cfg=math_cfg, locked=locked)

    is_trades: dict[str, tuple] = {}
    orb_trades: dict[str, tuple] = {}   # candidate_id -> IS全域 (ORB のみ)
    cost_inputs: dict[str, tuple] = {}
    for m in eligible:
        h, e = m.state["rule_spec_hash"], m.entry
        # 候補別 engine (filter_derived は NATR 有効)。リプレイと M3 で共用する
        engine = _candidate_engine(e, base_engine)
        if e.classification == NONORB_CLASS:
            intents = _nonorb_intents(e, h, is_days=replay_args["is_days"],
                                      cand1_inputs=cand1_inputs)
            trades = _replay_candidate(
                e, m.state["is_sharpe"], engine=engine,
                external_intents=intents, orb_params=OrbParams(),
                mismatch_message=_SHARPE_MISMATCH, **replay_args)
        elif e.classification in IMPLEMENTED_CLASSES:
            trades = _replay_candidate(e, m.state["is_sharpe"], engine=engine,
                                       mismatch_message=_SHARPE_MISMATCH,
                                       **replay_args)
            if e.classification in ORB_CLASSES:
                orb_trades[e.candidate_id] = trades
        else:
            if external is None or e.candidate_id not in external:
                raise ValueError(  # スナップショットで弾き済み (防御)
                    "eligible candidate whose replay is not implemented and "
                    "whose trades are not supplied; refusing the set gate")
            trades = external[e.candidate_id]
            train_trades = tuple(t for t in trades
                                 if t.trading_date in train_dates)
            _check_train_sharpe(days, train_trades, math_cfg,
                                m.state["is_sharpe"], _SHARPE_MISMATCH)
        metas = m3_metas_from_replay(days_by_date, trades, engine_cfg=engine)
        is_trades[h] = trades
        cost_inputs[h] = (trades, metas)

    minimax: dict[str, Decimal | None] = {}
    inversions: frozenset[str] = frozenset()
    if cost_inputs:
        report = evaluate_cost_stability(cost_inputs, cost_cfg)
        for ev in report.candidates:
            if ev.passes_m3_gate is not True:
                raise ValueError(
                    "recomputed M3 cost gate fails for a trial recorded as "
                    "stage2_gate_ok; refusing the set gate")
            minimax[ev.key] = ev.minimax_pf
        if set(minimax) != set(cost_inputs):
            raise ValueError("cost evaluation does not cover the candidates")
        inversions = frozenset(report.rank_inversions)
    pairs = _reversal_pairs(eligible, is_trades)

    states = [m.state for m in snap.members]
    rg3_inputs: dict[str, object] = {}
    overlap_inputs: dict[str, object] = {}
    for m in eligible:
        h, e = m.state["rule_spec_hash"], m.entry
        if e.classification == "filter_derived":
            rg3_inputs[h] = sp17_set_inputs.build_rg3_inputs(
                candidate_trades=is_trades[h], dates=dates, ledger=ledger,
                dataset_digest=dataset_digest, candidate_entry=e,
                states=states)
        elif (e.classification == "nonorb_independent"
              and e.overlap_partner_id is not None):
            pid = e.overlap_partner_id
            if pid not in orb_trades:
                # 資格でない相手: 台帳試行の Train Sharpe と照合してから IS全域列
                # を作る (+0 行は作らない)。資格 ORB の相手は上の結果を再利用
                pm = partner_members.get(pid)
                if pm is None:
                    raise ValueError(  # _partner_members で弾き済み (防御)
                        "overlap partner has no ledger trial to verify its "
                        "replay against; refusing the set gate")
                # 相手は ORB 系 (_partner_members で検証済み) = NATR を付けない
                orb_trades[pid] = _replay_candidate(
                    pm.entry, pm.state["is_sharpe"],
                    engine=_candidate_engine(pm.entry, base_engine),
                    mismatch_message=_PARTNER_SHARPE_MISMATCH, **replay_args)
            overlap_inputs[h] = sp17_set_inputs.build_overlap_inputs(
                candidate_trades=is_trades[h], partner_trades=orb_trades[pid])

    remaining_total = _remaining(OOS_OPEN_TOTAL_LIMIT, snap.open_total)
    remaining_by_family = {f: _remaining(OOS_OPEN_FAMILY_LIMIT, n)
                           for f, n in snap.open_by_family.items()}

    evals = []
    for m in snap.members:
        st, e = m.state, m.entry
        if m.eligible:
            h = st["rule_spec_hash"]
            evals.append(MemberEval(
                rule_spec_hash=h, candidate_id=e.candidate_id,
                strategy_family=e.strategy_family,
                classification=e.classification, eligible_stage2=True,
                minimax_pf=minimax[h], rg3=rg3_inputs.get(h),
                overlap=overlap_inputs.get(h),
                rank_inversion=h in inversions))
        else:
            evals.append(MemberEval(
                rule_spec_hash=st["rule_spec_hash"],
                candidate_id=e.candidate_id,
                strategy_family=e.strategy_family,
                classification=e.classification, eligible_stage2=False))
    result = stage2_set_codes(
        evals, remaining_total=remaining_total,
        remaining_by_family=remaining_by_family,
        unresolved_reversal_pairs=pairs)
    return {
        "set_fingerprint": snap.fingerprint,
        "members": [{"rule_spec_hash": sm.rule_spec_hash,
                     "candidate_id": sm.candidate_id,
                     "codes": list(sm.codes)} for sm in result.members],
        "selected": list(result.selected),
        "set_gate_source_hash": source_hash,
    }


# ---------------------------------------------------------------- 記録

def _record_center_zero_row(ledger: TrialLedger, st: dict, *,
                            aux_dataset_digest: str,
                            rolls_digest: str) -> dict:
    """資格候補1件の再リプレイを stress_sensitivity の +0 行1本で記録する。"""
    return ledger.record(
        KIND_STRESS_SENSITIVITY, dataset_digest=st["dataset_digest"],
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest,
        evaluator_hash=st["evaluator_hash"],
        rule_spec_hash=st["rule_spec_hash"],
        strategy_family=st["strategy_family"], stage=STAGE_2,
        candidate_id=st["candidate_id"], exit_variant=st["exit_variant"],
        is_sharpe=None, adopted_as_center=False, config_snapshot=None,
        outcome=None, return_series=None, futility_detail=None,
        stage2_detail=None)


def _latest_seq(row: dict | None):
    return None if row is None else row.get("seq")


# ---------------------------------------------------------------- 入口

def run_stage2_set_gate(
        days, *, ledger: TrialLedger, dataset_digest: str,
        aux_dataset_digest: str, rolls_digest: str,
        expected_evaluator_hash: str, cost_cfg: CostConfig,
        math_cfg: G1MathConfig, locked, engine_cfg, expected_oos_days,
        external_trades=None, cand1_inputs_by_date=None) -> SetGateRunResult:
    """候補集合ゲートを計算して台帳へ1行記録する (docstring 参照)。"""
    if not isinstance(ledger, TrialLedger):
        raise ValueError("ledger must be TrialLedger")
    if not isinstance(expected_evaluator_hash, str):
        raise ValueError("expected_evaluator_hash must be a string")
    evaluator_hash = compute_stage2_evaluator_hash()
    if evaluator_hash != expected_evaluator_hash:
        raise ValueError("evaluator_hash mismatch; refusing the set gate")
    for value, name in ((dataset_digest, "dataset_digest"),
                        (aux_dataset_digest, "aux_dataset_digest"),
                        (rolls_digest, "rolls_digest")):
        _check_str(value, name)
    if not isinstance(cost_cfg, CostConfig):
        raise ValueError("cost_cfg must be CostConfig")
    if cost_cfg.cost_multiplier != Decimal("1"):
        raise ValueError("cost_cfg.cost_multiplier must be 1 for the set gate")
    if not isinstance(math_cfg, G1MathConfig):
        raise ValueError("math_cfg must be G1MathConfig")
    base_engine = _base_engine(engine_cfg)
    external = _normalize_external(external_trades)
    cand1_inputs = _normalize_cand1_inputs(cand1_inputs_by_date)
    # SP-18: days の OOS 窓が凍結窓と一致することを、台帳を読む前・再利用で
    # 早期 return する前に照合する (不一致・不正な expected は ValueError)
    oos_layers = split_layers(_validate_days(days))
    _check_expected_oos_window(filter_days(days, oos_layers[LAYER_OOS]),
                               expected_oos_days)
    source_hash = compute_set_gate_source_hash()
    key = dict(dataset_digest=dataset_digest, evaluator_hash=evaluator_hash,
               aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)

    with ledger.transaction():
        snap = _read_snapshot(
            ledger, **key,
            external_keys=None if external is None else frozenset(external))
    reused = _reuse(snap, aux_dataset_digest=aux_dataset_digest,
                    rolls_digest=rolls_digest, source_hash=source_hash)
    if reused is not None:
        return reused

    # SP-19 N7: CAND1 資格候補があるのに封印入力が不足していれば、どの候補の
    # リプレイも始める前に拒否する (入力不足を Sharpe 不一致に化けさせない)
    if any(m.eligible and m.entry.candidate_id in CAND1_CANDIDATE_IDS
           for m in snap.members):
        if cand1_inputs is None:
            raise ValueError(
                "CAND1 candidate is eligible but cand1_inputs_by_date is "
                "not supplied; refusing the set gate")
        is_layers = split_layers(_validate_days(days))
        is_dates = (frozenset(is_layers[LAYER_TRAIN])
                    | frozenset(is_layers[LAYER_VALIDATION]))
        if not is_dates <= frozenset(cand1_inputs):
            raise ValueError(
                "CAND1 candidate is eligible but cand1_inputs_by_date has "
                "no entry for an IS trading day; refusing the set gate")

    payload = _compute_payload(
        days, snap, ledger=ledger, dataset_digest=dataset_digest,
        external=external, cand1_inputs=cand1_inputs, cost_cfg=cost_cfg,
        math_cfg=math_cfg,
        locked=locked, base_engine=base_engine, source_hash=source_hash)

    with ledger.transaction():
        families = sorted(snap.open_by_family)
        if (ledger.stage2_set_fingerprint(dataset_digest) != snap.fingerprint
                or ledger.oos_open_counts(dataset_digest) != snap.open_total
                or {f: ledger.oos_open_counts(dataset_digest, f)
                    for f in families} != snap.open_by_family
                or _latest_seq(ledger.latest_stage2_set_gate(
                    dataset_digest, evaluator_hash))
                != _latest_seq(snap.latest_row)):
            raise ValueError(
                "ledger changed during the set gate computation; "
                "refusing to record")
        for m in snap.members:
            if m.eligible:
                _record_center_zero_row(
                    ledger, m.state, aux_dataset_digest=aux_dataset_digest,
                    rolls_digest=rolls_digest)
        row = ledger.record(
            KIND_STAGE2_SET_GATE, dataset_digest=dataset_digest,
            evaluator_hash=evaluator_hash,
            aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest,
            stage2_set_gate=payload)
    return SetGateRunResult(payload=row["stage2_set_gate"], reused=False)
