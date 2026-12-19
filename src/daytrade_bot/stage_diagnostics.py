"""P-2 — Stage1/2 の Fail-Closed ウォームアップガード＋結果重複検知＋
仲値／執行損益分離診断 (フェーズ0)。

出典: PLAN.md P-2 (2026-12-07 日次自己改善・codecraft 記事の取り込み判定)。
3つの規律を検証基盤側で構造的に強制する:

  1. ウォームアップガード: 全特徴量・指標は最小必要足本数
     ``required_bars`` を宣言し、本数不足・欠損 (None)・NaN/Inf のときは
     暗黙フォールバック (fillna(0) 等) を一切せず
     ``INVALID_INSUFFICIENT_DATA`` で明示的に無効化する。候補銘柄への
     適用はランキング前に行い (``filter_ranked_candidates``)、無効銘柄が
     ランキングや銘柄コード順への退化に混入しないようにする。
  2. 結果重複検知: Stage1/2 スイープでは条件ごとに取引系列の
     フィンガープリント (sha256) を算出し、異なる条件間で同一の
     非空フィンガープリントが並んだら、既定値落ち・死にパラメータの
     バグ疑いとして ``DuplicateResultError`` で検証を自動停止する。
     トレード0件の結果同士は対象外 (何も起きなかった実行が複数ある
     こと自体は退化の証拠にならない)。
  3. 仲値／執行損益の分離診断: トレード列から仲値ベースの純粋合図損益
     ``Gross_Mid_bps`` と、執行摩擦 (スリッページ＋手数料＋逆選択)
     ``Exec_Drag_bps`` を分離して併記する。分離列は診断専用で、
     仲値損益がプラスでも現行モデルで基準未達の候補を救済しない
     (ゲート判定には一切接続しない)。執行方式の変更は DSR 試行回数
     への計上対象である点は trial_ledger 側の規約に従う。

現物限定・ブラックリストには触れない。実口座接続・実発注のコードは含まない。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Mapping, Sequence

from .config import CostConfig
from .replay import DayInput, G1MathConfig, LockedSizingParams, ReplayTrade, run_historical_replay
from .strategy_orb import MinuteBar, OrbParams

INVALID_INSUFFICIENT_DATA = "INVALID_INSUFFICIENT_DATA"


class DuplicateResultError(RuntimeError):
    """異なるスイープ条件で同一の取引系列が再現した (退化パラメータ疑い)。"""


# ---------------------------------------------------------------- ウォームアップガード

@dataclass(frozen=True)
class FeatureRequirement:
    """特徴量・指標の最小必要足本数の宣言。"""
    name: str
    required_bars: int

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ValueError("feature name must be a non-empty string")
        if isinstance(self.required_bars, bool) or not isinstance(self.required_bars, int):
            raise ValueError("required_bars must be an int")
        if self.required_bars <= 0:
            raise ValueError("required_bars must be positive")


def _is_finite_number(v) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, Decimal):
        return v.is_finite()
    if isinstance(v, int):
        return True
    if isinstance(v, float):
        return v == v and v not in (float("inf"), float("-inf"))
    return False


def validate_series(values: Sequence | None, required_bars: int) -> str | None:
    """系列が ``required_bars`` を満たし全要素が有限かを検証する。

    戻り値: 有効なら None、無効なら INVALID_INSUFFICIENT_DATA。
    本数不足・None (欠損)・要素の None・NaN/Inf は全て無効であり、
    0埋め等の暗黙フォールバックは行わない (fail-closed)。
    """
    if isinstance(required_bars, bool) or not isinstance(required_bars, int) or required_bars <= 0:
        raise ValueError("required_bars must be a positive int")
    if values is None or len(values) < required_bars:
        return INVALID_INSUFFICIENT_DATA
    for v in values:
        if v is None or not _is_finite_number(v):
            return INVALID_INSUFFICIENT_DATA
    return None


def validate_bars(bars: Sequence[MinuteBar] | None, required_bars: int) -> str | None:
    """分足系列のウォームアップ検証 (OHLC・出来高の有限性を含む)。"""
    if bars is None or len(bars or ()) < required_bars:
        return INVALID_INSUFFICIENT_DATA
    for b in bars:
        for v in (b.open, b.high, b.low, b.close, b.volume):
            if v is None or not _is_finite_number(v):
                return INVALID_INSUFFICIENT_DATA
    return None


@dataclass(frozen=True)
class FeatureEvaluation:
    valid: bool
    invalid: Mapping[str, str]   # 特徴量名 -> 理由コード (無効なものだけ)

    @property
    def entries_allowed(self) -> int:
        """無効時はエントリー0件を構造的に保証するための件数上限。"""
        return 0 if not self.valid else -1  # -1 = 制限なし


def evaluate_features(requirements: Sequence[FeatureRequirement],
                      series_by_name: Mapping[str, Sequence | None]) -> FeatureEvaluation:
    """宣言された全特徴量を検証する。1つでも無効なら全体を無効とする。"""
    invalid: dict[str, str] = {}
    for req in requirements:
        # 宣言した特徴量の系列自体が欠けている場合も欠損として無効化する。
        reason = validate_series(series_by_name.get(req.name), req.required_bars)
        if reason is not None:
            invalid[req.name] = reason
    return FeatureEvaluation(valid=not invalid, invalid=invalid)


def orb_feature_requirements(params: OrbParams) -> tuple[FeatureRequirement, ...]:
    """現行 ORB の特徴量宣言。レンジ計測には range_minutes 本が必要。"""
    return (FeatureRequirement("opening_range", params.range_minutes),)


def filter_ranked_candidates(ranked_codes: Sequence[str],
                             bars_by_code: Mapping[str, Sequence[MinuteBar] | None],
                             requirements: Sequence[FeatureRequirement],
                             ) -> tuple[tuple[str, ...], Mapping[str, str]]:
    """ランキング前にウォームアップ不足の銘柄を除外する。

    戻り値: (有効な銘柄コード (入力順を保持), 除外銘柄 -> 理由コード)。
    除外はランキング確定前に行うため、無効銘柄が順位を占有したり
    コード順ソートへの退化を招いたりしない。
    """
    required = max((r.required_bars for r in requirements), default=0)
    kept: list[str] = []
    excluded: dict[str, str] = {}
    for code in ranked_codes:
        reason = validate_bars(bars_by_code.get(code), required) if required else None
        if reason is None:
            kept.append(code)
        else:
            excluded[code] = reason
    return tuple(kept), excluded


# ---------------------------------------------------------------- 結果重複検知

def trade_series_fingerprint(trades: Sequence[ReplayTrade]) -> str:
    """取引系列の決定論的フィンガープリント (sha256)。

    銘柄・日付・数量・参照価格・約定価格・損益・決済理由まで含めるため、
    パラメータ変更が系列へ何も影響していない場合にだけ一致する。
    """
    rows = [{
        "code": t.code,
        "date": t.trading_date.isoformat(),
        "qty": t.qty,
        "entry_time": t.entry_time.isoformat(),
        "exit_time": t.exit_time.isoformat(),
        "entry_ref": str(t.entry_ref),
        "exit_ref": str(t.exit_ref),
        "entry_exec": str(t.entry_exec_price),
        "exit_exec": str(t.exit_exec_price),
        "net_pnl": str(t.net_pnl),
        "exit_reason": str(t.exit_reason),
    } for t in trades]
    payload = json.dumps(rows, ensure_ascii=False, sort_keys=True).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def detect_duplicates(fingerprints: Mapping[str, str],
                      trade_counts: Mapping[str, int]) -> tuple[str, str] | None:
    """異なる条件キー間で同一フィンガープリントの組があればその組を返す。

    トレード0件の条件は対象外 (空結果同士の一致は退化の証拠にしない)。
    """
    seen: dict[str, str] = {}
    for key in sorted(fingerprints):
        if trade_counts.get(key, 0) <= 0:
            continue
        fp = fingerprints[key]
        if fp in seen:
            return (seen[fp], key)
        seen[fp] = key
    return None


def assert_no_duplicate_results(fingerprints: Mapping[str, str],
                                trade_counts: Mapping[str, int]) -> None:
    """重複が検出されたら検証を自動停止する (DuplicateResultError)。"""
    dup = detect_duplicates(fingerprints, trade_counts)
    if dup is not None:
        raise DuplicateResultError(
            f"duplicate trade series across sweep conditions {dup[0]!r} and {dup[1]!r}: "
            "suspected dead/defaulted parameter — sweep stopped")


# ---------------------------------------------------------------- 分離診断

@dataclass(frozen=True)
class StageDiagnostics:
    round_trips: int
    net_profit: Decimal
    gross_mid_bps: Decimal | None    # 仲値ベース純粋合図損益 (診断専用)
    net_bps: Decimal | None          # 現行約定モデル損益 (同一分母)
    exec_drag_bps: Decimal | None    # = gross_mid_bps - net_bps (執行摩擦)

    def to_dict(self) -> dict:
        def s(v):
            return None if v is None else str(v)
        return {
            "round_trips": self.round_trips,
            "net_profit": s(self.net_profit),
            "gross_mid_bps": s(self.gross_mid_bps),
            "net_bps": s(self.net_bps),
            "exec_drag_bps": s(self.exec_drag_bps),
        }


def compute_stage_diagnostics(trades: Sequence[ReplayTrade]) -> StageDiagnostics:
    """トレード列から Gross_Mid / Exec_Drag を分離算出する。

    分母は全トレード共通で仲値想定元本 (entry_ref × qty の合計) に統一する。
    これにより gross_mid_bps - net_bps が執行摩擦そのものになる。
    トレード0件・想定元本0のときは bps を捏造せず None (未定義) とする。
    現物ロング前提: 仲値損益は (exit_ref - entry_ref) × qty。
    """
    net = sum((t.net_pnl for t in trades), Decimal("0"))
    if not trades:
        return StageDiagnostics(0, net, None, None, None)
    notional = sum((t.entry_ref * t.qty for t in trades), Decimal("0"))
    if notional <= 0:
        return StageDiagnostics(len(trades), net, None, None, None)
    gross_mid = sum(((t.exit_ref - t.entry_ref) * t.qty for t in trades), Decimal("0"))
    gross_bps = gross_mid / notional * Decimal("10000")
    net_bps = net / notional * Decimal("10000")
    return StageDiagnostics(len(trades), net, gross_bps, net_bps, gross_bps - net_bps)


# ------------------------------------------------- P-2追補: 0除算・条件付き内訳

INVALID_ZERO_DIVISION = "INVALID_ZERO_DIVISION"


def safe_ratio(numerator, denominator) -> Decimal | None:
    """0除算・非有限入力/結果を None で返す安全な比率計算 (fail-closed)。

    分母0 (基準出来高0・レンジ幅0等) や NaN/±inf の混入で生じる非有限値は
    呼び出し側が INVALID として扱う前提で、ここでは値を捏造しない。
    数値でない入力は TypeError (呼び出し側のバグを fail-closed で表面化)。
    """
    for v in (numerator, denominator):
        if isinstance(v, bool) or not isinstance(v, (Decimal, int, float)):
            raise TypeError("safe_ratio inputs must be numeric")
        if not _is_finite_number(v):
            return None
    if Decimal(str(denominator)) == 0:
        return None
    result = Decimal(str(numerator)) / Decimal(str(denominator))
    return result if result.is_finite() else None


def validate_feature_values(values: Mapping[str, object] | None) -> dict[str, str]:
    """派生特徴量の値マップを検証し、無効な特徴量名 -> 理由コードを返す。

    None・NaN/±inf は INVALID_INSUFFICIENT_DATA、0除算由来を表す
    マーカー文字列 INVALID_ZERO_DIVISION はそのまま理由として保持する。
    有効な特徴量は戻り値に含まれない。
    """
    invalid: dict[str, str] = {}
    if values is None:
        return {"<all>": INVALID_INSUFFICIENT_DATA}
    for name, v in values.items():
        if isinstance(v, str) and v == INVALID_ZERO_DIVISION:
            invalid[name] = INVALID_ZERO_DIVISION
        elif v is None or not _is_finite_number(v):
            invalid[name] = INVALID_INSUFFICIENT_DATA
    return invalid


def exclude_invalid_derived(ranked_codes: Sequence[str],
                            values_by_code: Mapping[str, Mapping[str, object] | None],
                            ) -> tuple[tuple[str, ...], Mapping[str, Mapping[str, str]]]:
    """派生特徴量が無効な銘柄をランキング前に除外する (入力順保持)。

    ウォームアップ完了後でも 0除算等で NaN/±inf になった銘柄は集計・
    ランキングへ漏らさず、当該銘柄のみを fail-closed で除外する。
    """
    kept: list[str] = []
    excluded: dict[str, Mapping[str, str]] = {}
    for code in ranked_codes:
        invalid = validate_feature_values(values_by_code.get(code))
        if invalid:
            excluded[code] = invalid
        else:
            kept.append(code)
    return tuple(kept), excluded


@dataclass(frozen=True)
class TradeExecutionMeta:
    """条件付き内訳診断用の約定メタ情報 (トレードと同順で渡す)。"""
    entry_delay_bars: int          # シグナル確定から約定までの実在バー数 (1=翌実在バー)
    participation_rate: Decimal    # 前実在バー出来高に対する約定数量の比率 (0..1想定)

    def __post_init__(self) -> None:
        if isinstance(self.entry_delay_bars, bool) or not isinstance(self.entry_delay_bars, int):
            raise ValueError("entry_delay_bars must be an int")
        if self.entry_delay_bars < 1:
            raise ValueError("entry_delay_bars must be >= 1")
        if not isinstance(self.participation_rate, Decimal) or not self.participation_rate.is_finite():
            raise ValueError("participation_rate must be a finite Decimal")
        if self.participation_rate < 0 or self.participation_rate > 1:
            raise ValueError("participation_rate must be within [0, 1]")


@dataclass(frozen=True)
class ConditionalDragRow:
    group: str                     # 例: delay:next_bar / delay:across_missing / participation:Q1
    diagnostics: StageDiagnostics

    def to_dict(self) -> dict:
        d = {"group": self.group}
        d.update(self.diagnostics.to_dict())
        return d


def _participation_quartile_boundaries(rates: Sequence[Decimal]) -> tuple[Decimal, Decimal, Decimal]:
    """参加率の分位境界 (25/50/75%) を決定論的に算出する (線形補間なし・順序統計量)。"""
    ordered = sorted(rates)
    n = len(ordered)
    def q(p: int) -> Decimal:
        # p パーセンタイル位置 (0-indexed, 小さい方へ丸め) — 実装固定で決定論的
        idx = min(n - 1, max(0, (n * p) // 100))
        return ordered[idx]
    return q(25), q(50), q(75)


def compute_conditional_exec_drag(trades: Sequence[ReplayTrade],
                                  metas: Sequence[TradeExecutionMeta],
                                  ) -> tuple[ConditionalDragRow, ...]:
    """全体値と並べて出す条件付き Exec_Drag_bps 内訳を算出する。

    内訳軸: ①約定遅延 (翌1分実在バー約定=next_bar / 欠損バー跨ぎ遅延=
    across_missing) ②前実在バー出来高参加率の分位 (Q1〜Q4、当該トレード
    集合の順序統計量で決定論的に分割)。各行は compute_stage_diagnostics と
    同一分母規約で算出し、トレード0件の群は捏造せず round_trips=0・bps=None。
    trades と metas の長さ不一致・重複のない素朴な対応付け以外は受け付けない。
    """
    if len(trades) != len(metas):
        raise ValueError("trades and metas must have the same length")
    rows: list[ConditionalDragRow] = [ConditionalDragRow("all", compute_stage_diagnostics(trades))]
    if not trades:
        return tuple(rows)
    delay_groups: dict[str, list[ReplayTrade]] = {"delay:next_bar": [], "delay:across_missing": []}
    for t, m in zip(trades, metas):
        key = "delay:next_bar" if m.entry_delay_bars == 1 else "delay:across_missing"
        delay_groups[key].append(t)
    for key in ("delay:next_bar", "delay:across_missing"):
        rows.append(ConditionalDragRow(key, compute_stage_diagnostics(delay_groups[key])))
    b1, b2, b3 = _participation_quartile_boundaries([m.participation_rate for m in metas])
    pq: dict[str, list[ReplayTrade]] = {f"participation:Q{i}": [] for i in range(1, 5)}
    for t, m in zip(trades, metas):
        r = m.participation_rate
        label = "Q1" if r <= b1 else "Q2" if r <= b2 else "Q3" if r <= b3 else "Q4"
        pq[f"participation:{label}"].append(t)
    for i in range(1, 5):
        key = f"participation:Q{i}"
        rows.append(ConditionalDragRow(key, compute_stage_diagnostics(pq[key])))
    return tuple(rows)


# ---------------------------------------------------------------- Stage1 スイープ

@dataclass(frozen=True)
class SweepEntry:
    key: str
    params: OrbParams
    diagnostics: StageDiagnostics
    fingerprint: str

    def to_dict(self) -> dict:
        d = {"key": self.key, "fingerprint": self.fingerprint}
        d.update(self.diagnostics.to_dict())
        return d


def run_stage1_sweep(days: Sequence[DayInput],
                     variants: Mapping[str, OrbParams], *,
                     cost_cfg: CostConfig = CostConfig(),
                     math_cfg: G1MathConfig,
                     locked: LockedSizingParams,
                     engine_cfg=None) -> tuple[SweepEntry, ...]:
    """Stage1 スイープ: 各条件を実行し、分離列付きレポート要素を返す。

    実行後に取引系列フィンガープリントの重複検知を行い、退化が疑われる
    場合は DuplicateResultError でスイープ全体を停止する (結果は返さない)。
    """
    if not variants:
        raise ValueError("variants must not be empty")
    entries: list[SweepEntry] = []
    fingerprints: dict[str, str] = {}
    counts: dict[str, int] = {}
    for key in sorted(variants):
        kw = {}
        if engine_cfg is not None:
            kw["engine_cfg"] = engine_cfg
        result = run_historical_replay(days, orb_params=variants[key], cost_cfg=cost_cfg,
                                       math_cfg=math_cfg, locked=locked, **kw)
        fp = trade_series_fingerprint(result.trades)
        fingerprints[key] = fp
        counts[key] = len(result.trades)
        entries.append(SweepEntry(key=key, params=variants[key],
                                  diagnostics=compute_stage_diagnostics(result.trades),
                                  fingerprint=fp))
    assert_no_duplicate_results(fingerprints, counts)
    return tuple(entries)
