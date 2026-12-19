"""X-4: 08:30 プリフライト拡張 (API 無応答検知・kabu ステーション版数変化検知・
履歴データ欠損検査・場中1分足収集欠損による銘柄単位の新規停止・運用ルール記録)。

フェーズ1 (Pre-G2)。単独モジュールで、既存のプリフライト／ゲートには依存しない。
判定に必要な観測値 (API 応答可否・スキーマ検証結果・版数・欠損日・欠損銘柄・
検査時刻) はすべて呼び出し側が PreflightInputs として明示的に注入する。

設計不変条件:
  - evaluate_preflight は純関数で決定的: 壁時計・ファイル・ネットワーク・
    環境変数を一切読まない。同じ入力からは常に等しい結果を返す。
  - ENTRY_HALT ラッチ条件 (いずれか1つで当日の新規エントリーを全停止):
      * API 無応答 (kabu ステーション自動更新待ち等)      -> "api_unresponsive"
      * API 応答スキーマ検証失敗                          -> "api_schema_invalid"
      * ORB / RVOL / ユニバース計算用の履歴データ欠損が1日でもある
                                                          -> "historical_data_missing"
    ラッチは本モジュールでは解除しない (解除 API を置かない)。
  - 場中1分足の収集欠損 ("intraday_collection_gap") は当日のラッチにはしない。
    該当銘柄だけを blocked_symbols に入れ、その銘柄の当日新規を止める。
    約定が無いだけの正当な空バーは呼び出し側で欠損から除外して渡すこと
    (本モジュールに渡された銘柄はすべて「収集欠損」として扱う)。
  - 版数変化 (gateway_version != previous_version) 単独ではラッチしない。
    version_changed=True・schema_strict_mode=True・警告を立てる。厳格スキーマ
    検証の結果が api_schema_ok=False ならば api_schema_invalid でラッチする。
    版数を取得できない (gateway_version=None) または前回記録が無い
    (previous_version=None) 場合は変化を判定できないため、version_changed は
    False のまま警告を出し、fail-closed 側として schema_strict_mode=True にする。
  - UI 自動操作 (画面クリック等) による更新ダイアログの回避は行わない。
    本モジュールは判定のみで、いかなる外部操作も実行しない。
  - reason_codes は REASON_ORDER の定義順、warnings も固定順で出力する。
  - checklist は運用ルールの固定文字列で、入力によって変化しない。
  - 不正入力はすべて ValueError で fail-closed。

本モジュールは標準ライブラリのみを使い、実口座・実発注・ネットワーク・
UI 自動操作には一切接続しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import FrozenSet, Optional, Tuple

# ---------------------------------------------------------------------------
# 理由コード (この順序で reason_codes に並ぶ)
# ---------------------------------------------------------------------------
REASON_API_UNRESPONSIVE = "api_unresponsive"
REASON_API_SCHEMA_INVALID = "api_schema_invalid"
REASON_HISTORICAL_DATA_MISSING = "historical_data_missing"
REASON_INTRADAY_COLLECTION_GAP = "intraday_collection_gap"

REASON_ORDER: Tuple[str, ...] = (
    REASON_API_UNRESPONSIVE,
    REASON_API_SCHEMA_INVALID,
    REASON_HISTORICAL_DATA_MISSING,
    REASON_INTRADAY_COLLECTION_GAP,
)

LATCHING_REASONS: FrozenSet[str] = frozenset({
    REASON_API_UNRESPONSIVE,
    REASON_API_SCHEMA_INVALID,
    REASON_HISTORICAL_DATA_MISSING,
})

# ---------------------------------------------------------------------------
# 警告 (接頭辞は固定。版数等の詳細は ":" 以降に付く)
# ---------------------------------------------------------------------------
WARN_VERSION_CHANGED = "gateway_version_changed"
WARN_VERSION_UNAVAILABLE = "gateway_version_unavailable"
WARN_VERSION_BASELINE_MISSING = "gateway_version_baseline_missing"

# ---------------------------------------------------------------------------
# 運用ルール (固定チェックリスト)
# ---------------------------------------------------------------------------
CHECKLIST_DEPLOY_WINDOW = (
    "deploy_window: デプロイ・差し替えは大引け後かつ当日照合 (reconciliation) "
    "完了後から翌営業日 08:25 までに限る。再開には 08:30 プリフライト合格が必須"
)
CHECKLIST_NO_OTHER_AI_TOOLS = (
    "gateway_hygiene: ゲートウェイ PC では他の AI ツールおよび不要な GUI "
    "アプリを起動しない"
)
CHECKLIST_NO_UI_AUTOMATION = (
    "no_ui_automation: kabu ステーションの更新待ち・版数変化を UI 自動操作で "
    "回避しない (検知時は警告と厳格スキーマ検証で対応する)"
)

CHECKLIST: Tuple[str, ...] = (
    CHECKLIST_DEPLOY_WINDOW,
    CHECKLIST_NO_OTHER_AI_TOOLS,
    CHECKLIST_NO_UI_AUTOMATION,
)


# ---------------------------------------------------------------------------
# 入力検証
# ---------------------------------------------------------------------------
def _require_bool(name: str, value: object) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be bool, got {value!r}")
    return value


def _require_version(name: str, value: object) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be str or None, got {value!r}")
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{name} must not be blank")
    if stripped != value:
        raise ValueError(f"{name} must not have surrounding whitespace: {value!r}")
    if value.startswith("-"):
        raise ValueError(f"{name} must not be negative: {value!r}")
    return value


def _require_str_tuple(name: str, value: object) -> Tuple[str, ...]:
    if not isinstance(value, tuple):
        raise ValueError(f"{name} must be a tuple, got {type(value).__name__}")
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{name} contains an empty/blank or non-str entry: {item!r}")
        if item.strip() != item:
            raise ValueError(f"{name} entry has surrounding whitespace: {item!r}")
    return value


@dataclass(frozen=True)
class PreflightInputs:
    """プリフライト判定への注入値。構築時に検証し、不正は ValueError。

    api_responsive:          API が時間内に応答したか (自動更新待ち等で無応答なら False)
    api_schema_ok:           API 応答スキーマ検証に合格したか
    gateway_version:         ゲートウェイ上の kabu ステーション実行ファイル版数 (取得失敗は None)
    previous_version:        前回記録された版数 (記録なしは None)
    historical_missing_days: ORB/RVOL/ユニバース計算用履歴データが欠損している日 (YYYY-MM-DD)
    collection_gap_symbols:  当日の場中1分足に収集欠損がある銘柄 (正当な空バーは除外済み)
    checked_at:              検査時刻 (tz-aware 必須)
    """

    api_responsive: bool
    api_schema_ok: bool
    gateway_version: Optional[str]
    previous_version: Optional[str]
    historical_missing_days: Tuple[str, ...]
    collection_gap_symbols: Tuple[str, ...]
    checked_at: datetime

    def __post_init__(self) -> None:
        _require_bool("api_responsive", self.api_responsive)
        _require_bool("api_schema_ok", self.api_schema_ok)
        _require_version("gateway_version", self.gateway_version)
        _require_version("previous_version", self.previous_version)

        days = _require_str_tuple("historical_missing_days", self.historical_missing_days)
        if len(set(days)) != len(days):
            raise ValueError(f"historical_missing_days contains duplicates: {days!r}")
        for day in days:
            try:
                parsed = date.fromisoformat(day)
            except ValueError as exc:
                raise ValueError(f"historical_missing_days entry is not YYYY-MM-DD: {day!r}") from exc
            if parsed.isoformat() != day:
                raise ValueError(f"historical_missing_days entry is not YYYY-MM-DD: {day!r}")

        _require_str_tuple("collection_gap_symbols", self.collection_gap_symbols)

        if not isinstance(self.checked_at, datetime):
            raise ValueError(f"checked_at must be datetime, got {self.checked_at!r}")
        if self.checked_at.tzinfo is None or self.checked_at.utcoffset() is None:
            raise ValueError("checked_at must be timezone-aware (naive datetime rejected)")


@dataclass(frozen=True)
class PreflightResult:
    """プリフライト判定結果 (不変)。"""

    entry_halt_latched: bool
    reason_codes: Tuple[str, ...]
    warnings: Tuple[str, ...]
    version_changed: bool
    blocked_symbols: FrozenSet[str]
    schema_strict_mode: bool
    checklist: Tuple[str, ...]
    checked_at: datetime

    def __post_init__(self) -> None:
        latching = any(code in LATCHING_REASONS for code in self.reason_codes)
        if self.entry_halt_latched != latching:
            raise ValueError("entry_halt_latched must match presence of a latching reason code")
        if self.version_changed and not self.schema_strict_mode:
            raise ValueError("version_changed requires schema_strict_mode")
        if self.blocked_symbols and REASON_INTRADAY_COLLECTION_GAP not in self.reason_codes:
            raise ValueError("blocked_symbols requires intraday_collection_gap reason")


# ---------------------------------------------------------------------------
# 判定
# ---------------------------------------------------------------------------
def evaluate_preflight(inputs: PreflightInputs) -> PreflightResult:
    """注入値のみから決定的にプリフライト結果を返す純関数。"""
    if not isinstance(inputs, PreflightInputs):
        raise ValueError(f"inputs must be PreflightInputs, got {type(inputs).__name__}")

    reasons = set()
    warnings = []

    if not inputs.api_responsive:
        reasons.add(REASON_API_UNRESPONSIVE)
    if not inputs.api_schema_ok:
        reasons.add(REASON_API_SCHEMA_INVALID)
    if inputs.historical_missing_days:
        reasons.add(REASON_HISTORICAL_DATA_MISSING)

    blocked = frozenset(inputs.collection_gap_symbols)
    if blocked:
        reasons.add(REASON_INTRADAY_COLLECTION_GAP)

    version_changed = False
    strict = False
    gw, prev = inputs.gateway_version, inputs.previous_version
    if gw is None:
        warnings.append(f"{WARN_VERSION_UNAVAILABLE}: previous={prev}")
        strict = True
    elif prev is None:
        warnings.append(f"{WARN_VERSION_BASELINE_MISSING}: current={gw}")
        strict = True
    elif gw != prev:
        version_changed = True
        strict = True
        warnings.append(f"{WARN_VERSION_CHANGED}: {prev} -> {gw}")

    reason_codes = tuple(code for code in REASON_ORDER if code in reasons)
    latched = any(code in LATCHING_REASONS for code in reason_codes)

    return PreflightResult(
        entry_halt_latched=latched,
        reason_codes=reason_codes,
        warnings=tuple(warnings),
        version_changed=version_changed,
        blocked_symbols=blocked,
        schema_strict_mode=strict,
        checklist=CHECKLIST,
        checked_at=inputs.checked_at,
    )


def run_preflight(inputs: PreflightInputs) -> PreflightResult:
    """evaluate_preflight の別名。"""
    return evaluate_preflight(inputs)


def symbol_entry_allowed(result: PreflightResult, symbol: str) -> bool:
    """当日その銘柄の新規エントリー可否。ラッチ中または収集欠損銘柄なら False。"""
    if not isinstance(result, PreflightResult):
        raise ValueError(f"result must be PreflightResult, got {type(result).__name__}")
    if not isinstance(symbol, str) or not symbol.strip():
        raise ValueError(f"symbol must be a non-blank str, got {symbol!r}")
    if result.entry_halt_latched:
        return False
    return symbol not in result.blocked_symbols
