"""試行台帳 (trial_ledger.jsonl) と開始前ハッシュ強制停止 — PLAN.md K-1.

Stage1/2/3 の全実行 (途中棄却を含む) を append-only の JSONL 台帳へ機械
記録し、DSR 算出に必要な IS Sharpe 分散 Var[SR_IS] と系統別試行回数 n_f を
自動集計する。trial_ledger は全実行の不可変監査ログ (DSR 母数の単一真実源)
であり、棄却仮説の再試行禁止レジストリ strategy_graveyard とは別物。

計上区分 (コードで固定):
  - candidate_eval     : N_IS に +1。ただし (dataset_digest, evaluator_hash,
                         rule_spec_hash) が既存の計上済みレコードと完全一致
                         する再実行は +0 (重複除外)。
  - oos_unseal         : OOS 開封枠 K_OOS に +1 (常に計上)。
  - stress_sensitivity : コスト2倍・±20% 感度は +0。ただし ±20% 近傍値を新中心
                         として採用した場合 (adopted_as_center=True) は
                         kind="candidate_eval" として記録し、candidate_eval と
                         同じ重複規則で +1 を強制計上する。
  - control_repeat     : V-1 対照反復。常に非計上。

台帳の書き込みは OosVault (g1_runner) と同じ作法: fcntl.flock の排他ロック
内で「読み込み → 判定 → 追記 → flush + fsync」を原子的に行う。キーの前後
空白・非文字列は正規化せず ValueError で fail-closed に拒否する。

現物限定・ブラックリストには触れない。実口座接続・実発注のコードは含まない。
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import threading
from contextlib import contextmanager
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from statistics import NormalDist
from typing import Iterable, Mapping
from zoneinfo import ZoneInfo

from .ein4_digest_gate import EvaluationDigests, count_oos_unseals

JST = ZoneInfo("Asia/Tokyo")

KIND_CANDIDATE_EVAL = "candidate_eval"
KIND_OOS_UNSEAL = "oos_unseal"
KIND_STRESS_SENSITIVITY = "stress_sensitivity"
KIND_CONTROL_REPEAT = "control_repeat"
KIND_CONFIG_SNAPSHOT = "config_snapshot"
KIND_STAGE2_SET_GATE = "stage2_set_gate"
RUN_KINDS = frozenset({KIND_CANDIDATE_EVAL, KIND_OOS_UNSEAL,
                       KIND_STRESS_SENSITIVITY, KIND_CONTROL_REPEAT,
                       KIND_CONFIG_SNAPSHOT, KIND_STAGE2_SET_GATE})
STAGE_1 = 1
STAGE_FUTILITY = 1.5
STAGE_2 = 2
STAGE_3 = 3
IS_STAGES = frozenset({STAGE_1, STAGE_FUTILITY, STAGE_2})
STAGES = frozenset({STAGE_1, STAGE_FUTILITY, STAGE_2, STAGE_3})

OUTCOME_COMPLETED = "completed"
OUTCOME_REJECTED = "rejected"
OUTCOMES = frozenset({OUTCOME_COMPLETED, OUTCOME_REJECTED})

EULER_MASCHERONI = 0.5772156649015329

# IMP-2: 試行ログの正規記録先。実行場所ごとの台帳分散で DSR 母数が
# 割れないよう、プロジェクト直下からの相対パスをコードで固定する。
TRIAL_LEDGER_RELATIVE_PATH = Path("data/trial_ledger.jsonl")


def default_trial_ledger_path(project_root: Path) -> Path:
    """プロジェクト直下を基準に正規の試行台帳パスを返す。"""
    if project_root is None or not str(project_root).strip():
        raise ValueError("project_root must not be empty")
    return Path(project_root) / TRIAL_LEDGER_RELATIVE_PATH


# ---------------------------------------------------------------- 検証ヘルパー

def _validate_key(value, name: str) -> None:
    # 前後空白付きキーは別キーとして集計され重複除外・計上を回避できるため、
    # 正規化せず fail-closed で拒否する (OosVault と同じ規則)。
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value or not value.strip():
        raise ValueError(f"{name} must not be empty")
    if value != value.strip():
        raise ValueError(f"{name} must not have leading/trailing whitespace")


def _to_finite_decimal(value, name: str) -> Decimal:
    # bool は int のサブクラスだが Sharpe として意味を持たないため拒否する。
    if isinstance(value, bool):
        raise ValueError(f"{name} must not be bool")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, (int, str)):
        try:
            d = Decimal(value.strip() if isinstance(value, str) else value)
        except (InvalidOperation, ValueError) as e:
            raise ValueError(f"{name} is not Decimal-convertible: {value!r}") from e
    elif isinstance(value, float):
        # 二進誤差の桁を持ち込まないよう repr 経由で変換する。
        d = Decimal(repr(value))
    else:
        raise ValueError(f"{name} is not Decimal-convertible: {type(value).__name__}")
    if not d.is_finite():
        raise ValueError(f"{name} must be finite")
    return d


def _validate_stage(stage) -> int | float:
    # bool (int サブクラス) や 1.0/2.0 等の float 混入を拒否し、
    # int の 1/2/3 と Stage 1.5 futility 用の float 1.5 のみ許可する。
    if type(stage) is int and stage in (STAGE_1, STAGE_2, STAGE_3):
        return stage
    if type(stage) is float and stage == STAGE_FUTILITY:
        return stage
    raise ValueError(f"stage must be one of [1, 1.5, 2, 3]: {stage!r}")


def _validate_return_series(return_series) -> list[str] | None:
    if return_series is None:
        return None
    if not isinstance(return_series, (list, tuple)):
        raise ValueError("return_series must be a list or tuple of finite numbers")
    if len(return_series) == 0:
        raise ValueError("return_series must not be empty")
    return [str(_to_finite_decimal(v, f"return_series[{i}]"))
            for i, v in enumerate(return_series)]


def _validate_futility_detail(detail) -> dict:
    """Stage 1.5 futility の判定詳細を検証し、JSON往復した深いコピーを返す。

    空でない Mapping で、JSON 往復の前後で値が等しいものだけを受ける。
    非JSON値 (Decimal 等)・NaN/Inf・循環参照は拒否し、往復で意味が
    変わる入力 (非文字列キー・tuple) も黙って変換せず拒否する。
    文言には値の repr を出さない。
    """
    if not isinstance(detail, Mapping):
        raise ValueError("futility_detail must be a Mapping")
    if not detail:
        raise ValueError("futility_detail must not be empty")
    plain = dict(detail)
    try:
        stored = json.loads(json.dumps(plain, sort_keys=True, ensure_ascii=False,
                                       allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        raise ValueError(
            "futility_detail must be JSON-serializable "
            "(no non-JSON values, NaN/Infinity, or circular references)") from None
    if stored != plain:
        raise ValueError(
            "futility_detail changes on JSON round trip "
            "(non-string keys or tuples are not allowed)")
    return stored


def _futility_detail_canon(detail: dict | None) -> str | None:
    # 1 と 1.0、True と 1 を同一視しないよう、比較は正規化 JSON 文字列で行う。
    if detail is None:
        return None
    return json.dumps(detail, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"))


def _read_futility_detail(r: Mapping, stage) -> dict | None:
    # 欄の無い旧行は None。Stage 1.5 以外に付いた detail は改竄として拒否する。
    detail = r.get("futility_detail")
    if detail is None:
        return None
    if stage != STAGE_FUTILITY:
        raise ValueError("futility_detail is only valid at stage 1.5")
    return _validate_futility_detail(detail)


# SP-11: Stage 2 の明細欄。数値明細が入る経路を構造的に塞ぐため、キーと型を固定する。
STAGE2_DETAIL_KEYS = frozenset({"validation_codes", "sharpe_basis",
                                "sharpe_observations"})
VALIDATION_OK = "validation_ok"
_STAGE2_DETAIL_PLACEMENT = "stage2_detail is only valid for candidate_eval at stage 2"
_STAGE2_DETAIL_PREREQ = ("stage2_detail requires a prior stage 1.5 completed "
                         "record with futility_detail in the same trial")

# SP-13 L1: Stage 2 通過ゲート (±20%感度・V-1対照・M3コスト) の合否コード。
# 4キー形式 (STAGE2_DETAIL_KEYS + gate_codes) の stage2_detail だけが持つ。
# 台帳に残すのは合否コードだけで、集計値・明細は残さない。コードの値から
# ゲートを再判定することはできない (再現は同じ引数での再実行に限られる)。
STAGE2_GATE_CODES_KEY = "gate_codes"
STAGE2_DETAIL_KEYS_WITH_GATE = STAGE2_DETAIL_KEYS | {STAGE2_GATE_CODES_KEY}
STAGE2_GATE_OK = "stage2_gate_ok"
# 不合格コードの正規順 (この順で並べたものだけを受ける)。
STAGE2_GATE_FAILURE_CODES = (
    "stage2_sensitivity_pm20_failed",
    "stage2_v1_control_failed",
    "stage2_v1_control_not_evaluated",
    "stage2_m3_cost_gate_failed",
    "stage2_m3_cost_gate_not_evaluated",
)
STAGE2_GATE_CODES = frozenset((STAGE2_GATE_OK,) + STAGE2_GATE_FAILURE_CODES)
# 同一ゲートで「評価して不合格」と「評価できず」は意味上両立しないため併記を拒否する。
_STAGE2_GATE_EXCLUSIVE_PAIRS = (
    ("stage2_v1_control_failed", "stage2_v1_control_not_evaluated"),
    ("stage2_m3_cost_gate_failed", "stage2_m3_cost_gate_not_evaluated"),
)


def validate_stage2_gate_codes(codes) -> list[str]:
    """Stage 2 通過ゲートの合否コード列を検証し、コピーした list を返す (SP-13)。

    台帳の stage2_detail.gate_codes と同じ規約 (validation_codes と同じ
    型規約で list のみ。tuple 等は呼び出し側で list にしてから渡す):
    空でない str の list、重複なし、STAGE2_GATE_CODES の既知コードのみ、
    "stage2_gate_ok" は単独時のみ、不合格コードは
    STAGE2_GATE_FAILURE_CODES の正規順、同一ゲートの failed と
    not_evaluated の併記は拒否。文言には値の repr を出さない。
    """
    if not isinstance(codes, list) or not codes:
        raise ValueError("stage2_detail.gate_codes must be a non-empty list")
    if not all(isinstance(c, str) for c in codes):
        raise ValueError("stage2_detail.gate_codes must contain only strings")
    if len(set(codes)) != len(codes):
        raise ValueError("stage2_detail.gate_codes must not contain duplicates")
    if not all(c in STAGE2_GATE_CODES for c in codes):
        raise ValueError("stage2_detail.gate_codes contains an unknown code")
    if STAGE2_GATE_OK in codes:
        if len(codes) != 1:
            raise ValueError(
                "stage2_detail.gate_codes: stage2_gate_ok must not be "
                "combined with other codes")
        return list(codes)
    order = [STAGE2_GATE_FAILURE_CODES.index(c) for c in codes]
    if order != sorted(order):
        raise ValueError(
            "stage2_detail.gate_codes must follow the canonical order")
    for a, b in _STAGE2_GATE_EXCLUSIVE_PAIRS:
        if a in codes and b in codes:
            raise ValueError(
                "stage2_detail.gate_codes must not combine failed and "
                "not_evaluated for the same gate")
    return list(codes)


def stage2_detail_has_gate_codes(detail: Mapping) -> bool:
    """検証済み stage2_detail が4キー形式 (gate_codes あり) なら True。"""
    return STAGE2_GATE_CODES_KEY in detail


def _check_stage2_outcome(detail: Mapping, outcome) -> None:
    # SP-13: 4キー形式では completed ⇔ validation_ok かつ stage2_gate_ok。
    # 3キー形式 (SP-11) の outcome 整合は従来どおり検査しない
    # (読み取り互換を維持し、OOS 受入で遮断する)。
    if not stage2_detail_has_gate_codes(detail):
        return
    passed = (detail["validation_codes"] == [VALIDATION_OK]
              and detail[STAGE2_GATE_CODES_KEY] == [STAGE2_GATE_OK])
    expected = OUTCOME_COMPLETED if passed else OUTCOME_REJECTED
    if outcome != expected:
        raise ValueError(
            "stage2_detail with gate_codes requires outcome=completed if and "
            "only if validation_codes is [validation_ok] and gate_codes is "
            "[stage2_gate_ok] (otherwise outcome=rejected)")


def _validate_stage2_detail(detail) -> dict:
    """Stage 2 明細を検証し、JSON往復した深いコピーを返す (SP-11／SP-13 L1)。

    キーはちょうど STAGE2_DETAIL_KEYS (3キー形式、SP-11) か、
    STAGE2_DETAIL_KEYS_WITH_GATE (4キー形式、SP-13) のどちらか。
    validation_codes は空でない重複無しの str リストで "validation_ok" は
    単独時のみ。gate_codes は validate_stage2_gate_codes で検証する。
    sharpe_basis は空でない str、sharpe_observations は 2 以上の int
    (bool 不可)。往復で変わる入力は拒否し、文言には値の repr を出さない。
    outcome との整合は呼び出し側 (_check_stage2_outcome) で検査する。
    """
    if not isinstance(detail, Mapping):
        raise ValueError("stage2_detail must be a Mapping")
    plain = dict(detail)
    if set(plain) not in (STAGE2_DETAIL_KEYS, STAGE2_DETAIL_KEYS_WITH_GATE):
        raise ValueError(
            f"stage2_detail keys must be exactly {sorted(STAGE2_DETAIL_KEYS)} "
            f"or {sorted(STAGE2_DETAIL_KEYS_WITH_GATE)}")
    if STAGE2_GATE_CODES_KEY in plain:
        validate_stage2_gate_codes(plain[STAGE2_GATE_CODES_KEY])
    codes = plain["validation_codes"]
    if not isinstance(codes, list) or not codes:
        raise ValueError("stage2_detail.validation_codes must be a non-empty list")
    if not all(isinstance(c, str) for c in codes):
        raise ValueError("stage2_detail.validation_codes must contain only strings")
    if len(set(codes)) != len(codes):
        raise ValueError("stage2_detail.validation_codes must not contain duplicates")
    if VALIDATION_OK in codes and len(codes) != 1:
        raise ValueError(
            "stage2_detail.validation_codes: validation_ok must not be "
            "combined with other codes")
    basis = plain["sharpe_basis"]
    if not isinstance(basis, str) or not basis:
        raise ValueError("stage2_detail.sharpe_basis must be a non-empty string")
    obs = plain["sharpe_observations"]
    if isinstance(obs, bool) or not isinstance(obs, int) or obs < 2:
        raise ValueError("stage2_detail.sharpe_observations must be an int >= 2")
    try:
        stored = json.loads(json.dumps(plain, sort_keys=True, ensure_ascii=False,
                                       allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        raise ValueError("stage2_detail must be JSON-serializable") from None
    if stored != plain:
        raise ValueError("stage2_detail changes on JSON round trip")
    return stored


def _read_stage2_detail(r: Mapping, stage) -> dict | None:
    # 欄の無い旧行は None。candidate_eval (要求種別も candidate_eval) の
    # int 2 以外に付いた detail は改竄として拒否する。
    detail = r.get("stage2_detail")
    if detail is None:
        return None
    if (r.get("kind") != KIND_CANDIDATE_EVAL
            or r.get("requested_run_kind") != KIND_CANDIDATE_EVAL
            or type(stage) is not int or stage != STAGE_2):
        raise ValueError(_STAGE2_DETAIL_PLACEMENT)
    stored = _validate_stage2_detail(detail)
    # SP-13: 4キー形式は読み取り時 (追記前の fold 照合を含む) にも outcome 整合を検査する。
    _check_stage2_outcome(stored, r.get("outcome"))
    return stored


# SP-15 L1: Stage 2→3 送り出しの候補集合ゲート行。台帳に残すのは合否
# コード・順位 (selected の並び) ・fingerprint だけで、PF・往復数・損益等の
# 数値は一切残さない (Validation が混ざる集計値の情報遮断、SP-13 と同じ)。
# 形式検査しかできないため、手書き行が実際にゲートを計算した結果である
# ことまでは保証しない (SP-13 の gate_codes と同じ限界)。
STAGE2_SET_GATE_KEYS = frozenset({"set_fingerprint", "members", "selected",
                                  "set_gate_source_hash"})
STAGE2_SET_MEMBER_KEYS = frozenset({"rule_spec_hash", "candidate_id", "codes"})
SP15_SELECTED = "sp15_selected"
SP15_INELIGIBLE = "sp15_ineligible_stage2"
SP15_DIAG_RANK_INVERSION = "sp15_diag_rank_inversion"
# コードの正規順 (この順で並べたものだけを受ける)。
STAGE2_SET_CODES = (
    SP15_SELECTED,
    SP15_INELIGIBLE,
    "sp15_rg3_round_trips_failed",
    "sp15_rg3_dsr_failed",
    "sp15_rg3_not_evaluated",
    "sp15_nonorb_overlap_skip",
    "sp15_minimax_not_evaluated",
    "sp15_not_selected_rank",
    "sp15_k2_capacity_blocked",
    SP15_DIAG_RANK_INVERSION,
)
_SHA256_HEX = re.compile(r"^[0-9a-f]{64}$")


def validate_stage2_set_codes(codes) -> list[str]:
    """集合ゲートの候補別コード列を検証し、コピーした list を返す (SP-15)。

    空でない str の list、重複なし、STAGE2_SET_CODES の既知コードのみ、
    正規順。sp15_ineligible_stage2 は単独のみ、診断コード
    sp15_diag_rank_inversion は単独不可 (合否を表さない)、
    sp15_selected は不合格・見送り・枠外コードと併記不可 (診断とは可)。
    文言には値の repr を出さない。
    """
    if not isinstance(codes, list) or not codes:
        raise ValueError("stage2_set_gate codes must be a non-empty list")
    if not all(isinstance(c, str) for c in codes):
        raise ValueError("stage2_set_gate codes must contain only strings")
    if len(set(codes)) != len(codes):
        raise ValueError("stage2_set_gate codes must not contain duplicates")
    if not all(c in STAGE2_SET_CODES for c in codes):
        raise ValueError("stage2_set_gate codes contains an unknown code")
    order = [STAGE2_SET_CODES.index(c) for c in codes]
    if order != sorted(order):
        raise ValueError("stage2_set_gate codes must follow the canonical order")
    if SP15_INELIGIBLE in codes and len(codes) != 1:
        raise ValueError(
            "stage2_set_gate codes: sp15_ineligible_stage2 must stand alone")
    if codes == [SP15_DIAG_RANK_INVERSION]:
        raise ValueError(
            "stage2_set_gate codes: diagnostic code must not stand alone")
    if SP15_SELECTED in codes and any(
            c not in (SP15_SELECTED, SP15_DIAG_RANK_INVERSION) for c in codes):
        raise ValueError(
            "stage2_set_gate codes: sp15_selected must not be combined "
            "with failure, skip, or capacity codes")
    return list(codes)


def _reject_numbers(value) -> None:
    if isinstance(value, (bool, int, float)):
        raise ValueError("stage2_set_gate must not contain numeric values")
    if isinstance(value, Mapping):
        for k, v in value.items():
            if not isinstance(k, str):
                raise ValueError("stage2_set_gate keys must be strings")
            _reject_numbers(v)
    elif isinstance(value, (list, tuple)):
        for v in value:
            _reject_numbers(v)


def _validate_stage2_set_gate(payload) -> dict:
    """集合ゲート行のペイロードを検証し、JSON往復した深いコピーを返す。

    キーはちょうど STAGE2_SET_GATE_KEYS。数値 (bool 含む) は再帰的に拒否
    する。members は空でない list で、各要素は rule_spec_hash・
    candidate_id (属性なし試行では None。実データ経路での None 遮断は
    集合ゲート本体側の責務) ・codes の3キーちょうど、ハッシュ重複なし。
    selected は順位順の0〜2件で members の部分集合であり、sp15_selected
    コードの有無と完全に対応する。
    """
    if not isinstance(payload, Mapping):
        raise ValueError("stage2_set_gate must be a Mapping")
    plain = dict(payload)
    if set(plain) != STAGE2_SET_GATE_KEYS:
        raise ValueError(
            f"stage2_set_gate keys must be exactly {sorted(STAGE2_SET_GATE_KEYS)}")
    _reject_numbers(plain)
    for name in ("set_fingerprint", "set_gate_source_hash"):
        if not isinstance(plain[name], str) or not _SHA256_HEX.match(plain[name]):
            raise ValueError(f"stage2_set_gate.{name} must be a sha256 hex string")
    members = plain["members"]
    if not isinstance(members, list) or not members:
        raise ValueError("stage2_set_gate.members must be a non-empty list")
    hashes = []
    for m in members:
        if not isinstance(m, Mapping) or set(m) != STAGE2_SET_MEMBER_KEYS:
            raise ValueError(
                "stage2_set_gate member keys must be exactly "
                f"{sorted(STAGE2_SET_MEMBER_KEYS)}")
        _validate_key(m["rule_spec_hash"], "rule_spec_hash")
        if m["candidate_id"] is not None:
            _validate_key(m["candidate_id"], "candidate_id")
        validate_stage2_set_codes(m["codes"])
        hashes.append(m["rule_spec_hash"])
    if len(set(hashes)) != len(hashes):
        raise ValueError("stage2_set_gate.members must not repeat rule_spec_hash")
    selected = plain["selected"]
    if not isinstance(selected, list) or len(selected) > 2:
        raise ValueError("stage2_set_gate.selected must be a list of at most 2")
    for h in selected:
        _validate_key(h, "selected rule_spec_hash")
    if len(set(selected)) != len(selected):
        raise ValueError("stage2_set_gate.selected must not contain duplicates")
    if not set(selected) <= set(hashes):
        raise ValueError("stage2_set_gate.selected must be a subset of members")
    for m in members:
        if (SP15_SELECTED in m["codes"]) != (m["rule_spec_hash"] in selected):
            raise ValueError(
                "stage2_set_gate: sp15_selected code must match selected")
    try:
        stored = json.loads(json.dumps(plain, sort_keys=True, ensure_ascii=False,
                                       allow_nan=False))
    except (TypeError, ValueError, RecursionError):
        raise ValueError("stage2_set_gate must be JSON-serializable") from None
    if stored != plain:
        raise ValueError("stage2_set_gate changes on JSON round trip")
    return stored


def _read_stage2_set_gate(r: Mapping) -> dict:
    # 読み取り時の集合ゲート行検証。非計上・属性なし・ペイロード必須を強制する。
    if r.get("requested_run_kind") != KIND_STAGE2_SET_GATE:
        raise ValueError("stage2_set_gate row must request stage2_set_gate")
    if r.get("counted") is not False:
        raise ValueError("stage2_set_gate row must be uncounted")
    if any(r.get(f) is not None for f in (
            "rule_spec_hash", "strategy_family", "candidate_id",
            "exit_variant", "stage", "outcome", "is_sharpe",
            "return_series", "futility_detail", "stage2_detail",
            "config_snapshot")):
        raise ValueError("stage2_set_gate row must not carry trial attributes")
    if r.get("stage2_set_gate") is None:
        raise ValueError("stage2_set_gate row requires its payload")
    return _validate_stage2_set_gate(r["stage2_set_gate"])


def _read_ledger_text(f) -> str:
    """台帳全体を読み、非空なら末尾改行を必須とする。

    有効なJSONでも改行だけ無い最終行は書き込み途中の可能性がある。
    読み取り・事前照合と追記で検査を分けると、事前照合だけ通って
    不可逆な外部記録の後で追記が拒否されるため、入口をここへ一本化する。
    """
    f.seek(0)
    text = f.read()
    if text and not text.endswith("\n"):
        raise ValueError(
            "ledger does not end with a newline; refusing to append "
            "to a possibly incomplete final line")
    return text


def _parse_records(text: str) -> list[dict]:
    # 壊れた行は json.JSONDecodeError (ValueError) で fail-closed に落とす。
    out = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            obj = json.loads(line)
            if not isinstance(obj, dict):
                raise ValueError("ledger line must be a JSON object")
            out.append(obj)
    return out


# ---------------------------------------------------------------- ハッシュ

def compute_evaluator_hash(source_texts: Iterable[str]) -> str:
    """採点ロジックのソース群から evaluator_hash (sha256 hex) を作る。

    入力順に連結してハッシュする。境界の曖昧さ ("ab","c" と "a","bc" の衝突)
    を防ぐため、各テキストは UTF-8 バイト長 (8バイト big-endian) を前置して
    連結する。空の入力・非文字列要素は ValueError。
    """
    if isinstance(source_texts, (str, bytes)):
        raise ValueError("source_texts must be an iterable of str, not a single str")
    h = hashlib.sha256()
    n = 0
    for i, text in enumerate(source_texts):
        if not isinstance(text, str):
            raise ValueError(f"source_texts[{i}] must be a string")
        b = text.encode("utf-8")
        h.update(len(b).to_bytes(8, "big"))
        h.update(b)
        n += 1
    if n == 0:
        raise ValueError("source_texts must not be empty")
    return h.hexdigest()


def _json_default(obj):
    if isinstance(obj, Decimal):
        if not obj.is_finite():
            raise ValueError("rule spec must not contain non-finite Decimal")
        # 文字列 "1.5" と Decimal("1.5") が同一ハッシュにならないよう型を残す。
        return {"$decimal": str(obj)}
    raise ValueError(f"rule spec contains non-JSON value: {type(obj).__name__}")


def compute_rule_spec_hash(spec: Mapping) -> str:
    """ルール仕様から rule_spec_hash (sha256 hex) を作る。

    キーをソートした正規化 JSON (区切り空白なし・NaN/Inf 不可) をハッシュする。
    Decimal は {"$decimal": str} として型付きで直列化する。
    """
    if not isinstance(spec, Mapping):
        raise ValueError("spec must be a Mapping")
    try:
        canon = json.dumps(dict(spec), sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, allow_nan=False, default=_json_default)
    except TypeError as e:  # 非文字列キー同士の比較不能など
        raise ValueError(f"rule spec is not canonicalizable: {e}") from e
    return hashlib.sha256(canon.encode("utf-8")).hexdigest()


def assert_campaign_hashes(*, expected_dataset_digest: str, actual_dataset_digest: str,
                           expected_evaluator_hash: str, actual_evaluator_hash: str) -> None:
    """キャンペーン固定マニフェストと実際の dataset_digest / evaluator_hash を照合する。

    採点前に呼び、どちらか1バイトでも異なれば ValueError で即時停止する
    (呼び出し側 CLI はこれを非ゼロ終了に写す)。空文字・非文字列・前後空白も
    ValueError (fail-closed)。
    """
    _validate_key(expected_dataset_digest, "expected_dataset_digest")
    _validate_key(actual_dataset_digest, "actual_dataset_digest")
    _validate_key(expected_evaluator_hash, "expected_evaluator_hash")
    _validate_key(actual_evaluator_hash, "actual_evaluator_hash")
    if expected_dataset_digest != actual_dataset_digest:
        raise ValueError(
            f"dataset_digest mismatch: manifest={expected_dataset_digest} "
            f"actual={actual_dataset_digest}; refusing to score")
    if expected_evaluator_hash != actual_evaluator_hash:
        raise ValueError(
            f"evaluator_hash mismatch: manifest={expected_evaluator_hash} "
            f"actual={actual_evaluator_hash}; refusing to score")


# ---------------------------------------------------------------- 台帳

def _triple(r: Mapping) -> tuple:
    return (r.get("dataset_digest"), r.get("evaluator_hash"), r.get("rule_spec_hash"))


class TrialLedger:
    """試行台帳 (append-only JSONL)。DSR 母数の単一真実源。"""

    def __init__(self, ledger_path: Path):
        self.ledger_path = Path(ledger_path)
        self._transaction_file = None
        self._transaction_owner = None

    @classmethod
    def for_project(cls, project_root: Path) -> "TrialLedger":
        """IMP-2 の正規記録先 ``data/trial_ledger.jsonl`` を開く。"""
        return cls(default_trial_ledger_path(project_root))

    def _held_transaction_file(self):
        """現スレッドが保持する取引区間のファイルだけを返す。"""
        if self._transaction_owner == threading.get_ident():
            return self._transaction_file
        return None

    @contextmanager
    def transaction(self):
        """排他ロックを保持したまま照合・外部記録・追記を行う区間。

        区間内で現スレッドがこの台帳の照合・集計・``record`` を呼ぶと、
        別ファイル記述子で同じ flock を取り直さず保持中の記述子を使う。
        別スレッド・別プロセス・別インスタンスからのアクセスは通常の
        flock で区間終了まで待つため、事前照合と追記の間に台帳状態が
        変わらない。同一スレッドの入れ子区間は、内側終了で解放されたと
        誤認しないよう拒否する。

        これは直列化のための区間であり、巻き戻しはしない。台帳は
        append-only のため、区間内で追記済みの記録は例外時も残る。
        区間内で別台帳を開く場合は、この台帳とは別ファイルでなければ
        ならない（同一ファイルの別記述子は保持中の flock で止まる）。
        """
        if self._held_transaction_file() is not None:
            raise RuntimeError("trial ledger transaction is already active")
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        f = self.ledger_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            self._transaction_file = f
            self._transaction_owner = threading.get_ident()
            try:
                yield self
            finally:
                self._transaction_file = None
                self._transaction_owner = None
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        finally:
            f.close()

    @contextmanager
    def _exclusive_file(self):
        held = self._held_transaction_file()
        if held is not None:
            yield held
            return
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        with self.ledger_path.open("a+", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
            try:
                yield f
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    def _records(self) -> list[dict]:
        held = self._held_transaction_file()
        if held is not None:
            held.flush()
            return _parse_records(_read_ledger_text(held))
        if not self.ledger_path.exists():
            return []
        with self.ledger_path.open("r", encoding="utf-8") as f:
            fcntl.flock(f.fileno(), fcntl.LOCK_SH)
            try:
                return _parse_records(_read_ledger_text(f))
            finally:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)

    @staticmethod
    def _decide(recs: list[dict], requested_kind: str, triple: tuple,
                adopted_as_center: bool) -> tuple[str, bool]:
        """(記録上の kind, counted) を返す。計上区分の唯一の決定点。"""
        if requested_kind == KIND_OOS_UNSEAL:
            return KIND_OOS_UNSEAL, True
        if requested_kind == KIND_CONTROL_REPEAT:
            return KIND_CONTROL_REPEAT, False
        if requested_kind == KIND_CONFIG_SNAPSHOT:
            return KIND_CONFIG_SNAPSHOT, False
        if requested_kind == KIND_STAGE2_SET_GATE:
            return KIND_STAGE2_SET_GATE, False
        if requested_kind == KIND_STRESS_SENSITIVITY and not adopted_as_center:
            return KIND_STRESS_SENSITIVITY, False
        # candidate_eval、または近傍値を新中心として採用した stress_sensitivity。
        dup = any(r.get("kind") == KIND_CANDIDATE_EVAL and r.get("counted") is True
                  and _triple(r) == triple for r in recs)
        return KIND_CANDIDATE_EVAL, not dup

    @staticmethod
    def _validate_triple_attributes(recs: list[dict], triple: tuple,
                                    effective_kind: str,
                                    strategy_family: str,
                                    candidate_id: str | None,
                                    exit_variant: str | None) -> None:
        same_triple = [r for r in recs
                       if r.get("kind") != KIND_CONFIG_SNAPSHOT
                       and _triple(r) == triple]
        prior_cands = [r for r in same_triple if r.get("kind") == KIND_CANDIDATE_EVAL]
        # strategy_family の束縛はここでは試行そのもの (candidate_eval
        # 同士) に限る。oos_unseal は 2026-12-15 裁定で昇格元候補の
        # 試行キーで記録することになったため、系統の一致は受入条件
        # (_validate_oos_unseal_admission) が別途強制する。
        if effective_kind == KIND_CANDIDATE_EVAL:
            for r in prior_cands:
                if r.get("strategy_family") != strategy_family:
                    raise ValueError(
                        f"conflicting strategy_family for triple: "
                        f"existing={r.get('strategy_family')!r} new={strategy_family!r}")
        if effective_kind == KIND_CANDIDATE_EVAL:
            if prior_cands:
                anchor = prior_cands[0]
                if anchor.get("candidate_id") != candidate_id:
                    raise ValueError(
                        f"conflicting candidate_id for triple: "
                        f"existing={anchor.get('candidate_id')!r} new={candidate_id!r}")
                if anchor.get("exit_variant") != exit_variant:
                    raise ValueError(
                        f"conflicting exit_variant for triple: "
                        f"existing={anchor.get('exit_variant')!r} new={exit_variant!r}")
            for r in same_triple:
                if (r.get("candidate_id") is not None
                        and r.get("candidate_id") != candidate_id):
                    raise ValueError(
                        f"conflicting candidate_id for triple: "
                        f"existing={r.get('candidate_id')!r} new={candidate_id!r}")
                if (r.get("exit_variant") is not None
                        and r.get("exit_variant") != exit_variant):
                    raise ValueError(
                        f"conflicting exit_variant for triple: "
                        f"existing={r.get('exit_variant')!r} new={exit_variant!r}")
        else:
            if candidate_id is not None:
                for r in same_triple:
                    if (r.get("candidate_id") is not None
                            and r.get("candidate_id") != candidate_id):
                        raise ValueError(
                            f"conflicting candidate_id for triple: "
                            f"existing={r.get('candidate_id')!r} new={candidate_id!r}")
                    if (r.get("kind") == KIND_CANDIDATE_EVAL
                            and r.get("candidate_id") is None):
                        raise ValueError(
                            "cannot attach candidate_id to unattributed triple")
            if exit_variant is not None:
                for r in same_triple:
                    if (r.get("exit_variant") is not None
                            and r.get("exit_variant") != exit_variant):
                        raise ValueError(
                            f"conflicting exit_variant for triple: "
                            f"existing={r.get('exit_variant')!r} new={exit_variant!r}")
                    if (r.get("kind") == KIND_CANDIDATE_EVAL
                            and r.get("exit_variant") is None):
                        raise ValueError(
                            "cannot attach exit_variant to unattributed triple")

    @staticmethod
    def _validate_evaluation_digests(
            recs: list[dict], triple: tuple,
            digests: EvaluationDigests) -> EvaluationDigests | None:
        """同一試行の EIN-4 digest 三つ組を追記前に照合する。

        記録済みの三つ組 (一致確認済み) を返し、無ければ None を返す。

        三つ組を一度記録した試行では、以降の記録にも完全一致する
        三つ組を必須とする。``rule_spec_hash`` で同一試行を特定できる
        設定スナップショットも照合対象であり、先に記録された場合は
        後続の試行記録を拘束する。旧形式（補助digestなし）の IS 記録が
        ある試行へ三つ組を後付けしようとした場合は、記録種別を問わず
        IS 時点の補助入力を検証できないため拒否する。OOS 開封数の
        キー自体は従来どおり分足 ``dataset_digest`` 単独であり、
        ここでは変えない。
        """
        same_trial = [r for r in recs if _triple(r) == triple]
        recorded: list[EvaluationDigests] = []
        for r in same_trial:
            aux = r.get("aux_dataset_digest")
            rolls = r.get("rolls_digest")
            if aux is None and rolls is None:
                continue
            if aux is None or rolls is None:
                raise ValueError(
                    "corrupted evaluation digests in ledger: "
                    "aux_dataset_digest and rolls_digest must be recorded together")
            recorded.append(EvaluationDigests(
                dataset_digest=r.get("dataset_digest"),
                aux_dataset_digest=aux, rolls_digest=rolls))
        if any(
                r.get("kind") == KIND_CANDIDATE_EVAL
                and r.get("aux_dataset_digest") is None
                and r.get("rolls_digest") is None
                for r in same_trial):
            raise ValueError(
                "cannot verify IS evaluation digests for legacy trial; "
                "refusing formal record with evaluation digests")
        if recorded:
            if any(d != recorded[0] for d in recorded[1:]):
                raise ValueError(
                    "conflicting evaluation digests in ledger for trial")
            if digests != recorded[0]:
                raise ValueError(
                    "evaluation digest mismatch for trial: "
                    f"existing={recorded[0].record_fields()!r} "
                    f"new={digests.record_fields()!r}")
            return recorded[0]
        return None

    @classmethod
    def _stage2_set_fingerprint(cls, recs: list[dict],
                                dataset_digest: str) -> str:
        """同一スナップショットから集合ゲート fingerprint を計算する (SP-15)。

        対象は同じ dataset_digest の計上済み candidate_eval 試行全件で、
        試行キー (evaluator_hash・rule_spec_hash)・属性 (strategy_family・
        candidate_id・exit_variant・補助digest対)・final_stage・
        final_outcome・is_sharpe・stage2_detail と n_is を正規化JSONで
        ハッシュする。追記順・時刻・seq・+0行・oos_unseal では不変なため
        選抜2件目も開封でき、新規計上試行や状態変化では変化して旧い
        集合ゲート行が失効する。
        """
        states = cls._consolidate_candidates(recs, dataset_digest)
        trials = []
        for t in sorted(states, key=lambda s: (s["evaluator_hash"],
                                               s["rule_spec_hash"])):
            tr = (dataset_digest, t["evaluator_hash"], t["rule_spec_hash"])
            pairs = sorted({(r.get("aux_dataset_digest"), r.get("rolls_digest"))
                            for r in recs
                            if r.get("kind") == KIND_CANDIDATE_EVAL
                            and _triple(r) == tr},
                           key=lambda p: (p[0] or "", p[1] or ""))
            trials.append({
                "evaluator_hash": t["evaluator_hash"],
                "rule_spec_hash": t["rule_spec_hash"],
                "strategy_family": t["strategy_family"],
                "candidate_id": t["candidate_id"],
                "exit_variant": t["exit_variant"],
                "aux_rolls": [list(p) for p in pairs],
                "final_stage": t["final_stage"],
                "final_outcome": t["final_outcome"],
                "is_sharpe": t["is_sharpe"],
                "stage2_detail": t["stage2_detail"],
            })
        canon = json.dumps({"dataset_digest": dataset_digest,
                            "n_is": len(trials), "trials": trials},
                           sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, allow_nan=False)
        return hashlib.sha256(canon.encode("utf-8")).hexdigest()

    def stage2_set_fingerprint(self, dataset_digest: str) -> str:
        """現在の台帳に対する集合ゲート fingerprint を返す (SP-15)。"""
        _validate_key(dataset_digest, "dataset_digest")
        return self._stage2_set_fingerprint(self._records(), dataset_digest)

    def latest_stage2_set_gate(self, dataset_digest: str,
                               evaluator_hash: str) -> dict | None:
        """同じ dataset/evaluator の最新の集合ゲート行を返す (SP-15 L3、読み取り専用)。

        OOS 受入条件(e) と同じく追記順で最後の行だけを対象とし、読み取り時
        検証 (_read_stage2_set_gate) を通した行の写しを返す。無ければ None。
        台帳へは書き込まない。
        """
        _validate_key(dataset_digest, "dataset_digest")
        _validate_key(evaluator_hash, "evaluator_hash")
        rows = [r for r in self._records()
                if r.get("kind") == KIND_STAGE2_SET_GATE
                and r.get("dataset_digest") == dataset_digest
                and r.get("evaluator_hash") == evaluator_hash]
        if not rows:
            return None
        latest = rows[-1]
        _read_stage2_set_gate(latest)
        return json.loads(json.dumps(latest, sort_keys=True, ensure_ascii=False))

    @staticmethod
    def _validate_oos_unseal_admission(
            recs: list[dict], triple: tuple, digests: EvaluationDigests,
            strategy_family: str, candidate_id: str | None,
            exit_variant: str | None) -> None:
        """oos_unseal の受入条件の唯一の実装 (2026-12-15 担当裁定)。

        OOS開封記録の試行キーは昇格元候補の
        ``(dataset_digest, evaluator_hash, rule_spec_hash)`` であり、
        系統単位のキーではない (開封枠の全体4回・系統2回カウント自体は
        従来どおり分足 dataset_digest 単独キーのまま)。事前照合
        ``check_oos_unseal_digests`` と追記時 ``record`` はどちらも
        これだけを通るため、事前照合を通って record だけ拒否される
        検証のずれは無い。条件は (a) 同じ試行キーの candidate_eval が
        1件以上、(b) final_outcome が
        "completed" かつ final_stage >= 2 (outcome 無しは拒否側)、
        (c) fold 済みの stage2_detail が存在し、その validation_codes が
        ["validation_ok"] と完全一致 (SP-12)、
        (d) その stage2_detail が4キー形式で gate_codes が
        ["stage2_gate_ok"] と完全一致 (SP-13 L1)、
        (e) 同じ dataset/evaluator の最新の集合ゲート行に選抜され、
        set_fingerprint が現在の台帳から再計算したものと完全一致
        (SP-15 L1。集合ゲート後の新規試行・状態変化で失効)、
        加えて digest 三つ組の完全一致と系統・candidate_id・
        exit_variant の属性一致。IS が candidate_id／exit_variant を
        持つ場合は省略 (None) で照合を飛ばせず、同じ値を必須とする
        (属性なしで記録された IS には従来どおり後付けもできない)。
        stage2_detail の無い旧形式の Stage 2 行は読み取り・集計・計上・
        旧形式同士の遷移／重複互換では従来どおり扱うが、OOS 受入には
        使えない (detail の後付け経路は無い)。gate_codes の無い3キー形式
        (SP-11) の Stage 2 行も同様に、読み取り・集計・計上互換は維持するが
        OOS 受入には使えない。(c)(d) は Stage 2 明細の形式上の条件であり、
        記録された合否コードがゲートを実際に計算した結果であること
        (手書き台帳でないこと)、候補集合が要るゲート (SP-15) の通過、
        sharpe_basis の出所までは保証しない。SP-13 L1 時点では
        sp11 の記録経路はまだ3キー形式しか書かないため、入口から
        この受入までの通しは L3 の配線まで成立しない。
        """
        TrialLedger._validate_evaluation_digests(
            recs, triple, digests)
        prior_cands = [r for r in recs
                       if r.get("kind") == KIND_CANDIDATE_EVAL
                       and _triple(r) == triple]
        if not prior_cands:
            raise ValueError(
                "OOS unseal requires a candidate_eval record for the same "
                f"trial key {triple!r}; refusing to unseal without IS")
        # 先行する digest 照合が旧形式 (補助digest両方なし) と片方欠落の
        # candidate_eval を拒否済みのため、ここへ到達した IS は全て
        # digest 三つ組付きである (到達しない再検査は置かない)。
        for field, value in (("candidate_id", candidate_id),
                             ("exit_variant", exit_variant)):
            if value is None and any(
                    r.get(field) is not None for r in prior_cands):
                raise ValueError(
                    f"{field} is required for OOS unseal when the IS "
                    f"candidate_eval records it; refusing to skip "
                    f"attribute matching by omission")
        TrialLedger._validate_triple_attributes(
            recs, triple, KIND_OOS_UNSEAL, strategy_family,
            candidate_id, exit_variant)
        for r in prior_cands:
            if r.get("strategy_family") != strategy_family:
                raise ValueError(
                    f"conflicting strategy_family for triple: "
                    f"existing={r.get('strategy_family')!r} "
                    f"new={strategy_family!r}")
        state = TrialLedger._fold_single_trial(prior_cands)
        if state["final_outcome"] != OUTCOME_COMPLETED:
            raise ValueError(
                f"cannot unseal OOS for non-completed trial "
                f"(outcome={state['final_outcome']!r})")
        if state["final_stage"] < STAGE_2:
            raise ValueError(
                f"early pass prohibited: OOS unseal requires "
                f"stage 2 completion, got stage {state['final_stage']}")
        # SP-12: detail の無い旧形式 Stage 2 と、completed と矛盾する失敗
        # コード付き detail は受け入れない (文言に detail の値は出さない)。
        stage2_detail = state["stage2_detail"]
        if stage2_detail is None:
            raise ValueError(
                "OOS unseal requires stage2_detail on the stage 2 record; "
                "refusing legacy stage 2 without detail")
        if stage2_detail.get("validation_codes") != [VALIDATION_OK]:
            raise ValueError(
                "OOS unseal requires stage2_detail.validation_codes to be "
                "exactly [validation_ok]")
        # SP-13 L1: gate_codes の無い3キー形式と、ゲート不合格コードは受け入れない。
        if not stage2_detail_has_gate_codes(stage2_detail):
            raise ValueError(
                "OOS unseal requires stage2_detail with gate_codes; "
                "refusing stage 2 detail without stage 2 gate codes")
        if stage2_detail[STAGE2_GATE_CODES_KEY] != [STAGE2_GATE_OK]:
            raise ValueError(
                "OOS unseal requires stage2_detail.gate_codes to be "
                "exactly [stage2_gate_ok]")
        # SP-15 L1 条件(e): 同じ dataset/evaluator の最新の集合ゲート行に
        # 選抜され、fingerprint が現在のスナップショットと一致すること。
        # 集合ゲート後の新規試行・状態変化で旧行は失効し、+0行や
        # oos_unseal では fingerprint が変わらないため選抜2件目も開ける。
        set_rows = [r for r in recs
                    if r.get("kind") == KIND_STAGE2_SET_GATE
                    and r.get("dataset_digest") == triple[0]
                    and r.get("evaluator_hash") == triple[1]]
        if not set_rows:
            raise ValueError(
                "OOS unseal requires a stage2_set_gate record; "
                "refusing to unseal without the candidate set gate")
        latest = set_rows[-1]
        payload = _read_stage2_set_gate(latest)
        if (latest.get("aux_dataset_digest") != digests.aux_dataset_digest
                or latest.get("rolls_digest") != digests.rolls_digest):
            raise ValueError(
                "stage2_set_gate evaluation digests do not match the trial")
        if triple[2] not in payload["selected"]:
            raise ValueError(
                "OOS unseal trial is not selected by the latest "
                "stage2_set_gate record")
        if payload["set_fingerprint"] != TrialLedger._stage2_set_fingerprint(
                recs, triple[0]):
            raise ValueError(
                "stage2_set_gate fingerprint no longer matches the ledger; "
                "the candidate set changed after the set gate")

    def check_oos_unseal_digests(self, *, dataset_digest: str,
                                 evaluator_hash: str, rule_spec_hash: str,
                                 aux_dataset_digest: str,
                                 rolls_digest: str,
                                 strategy_family: str,
                                 candidate_id: str | None = None,
                                 exit_variant: str | None = None) -> None:
        """OOS金庫を開ける前の読み取り専用受入照合。

        補助digest対と strategy_family は既定値なしの必須キーワード
        引数であり、省略は TypeError、None・不正sha256は ValueError で
        拒否する。検証内容は追記時 ``record`` と完全に同じ
        ``_validate_oos_unseal_admission`` であり、digest不一致・IS不在・
        Stage 2 未完了・属性食い違いを不可逆な開封枠の消費前に拒否する。
        追記時の ``record`` でも同じ検証を繰り返す（事前確認は追記検証の
        代替でない）。不可逆な外部記録を挟む場合は、照合から追記までを
        ``transaction`` 区間内で行うこと。区間外で単独に呼んだ場合の
        共有ロックはこの照合の間だけであり、後続処理までの状態不変は
        保証しない。
        """
        _validate_key(dataset_digest, "dataset_digest")
        _validate_key(evaluator_hash, "evaluator_hash")
        _validate_key(rule_spec_hash, "rule_spec_hash")
        _validate_key(strategy_family, "strategy_family")
        if candidate_id is not None:
            _validate_key(candidate_id, "candidate_id")
        if exit_variant is not None:
            _validate_key(exit_variant, "exit_variant")
        digests = EvaluationDigests(
            dataset_digest=dataset_digest,
            aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)
        self._validate_oos_unseal_admission(
            self._records(), (dataset_digest, evaluator_hash, rule_spec_hash),
            digests, strategy_family, candidate_id, exit_variant)

    def check_trial_evaluation_digests(self, *, dataset_digest: str,
                                       evaluator_hash: str, rule_spec_hash: str,
                                       aux_dataset_digest: str,
                                       rolls_digest: str) -> None:
        """試行の EIN-4 digest 三つ組を読み取り専用で照合する (SP-10 Loop 1)。

        全引数は既定値なしの必須キーワード引数。照合は追記時と同じ
        ``_validate_evaluation_digests`` を通し、対象は同じ
        (dataset_digest, evaluator_hash, rule_spec_hash) を持つ全種別の
        記録である。加えて、三つ組付きの記録が1件も無ければ拒否する。
        aux／rolls の不一致・旧形式 IS・台帳内の食い違いも ValueError。
        台帳へは書き込まない。
        """
        _validate_key(dataset_digest, "dataset_digest")
        _validate_key(evaluator_hash, "evaluator_hash")
        _validate_key(rule_spec_hash, "rule_spec_hash")
        digests = EvaluationDigests(
            dataset_digest=dataset_digest,
            aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest)
        recorded = self._validate_evaluation_digests(
            self._records(), (dataset_digest, evaluator_hash, rule_spec_hash),
            digests)
        if recorded is None:
            raise ValueError(
                "no evaluation digest record for trial; refusing to confirm digests")

    @staticmethod
    def _fold_single_trial(cands: list[dict]) -> dict:
        first = cands[0]
        first_stage = _validate_stage(first.get("stage"))
        first_outcome = first.get("outcome")
        if first_outcome is not None:
            if not isinstance(first_outcome, str) or first_outcome not in OUTCOMES:
                raise ValueError(f"outcome must be one of {sorted(OUTCOMES)}: {first_outcome!r}")
            if first_stage not in IS_STAGES:
                raise ValueError(
                    f"candidate_eval with outcome must use IS stage [1, 1.5, 2], "
                    f"got {first_stage!r}")
        elif first_stage == STAGE_FUTILITY:
            raise ValueError("stage 1.5 (futility) requires an explicit outcome")
        first_rs = _validate_return_series(first.get("return_series"))
        futility_detail = _read_futility_detail(first, first_stage)
        first_sr = (None if first.get("is_sharpe") is None
                    else str(_to_finite_decimal(first["is_sharpe"], "is_sharpe")))
        # 試行の先頭行には先行する 1.5 が無いため、detail 付き Stage 2 は拒否する。
        if _read_stage2_detail(first, first_stage) is not None:
            raise ValueError(_STAGE2_DETAIL_PREREQ)
        stage2_detail: dict | None = None
        # 同段階重複の照合用: 最初の Stage 2 行の is_sharpe (None を含む)。
        stage2_sharpe: str | None = first_sr if first_stage == STAGE_2 else None

        stages_visited: list[int | float] = [first_stage]
        final_stage: int | float = first_stage
        final_outcome: str | None = first_outcome
        stage_outcomes: dict[str, str | None] = {str(first_stage): first_outcome}
        is_sharpe: str | None = first_sr
        stage_return_series: dict[str, list[str]] = {}
        latest_return_series: list[str] | None = None
        if first_rs is not None:
            stage_return_series[str(first_stage)] = first_rs
            latest_return_series = list(first_rs)
        last_seq = first.get("seq")

        for r in cands[1:]:
            st = _validate_stage(r.get("stage"))
            out = r.get("outcome")
            if out is not None:
                if not isinstance(out, str) or out not in OUTCOMES:
                    raise ValueError(f"outcome must be one of {sorted(OUTCOMES)}: {out!r}")
                if st not in IS_STAGES:
                    raise ValueError(
                        f"candidate_eval with outcome must use IS stage [1, 1.5, 2], "
                        f"got {st!r}")
            elif st == STAGE_FUTILITY:
                raise ValueError("stage 1.5 (futility) requires an explicit outcome")
            rs = _validate_return_series(r.get("return_series"))
            fd = _read_futility_detail(r, st)
            sd = _read_stage2_detail(r, st)
            sr = (None if r.get("is_sharpe") is None
                  else str(_to_finite_decimal(r["is_sharpe"], "is_sharpe")))

            if st < final_stage:
                raise ValueError(
                    f"stage reversal is not allowed: current={final_stage} new={st}")
            if st == final_stage:
                if out != final_outcome:
                    raise ValueError(
                        f"conflicting outcome at stage {st}: "
                        f"existing={final_outcome!r} new={out!r}")
                existing_rs = stage_return_series.get(str(st))
                if rs is not None and existing_rs != rs:
                    raise ValueError(f"conflicting return_series at stage {st}")
                # return_series より厳しく、detail の有無の食い違いも衝突とする
                # (後続行の欠落で黙って既存 detail を残す／後付けで上書きしない)。
                if (st == STAGE_FUTILITY and _futility_detail_canon(fd)
                        != _futility_detail_canon(futility_detail)):
                    raise ValueError(f"conflicting futility_detail at stage {st}")
                # SP-11: どちらかが stage2_detail を持つ Stage 2 重複では、detail
                # (有無を含む)・is_sharpe 文字列 (有無を含む) の完全一致を必須とする
                # (outcome の一致は上で検査済み)。detail の無い旧形式同士は従来どおり。
                if st == STAGE_2 and (sd is not None or stage2_detail is not None):
                    if (_futility_detail_canon(sd)
                            != _futility_detail_canon(stage2_detail)):
                        raise ValueError(f"conflicting stage2_detail at stage {st}")
                    if sr != stage2_sharpe:
                        raise ValueError(f"conflicting is_sharpe at stage {st}")
                continue

            if final_outcome != OUTCOME_COMPLETED:
                raise ValueError(
                    f"cannot advance from stage {final_stage} "
                    f"(outcome={final_outcome!r}) to stage {st}")
            if out is None:
                raise ValueError(
                    f"outcome is required when advancing to stage {st}")
            # SP-11: detail 付き Stage 2 へは「1.5 completed かつ futility_detail
            # あり」からのみ進める (detail の無い旧形式の遷移は従来どおり)。
            if sd is not None and (final_stage != STAGE_FUTILITY
                                   or futility_detail is None):
                raise ValueError(_STAGE2_DETAIL_PREREQ)
            stages_visited.append(st)
            final_stage = st
            final_outcome = out
            stage_outcomes[str(st)] = out
            last_seq = r.get("seq")
            if sr is not None:
                is_sharpe = sr
            if rs is not None:
                stage_return_series[str(st)] = rs
                latest_return_series = list(rs)
            if st == STAGE_FUTILITY:
                futility_detail = fd
            if st == STAGE_2:
                stage2_detail = sd
                stage2_sharpe = sr

        return {
            "last_seq": last_seq,
            "stages_visited": stages_visited,
            "final_stage": final_stage,
            "final_outcome": final_outcome,
            "stage_outcomes": stage_outcomes,
            "is_sharpe": is_sharpe,
            "stage_return_series": stage_return_series,
            "latest_return_series": latest_return_series,
            "futility_detail": futility_detail,
            "stage2_detail": stage2_detail,
        }

    @classmethod
    def _consolidate_candidates(cls, recs: list[dict],
                                dataset_digest: str) -> list[dict]:
        digest_recs = [r for r in recs if r.get("dataset_digest") == dataset_digest]
        grouped_cands: dict[tuple, list[dict]] = {}
        all_by_triple: dict[tuple, list[dict]] = {}
        for r in digest_recs:
            kind = r.get("kind")
            # candidate_eval 行は fold で検査する。fold を通らない他種別の行に
            # 付いた stage2_detail はここで改竄として拒否する。
            if kind != KIND_CANDIDATE_EVAL and r.get("stage2_detail") is not None:
                raise ValueError(_STAGE2_DETAIL_PLACEMENT)
            if kind == KIND_STAGE2_SET_GATE:
                _read_stage2_set_gate(r)
                continue
            if r.get("stage2_set_gate") is not None:
                raise ValueError(
                    "stage2_set_gate payload is only valid on stage2_set_gate rows")
            if kind == KIND_CONFIG_SNAPSHOT:
                continue
            tr = _triple(r)
            all_by_triple.setdefault(tr, []).append(r)
            if kind == KIND_CANDIDATE_EVAL:
                grouped_cands.setdefault(tr, []).append(r)

        states: list[dict] = []
        for tr, cands in grouped_cands.items():
            _validate_key(tr[1], "evaluator_hash")
            _validate_key(tr[2], "rule_spec_hash")
            if cands[0].get("counted") is not True or any(
                    r.get("counted") is not False for r in cands[1:]):
                raise ValueError(f"corrupted counted flags for triple {tr!r}")
            fam = cands[0].get("strategy_family")
            _validate_key(fam, "strategy_family")
            cid = cands[0].get("candidate_id")
            if cid is not None:
                _validate_key(cid, "candidate_id")
            ev = cands[0].get("exit_variant")
            if ev is not None:
                _validate_key(ev, "exit_variant")
            for r in cands[1:]:
                if (r.get("strategy_family") != fam
                        or r.get("candidate_id") != cid
                        or r.get("exit_variant") != ev):
                    raise ValueError(
                        f"conflicting trial attributes in ledger for triple {tr!r}")
            for r in all_by_triple[tr]:
                if r.get("strategy_family") != fam:
                    raise ValueError(
                        f"conflicting strategy_family in ledger for triple {tr!r}")
                if r.get("candidate_id") is not None and r.get("candidate_id") != cid:
                    raise ValueError(
                        f"conflicting candidate_id in ledger for triple {tr!r}")
                if r.get("exit_variant") is not None and r.get("exit_variant") != ev:
                    raise ValueError(
                        f"conflicting exit_variant in ledger for triple {tr!r}")
            folded = cls._fold_single_trial(cands)
            states.append({
                "dataset_digest": tr[0],
                "evaluator_hash": tr[1],
                "rule_spec_hash": tr[2],
                "strategy_family": fam,
                "candidate_id": cid,
                "exit_variant": ev,
                "first_seq": cands[0].get("seq"),
                **folded,
            })
        return states

    def record(self, run_kind: str, *, dataset_digest: str, evaluator_hash: str,
               aux_dataset_digest: str,
               rolls_digest: str,
               rule_spec_hash: str = None, strategy_family: str = None,
               stage: int | float = None,
               is_sharpe=None, adopted_as_center: bool = False,
               config_snapshot: dict = None,
               candidate_id: str | None = None,
               exit_variant: str | None = None,
               outcome: str | None = None,
               return_series: Iterable | None = None,
               futility_detail: Mapping | None = None,
               stage2_detail: Mapping | None = None,
               stage2_set_gate: Mapping | None = None) -> dict:
        """1実行を台帳へ不可逆に追記し、追記したレコードを返す。

        stage は 1/2/3 の int または Stage 1.5 futility の 1.5 (float)。
        is_sharpe と return_series 要素は Decimal 変換可能な有限値のみで、
        文字列として保存する。outcome は "completed" / "rejected" (省略時 None)。
        adopted_as_center は stress_sensitivity でのみ
        True を許す (他種別での True は意味が曖昧なため ValueError)。
        config_snapshot (X-1) は run_kind="config_snapshot" 専用で、その場合のみ
        rule_spec_hash / strategy_family / stage は None を許し、スナップショット
        dict (resolved_config + config_hash) をレコードへ同梱する。常に非計上。
        aux_dataset_digest／rolls_digest (EIN-4) は既定値なしの必須
        キーワード引数であり、省略は TypeError、None・不正sha256は
        ValueError で拒否する。分足 dataset_digest を含む sha256 三つ組
        として検証して保存し、同一試行の既存三つ組との不一致や、
        補助digestの無い旧IS記録への後付けも追記前に拒否する。
        futility_detail (SP-10) は任意で、run_kind="candidate_eval" かつ
        stage 1.5 でのみ受ける。空でない JSON 往復不変の Mapping に限り、
        JSON 往復した深いコピーを保存する。同一試行の Stage 1.5 で
        detail (有無を含む) が食い違う追記は衝突として拒否する。
        stage2_detail (SP-11) は任意で、run_kind="candidate_eval" かつ
        stage が int の 2 でのみ受ける。キーと型は _validate_stage2_detail で
        固定検証し、JSON 往復した深いコピーを保存する。同一試行に
        「1.5 completed かつ futility_detail あり」の行が無い場合、および
        Stage 2 重複で detail・is_sharpe (有無を含む)・outcome が食い違う
        場合は、追記前の fold 照合で拒否する。detail は3キー形式か、
        gate_codes を足した4キー形式 (SP-13) のどちらかで、4キー形式では
        outcome=completed ⇔ validation_codes==["validation_ok"] かつ
        gate_codes==["stage2_gate_ok"] を追記前に検査する (読み取り時も同じ)。
        同一試行の Stage 2 重複で3キーと4キーが混ざるものは detail の
        食い違いとして拒否する。
        """
        if not isinstance(run_kind, str) or run_kind not in RUN_KINDS:
            raise ValueError(f"unknown run_kind: {run_kind!r}")
        _validate_key(dataset_digest, "dataset_digest")
        _validate_key(evaluator_hash, "evaluator_hash")
        evaluation_digests = EvaluationDigests(
            dataset_digest=dataset_digest,
            aux_dataset_digest=aux_dataset_digest,
            rolls_digest=rolls_digest)
        if not isinstance(adopted_as_center, bool):
            raise ValueError("adopted_as_center must be bool")
        if adopted_as_center and run_kind != KIND_STRESS_SENSITIVITY:
            raise ValueError("adopted_as_center=True is only valid for stress_sensitivity")
        effective_kind = (
            KIND_CANDIDATE_EVAL
            if (run_kind == KIND_CANDIDATE_EVAL
                or (run_kind == KIND_STRESS_SENSITIVITY and adopted_as_center))
            else run_kind
        )
        set_gate_copy = None
        if run_kind == KIND_STAGE2_SET_GATE:
            # SP-15 L1: 試行属性・数値を持たない非計上行。fingerprint と
            # members の完全性はロック内の現スナップショットで照合する。
            if stage2_set_gate is None:
                raise ValueError("stage2_set_gate run_kind requires its payload")
            if any(x is not None for x in (
                    rule_spec_hash, strategy_family, stage, is_sharpe,
                    config_snapshot, candidate_id, exit_variant, outcome,
                    return_series, futility_detail, stage2_detail)):
                raise ValueError(
                    "stage2_set_gate must not carry trial attributes")
            set_gate_copy = _validate_stage2_set_gate(stage2_set_gate)
        elif stage2_set_gate is not None:
            raise ValueError(
                "stage2_set_gate payload is only valid for "
                "run_kind=stage2_set_gate")
        if run_kind == KIND_CONFIG_SNAPSHOT:
            if not isinstance(config_snapshot, dict) or not config_snapshot:
                raise ValueError("config_snapshot run_kind requires a non-empty config_snapshot dict")
            if is_sharpe is not None:
                raise ValueError("config_snapshot must not carry is_sharpe")
            if any(x is not None for x in (
                    candidate_id, exit_variant, outcome, return_series)):
                raise ValueError(
                    "config_snapshot must not carry candidate_id, exit_variant, "
                    "outcome, or return_series")
            if rule_spec_hash is not None:
                _validate_key(rule_spec_hash, "rule_spec_hash")
            if strategy_family is not None:
                _validate_key(strategy_family, "strategy_family")
            if stage is not None:
                _validate_stage(stage)
        elif run_kind != KIND_STAGE2_SET_GATE:
            if config_snapshot is not None:
                raise ValueError("config_snapshot is only valid for run_kind=config_snapshot")
            _validate_key(rule_spec_hash, "rule_spec_hash")
            _validate_key(strategy_family, "strategy_family")
            _validate_stage(stage)
            if candidate_id is not None:
                _validate_key(candidate_id, "candidate_id")
            if exit_variant is not None:
                _validate_key(exit_variant, "exit_variant")
            if outcome is not None:
                if effective_kind != KIND_CANDIDATE_EVAL:
                    raise ValueError(
                        "outcome is only valid for candidate_eval "
                        "(or adopted stress_sensitivity)")
                if not isinstance(outcome, str) or outcome not in OUTCOMES:
                    raise ValueError(
                        f"outcome must be one of {sorted(OUTCOMES)}: {outcome!r}")
                if stage not in IS_STAGES:
                    raise ValueError(
                        f"candidate_eval with outcome must use IS stage [1, 1.5, 2], "
                        f"got {stage!r}")
            if stage == STAGE_FUTILITY:
                if effective_kind != KIND_CANDIDATE_EVAL:
                    raise ValueError("stage 1.5 (futility) is only valid for candidate_eval")
                if outcome is None:
                    raise ValueError("stage 1.5 (futility) requires an explicit outcome")
        detail_copy = None
        if futility_detail is not None:
            if run_kind != KIND_CANDIDATE_EVAL or stage != STAGE_FUTILITY:
                raise ValueError(
                    "futility_detail is only valid for candidate_eval at stage 1.5")
            detail_copy = _validate_futility_detail(futility_detail)
        stage2_copy = None
        if stage2_detail is not None:
            if (run_kind != KIND_CANDIDATE_EVAL
                    or type(stage) is not int or stage != STAGE_2):
                raise ValueError(_STAGE2_DETAIL_PLACEMENT)
            stage2_copy = _validate_stage2_detail(stage2_detail)
            _check_stage2_outcome(stage2_copy, outcome)
        sharpe_str = (None if is_sharpe is None
                      else str(_to_finite_decimal(is_sharpe, "is_sharpe")))
        return_series_strs = _validate_return_series(return_series)
        triple = (dataset_digest, evaluator_hash, rule_spec_hash)

        with self._exclusive_file() as f:
            recs = _parse_records(_read_ledger_text(f))
            kind, counted = self._decide(recs, run_kind, triple, adopted_as_center)
            record = {
                "seq": len(recs) + 1,
                "kind": kind,
                "requested_run_kind": run_kind,
                "counted": counted,
                "adopted_as_center": adopted_as_center,
                "dataset_digest": dataset_digest,
                "aux_dataset_digest": aux_dataset_digest,
                "rolls_digest": rolls_digest,
                "evaluator_hash": evaluator_hash,
                "rule_spec_hash": rule_spec_hash,
                "strategy_family": strategy_family,
                "candidate_id": candidate_id,
                "exit_variant": exit_variant,
                "stage": stage,
                "outcome": outcome,
                "is_sharpe": sharpe_str,
                "return_series": return_series_strs,
                "futility_detail": detail_copy,
                "stage2_detail": stage2_copy,
                "config_snapshot": config_snapshot,
                "stage2_set_gate": set_gate_copy,
                "recorded_at": datetime.now(JST).isoformat(timespec="seconds"),
            }
            if kind == KIND_CONFIG_SNAPSHOT and rule_spec_hash is not None:
                self._validate_evaluation_digests(
                    recs, triple, evaluation_digests)
            if kind == KIND_OOS_UNSEAL:
                # 事前照合と完全に同じ受入条件だけを通す (検証を二重に
                # 書くと片方だけ直したときにずれるため)。
                self._validate_oos_unseal_admission(
                    recs, triple, evaluation_digests, strategy_family,
                    candidate_id, exit_variant)
            elif kind == KIND_STAGE2_SET_GATE:
                # 計算中に台帳が変わっていたら書かずに中止する (SP-15 裁定)。
                # members は同じ dataset/evaluator の計上試行全件と過不足なく
                # 一致し、candidate_id も試行属性と一致すること。
                if set_gate_copy["set_fingerprint"] != \
                        self._stage2_set_fingerprint(recs, dataset_digest):
                    raise ValueError(
                        "stage2_set_gate fingerprint does not match the "
                        "current ledger; refusing to record a stale set gate")
                states = [t for t in self._consolidate_candidates(
                              recs, dataset_digest)
                          if t["evaluator_hash"] == evaluator_hash]
                expected = {t["rule_spec_hash"]: t["candidate_id"]
                            for t in states}
                actual = {m["rule_spec_hash"]: m["candidate_id"]
                          for m in set_gate_copy["members"]}
                if actual != expected:
                    raise ValueError(
                        "stage2_set_gate.members must cover exactly the "
                        "counted trials for this dataset and evaluator")
            elif kind != KIND_CONFIG_SNAPSHOT:
                self._validate_evaluation_digests(
                    recs, triple, evaluation_digests)
                self._validate_triple_attributes(
                    recs, triple, kind, strategy_family,
                    candidate_id, exit_variant)
                if kind == KIND_CANDIDATE_EVAL:
                    prior_cands = [r for r in recs
                                   if r.get("kind") == KIND_CANDIDATE_EVAL
                                   and _triple(r) == triple]
                    self._fold_single_trial(prior_cands + [record])
            f.seek(0, os.SEEK_END)
            f.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
            f.flush()
            os.fsync(f.fileno())
            return record

    # ------------------------------------------------------------ 集計

    def trial_states(self, dataset_digest: str) -> list[dict]:
        """計上済み candidate_eval を triple 単位に集約した試行状態一覧を返す。"""
        _validate_key(dataset_digest, "dataset_digest")
        return self._consolidate_candidates(self._records(), dataset_digest)

    def _counted_candidates(self, dataset_digest: str) -> list[dict]:
        return [r for r in self._records()
                if r.get("dataset_digest") == dataset_digest
                and r.get("kind") == KIND_CANDIDATE_EVAL and r.get("counted") is True]

    def _sharpes(self, dataset_digest: str) -> list[Decimal]:
        return [Decimal(t["is_sharpe"]) for t in self.trial_states(dataset_digest)
                if t["is_sharpe"] is not None]

    def summary(self, dataset_digest: str) -> dict:
        """digest ごとの DSR 母数を集計する。

        n_is: 計上済み candidate_eval 件数 / n_f: 系統別のその内訳 /
        k_oos: oos_unseal 件数 / var_sr_is: 計上済み candidate_eval の
        is_sharpe (記録があるもの) の母集団分散 (Decimal 文字列、標本1件以下は
        "0") / sr_count: Sharpe 標本数。
        """
        _validate_key(dataset_digest, "dataset_digest")
        all_recs = self._records()
        states = self._consolidate_candidates(all_recs, dataset_digest)
        n_f: dict[str, int] = {}
        n_by_candidate: dict[str, int] = {}
        n_by_outcome: dict[str, int] = {}
        return_series_count = 0
        for t in states:
            fam = t["strategy_family"]
            n_f[fam] = n_f.get(fam, 0) + 1
            cid = t["candidate_id"]
            if cid is not None:
                n_by_candidate[cid] = n_by_candidate.get(cid, 0) + 1
            out = t["final_outcome"]
            if out is not None:
                n_by_outcome[out] = n_by_outcome.get(out, 0) + 1
            if t["latest_return_series"] is not None:
                return_series_count += 1
        sharpes = [Decimal(t["is_sharpe"]) for t in states if t["is_sharpe"] is not None]
        if len(sharpes) <= 1:
            var = Decimal("0")
        else:
            mean = sum(sharpes, Decimal("0")) / len(sharpes)
            var = sum(((x - mean) ** 2 for x in sharpes), Decimal("0")) / len(sharpes)
        k_oos = count_oos_unseals(all_recs, dataset_digest)
        return {
            "dataset_digest": dataset_digest,
            "n_is": len(states),
            "n_f": dict(sorted(n_f.items())),
            "n_by_candidate": dict(sorted(n_by_candidate.items())),
            "n_by_outcome": dict(sorted(n_by_outcome.items())),
            "return_series_count": return_series_count,
            "k_oos": k_oos,
            "var_sr_is": str(var),
            "sr_count": len(sharpes),
        }

    def oos_open_counts(self, dataset_digest: str,
                        strategy_family: str | None = None) -> int:
        """oos_unseal レコードの件数を返す (K-2: OOS開封上限の参照源)。

        開封は _decide で常に counted=True になるため counted は見ない。
        strategy_family 指定時はその系統だけを数える。不正なキーは
        _validate_key で ValueError (fail-closed)。
        """
        _validate_key(dataset_digest, "dataset_digest")
        if strategy_family is not None:
            _validate_key(strategy_family, "strategy_family")
        return count_oos_unseals(self._records(), dataset_digest, strategy_family)

    def dsr_summary(self, dataset_digest: str, *, observed_sharpe=None,
                    n_observations: int | None = None,
                    skewness=0, kurtosis=3) -> dict:
        """Deflated Sharpe Ratio (Bailey & López de Prado, 2014) の近似を返す。

        式:
          SR0 = sqrt(V) * ((1 - g) * Z^-1(1 - 1/N) + g * Z^-1(1 - 1/(N*e)))
              V = Var[SR_IS] (計上済み IS Sharpe の母集団分散)、N = n_is、
              g = オイラー・マスケローニ定数、Z = 標準正規 CDF。
              (False Strategy Theorem による N 回試行下の期待最大 Sharpe)
          DSR = Z((SR* - SR0) / sigma_SR)
              SR* = observed_sharpe (省略時は計上済み IS Sharpe の最大値)。
              n_observations=T を与えた場合 (method="bailey_lopez_de_prado"):
                sigma_SR = sqrt((1 - g3*SR* + (g4 - 1)/4 * SR*^2) / (T - 1))
                g3 = 歪度、g4 = 尖度 (正規なら 0 と 3)。SR は T と同じ周期の
                非年率値であること。
              T を与えない場合 (method="cross_sectional"): 帰無仮説 (全試行の
                真の Sharpe が 0) の下で試行間のばらつきは推定誤差そのもの、
                という前提で sigma_SR = sqrt(V) と近似する。

        前提: 試行は独立 (N は独立試行数の上限近似で、相関がある場合 DSR は
        保守側に倒れる)。標本 2 件未満・分散 0・分母が非正のときは
        status="not_evaluated" と理由を返し、合格値を黙って作らない。
        """
        s = self.summary(dataset_digest)
        base = {"n_is": s["n_is"], "var_sr_is": s["var_sr_is"], "sr_count": s["sr_count"]}

        def not_eval(reason: str) -> dict:
            return {"status": "not_evaluated", "reason": reason, "dsr": None, **base}

        if s["sr_count"] < 2:
            return not_eval(f"need >=2 IS Sharpe samples, got {s['sr_count']}")
        var = Decimal(s["var_sr_is"])
        if var <= 0:
            return not_eval("Var[SR_IS] is 0")
        sharpes = self._sharpes(dataset_digest)
        sr_star = (max(sharpes) if observed_sharpe is None
                   else _to_finite_decimal(observed_sharpe, "observed_sharpe"))
        n = s["n_is"]
        nd = NormalDist()
        g = EULER_MASCHERONI
        sd = math.sqrt(float(var))
        sr0 = sd * ((1 - g) * nd.inv_cdf(1 - 1 / n) + g * nd.inv_cdf(1 - 1 / (n * math.e)))
        sr = float(sr_star)
        if n_observations is None:
            method = "cross_sectional"
            sigma = sd
        else:
            if (isinstance(n_observations, bool) or not isinstance(n_observations, int)
                    or n_observations < 2):
                raise ValueError("n_observations must be an int >= 2")
            g3 = float(_to_finite_decimal(skewness, "skewness"))
            g4 = float(_to_finite_decimal(kurtosis, "kurtosis"))
            inner = 1 - g3 * sr + (g4 - 1) / 4 * sr * sr
            if inner <= 0:
                return not_eval("non-positive variance term in DSR denominator")
            method = "bailey_lopez_de_prado"
            sigma = math.sqrt(inner / (n_observations - 1))
        dsr = nd.cdf((sr - sr0) / sigma)
        return {
            "status": "evaluated",
            "method": method,
            "dsr": repr(dsr),
            "sr_star": str(sr_star),
            "expected_max_sr": repr(sr0),
            **base,
        }


def g1_trial_summary(ledger: TrialLedger, dataset_digest: str, **dsr_kwargs) -> dict:
    """evaluate_g1(trial_summary=...) へ渡す添付用の集計を作る。"""
    s = ledger.summary(dataset_digest)
    d = ledger.dsr_summary(dataset_digest, **dsr_kwargs)
    return {"n_is": s["n_is"], "n_f": s["n_f"], "k_oos": s["k_oos"],
            "var_sr_is": s["var_sr_is"], "dsr_status": d["status"], "dsr": d["dsr"]}
