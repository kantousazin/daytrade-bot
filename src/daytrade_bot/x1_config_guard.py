"""X-1 (K-1追補): バックテスト設定の Fail-Closed 検証と解決済みスナップショット.

PLAN.md X-1 (フェーズ0・対応: Zephris):
  - 暗黙デフォルト (スリッページ0% 等) と相対期間指定を全廃し、全必須項目の
    明示を強制する。欠落・未知キー・相対期間・型違いは本体実行前に ValueError
    で即時停止する (呼び出し側 CLI はこれを非ゼロ終了に写す)。
  - 解決済み全条件 + 実営業日境界を resolved_config に固め、その正規化 JSON の
    sha256 を config_hash とする (キー順に依存しない)。
  - 秘密情報 (password / token / api_key 等を名前に含むキー) は入力の段階で
    拒否し、config にも台帳にも入らないようにする。

台帳記録 (record_config_snapshot) について:
  trial_ledger に非計上の専用種別 "config_snapshot" と config_snapshot
  ペイロード受け口を追加した (司令塔統合時に実施)。record_config_snapshot は
  その種別で台帳へ実際に追記し、resolved_config + config_hash +
  dataset_digest + evaluator_hash の4点を同一レコードに記録する。種別は
  _decide で常に counted=False のため DSR 試行回数は変化しない。

現物限定・ブラックリストには触れない。実口座接続・実発注のコードは含まない。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal, InvalidOperation
from types import MappingProxyType
from typing import Any, Mapping

from .trial_ledger import TrialLedger

REQUIRED_TOP_LEVEL_KEYS = frozenset({
    "period_start", "period_end", "exit_variant", "cost_multiplier",
    "execution", "strategy_params", "actual_trading_days",
})
EXECUTION_KEYS = frozenset({"participation_rate", "stop_first", "volume_cap_enabled"})
EXIT_VARIANTS = frozenset({"E0", "E4"})
MAX_STRATEGY_PARAMS = 4  # プロジェクト規約: パラメータ数は識別子込み4個以内
SECRET_MARKERS = ("password", "passwd", "secret", "token", "api_key", "apikey",
                  "credential")
SNAPSHOT_KIND = "config_snapshot"

# ASCII 数字限定 (\d は全角数字等にも一致するため使わない)。
_DATE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


# ---------------------------------------------------------------- 検証ヘルパー

def _check_no_secret_keys(obj: Any, path: str = "") -> None:
    """全ネスト階層のキーを大文字小文字無視で検査し、秘密情報らしき名前を拒否する。"""
    if isinstance(obj, Mapping):
        for k, v in obj.items():
            here = f"{path}.{k}" if path else str(k)
            if isinstance(k, str):
                low = k.lower()
                for marker in SECRET_MARKERS:
                    if marker in low:
                        raise ValueError(
                            f"secret-looking key is not allowed in config: {here!r} "
                            f"(matches {marker!r}); secrets must never enter config/ledger")
            _check_no_secret_keys(v, here)
    elif isinstance(obj, (list, tuple)):
        for i, v in enumerate(obj):
            _check_no_secret_keys(v, f"{path}[{i}]")


def _parse_date(value: Any, name: str) -> date:
    # datetime は date のサブクラスだが、文字列以外は一律拒否する (暗黙変換禁止)。
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a 'YYYY-MM-DD' string, got {type(value).__name__}")
    if not _DATE_RE.fullmatch(value):
        raise ValueError(f"{name} must strictly match YYYY-MM-DD (no relative spec): {value!r}")
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"{name} is not a real calendar date: {value!r}") from e


def _to_finite_decimal(value: Any, name: str) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{name} must not be bool")
    if isinstance(value, Decimal):
        d = value
    elif isinstance(value, int):
        d = Decimal(value)
    elif isinstance(value, float):
        d = Decimal(repr(value))  # 二進誤差の桁を持ち込まない
    elif isinstance(value, str):
        if not value or value != value.strip():
            raise ValueError(f"{name} must be a non-empty string without surrounding whitespace")
        try:
            d = Decimal(value)
        except (InvalidOperation, ValueError) as e:
            raise ValueError(f"{name} is not Decimal-convertible: {value!r}") from e
    else:
        raise ValueError(f"{name} is not Decimal-convertible: {type(value).__name__}")
    if not d.is_finite():
        raise ValueError(f"{name} must be finite: {value!r}")
    return d


def _check_exact_keys(m: Mapping, required: frozenset, where: str) -> None:
    for k in m:
        if not isinstance(k, str):
            raise ValueError(f"{where}: keys must be strings, got {type(k).__name__}")
    unknown = sorted(set(m) - required)
    if unknown:
        raise ValueError(f"{where}: unknown key(s): {unknown}")
    missing = sorted(required - set(m))
    if missing:
        raise ValueError(f"{where}: missing required key: {missing[0]!r} (all missing: {missing})")


def _validate_hash_key(value: Any, name: str) -> None:
    # trial_ledger._validate_key と同じ規則 (前後空白も正規化せず拒否)。
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string")
    if not value or not value.strip():
        raise ValueError(f"{name} must not be empty")
    if value != value.strip():
        raise ValueError(f"{name} must not have leading/trailing whitespace")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
                      allow_nan=False)


def compute_config_hash(resolved_config: Mapping) -> str:
    return hashlib.sha256(canonical_json(dict(resolved_config)).encode("utf-8")).hexdigest()


# ---------------------------------------------------------------- 解決済み設定

@dataclass(frozen=True)
class ResolvedConfig:
    period_start: date
    period_end: date
    exit_variant: str
    cost_multiplier: Decimal
    execution: Mapping[str, Any]          # MappingProxyType (読み取り専用)
    strategy_params: Mapping[str, Any]    # MappingProxyType (読み取り専用)
    actual_start: date
    actual_end: date
    trading_day_count: int
    resolved_config: dict
    config_hash: str


def load_and_validate_config(raw: Mapping) -> ResolvedConfig:
    """生の設定 Mapping を Fail-Closed で検証し ResolvedConfig に解決する。

    暗黙デフォルトは一切持たない。欠落・未知キー・相対期間・型違い・範囲外は
    全て ValueError。
    """
    if not isinstance(raw, Mapping):
        raise ValueError("config must be a Mapping")
    _check_no_secret_keys(raw)
    _check_exact_keys(raw, REQUIRED_TOP_LEVEL_KEYS, "config")

    period_start = _parse_date(raw["period_start"], "period_start")
    period_end = _parse_date(raw["period_end"], "period_end")
    if period_start > period_end:
        raise ValueError(f"period_start {period_start} must be <= period_end {period_end}")

    exit_variant = raw["exit_variant"]
    if not isinstance(exit_variant, str) or exit_variant not in EXIT_VARIANTS:
        raise ValueError(f"exit_variant must be exactly one of {sorted(EXIT_VARIANTS)}: "
                         f"{exit_variant!r}")

    cost_multiplier = _to_finite_decimal(raw["cost_multiplier"], "cost_multiplier")
    if cost_multiplier <= 0:
        raise ValueError(f"cost_multiplier must be > 0: {cost_multiplier}")

    ex = raw["execution"]
    if not isinstance(ex, Mapping):
        raise ValueError("execution must be a Mapping")
    _check_exact_keys(ex, EXECUTION_KEYS, "execution")
    participation_rate = _to_finite_decimal(ex["participation_rate"],
                                            "execution.participation_rate")
    if not (Decimal("0") < participation_rate <= Decimal("1")):
        raise ValueError(f"execution.participation_rate must satisfy 0 < x <= 1: "
                         f"{participation_rate}")
    if ex["stop_first"] is not True:
        raise ValueError(f"execution.stop_first must be exactly True: {ex['stop_first']!r}")
    volume_cap_enabled = ex["volume_cap_enabled"]
    if not isinstance(volume_cap_enabled, bool):
        raise ValueError("execution.volume_cap_enabled must be bool")
    execution = {"participation_rate": participation_rate, "stop_first": True,
                 "volume_cap_enabled": volume_cap_enabled}

    sp = raw["strategy_params"]
    if not isinstance(sp, Mapping):
        raise ValueError("strategy_params must be a Mapping")
    if not (1 <= len(sp) <= MAX_STRATEGY_PARAMS):
        raise ValueError(f"strategy_params must have 1..{MAX_STRATEGY_PARAMS} entries, "
                         f"got {len(sp)}")
    strategy_params: dict[str, Any] = {}
    sp_json: dict[str, Any] = {}
    for k, v in sp.items():
        if not isinstance(k, str) or not k.strip() or k != k.strip():
            raise ValueError(f"strategy_params key must be a non-empty string without "
                             f"surrounding whitespace: {k!r}")
        name = f"strategy_params.{k}"
        if isinstance(v, str):
            if not v:
                raise ValueError(f"{name} must not be an empty string")
            strategy_params[k] = v
            sp_json[k] = v
        elif isinstance(v, (bool, int, float, Decimal)):
            d = _to_finite_decimal(v, name)  # bool はここで拒否される
            strategy_params[k] = d
            sp_json[k] = str(d)
        else:
            raise ValueError(f"{name} must be a finite number or string, "
                             f"got {type(v).__name__}")

    days_raw = raw["actual_trading_days"]
    if not isinstance(days_raw, (list, tuple)):
        raise ValueError("actual_trading_days must be a list of 'YYYY-MM-DD' strings")
    if not days_raw:
        raise ValueError("actual_trading_days must not be empty")
    days = [_parse_date(s, f"actual_trading_days[{i}]") for i, s in enumerate(days_raw)]
    if len(set(days)) != len(days):
        raise ValueError("actual_trading_days must not contain duplicates")
    for prev, cur in zip(days, days[1:]):
        if cur <= prev:
            raise ValueError(f"actual_trading_days must be strictly increasing: "
                             f"{prev} then {cur}")
    if days[0] < period_start or days[-1] > period_end:
        raise ValueError(f"actual_trading_days must lie within [{period_start}, {period_end}]: "
                         f"got [{days[0]}, {days[-1]}]")

    resolved = {
        "period_start": period_start.isoformat(),
        "period_end": period_end.isoformat(),
        "exit_variant": exit_variant,
        "cost_multiplier": str(cost_multiplier),
        "execution": {"participation_rate": str(participation_rate),
                      "stop_first": True,
                      "volume_cap_enabled": volume_cap_enabled},
        "strategy_params": sp_json,
        "actual_trading_days": [d.isoformat() for d in days],
        "actual_start": days[0].isoformat(),
        "actual_end": days[-1].isoformat(),
        "trading_day_count": len(days),
    }
    return ResolvedConfig(
        period_start=period_start,
        period_end=period_end,
        exit_variant=exit_variant,
        cost_multiplier=cost_multiplier,
        execution=MappingProxyType(execution),
        strategy_params=MappingProxyType(strategy_params),
        actual_start=days[0],
        actual_end=days[-1],
        trading_day_count=len(days),
        resolved_config=resolved,
        config_hash=compute_config_hash(resolved),
    )


# ---------------------------------------------------------------- 台帳スナップショット

def record_config_snapshot(ledger: TrialLedger, *, resolved: ResolvedConfig,
                           dataset_digest: str, evaluator_hash: str,
                           aux_dataset_digest: str, rolls_digest: str,
                           rule_spec_hash: str | None = None) -> dict:
    """解決済み設定スナップショットを台帳へ追記し、追記したレコードを返す。

    非計上の専用種別 "config_snapshot" で TrialLedger.record へ実際に
    追記し、成功時は "recorded": True・"counted": False を付けて返す。
    resolved_config が config_hash と一致しない (生成後に改変された) 場合は
    追記前に ValueError (fail-closed)。EIN-4 の digest 三つ組はこの経路では
    必須で、sha256 形式の検証と保存は TrialLedger.record が行う。
    rule_spec_hash 付きのときは、同じ試行キーの既存記録と digest 三つ組が
    照合される。ただし拘束するのは三つ組だけであり、resolved_config の
    exit_variant と candidate_eval の exit_variant の一致や、config_hash と
    rule_spec_hash の対応はここでは検証しない (X-1 の仕様判断として未確定)。
    rule_spec_hash=None のスナップショットは試行を特定できず、三つ組も
    既存試行には拘束されない。
    """
    if not isinstance(ledger, TrialLedger):
        raise ValueError("ledger must be a TrialLedger")
    if not isinstance(resolved, ResolvedConfig):
        raise ValueError("resolved must be a ResolvedConfig")
    _validate_hash_key(dataset_digest, "dataset_digest")
    _validate_hash_key(evaluator_hash, "evaluator_hash")
    if rule_spec_hash is not None:
        _validate_hash_key(rule_spec_hash, "rule_spec_hash")
    if compute_config_hash(resolved.resolved_config) != resolved.config_hash:
        raise ValueError("resolved_config does not match config_hash (mutated after resolve)")
    snapshot = json.loads(canonical_json(resolved.resolved_config))  # 深いコピー
    _check_no_secret_keys(snapshot)
    rec = ledger.record(
        SNAPSHOT_KIND, dataset_digest=dataset_digest, evaluator_hash=evaluator_hash,
        aux_dataset_digest=aux_dataset_digest, rolls_digest=rolls_digest,
        rule_spec_hash=rule_spec_hash,
        config_snapshot={"resolved_config": snapshot,
                         "config_hash": resolved.config_hash})
    return {
        **rec,
        "kind": SNAPSHOT_KIND,
        "recorded": True,
        "counted": False,
        "config_hash": resolved.config_hash,
        "resolved_config": snapshot,
        "ledger_path": str(ledger.ledger_path),
    }
