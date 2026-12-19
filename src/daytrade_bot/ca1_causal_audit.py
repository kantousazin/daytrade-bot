"""CA-1 S1〜S4: 1分足ラベルの確定時刻・バー使用の因果監査、因果切断再計算、fitted 窓監査と EIN-2 照合 (純粋監査モジュール)。

位置づけ (PLAN.md CA-1 進捗 2026-12-18 技術裁定):
  - 本モジュールは監査モード／CIテスト専用の純粋関数群であり、どの本番モジュール
    (desk_forward_test・replay 等) からも import しない。本番全行への列追加は行わない。
  - 時刻比較は既存 ``ein2_evaluation_inputs.audit_causal_availability`` /
    ``CausalTimestamp`` の全順序を再利用し、切断・出力比較は既存
    ``intraday_cut.truncate_day_at`` / ``outputs_up_to`` を再利用する。
  - 違反・不正入力はすべて ``CausalAuditViolation`` (ValueError 派生) で fail-closed に止める。
  - S1: 1分足ラベル t の確定時刻 = t + 1分 (``bar_confirmed_at`` / ``audit_bar_usage``)。
  - S2: 寄付き前確定欄を保持し RVOL を因果時刻で絞る日内切断
    (``truncate_day_causal`` / ``assert_cut_consistency_causal``)。
  - S3: 固定統計量 (alpha_stop_lock と由来する Pmax) の fitted 窓監査
    (``audit_alpha_stop_fitted_window`` / ``audit_locked_sizing``)。
  - S4: replay へ渡る DayInput と EIN-2 公式入力の因果照合
    (``audit_dayinput_against_ein2``)。
  - S5 以降 (合成エンドツーエンド) は本モジュールにまだ無い。
"""
from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import fields, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal

from .ein2_evaluation_inputs import (
    CausalTimestamp,
    Ein2EvaluationDayInputs,
    audit_causal_availability,
    require_official_evaluation_inputs,
)
from .evaluation_window import EvaluationWindow
from .g1_runner import LAYER_OOS, LAYER_TRAIN, LAYER_VALIDATION, split_layers
from .intraday_cut import CutConsistencyError, Runner, outputs_up_to, truncate_day_at
from .minute_pipeline import JST, expected_bar_times
from .range_window import MORNING_CLOSE, extract_opening_window
from .replay import (
    DayInput, G1MathConfig, LockedSizingParams, ReplayResult,
    derive_execution_limit_prices,
)
from .sc1_alpha_stop import (
    STATUS_LOCKED,
    AlphaStopReport,
    StopRatioObservation,
    pmax_from_alpha,
)

_BAR_LABEL_TIMES = frozenset(expected_bar_times())
_ONE_MINUTE = timedelta(minutes=1)
_SESSION_OPEN = time(9, 0)
_SESSION_LAST = time(15, 30)


class CausalAuditViolation(ValueError):
    """CA-1 因果監査の違反または監査入力の不正。監査対象の実行を即時停止させる。"""


def bar_confirmed_at(label_ts: datetime) -> CausalTimestamp:
    """1分足ラベル ``t`` の高値・安値・終値・出来高・陽線が確定する因果時刻を返す。

    規則:
      - ``label_ts`` は tz-aware な ``datetime`` 必須。JST へ変換して判定する。
      - 秒・マイクロ秒が 0 でないラベル、``minute_pipeline.expected_bar_times()``
        (前場 09:00-11:30 / 後場 12:30-15:24 / 15:30) に無い時刻は拒否する。
      - ``t + 1分 <= 15:30`` なら ``CausalTimestamp.intraday(日, t + 1分)``。
      - 15:30 ラベル (大引けバー) は ``CausalTimestamp.post_close(日)`` とする。

    15:30 ラベルの扱いについて:
      15:30 バーの確定壁時計時刻は記録が無く、15:31 等の時刻を捏造すると
      ``CausalTimestamp`` の INTRADAY 上限 (15:30) を超える。そこで壁時計を
      捏造しない保守案として「当日大引け後 (POST_CLOSE)」に確定するとみなす。
      これにより 15:30 バーは当日ザラ場中のどの判断時刻にも使えない側へ倒れる。
      この 15:30 ラベル = POST_CLOSE は PLAN.md CA-1 で「未確定」として残っている
      保守案であり、正式仕様の確定時に見直しうる。

    不正入力・規則外の時刻はすべて ``CausalAuditViolation`` で fail-closed に止める。
    営業日判定 (土日祝の拒否) は行わない。
    """
    if not isinstance(label_ts, datetime):
        raise CausalAuditViolation(
            f"bar label must be a tz-aware datetime, got {label_ts!r}"
        )
    if label_ts.tzinfo is None or label_ts.utcoffset() is None:
        raise CausalAuditViolation(
            f"bar label must be tz-aware (naive datetime rejected): {label_ts!r}"
        )
    local = label_ts.astimezone(JST)
    if local.second != 0 or local.microsecond != 0:
        raise CausalAuditViolation(
            f"bar label must be on a whole minute (second/microsecond == 0): "
            f"{label_ts.isoformat()}"
        )
    tod = local.time().replace(tzinfo=None)
    if tod not in _BAR_LABEL_TIMES:
        raise CausalAuditViolation(
            f"bar label {local.isoformat()} is not a standard minute-bar time "
            f"(minute_pipeline.expected_bar_times)"
        )
    day = local.date()
    confirmed = datetime.combine(day, tod) + _ONE_MINUTE
    try:
        if confirmed.date() == day and confirmed.time() <= _SESSION_LAST:
            return CausalTimestamp.intraday(day, confirmed.time())
        return CausalTimestamp.post_close(day)
    except ValueError as exc:  # 防御: 上の規則下では到達しない想定
        raise CausalAuditViolation(
            f"cannot build confirmation timestamp for {local.isoformat()}: {exc}"
        ) from exc


def _coerce_causal_timestamp(value: object, what: str) -> CausalTimestamp:
    """``CausalTimestamp`` か tz-aware ``datetime`` (from_datetime で変換) だけを受ける。"""
    if isinstance(value, CausalTimestamp):
        return value
    if isinstance(value, datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise CausalAuditViolation(
                f"{what} datetime must be tz-aware (naive rejected): {value!r}"
            )
        try:
            return CausalTimestamp.from_datetime(value)
        except ValueError as exc:
            raise CausalAuditViolation(
                f"{what} {value.isoformat()} is not a valid causal "
                f"timestamp: {exc}"
            ) from exc
    raise CausalAuditViolation(
        f"{what} must be CausalTimestamp or tz-aware datetime, got {value!r}"
    )


def _coerce_decision_at(decision_at: object) -> CausalTimestamp:
    return _coerce_causal_timestamp(decision_at, "decision_at")


def audit_bar_usage(
    used_labels: Iterable[datetime],
    decision_at: CausalTimestamp | datetime,
    *,
    label: str = "bars",
) -> None:
    """判断時刻 ``decision_at`` に使った各1分足ラベルの確定時刻 <= ``decision_at`` を検証する。

    - 比較は ``ein2_evaluation_inputs.audit_causal_availability`` に委ねる。
    - ``decision_at`` は ``CausalTimestamp`` か tz-aware ``datetime``
      (``CausalTimestamp.from_datetime`` で変換。naive・不正型・変換拒否はすべて違反)。
    - ``used_labels`` が空なら「バー未使用」として通過する。文字列・bytes・Mapping・
      非反復可能など、ラベル列として不正な入力は拒否する。
    - 違反メッセージには ``{label}[{index}]@{ラベル時刻}`` を含め、どのバーが先読みかを示す。
    """
    if not isinstance(label, str) or not label:
        raise CausalAuditViolation(f"label must be a non-empty str, got {label!r}")
    decision = _coerce_decision_at(decision_at)
    if isinstance(used_labels, (str, bytes, bytearray, Mapping)) or not isinstance(
        used_labels, Iterable
    ):
        raise CausalAuditViolation(
            f"{label}: used_labels must be an iterable of bar-label datetimes, "
            f"got {type(used_labels).__name__}"
        )
    available: dict[str, CausalTimestamp] = {}
    for i, label_ts in enumerate(used_labels):
        try:
            confirmed = bar_confirmed_at(label_ts)
        except CausalAuditViolation as exc:
            raise CausalAuditViolation(f"{label}[{i}]: {exc}") from exc
        available[f"{label}[{i}]@{label_ts.isoformat()}"] = confirmed
    if not available:
        return  # バー未使用
    try:
        audit_causal_availability(available, decision, label=label)
    except ValueError as exc:
        raise CausalAuditViolation(str(exc)) from exc


# ---------------------------------------------------------------- S2: 因果切断

# DayInput の全欄の切断時の扱い。DayInput に欄が増えたら未分類として
# fail-closed で止める (新しい欄を黙って既定値へ落とす/素通しすることを防ぐ)。
_IDENTITY_FIELDS = ("trading_date",)
_BAR_FIELDS = ("bars_by_code",)          # intraday_cut.truncate_day_at で切断
_RVOL_FIELDS = ("rvol_by_code",)         # rvol_available_at <= cutoff の銘柄だけ残す
# 寄付き前 (T_preopen(d)) 以前に確定する欄。EIN-2 の available_at では
# prev_closes=T_post_close(d-1)、sector_map／topix500 (マスタ)・ranked_codes=
# T_post_close(asof<d)、adj_factors=T_preopen(d) で、当日のどの cutoff 以下でもある。
_PREOPEN_RETAINED_FIELDS = (
    "prev_closes",
    "topix500_codes",
    "sector_map",
    "adj_factors",
    # CCA-1: ex_rt_by_code は EIN-2 の当日列射影で T_preopen(d) に確定する
    # 定数 (adj_factors と対称) のため保持する
    "ex_rt_by_code",
    "ranked_codes",
    # SP-18: NATR14 は前営業日までの確定日足のみから寄付き前に算出される
    # PiT 値 (EIN-2 の available_at は寄付き前) ため保持する
    "natr_by_code",
    # EIN-3 ステップE: untradable_codes は EIN-2 の当日 AdjFactor 欠落判定で、
    # available_at は T_preopen(d) (寄付き前確定) ため保持する
    "untradable_codes",
)
# PLM-2 S5: 執行封印定数欄 (切断で引き継ぐ・意思決定での利用は禁止)。
# フラグ欄と定数欄の2欄だけが例外で、根拠は PLM-1 の恒等一致
# (UL==1 日の日内High＝真の制限値段) により、切断前の全バーから計算した
# 定数を引き継いでも判定値は後続バーで変わらないことにある
_EXECUTION_SEALED_FIELDS = ("limit_flags_by_code", "limit_prices_by_code")
_CLASSIFIED_DAYINPUT_FIELDS = frozenset(
    _IDENTITY_FIELDS + _BAR_FIELDS + _RVOL_FIELDS + _PREOPEN_RETAINED_FIELDS
    + _EXECUTION_SEALED_FIELDS
)


def _require_dayinput_fields_classified() -> None:
    actual = frozenset(f.name for f in fields(DayInput))
    if actual != _CLASSIFIED_DAYINPUT_FIELDS:
        raise CausalAuditViolation(
            "DayInput fields are not fully classified for causal truncation: "
            f"unclassified={sorted(actual - _CLASSIFIED_DAYINPUT_FIELDS)}, "
            f"stale={sorted(_CLASSIFIED_DAYINPUT_FIELDS - actual)}"
        )


def _cutoff_local(cutoff: object) -> datetime:
    """cutoff を検証して JST の壁時計 datetime を返す (日付整合は呼び出し側)。"""
    if not isinstance(cutoff, datetime):
        raise CausalAuditViolation(f"cutoff must be a tz-aware datetime, got {cutoff!r}")
    if cutoff.tzinfo is None or cutoff.utcoffset() is None:
        raise CausalAuditViolation(
            f"cutoff must be tz-aware (naive datetime rejected): {cutoff!r}"
        )
    local = cutoff.astimezone(JST)
    if local.second != 0 or local.microsecond != 0:
        # 分境界でない cutoff では「ts < cutoff ⇔ ts + 1分 <= cutoff」が崩れ、
        # 未確定バー (例: cutoff 09:15:30 での 09:15 バー) を残してしまう
        raise CausalAuditViolation(
            f"cutoff must be on a whole minute (second/microsecond == 0): "
            f"{cutoff.isoformat()}"
        )
    if cutoff.date() != local.date():
        raise CausalAuditViolation(
            f"cutoff calendar date {cutoff.date()} differs from its JST date "
            f"{local.date()}: ambiguous trading day"
        )
    return local


def _cutoff_as_causal(day: DayInput, cutoff: object) -> CausalTimestamp:
    """cutoff (壁時計確認時刻) を CausalTimestamp へ写像する。

    JST で 09:00 未満は T_preopen(d)、09:00〜15:30 は T_intraday(d, 時刻)、
    15:30 超は T_post_close(d)。15:30 超を POST_CLOSE とするのは S1 の
    15:30 ラベル = POST_CLOSE 保守案と整合させるため (cutoff 15:31 で残る
    15:30 バーの確定時刻が POST_CLOSE(d) <= cutoff になる)。
    """
    local = _cutoff_local(cutoff)
    if local.date() != day.trading_date:
        raise CausalAuditViolation(
            f"cutoff JST date {local.date()} != trading_date {day.trading_date}"
        )
    tod = local.time().replace(tzinfo=None)
    if tod < _SESSION_OPEN:
        return CausalTimestamp.preopen(day.trading_date)
    if tod <= _SESSION_LAST:
        return CausalTimestamp.intraday(day.trading_date, tod)
    return CausalTimestamp.post_close(day.trading_date)


def _validated_rvol_available_at(
    day: DayInput, rvol_available_at: object
) -> dict[str, CausalTimestamp]:
    """rvol_by_code と rvol_available_at の整合を検証し、銘柄→確定時刻を返す。"""
    rvol = day.rvol_by_code
    if not isinstance(rvol, Mapping):
        raise CausalAuditViolation(
            f"{day.trading_date}: rvol_by_code must be a Mapping, "
            f"got {type(rvol).__name__}"
        )
    if not isinstance(rvol_available_at, Mapping):
        raise CausalAuditViolation(
            f"{day.trading_date}: rvol_available_at must be a Mapping, "
            f"got {type(rvol_available_at).__name__}"
        )
    for what, mapping in (("rvol_by_code", rvol), ("rvol_available_at", rvol_available_at)):
        for code in mapping:
            if not isinstance(code, str) or not code:
                raise CausalAuditViolation(
                    f"{day.trading_date}: {what} key must be a non-empty str, got {code!r}"
                )
    rvol_keys = set(rvol)
    avail_keys = set(rvol_available_at)
    if rvol_keys != avail_keys:
        raise CausalAuditViolation(
            f"{day.trading_date}: rvol_by_code / rvol_available_at key mismatch: "
            f"missing_available_at={sorted(rvol_keys - avail_keys)}, "
            f"extra_available_at={sorted(avail_keys - rvol_keys)}"
        )
    out: dict[str, CausalTimestamp] = {}
    for code in rvol:
        value = rvol[code]
        if value is not None and (
            not isinstance(value, Decimal) or not value.is_finite()
        ):
            raise CausalAuditViolation(
                f"{day.trading_date}: rvol_by_code[{code!r}] must be a finite "
                f"Decimal or None, got {value!r}"
            )
        ts = _coerce_causal_timestamp(
            rvol_available_at[code], f"rvol_available_at[{code!r}]"
        )
        if ts.trading_day > day.trading_date:
            raise CausalAuditViolation(
                f"{day.trading_date}: rvol_available_at[{code!r}]="
                f"{ts.format_label()} lies after the trading day"
            )
        out[code] = ts
    return out


def _copy_retained(day: DayInput, name: str) -> object:
    value = getattr(day, name)
    if name == "ranked_codes":
        if value is None:
            return None
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise CausalAuditViolation(
                f"{day.trading_date}: ranked_codes must be None or a sequence, "
                f"got {type(value).__name__}"
            )
        return tuple(value)
    if name == "topix500_codes":
        if not isinstance(value, (frozenset, set)):
            raise CausalAuditViolation(
                f"{day.trading_date}: topix500_codes must be a set, "
                f"got {type(value).__name__}"
            )
        return frozenset(value)
    if name == "untradable_codes":
        if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
            raise CausalAuditViolation(
                f"{day.trading_date}: untradable_codes must be a sequence, "
                f"got {type(value).__name__}"
            )
        return tuple(value)
    if not isinstance(value, Mapping):
        raise CausalAuditViolation(
            f"{day.trading_date}: {name} must be a Mapping, got {type(value).__name__}"
        )
    return dict(value)


def truncate_day_causal(
    day: DayInput,
    cutoff: datetime,
    *,
    rvol_available_at: Mapping[str, CausalTimestamp | datetime],
) -> DayInput:
    """1営業日を cutoff で因果切断する (CA-1 S2)。入力 ``day`` は変更しない。

    cutoff の意味は ``intraday_cut`` の契約と同一:
      - cutoff は壁時計の確認時刻 (tz-aware、JST の日付が ``day.trading_date``)。
      - バーは ``intraday_cut.truncate_day_at`` をそのまま使い ``ts < cutoff`` を残す。
        これは S1 の「ラベル t の確定 = t + 1分」の下で ``t + 1分 <= cutoff``
        (cutoff 以前に確定したバーだけ) と等価であり、この等価性を保つため
        cutoff は分境界 (秒・マイクロ秒 0) に限る。
      - 出力側の「cutoff までに確定」(``outputs_up_to``: 時刻 < cutoff) は
        ``assert_cut_consistency_causal`` が既存定義のまま使う。

    ``truncate_day_at`` は DayInput を4欄だけで作り直すため ranked_codes /
    sector_map / rvol_by_code / adj_factors を既定値へ落とす。本関数は:
      - 寄付き前以前に確定する欄 (prev_closes / topix500_codes / sector_map /
        adj_factors / ex_rt_by_code / ranked_codes / natr_by_code /
        untradable_codes) を
        入力から写し (浅いコピー) で戻す。
      - rvol_by_code は ``rvol_available_at[code] <= cutoff`` の銘柄だけ残す。
        比較は ``CausalTimestamp`` の全順序で、cutoff は JST で 09:00 未満を
        T_preopen(d)、09:00〜15:30 を T_intraday(d)、15:30 超を T_post_close(d)
        へ写す (EIN-2 では RVOL の確定はレンジ窓終端 t_end、窓不成立は 11:30)。
      - DayInput に未分類の欄があれば止める。

    fail-closed (``CausalAuditViolation``): DayInput 以外・naive／非 datetime・
    分境界でない・取引日と日付が合わない cutoff、rvol_by_code と
    rvol_available_at のキー集合不一致、CausalTimestamp／tz-aware datetime 以外
    の確定時刻、取引日より後の確定時刻、有限 Decimal／None 以外の RVOL 値、
    型の不正な保持欄、``truncate_day_at`` が拒否する入力 (naive バー等)。
    """
    _require_dayinput_fields_classified()
    if not isinstance(day, DayInput):
        raise CausalAuditViolation(f"day must be a DayInput, got {type(day).__name__}")
    cutoff_at = _cutoff_as_causal(day, cutoff)
    available = _validated_rvol_available_at(day, rvol_available_at)
    retained = {name: _copy_retained(day, name) for name in _PREOPEN_RETAINED_FIELDS}
    try:
        cut = truncate_day_at(day, cutoff)
    except (ValueError, TypeError, AttributeError) as exc:
        raise CausalAuditViolation(
            f"{day.trading_date}: intraday_cut.truncate_day_at rejected the input: {exc}"
        ) from exc
    rvol = {
        code: day.rvol_by_code[code]
        for code in day.rvol_by_code
        if available[code] <= cutoff_at
    }
    # PLM-2 S5: 執行封印定数欄は切断前の全バーから計算した定数を引き継ぐ
    # (恒等一致により判定は不変)。フラグ欄も変更せず引き継ぐ
    sealed_prices = derive_execution_limit_prices(day)
    return replace(cut, rvol_by_code=rvol,
                   limit_flags_by_code=dict(day.limit_flags_by_code),
                   limit_prices_by_code=sealed_prices, **retained)


def _divergence_summary(full_out: tuple, cut_out: tuple) -> str:
    """件数と最初の不一致位置だけを返す (価格・銘柄などの明細は出さない)。"""
    parts: list[str] = []
    for kind, f, c in (("trades", full_out[0], cut_out[0]),
                       ("events", full_out[1], cut_out[1])):
        if f == c:
            continue
        n = min(len(f), len(c))
        idx = next((i for i in range(n) if f[i] != c[i]), n)
        parts.append(f"{kind}: full={len(f)} cut={len(c)} first_diff_index={idx}")
    return "; ".join(parts)


def assert_cut_consistency_causal(
    days: Sequence[DayInput],
    cutoff: datetime,
    runner: Runner,
    *,
    rvol_available_at_by_day: Mapping[date, Mapping[str, CausalTimestamp | datetime]],
) -> None:
    """通期実行と因果切断実行の cutoff までの出力が完全一致することを検証する (CA-1 S2)。

    ``intraday_cut.assert_cut_consistency`` と同じ比較契約を使う:
    runner(days) と runner(切断日列) の ``outputs_up_to(result, cutoff)``
    (exit_time < cutoff のトレードと at < cutoff のイベント) の完全一致。
    違いは切断日の作り方だけで、cutoff 日は ``truncate_day_causal``、それより前の
    日は無変更、後の日は除外する (``truncate_days_at`` と同じ日の扱い)。

    fail-closed (``CausalAuditViolation``):
      - days が空・DayInput 以外を含む・trading_date の重複・昇順でない。
      - rvol_available_at_by_day が Mapping でない、キーが date でない、
        days の取引日集合とキー集合が一致しない (欠落・余剰)。各日の
        rvol_available_at は切断しない日も同じ規則で検証する。
      - cutoff が不正、または cutoff の JST 日付が days に無い。
      - runner が呼び出し可能でない、ReplayResult 以外を返す。
      - 出力不一致 (未来参照の疑い)。既存の ``CutConsistencyError`` を
        ``__cause__`` に連鎖させる。メッセージは件数と最初の不一致位置のみ。
    runner 自身の例外は包まずそのまま送出する (監査違反と取り違えないため)。
    """
    if isinstance(days, (str, bytes, Mapping)) or not isinstance(days, Iterable):
        raise CausalAuditViolation(
            f"days must be a sequence of DayInput, got {type(days).__name__}"
        )
    days = list(days)
    if not days:
        raise CausalAuditViolation("days must not be empty")
    for i, day in enumerate(days):
        if not isinstance(day, DayInput):
            raise CausalAuditViolation(
                f"days[{i}] must be a DayInput, got {type(day).__name__}"
            )
        if isinstance(day.trading_date, datetime) or not isinstance(day.trading_date, date):
            raise CausalAuditViolation(
                f"days[{i}].trading_date must be a date, got {day.trading_date!r}"
            )
    dates =[day.trading_date for day in days]
    if len(set(dates)) != len(dates):
        dup = sorted({d for d in dates if dates.count(d) > 1})
        raise CausalAuditViolation(f"duplicate trading_date in days: {dup}")
    if any(later <= earlier for earlier, later in zip(dates, dates[1:])):
        raise CausalAuditViolation("days must be strictly ascending by trading_date")
    if not callable(runner):
        raise CausalAuditViolation(f"runner must be callable, got {runner!r}")
    if not isinstance(rvol_available_at_by_day, Mapping):
        raise CausalAuditViolation(
            f"rvol_available_at_by_day must be a Mapping, "
            f"got {type(rvol_available_at_by_day).__name__}"
        )
    for key in rvol_available_at_by_day:
        if isinstance(key, datetime) or not isinstance(key, date):
            raise CausalAuditViolation(
                f"rvol_available_at_by_day key must be a date, got {key!r}"
            )
    key_set = set(rvol_available_at_by_day)
    date_set = set(dates)
    if key_set != date_set:
        raise CausalAuditViolation(
            "rvol_available_at_by_day keys must equal the days' trading dates: "
            f"missing={sorted(date_set - key_set)}, extra={sorted(key_set - date_set)}"
        )
    cutoff_day = _cutoff_local(cutoff).date()
    if cutoff_day not in date_set:
        raise CausalAuditViolation(
            f"cutoff date {cutoff_day} is not one of the days' trading dates"
        )

    cut_days: list[DayInput] = []
    for day in days:
        available = rvol_available_at_by_day[day.trading_date]
        if day.trading_date == cutoff_day:
            cut_days.append(
                truncate_day_causal(day, cutoff, rvol_available_at=available)
            )
            continue
        _validated_rvol_available_at(day, available)
        if day.trading_date < cutoff_day:
            cut_days.append(day)
        # cutoff 日より後の営業日は物理的に除外する

    full = runner(list(days))
    cut = runner(cut_days)
    for what, result in (("full", full), ("cut", cut)):
        if not isinstance(result, ReplayResult):
            raise CausalAuditViolation(
                f"runner must return ReplayResult ({what} run returned "
                f"{type(result).__name__})"
            )
    full_out = outputs_up_to(full, cutoff)
    cut_out = outputs_up_to(cut, cutoff)
    if full_out != cut_out:
        summary = _divergence_summary(full_out, cut_out)
        cause = CutConsistencyError(
            f"intraday cut mismatch at {cutoff.isoformat()}: "
            f"full trades={len(full_out[0])} events={len(full_out[1])} vs "
            f"cut trades={len(cut_out[0])} events={len(cut_out[1])}")
        raise CausalAuditViolation(
            f"CA-1 causal cut mismatch at {cutoff.isoformat()} "
            f"(lookahead suspected): {summary}"
        ) from cause


# ---------------------------------------------------------------- S3: fitted 窓


def _validated_window_days(window: object) -> tuple[date, ...]:
    """凍結済み ``EvaluationWindow`` の内部整合を検証し、その営業日列を返す。

    素の日付列や、部分集合の日付列に元の start/end/pair_count を付けた窓を
    受けない。ただし直接構築された「内部整合の取れた別の窓」自体が凍結済み
    正本であることはこの純粋関数では証明できない (正本の同一性は正式
    ランナーが凍結窓オブジェクトを渡す責務であり、S6/S7 の範囲)。
    """
    if not isinstance(window, EvaluationWindow):
        raise CausalAuditViolation(
            f"window must be a frozen EvaluationWindow, got {type(window).__name__}"
        )
    days = window.days
    if not isinstance(days, tuple) or not days:
        raise CausalAuditViolation("window.days must be a non-empty tuple")
    for d in days:
        if isinstance(d, datetime) or not isinstance(d, date):
            raise CausalAuditViolation(f"window.days must contain dates, got {d!r}")
    if any(later <= earlier for earlier, later in zip(days, days[1:])):
        raise CausalAuditViolation("window.days must be unique and strictly ascending")
    for what, value in (("start", window.start), ("end", window.end)):
        if isinstance(value, datetime) or not isinstance(value, date):
            raise CausalAuditViolation(f"window.{what} must be a date, got {value!r}")
    if window.start != days[0] or window.end != days[-1]:
        raise CausalAuditViolation(
            "window start/end do not match window.days (partial or stale window)"
        )
    codes = window.codes
    if (not isinstance(codes, tuple) or not codes
            or len(set(codes)) != len(codes)
            or any(not isinstance(c, str) or not c for c in codes)):
        raise CausalAuditViolation("window.codes must be a non-empty tuple of unique codes")
    if not isinstance(window.dataset_digest, str) or not window.dataset_digest.strip():
        raise CausalAuditViolation("window.dataset_digest must be a non-empty str")
    if not isinstance(window.ruling_reference, str) or not window.ruling_reference.strip():
        raise CausalAuditViolation("window.ruling_reference must be a non-empty str")
    if isinstance(window.pair_count, bool) or not isinstance(window.pair_count, int) \
            or window.pair_count != len(days) * len(codes):
        raise CausalAuditViolation(
            "window.pair_count does not match days x codes (partial or stale window)"
        )
    if isinstance(window.zero_bar_days, bool) or not isinstance(window.zero_bar_days, int) \
            or not 0 <= window.zero_bar_days <= window.pair_count:
        raise CausalAuditViolation("window.zero_bar_days is out of range")
    return days


def audit_alpha_stop_fitted_window(
    observations: Sequence[StopRatioObservation],
    layer_by_date: Mapping[date, str],
    window: EvaluationWindow,
) -> None:
    """alpha_stop の fitted 窓が事前登録定義どおりであることを検証する (CA-1 S3、境界④)。

    正は凍結窓全体への ``g1_runner.split_layers(window.days)`` で、
    ``alpha_stop_lock = max(p75(IS-Train), p75(IS-Validation))`` の層割当を
    呼び出し側の名札 (``layer_by_date``) から独立に再計算する。これにより
    現行 SC-1 が通してしまう「Locked OOS の日へ is_validation の名札を
    付け替える」「Train 最終日を validation へずらす」を止める。

    fail-closed (``CausalAuditViolation``):
      - 窓が ``EvaluationWindow`` でない、内部整合が崩れている (部分窓等)、
        ``split_layers`` が拒否する (19暦月未満等)。
      - 観測が空・``StopRatioObservation`` 以外を含む。
      - ``layer_by_date`` のキーが date でない、窓外の日を含む、名札が
        再計算した層割当と1件でも食い違う。
      - 観測日が名札に無い、IS-Train ∪ IS-Validation の外にある
        (Locked OOS の観測は正しい名札でも違反)。

    観測は日付粒度しか持たないため、最小の注入単位は1営業日である。
    比率などの数値はメッセージに出さない。両層に観測があること
    (locked になる条件) は SC-1 と ``audit_locked_sizing`` の責務で、
    ここでは要求しない。④の基準窓を凍結窓全体とする点は PLAN.md CA-1 で
    正式ランナー仕様の確定待ちとして残る案である。
    """
    days = _validated_window_days(window)
    try:
        ref = split_layers(days)
    except ValueError as exc:
        raise CausalAuditViolation(f"split_layers rejected the window: {exc}") from exc
    expected = {d: layer for layer, layer_days in ref.items() for d in layer_days}
    if isinstance(observations, (str, bytes, Mapping)) or not isinstance(
        observations, Iterable
    ):
        raise CausalAuditViolation(
            f"observations must be a sequence of StopRatioObservation, "
            f"got {type(observations).__name__}"
        )
    obs = list(observations)
    if not obs:
        raise CausalAuditViolation("observations must not be empty")
    for i, o in enumerate(obs):
        if not isinstance(o, StopRatioObservation):
            raise CausalAuditViolation(
                f"observations[{i}] must be a StopRatioObservation, "
                f"got {type(o).__name__}"
            )
    if not isinstance(layer_by_date, Mapping):
        raise CausalAuditViolation(
            f"layer_by_date must be a Mapping, got {type(layer_by_date).__name__}"
        )
    for key, label in layer_by_date.items():
        if isinstance(key, datetime) or not isinstance(key, date):
            raise CausalAuditViolation(f"layer_by_date key must be a date, got {key!r}")
        if key not in expected:
            raise CausalAuditViolation(
                f"layer_by_date contains a day outside the frozen window: {key}"
            )
        if label != expected[key]:
            raise CausalAuditViolation(
                f"layer label for {key} does not match split_layers(window.days) "
                f"(relabeled or shifted boundary)"
            )
    is_days = set(ref[LAYER_TRAIN]) | set(ref[LAYER_VALIDATION])
    for o in obs:
        if o.trading_date not in layer_by_date:
            raise CausalAuditViolation(
                f"observation day {o.trading_date} is missing from layer_by_date"
            )
        if o.trading_date in set(ref[LAYER_OOS]) or o.trading_date not in is_days:
            raise CausalAuditViolation(
                f"observation day {o.trading_date} is outside IS-Train/IS-Validation "
                f"(Locked OOS must not be referenced)"
            )


def _require_positive_decimal(value: object, what: str) -> Decimal:
    if not isinstance(value, Decimal) or not value.is_finite() or value <= 0:
        raise CausalAuditViolation(f"{what} must be a finite positive Decimal")
    return value


def audit_locked_sizing(
    locked: LockedSizingParams,
    report: AlphaStopReport,
    math_cfg: G1MathConfig,
) -> None:
    """``LockedSizingParams`` が SC-1 報告のロック値そのものであることを検証する (CA-1 S3)。

    ``LockedSizingParams`` は出所を持たず、``replay.lock_sizing_from_is`` の
    結合系列 p75 (層別 p75 の max と食い違う) でも直接構築できてしまう。
    ここでは報告が locked で、``alpha_lock`` が層別 p75 の max に一致し、
    ``p_max`` が同じ ``math_cfg`` で再計算した式に一致することまで照合した
    うえで、locked の3欄 (r_trade / alpha_stop_p75 / p_max) の完全一致を
    要求する。裁定仕様 (3欄一致) に報告内部の再計算照合を足したもので、
    手作り報告と locked を同じ誤った値で揃える経路も止める。

    fail-closed (``CausalAuditViolation``): 型不正、locked でない報告、
    どちらかの層が空・p75 欠落、有限正 Decimal でない値、1欄でも不一致。
    数値はメッセージに出さない。報告の観測そのものの出所は
    ``audit_alpha_stop_fitted_window`` を同じ観測・名札・凍結窓で先に通す
    ことが前提で、この関数単体では証明しない。
    """
    if not isinstance(locked, LockedSizingParams):
        raise CausalAuditViolation(
            f"locked must be a LockedSizingParams, got {type(locked).__name__}"
        )
    if not isinstance(report, AlphaStopReport):
        raise CausalAuditViolation(
            f"report must be an AlphaStopReport, got {type(report).__name__}"
        )
    if not isinstance(math_cfg, G1MathConfig):
        raise CausalAuditViolation(
            f"math_cfg must be a G1MathConfig, got {type(math_cfg).__name__}"
        )
    if report.status != STATUS_LOCKED:
        raise CausalAuditViolation("alpha_stop report is not locked")
    for what, summary in (("train", report.train), ("validation", report.validation)):
        if isinstance(summary.n, bool) or not isinstance(summary.n, int) or summary.n < 1:
            raise CausalAuditViolation(f"report.{what} has no observations")
        _require_positive_decimal(summary.p75, f"report.{what}.p75")
    alpha_lock = _require_positive_decimal(report.alpha_lock, "report.alpha_lock")
    p_max = _require_positive_decimal(report.p_max, "report.p_max")
    if alpha_lock != max(report.train.p75, report.validation.p75):
        raise CausalAuditViolation(
            "report.alpha_lock is not max(p75(IS-Train), p75(IS-Validation))"
        )
    if p_max != pmax_from_alpha(alpha_lock, math_cfg):
        raise CausalAuditViolation(
            "report.p_max does not match the sizing formula for this math_cfg"
        )
    _require_positive_decimal(locked.r_trade, "locked.r_trade")
    _require_positive_decimal(locked.alpha_stop_p75, "locked.alpha_stop_p75")
    _require_positive_decimal(locked.p_max, "locked.p_max")
    if locked.r_trade != math_cfg.r_trade:
        raise CausalAuditViolation("locked.r_trade does not match math_cfg.r_trade")
    if locked.alpha_stop_p75 != alpha_lock:
        raise CausalAuditViolation(
            "locked.alpha_stop_p75 does not match report.alpha_lock "
            "(combined-series p75 or other provenance)"
        )
    if locked.p_max != p_max:
        raise CausalAuditViolation("locked.p_max does not match report.p_max")


def audit_dayinput_against_ein2(
    day: DayInput, inputs: Ein2EvaluationDayInputs
) -> None:
    """replay へ渡る ``DayInput`` が EIN-2 公式入力と食い違わないことを検証する (CA-1 S4)。

    裁定の穴 ①-d／②-c／③-a への対応。EIN-2 単体のガード (日足の d-1
    ハードカット・PiT ロールの asof < d・RVOL の t_end 切り詰め) は
    再実装せず、つなぎ目だけを照合する:

      - ``inputs`` は ``require_official_evaluation_inputs`` を通る
        ビルダー出力のみ (生 dict・手作りは違反)。
      - 評価日一致、``ranked_codes is None`` (replay の
        ``tuple(day.bars_by_code)`` 挿入順フォールバック) は違反で、
        順序込みで EIN-2 の ``ranked_codes`` と完全一致すること。
      - ``prev_closes``／``adj_factors`` がキー集合・値とも完全一致
        すること (当日の終値を前日終値へ差し込む経路を止める)。
      - 新規枠の各銘柄で EIN-2 の ``rvol_available_at`` が、DayInput の
        当日バーから再計算したレンジ窓終端 t_end に一致すること。
        窓不成立 (当日バー無し・t_end > 11:30 等) の場合は EIN-2 と同じ
        前引け (``MORNING_CLOSE``) を要求する。AdjFactor 欠落で取引不能の
        銘柄も EIN-2 は前引けを付与するため、当日バーが在って窓が成立する
        DayInput はここで違反になる (当日0本であることの照合を兼ねる)。

    fail-closed (``CausalAuditViolation``): 型不正、非公式入力、上記の
    不一致、新規枠銘柄のバーキー欠落、当日でない日付のバー、バー列が
    文字列等の非列。数値はメッセージに出さない。

    範囲外 (裁定どおり): キー欠落・既定値の扱い全般と正式 DayInput の
    組み立ては EIN-3、RVOL 値そのものの再計算は EIN-2 の切り詰めと
    ``cumulative_volume_until`` の二重ガード＋注入テストが担い、ここでは
    利用可能時刻の一致までを見る。和集合銘柄が ``prev_closes`` に入る
    こと自体は咎めず、判断出力が変わらないことは注入テストで固定する。
    """
    if not isinstance(day, DayInput):
        raise CausalAuditViolation(
            f"day must be a DayInput, got {type(day).__name__}"
        )
    try:
        verified = require_official_evaluation_inputs(inputs)
    except ValueError as exc:
        raise CausalAuditViolation(
            "inputs are not official EIN-2 evaluation inputs"
        ) from exc
    if isinstance(day.trading_date, datetime) or not isinstance(
        day.trading_date, date
    ):
        raise CausalAuditViolation("day.trading_date must be a date")
    if day.trading_date != verified.evaluation_day:
        raise CausalAuditViolation(
            "day.trading_date does not match EIN-2 evaluation_day"
        )
    if day.ranked_codes is None:
        raise CausalAuditViolation(
            "day.ranked_codes is None (replay insertion-order fallback is "
            "forbidden on the official path)"
        )
    if isinstance(day.ranked_codes, (str, bytes)) or not isinstance(
        day.ranked_codes, Sequence
    ):
        raise CausalAuditViolation("day.ranked_codes must be an ordered sequence")
    if tuple(day.ranked_codes) != verified.ranked_codes:
        raise CausalAuditViolation(
            "day.ranked_codes does not match EIN-2 ranked_codes (order included)"
        )
    for what, actual, expected in (
        ("prev_closes", day.prev_closes, verified.prev_closes),
        ("adj_factors", day.adj_factors, verified.adj_factors),
    ):
        if not isinstance(actual, Mapping):
            raise CausalAuditViolation(f"day.{what} must be a mapping")
        if dict(actual) != dict(expected):
            raise CausalAuditViolation(
                f"day.{what} does not match EIN-2 {what} (keys and values)"
            )
    if not isinstance(day.bars_by_code, Mapping):
        raise CausalAuditViolation("day.bars_by_code must be a mapping")
    d = verified.evaluation_day
    for code in verified.subuniverse.new_codes:
        if code not in day.bars_by_code:
            raise CausalAuditViolation(
                f"day.bars_by_code is missing new code {code}"
            )
        bars = day.bars_by_code[code]
        if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence):
            raise CausalAuditViolation(
                f"day.bars_by_code[{code}] must be a sequence of bars"
            )
        for bar in bars:
            ts = getattr(bar, "ts", None)
            if not isinstance(ts, datetime):
                raise CausalAuditViolation(
                    f"day.bars_by_code[{code}] holds a bar without a datetime ts"
                )
            local_day = ts.astimezone(JST).date() if ts.tzinfo is not None else ts.date()
            if local_day != d:
                raise CausalAuditViolation(
                    f"day.bars_by_code[{code}] holds a bar from another day"
                )
        opening = extract_opening_window(tuple(bars), verified.range_minutes)
        expected_at = (
            CausalTimestamp.intraday(d, MORNING_CLOSE)
            if opening is None
            else CausalTimestamp.from_datetime(opening.t_end)
        )
        if verified.rvol_available_at[code] != expected_at:
            raise CausalAuditViolation(
                f"EIN-2 rvol_available_at[{code}] does not match the opening "
                f"window end recomputed from day.bars_by_code"
            )
