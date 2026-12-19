"""EIN-2: 5文字J-Quantsコード正準の単一評価入力ビルダーとCA-1因果時刻監査接続。

凍結済み補助入力在庫 (EIN-1) と凍結済み分足評価窓 (EvaluationWindow) から、
営業日 d の評価入力一式を決定論・fail-closed で組み立てる。

主な規律:
  - 全境界で5文字J-Quantsコード ([0-9A-Z]{5}) を強制し、4文字混入を拒否 (5↔4変換なし)。
  - 日足OHLCV参照は Date <= d-1 でハードカットし、Date >= d のOHLCV読込経路を持たない。
  - UCAP-1の45枠を Date <= d-1 / asof < d 情報のみで確定した後に、当日AdjFactorを
    (Date, Code, AdjFactor) 列射影専用アクセサで参照する。
  - 当日AdjFactor欠落は単調末尾不在の遷移日に限り繰り上げず枠消費ありで
    untradable_adj_absent_codes へ分離し、持ち越しを含む45枠全体の完全直和を強制する。
  - PiTロールの asof は営業日に限る (2026-12-15 担当裁定。実在庫25ロールは
    全て営業日であることを実測済み)。
  - 持ち越し (close_only) が当月 asof マスタに無い場合は、直近の旧マスタ
    (asof より厳密に前のみ、未来マスタ不参照) の業種・TOPIX500 で決済専用
    として通し、出所 asof を carryover_master_fallback_asof に監査可能に残す
    (2026-12-15 担当裁定)。ただし通るのは当日AdjFactor欠落が EIN-1 確定規則の
    単調末尾不在の遷移日として untradable になる場合だけで、当日行が実在する
    のにマスタ不在・旧マスタにも無い・非持ち越し銘柄のマスタ不在は
    fail-closed で止める。
  - RVOLは min_days == lookback_days・過去日 < d 厳密検査・明示Decimal累積AdjFactor必須・
    区画境界を跨ぐ直前L営業日ウォームアップ対応・0バー日出来高0算入とする。
  - 各入力群および銘柄別RVOLに壁時計を捏造しない CausalTimestamp を付与し、
    available_at <= decision_at 監査関数を提供する。
  - NATR14表 (SP-18 S3, build_natr_table) は d より前の直近15営業日
    (ATR_PERIOD + 1) の生値日足だけを load_daily_history_before 経由で読み、
    過去日の AdjFactor は日ごとの (Date, Code, AdjFactor) 列射影から明示供給する
    (バー実在で係数欠落なら ValueError、既定値1に頼らない)。当日 evaluation_day の
    係数を含む compute_cumulative_adj_scale は流用せず、当日以降の日足・係数は
    一切参照しない。カレンダー先頭不足はそのまま ValueError で日全体を止める。
  - CAND1 売買代金入力 (SP-19 N3, build_cand1_turnover_inputs) は replay DayInput とは
    別の封印入力 Cand1TurnoverDayInput として、tradable 銘柄だけの当日 TurnoverBar
    (MinuteBar + 実売買代金 Va) と d 直前の連続 L_RVOL (20) 窓営業日の TurnoverBar を
    供給する。Va は同じ gzip JSONL を読み直して turnover_bar_from_record で取り
    (欠損・null・不正は ValueError で全体停止、TP*V 代用なし)、load_evaluation_day の
    検証済み MinuteBar と OHLCV 完全一致を強制する。窓先頭では窓内の前日群だけを
    返し (窓開始前へ遡らず L+1 日前で補充しない、0バー日は空タプルで1日算入)、
    untradable 銘柄・d 以降の日・日足・AdjFactor は一切読まない。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from enum import IntEnum
import gzip
import hashlib
import json
import math
from pathlib import Path
import re
from types import MappingProxyType
from typing import Any, Iterable, Mapping, Sequence

from .config import is_topix500_scale_category
from .ein1_aux_freeze import (
    _KNOWN_HOLDIV,
    _KNOWN_S33,
    _KNOWN_SCALE_CAT,
    _span_classification,
    check_ein1_gate,
)
from .evaluation_window import EvaluationWindow, load_evaluation_day
from .minute_pipeline import day_file_path
from .natr_filter import ATR_PERIOD, DailyBar as NatrDailyBar, natr14
from .range_window import (
    MORNING_CLOSE,
    SESSION_OPEN,
    compute_rvol,
    extract_opening_window,
)
from .strategy_orb import MinuteBar
from .subuniverse_selector import SubuniverseSelection, select_preopen_subuniverse
from .vwap_pullback import L_RVOL, TurnoverBar, turnover_bar_from_record

_DATE_RE = re.compile(r"\A\d{4}-\d{2}-\d{2}\Z")
_CODE5_RE = re.compile(r"\A[0-9A-Z]{5}\Z")
_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
_JST = timezone(timedelta(hours=9))


class _BuilderSeal:
    """正式ビルダー経由で生成されたことのみを示すモジュール内部封印トークン。"""


_OFFICIAL_BUILDER_SEAL = _BuilderSeal()


def validate_jquants_code5(code: object, what: str = "code") -> str:
    """5文字J-Quants正準コードを検証する。4文字コードや前後空白・変換補完は一切許さない。"""
    if not isinstance(code, str) or not _CODE5_RE.match(code):
        raise ValueError(
            f"{what} must be a canonical 5-character J-Quants code ([0-9A-Z]{{5}}), "
            f"got {code!r}"
        )
    return code


def _validate_unique_codes5(codes: Sequence[str], what: str) -> tuple[str, ...]:
    if isinstance(codes, (str, bytes)) or not isinstance(codes, Sequence):
        raise ValueError(f"{what} must be a sequence of 5-character codes")
    out = tuple(validate_jquants_code5(c, what) for c in codes)
    if len(set(out)) != len(out):
        raise ValueError(f"{what} contains duplicate codes")
    return out


def _as_strict_date(value: object, what: str) -> date:
    if isinstance(value, datetime):
        raise ValueError(f"{what} must be date or YYYY-MM-DD string, not datetime")
    if isinstance(value, date):
        return value
    if isinstance(value, str) and _DATE_RE.match(value):
        try:
            return date.fromisoformat(value)
        except ValueError as exc:
            raise ValueError(f"invalid ISO date for {what}: {value!r}") from exc
    raise ValueError(f"{what} must be date or YYYY-MM-DD string, got {value!r}")


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"non-finite JSON constant is forbidden: {token!r}")


def _load_json_strict(path: Path, raw: bytes | None = None) -> Any:
    if raw is None and not path.is_file():
        raise ValueError(f"required JSON file is missing: {path}")
    try:
        text = path.read_text(encoding="utf-8") if raw is None else raw.decode("utf-8")
        return json.loads(
            text,
            parse_float=Decimal,
            parse_constant=_reject_json_constant,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ArithmeticError) as exc:
        raise ValueError(f"cannot read JSON {path}: {exc}") from exc


def _parse_json_decimal(value: object, what: str, *, allow_zero: bool) -> Decimal:
    if isinstance(value, bool):
        raise ValueError(f"{what} must not be bool")
    if isinstance(value, Decimal):
        dec = value
    elif isinstance(value, int):
        dec = Decimal(value)
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"{what} must be finite, got {value!r}")
        dec = Decimal(str(value))
    else:
        raise ValueError(f"{what} must be a finite number, got {value!r}")
    if not dec.is_finite():
        raise ValueError(f"{what} must be finite, got {value!r}")
    if allow_zero:
        if dec < 0:
            raise ValueError(f"{what} must be >= 0, got {value!r}")
    else:
        if dec <= 0:
            raise ValueError(f"{what} must be > 0, got {value!r}")
    return dec


def _parse_limit_flag(value: object, what: str) -> int:
    """PLM-2 S3: UL/LL フラグ値のパース。文字列 "0"/"1" と整数 0/1 のみ受理する。

    bool・float・Decimal・"2"・空文字・None・欠落 (呼び出し側で .get が返す
    None) は全て ValueError で fail-closed に拒否する (裁定 G2)。
    """
    if isinstance(value, bool):
        raise ValueError(f"{what} must be 0 or 1, got {value!r}")
    if isinstance(value, int):
        if value in (0, 1):
            return value
        raise ValueError(f"{what} must be 0 or 1, got {value!r}")
    if isinstance(value, str):
        if value in ("0", "1"):
            return int(value)
        raise ValueError(f"{what} must be 0 or 1, got {value!r}")
    raise ValueError(f"{what} must be 0 or 1, got {value!r}")


def _parse_ex_rt(value: object, what: str) -> int | None:
    """CCA-1 S1: ExRT 値のパース。文字列 "1"/"2"/"3" と整数 1/2/3 のみ受理し int へ正規化する。

    None は「行実在・CA該当なし」として None のまま保持する (欠損行とは区別する)。
    bool・float・"0"・"4"・空文字等は ValueError で fail-closed に拒否する。
    列自体の欠落は呼び出し側がキー存在で別途拒否する。
    """
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError(f"{what} must be 1, 2, 3 or null, got {value!r}")
    if isinstance(value, int):
        if value in (1, 2, 3):
            return value
        raise ValueError(f"{what} must be 1, 2, 3 or null, got {value!r}")
    if isinstance(value, str):
        if value in ("1", "2", "3"):
            return int(value)
        raise ValueError(f"{what} must be 1, 2, 3 or null, got {value!r}")
    raise ValueError(f"{what} must be 1, 2, 3 or null, got {value!r}")


class CausalStage(IntEnum):
    """営業日内の因果ステージ。未記録の壁時計時刻を捏造せず全順序を定義する。"""

    PREOPEN = 10     # T_preopen(d): 当日09:00より厳密に前
    INTRADAY = 20    # 当日ザラ場の実バー・レンジ窓終端時刻 (>= 09:00)
    POST_CLOSE = 30  # 当日大引け後 (全ザラ場終了後かつ翌営業日PREOPENより前)


@dataclass(frozen=True)
class CausalTimestamp:
    """壁時計を捏造しないCA-1接続用の全順序因果タイムスタンプ。"""

    trading_day: date
    stage: CausalStage
    intraday_time: time | None = None

    def __post_init__(self) -> None:
        if isinstance(self.trading_day, datetime) or not isinstance(self.trading_day, date):
            raise ValueError("trading_day must be a date instance")
        if not isinstance(self.stage, CausalStage):
            raise ValueError(f"stage must be CausalStage, got {self.stage!r}")
        if self.stage == CausalStage.INTRADAY:
            if not isinstance(self.intraday_time, time):
                raise ValueError("INTRADAY stage requires an explicit intraday_time")
            tod = self.intraday_time
            if tod.tzinfo is not None:
                combined = datetime.combine(self.trading_day, tod).astimezone(_JST)
                if combined.date() != self.trading_day:
                    raise ValueError(
                        "timezone-converted intraday_time crosses trading_day boundary"
                    )
                tod = combined.time().replace(tzinfo=None)
            if tod < SESSION_OPEN:
                raise ValueError(
                    f"INTRADAY time must be >= 09:00 (use PREOPEN before 09:00): {tod}"
                )
            if tod > time(15, 30):
                raise ValueError(
                    f"INTRADAY time must be <= 15:30 (use POST_CLOSE after 15:30): {tod}"
                )
            object.__setattr__(self, "intraday_time", tod)
        else:
            if self.intraday_time is not None:
                raise ValueError(
                    f"{self.stage.name} must not carry a fabricated wall-clock time"
                )

    @classmethod
    def preopen(cls, day: date | str) -> CausalTimestamp:
        return cls(_as_strict_date(day, "day"), CausalStage.PREOPEN, None)

    @classmethod
    def post_close(cls, day: date | str) -> CausalTimestamp:
        return cls(_as_strict_date(day, "day"), CausalStage.POST_CLOSE, None)

    @classmethod
    def intraday(cls, day: date | str, at_time: time) -> CausalTimestamp:
        return cls(_as_strict_date(day, "day"), CausalStage.INTRADAY, at_time)

    @classmethod
    def from_datetime(cls, dt: datetime) -> CausalTimestamp:
        if not isinstance(dt, datetime):
            raise ValueError(f"dt must be datetime, got {dt!r}")
        normalized = dt.astimezone(_JST) if dt.tzinfo is not None else dt
        return cls(
            normalized.date(),
            CausalStage.INTRADAY,
            normalized.time().replace(tzinfo=None),
        )

    def _order_key(self) -> tuple[date, int, time]:
        return (self.trading_day, int(self.stage), self.intraday_time or time.min)

    def __lt__(self, other: object) -> bool:
        if not isinstance(other, CausalTimestamp):
            return NotImplemented
        return self._order_key() < other._order_key()

    def __le__(self, other: object) -> bool:
        if not isinstance(other, CausalTimestamp):
            return NotImplemented
        return self._order_key() <= other._order_key()

    def __gt__(self, other: object) -> bool:
        if not isinstance(other, CausalTimestamp):
            return NotImplemented
        return self._order_key() > other._order_key()

    def __ge__(self, other: object) -> bool:
        if not isinstance(other, CausalTimestamp):
            return NotImplemented
        return self._order_key() >= other._order_key()

    def format_label(self) -> str:
        d_iso = self.trading_day.isoformat()
        if self.stage == CausalStage.PREOPEN:
            return f"T_preopen({d_iso})"
        if self.stage == CausalStage.POST_CLOSE:
            return f"T_post_close({d_iso})"
        assert self.intraday_time is not None
        return f"T_intraday({d_iso}T{self.intraday_time.isoformat()})"


def audit_causal_availability(
    available_at: CausalTimestamp | Mapping[str, CausalTimestamp],
    decision_at: CausalTimestamp,
    *,
    label: str = "input",
) -> None:
    """CA-1接続監査: available_at <= decision_at を検証し、先読み時は ValueError で止める。"""
    if not isinstance(decision_at, CausalTimestamp):
        raise ValueError(f"decision_at must be CausalTimestamp, got {decision_at!r}")
    if isinstance(available_at, CausalTimestamp):
        if not (available_at <= decision_at):
            raise ValueError(
                f"causal lookahead violation for {label}: "
                f"available_at={available_at.format_label()} > "
                f"decision_at={decision_at.format_label()}"
            )
        return
    if isinstance(available_at, Mapping):
        if not available_at:
            raise ValueError("available_at mapping must not be empty")
        for key, ts in available_at.items():
            if not isinstance(key, str) or not key:
                raise ValueError(f"invalid available_at key: {key!r}")
            if not isinstance(ts, CausalTimestamp):
                raise ValueError(
                    f"available_at[{key!r}] must be CausalTimestamp, got {ts!r}"
                )
            if not (ts <= decision_at):
                raise ValueError(
                    f"causal lookahead violation for {key}: "
                    f"available_at={ts.format_label()} > "
                    f"decision_at={decision_at.format_label()}"
                )
        return
    raise ValueError(
        f"available_at must be CausalTimestamp or Mapping, got {available_at!r}"
    )


@dataclass(frozen=True)
class PitRoll:
    roll_date: date
    asof: date
    selected_codes: tuple[str, ...]

    def __post_init__(self) -> None:
        for what, value in (("roll_date", self.roll_date), ("asof", self.asof)):
            if isinstance(value, datetime) or not isinstance(value, date):
                raise ValueError(f"{what} must be a date instance, got {value!r}")
        if not (self.asof < self.roll_date):
            raise ValueError(
                f"roll asof must be < roll_date: "
                f"{self.asof.isoformat()} >= {self.roll_date.isoformat()}"
            )
        codes = _validate_unique_codes5(self.selected_codes, "selected_codes")
        if not codes:
            raise ValueError("selected_codes must be non-empty")
        object.__setattr__(self, "selected_codes", codes)


@dataclass(frozen=True)
class DailyHistoricalBar:
    """Date <= d-1 ハードカット済みの日足レコード (AdjFactorは含めない)。"""

    trading_day: date
    code: str
    open: Decimal | None
    high: Decimal | None
    low: Decimal | None
    close: Decimal
    volume: Decimal


@dataclass(frozen=True)
class Ein2EvaluationDayInputs:
    """正式評価の単一入口データクラス。ビルダー外からの生dict直接構築は拒否する。"""

    evaluation_day: date
    prev_trading_day: date
    roll_date: date
    asof_date: date
    ranked_codes: tuple[str, ...]
    prev_closes: Mapping[str, Decimal]
    sector_map: Mapping[str, str]
    topix500: Mapping[str, bool]
    subuniverse: SubuniverseSelection
    adj_factors: Mapping[str, Decimal]
    # CCA-1 S2: 当日 ExRT (権利落ち区分 1/2/3、CA該当なしは None) の列射影。
    # キー集合は adj_factors と同一 (registered − untradable) で必須供給。
    ex_rt: Mapping[str, int | None]
    untradable_adj_absent_codes: tuple[str, ...]
    rvol: Mapping[str, Decimal | None]
    rvol_lookback_days: int
    rvol_past_days: tuple[date, ...]
    range_minutes: int
    available_at: Mapping[str, CausalTimestamp]
    rvol_available_at: Mapping[str, CausalTimestamp]
    minute_dataset_digest: str
    aux_dataset_digest: str
    rolls_digest: str
    # 当月asofマスタに無く旧マスタ値で通した持ち越しの出所 (code -> 旧asof)。
    # 通常日は空。旧asofは asof_date より厳密に前だけを許す (監査用)。
    carryover_master_fallback_asof: Mapping[str, date] = field(
        default_factory=dict
    )
    _seal: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._seal is not _OFFICIAL_BUILDER_SEAL:
            raise ValueError(
                "Ein2EvaluationDayInputs must be constructed only via "
                "Ein2EvaluationInputBuilder"
            )
        if not (self.asof_date < self.evaluation_day):
            raise ValueError("asof_date must be strictly before evaluation_day")
        if not (self.prev_trading_day < self.evaluation_day):
            raise ValueError("prev_trading_day must be strictly before evaluation_day")
        _validate_unique_codes5(self.ranked_codes, "ranked_codes")
        # 直和は新規枠だけでなく持ち越し(close_only)を含む45枠全体。
        slot_codes = _validate_unique_codes5(
            self.subuniverse.registered, "slot_codes"
        )
        verify_new_codes_adj_partition(
            slot_codes,
            self.adj_factors,
            self.untradable_adj_absent_codes,
        )
        # CCA-1 S2 (裁定 D2/D3): ex_rt のキー集合は adj_factors と同一
        # (registered − untradable) で、値域は {1, 2, 3, None} のみ。
        # 「adj_factor != 1 かつ ex_rt is None」は CA 種別不明のまま
        # 持ち越し変換 (CCA-2) へ進めないため入力確定時点で全体停止する。
        if not isinstance(self.ex_rt, Mapping):
            raise ValueError("ex_rt must be a mapping")
        ex_rt_keys: set[str] = set()
        for code, val in self.ex_rt.items():
            validate_jquants_code5(code, "ex_rt key")
            if val is not None and (
                isinstance(val, bool)
                or not isinstance(val, int)
                or val not in (1, 2, 3)
            ):
                raise ValueError(f"invalid ex_rt for {code}: {val!r}")
            ex_rt_keys.add(code)
        adj_keys = set(self.adj_factors)
        if ex_rt_keys != adj_keys:
            missing = sorted(adj_keys - ex_rt_keys)
            extra = sorted(ex_rt_keys - adj_keys)
            raise ValueError(
                f"ex_rt keys must equal adj_factors keys: "
                f"missing={missing}, extra={extra}"
            )
        for code, adj in self.adj_factors.items():
            if adj != Decimal("1") and self.ex_rt[code] is None:
                raise ValueError(
                    f"ex_rt missing for corporate action on {code}: "
                    f"adj_factor={adj} != 1 but ex_rt is None"
                )
        for what, mapping in (
            ("sector_map", self.sector_map),
            ("topix500", self.topix500),
        ):
            for code in mapping:
                validate_jquants_code5(code, f"{what} key")
            missing = [c for c in slot_codes if c not in mapping]
            if missing:
                raise ValueError(f"{what} missing slot codes: {missing}")
        if not isinstance(self.carryover_master_fallback_asof, Mapping):
            raise ValueError("carryover_master_fallback_asof must be a mapping")
        close_only_set = set(self.subuniverse.close_only)
        for code, fallback_asof in self.carryover_master_fallback_asof.items():
            validate_jquants_code5(code, "carryover_master_fallback_asof key")
            if code not in close_only_set:
                raise ValueError(
                    f"master fallback is carryover-only, {code} is not close_only"
                )
            if isinstance(fallback_asof, datetime) or not isinstance(
                fallback_asof, date
            ):
                raise ValueError(
                    f"carryover_master_fallback_asof[{code}] must be a date"
                )
            if not (fallback_asof < self.asof_date):
                raise ValueError(
                    f"carryover master fallback asof must be strictly before "
                    f"asof_date: {code} {fallback_asof.isoformat()} >= "
                    f"{self.asof_date.isoformat()}"
                )
            if code not in self.sector_map or code not in self.topix500:
                raise ValueError(f"master fallback code {code} missing from maps")
            # 旧マスタで通してよいのは単調末尾不在の遷移日 (untradable) だけ。
            if code not in self.untradable_adj_absent_codes:
                raise ValueError(
                    f"master fallback code {code} must be untradable_adj_absent"
                )
        if set(self.rvol.keys()) != set(self.subuniverse.new_codes):
            raise ValueError("rvol keys must equal subuniverse.new_codes")
        if set(self.rvol_available_at.keys()) != set(self.subuniverse.new_codes):
            raise ValueError("rvol_available_at keys must equal subuniverse.new_codes")
        for digest_name, digest_val in (
            ("minute_dataset_digest", self.minute_dataset_digest),
            ("aux_dataset_digest", self.aux_dataset_digest),
            ("rolls_digest", self.rolls_digest),
        ):
            if not isinstance(digest_val, str) or not _SHA256_RE.match(digest_val):
                raise ValueError(f"invalid {digest_name}: {digest_val!r}")

        object.__setattr__(self, "prev_closes", MappingProxyType(dict(self.prev_closes)))
        object.__setattr__(self, "sector_map", MappingProxyType(dict(self.sector_map)))
        object.__setattr__(self, "topix500", MappingProxyType(dict(self.topix500)))
        object.__setattr__(self, "adj_factors", MappingProxyType(dict(self.adj_factors)))
        object.__setattr__(self, "ex_rt", MappingProxyType(dict(self.ex_rt)))
        object.__setattr__(self, "rvol", MappingProxyType(dict(self.rvol)))
        object.__setattr__(self, "available_at", MappingProxyType(dict(self.available_at)))
        object.__setattr__(
            self, "rvol_available_at", MappingProxyType(dict(self.rvol_available_at))
        )
        object.__setattr__(
            self,
            "carryover_master_fallback_asof",
            MappingProxyType(dict(self.carryover_master_fallback_asof)),
        )

    @property
    def tradable_new_codes(self) -> tuple[str, ...]:
        """当日取引可能な新規枠銘柄列 (PiT順保持)。"""
        return tuple(c for c in self.subuniverse.new_codes if c in self.adj_factors)

    @property
    def topix500_codes(self) -> frozenset[str]:
        return frozenset(c for c, is_t500 in self.topix500.items() if is_t500)

    def available_at_for(
        self, input_name: str, *, code: str | None = None
    ) -> CausalTimestamp:
        """入力群名 (およびRVOL時の銘柄コード) から利用可能時刻を返す。"""
        alias = {
            "prev_closes": "prev_closes",
            "master": "master",
            "sector_map": "master",
            "topix500": "master",
            "ranked": "ranked",
            "ranked_codes": "ranked",
            "adj_factors": "adj_factors",
            "ex_rt": "ex_rt",
            "subuniverse": "subuniverse",
            "untradable_adj_absent_codes": "untradable_adj_absent_codes",
            "rvol": "rvol",
        }
        canonical = alias.get(input_name)
        if canonical is None:
            raise ValueError(f"unknown input_name: {input_name!r}")
        if code is not None:
            c = validate_jquants_code5(code, "code")
            if canonical != "rvol":
                raise ValueError(
                    f"code is only valid for rvol, not {input_name!r}"
                )
            if c not in self.rvol_available_at:
                raise ValueError(f"code not in new_codes rvol_available_at: {c}")
            return self.rvol_available_at[c]
        return self.available_at[canonical]


def is_official_evaluation_inputs(obj: object) -> bool:
    return (
        isinstance(obj, Ein2EvaluationDayInputs)
        and obj._seal is _OFFICIAL_BUILDER_SEAL
    )


def require_official_evaluation_inputs(obj: object) -> Ein2EvaluationDayInputs:
    """正式評価経路の型ガード: 本ビルダー出力以外は ValueError で拒否する。"""
    if not is_official_evaluation_inputs(obj):
        raise ValueError(
            "official evaluation requires Ein2EvaluationDayInputs built by "
            "Ein2EvaluationInputBuilder"
        )
    assert isinstance(obj, Ein2EvaluationDayInputs)
    return obj


def _turnover_bar_jst_date(bar: object, what: str) -> date:
    if not isinstance(bar, TurnoverBar):
        raise ValueError(f"{what} must contain only TurnoverBar, got {bar!r}")
    return bar.ts.astimezone(_JST).date()


@dataclass(frozen=True)
class Cand1TurnoverDayInput:
    """CAND1 (VWAP押し目) 用の売買代金付き分足入力 (SP-19 N3)。

    replay DayInput とは別の封印入力で、ビルダー
    (build_cand1_turnover_inputs) 外からの直接構築は拒否する。
    past_days は d より前の窓営業日 (昇順) -> その日の TurnoverBar 列。
    """

    evaluation_day: date
    code: str
    today_bars: tuple[TurnoverBar, ...]
    past_days: Mapping[date, tuple[TurnoverBar, ...]]
    past_day_dates: tuple[date, ...]
    minute_dataset_digest: str
    _seal: object = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self._seal is not _OFFICIAL_BUILDER_SEAL:
            raise ValueError(
                "Cand1TurnoverDayInput must be constructed only via "
                "Ein2EvaluationInputBuilder.build_cand1_turnover_inputs"
            )
        validate_jquants_code5(self.code, "code")
        d = self.evaluation_day
        if isinstance(d, datetime) or not isinstance(d, date):
            raise ValueError(f"evaluation_day must be a date (not datetime): {d!r}")
        if not isinstance(self.past_days, Mapping):
            raise ValueError("past_days must be a mapping")
        for key in self.past_days:
            if isinstance(key, datetime) or not isinstance(key, date):
                raise ValueError(f"past_days key must be a date (not datetime): {key!r}")
        if not isinstance(self.past_day_dates, tuple):
            raise ValueError("past_day_dates must be a tuple")
        prev: date | None = None
        for p_day in self.past_day_dates:
            if isinstance(p_day, datetime) or not isinstance(p_day, date):
                raise ValueError(
                    f"past_day_dates must contain dates (not datetime): {p_day!r}"
                )
            if prev is not None and not (prev < p_day):
                raise ValueError("past_day_dates must be strictly ascending")
            if not (p_day < d):
                raise ValueError(
                    f"past day must be strictly before evaluation_day: "
                    f"{p_day.isoformat()} >= {d.isoformat()}"
                )
            prev = p_day
        if self.past_day_dates != tuple(sorted(self.past_days.keys())):
            raise ValueError("past_day_dates must equal sorted(past_days.keys())")
        if not isinstance(self.today_bars, tuple):
            raise ValueError("today_bars must be a tuple of TurnoverBar")
        for bar in self.today_bars:
            bar_day = _turnover_bar_jst_date(bar, "today_bars")
            if bar_day != d:
                raise ValueError(
                    f"today bar date mismatch for {self.code}: "
                    f"{bar_day.isoformat()} != {d.isoformat()}"
                )
        for p_day in self.past_day_dates:
            bars = self.past_days[p_day]
            if not isinstance(bars, tuple):
                raise ValueError(
                    f"past_days[{p_day.isoformat()}] must be a tuple of TurnoverBar"
                )
            for bar in bars:
                bar_day = _turnover_bar_jst_date(
                    bar, f"past_days[{p_day.isoformat()}]"
                )
                if bar_day != p_day:
                    raise ValueError(
                        f"past bar date mismatch for {self.code}: "
                        f"{bar_day.isoformat()} != {p_day.isoformat()}"
                    )
        if not isinstance(self.minute_dataset_digest, str) or not _SHA256_RE.match(
            self.minute_dataset_digest
        ):
            raise ValueError(
                f"invalid minute_dataset_digest: {self.minute_dataset_digest!r}"
            )
        object.__setattr__(
            self,
            "past_days",
            MappingProxyType(
                {p_day: self.past_days[p_day] for p_day in self.past_day_dates}
            ),
        )


def is_official_cand1_turnover_input(obj: object) -> bool:
    return (
        isinstance(obj, Cand1TurnoverDayInput)
        and obj._seal is _OFFICIAL_BUILDER_SEAL
    )


def require_official_cand1_turnover_input(obj: object) -> Cand1TurnoverDayInput:
    """CAND1 正式経路の型ガード: 本ビルダー出力以外は ValueError で拒否する。"""
    if not is_official_cand1_turnover_input(obj):
        raise ValueError(
            "official CAND1 evaluation requires Cand1TurnoverDayInput built by "
            "Ein2EvaluationInputBuilder.build_cand1_turnover_inputs"
        )
    assert isinstance(obj, Cand1TurnoverDayInput)
    return obj


def _as_causal_decision(decision_at: CausalTimestamp | datetime) -> CausalTimestamp:
    return (
        CausalTimestamp.from_datetime(decision_at)
        if isinstance(decision_at, datetime)
        else decision_at
    )


def audit_preopen_inputs_availability(
    inputs: Ein2EvaluationDayInputs,
    decision_at: CausalTimestamp | datetime,
) -> None:
    """寄付き前確定入力だけのCA-1監査。RVOLを含む監査には下の関数を使う。"""
    verified = require_official_evaluation_inputs(inputs)
    bundle = {
        k: verified.available_at[k]
        for k in (
            "prev_closes",
            "master",
            "ranked",
            "subuniverse",
            "adj_factors",
            "ex_rt",
            "untradable_adj_absent_codes",
        )
    }
    audit_causal_availability(bundle, _as_causal_decision(decision_at))


def audit_day_inputs_availability(
    inputs: Ein2EvaluationDayInputs,
    decision_at: CausalTimestamp | datetime,
    *,
    include_rvol_for_code: str | None = None,
) -> None:
    """評価日入力に対するCA-1監査ヘルパー (既定fail-closed)。

    銘柄指定なしでは群レベルRVOLを含む全 available_at を検証する。
    銘柄指定時は群レベルRVOLの代わりに当該銘柄のレンジ窓確定時刻を
    検証し、それ以外の全入力は同様に検証する。
    """
    verified = require_official_evaluation_inputs(inputs)
    ts = _as_causal_decision(decision_at)
    if include_rvol_for_code is None:
        audit_causal_availability(verified.available_at, ts)
        return
    bundle = {k: v for k, v in verified.available_at.items() if k != "rvol"}
    audit_causal_availability(bundle, ts)
    rvol_ts = verified.available_at_for("rvol", code=include_rvol_for_code)
    audit_causal_availability(
        rvol_ts, ts, label=f"rvol[{include_rvol_for_code}]"
    )

def verify_new_codes_adj_partition(
    new_codes: Sequence[str],
    adj_factors: Mapping[str, Decimal],
    untradable_adj_absent_codes: Sequence[str],
) -> None:
    """new_codes が adj_factors と untradable_adj_absent_codes の完全直和であることを検証する。"""
    expected = _validate_unique_codes5(new_codes, "new_codes")
    untradable = _validate_unique_codes5(
        untradable_adj_absent_codes, "untradable_adj_absent_codes"
    )
    if not isinstance(adj_factors, Mapping):
        raise ValueError("adj_factors must be a mapping")
    adj_keys: set[str] = set()
    for code, val in adj_factors.items():
        validate_jquants_code5(code, "adj_factors key")
        if (
            isinstance(val, bool)
            or not isinstance(val, Decimal)
            or not val.is_finite()
            or val <= 0
        ):
            raise ValueError(f"invalid Decimal adj_factor for {code}: {val!r}")
        adj_keys.add(code)
    untradable_set = set(untradable)
    if not adj_keys.isdisjoint(untradable_set):
        overlap = sorted(adj_keys & untradable_set)
        raise ValueError(
            f"adj_factors and untradable_adj_absent_codes overlap: {overlap}"
        )
    if (adj_keys | untradable_set) != set(expected):
        missing = sorted(set(expected) - (adj_keys | untradable_set))
        extra = sorted((adj_keys | untradable_set) - set(expected))
        raise ValueError(
            f"new_codes partition mismatch: missing={missing}, extra={extra}"
        )


def select_pit_roll_for_day(rolls: Sequence[PitRoll], evaluation_day: date | str) -> PitRoll:
    """営業日 d に対する当月PiTロールを選択する (roll_date <= d の最新、asof < d 必須)。"""
    d = _as_strict_date(evaluation_day, "evaluation_day")
    if not rolls:
        raise ValueError("pit rolls must be non-empty")
    prev_roll_date: date | None = None
    for r in rolls:
        if not isinstance(r, PitRoll):
            raise ValueError(f"expected PitRoll, got {r!r}")
        if prev_roll_date is not None and r.roll_date <= prev_roll_date:
            raise ValueError(
                f"pit rolls must be strictly ascending by roll_date: "
                f"{prev_roll_date} -> {r.roll_date}"
            )
        prev_roll_date = r.roll_date

    eligible = [r for r in rolls if r.roll_date <= d]
    if not eligible:
        raise ValueError(f"no active PiT roll for evaluation_day {d.isoformat()}")
    chosen = eligible[-1]
    # 次ロール開始日以降の誤選択防止を事後不変条件としても検証する。
    if any(chosen.roll_date < r.roll_date <= d for r in rolls):
        raise ValueError(f"stale PiT roll selected for {d.isoformat()}")
    if not (chosen.asof < d):
        raise ValueError(
            f"PiT roll asof must be strictly before evaluation_day: "
            f"asof={chosen.asof.isoformat()} >= d={d.isoformat()}"
        )
    return chosen


def validate_strict_past_days(
    evaluation_day: date | str,
    past_days: Sequence[date | str],
    *,
    lookback_days: int | None = None,
) -> tuple[date, ...]:
    """RVOL過去日列が厳密昇順かつ全て evaluation_day より厳密に前であることを検証する。"""
    d = _as_strict_date(evaluation_day, "evaluation_day")
    if isinstance(past_days, (str, bytes)) or not isinstance(past_days, Sequence):
        raise ValueError("past_days must be a sequence of dates")
    normalized = tuple(_as_strict_date(p, "past_day") for p in past_days)
    for idx, p in enumerate(normalized):
        if p >= d:
            raise ValueError(
                f"RVOL past_day must be strictly before evaluation_day "
                f"({p.isoformat()} >= {d.isoformat()})"
            )
        if idx > 0 and p <= normalized[idx - 1]:
            raise ValueError("RVOL past_days must be unique and strictly ascending")
    if lookback_days is not None and (
        isinstance(lookback_days, bool)
        or not isinstance(lookback_days, int)
        or lookback_days <= 0
    ):
        raise ValueError("lookback_days must be a positive int")
    if lookback_days is not None and len(normalized) != lookback_days:
        raise ValueError(
            f"past_days length {len(normalized)} != lookback_days {lookback_days}"
        )
    return normalized


class Ein2EvaluationInputBuilder:
    """EIN-2 単一評価入力ビルダー。初期化時に1回だけ EIN-1 前提ゲートを検証する。"""

    def __init__(
        self,
        root: Path | str,
        aux_manifest: Mapping[str, Any],
        *,
        minute_window: EvaluationWindow,
    ) -> None:
        self._root = Path(root)
        if not isinstance(aux_manifest, Mapping):
            raise ValueError("aux_manifest must be a mapping")
        manifest_copy = dict(aux_manifest)
        gate = check_ein1_gate(self._root, manifest_copy)
        if not gate.get("ok"):
            raise ValueError(f"EIN-1 prerequisite gate failed: {gate}")
        self._gate_result = gate
        # MAJOR-3: 以後の全読込は検証済み凍結マニフェストを単一の情報源とし、
        # ディスク再走査や未凍結ファイルの混入を許さない。
        frozen_entries = manifest_copy["files"]
        self._frozen_files: dict[str, tuple[str, str]] = {
            f["path"]: (f["category"], f["sha256"]) for f in frozen_entries
        }
        if len(self._frozen_files) != len(frozen_entries):
            raise ValueError("duplicate path in frozen aux manifest")
        self._aux_dataset_digest: str = manifest_copy["aux_dataset_digest"]
        self._rolls_digest: str = manifest_copy["rolls_digest"]

        self._trading_days, self._trading_day_index = self._load_trading_calendar()
        self._rolls, self._union_codes = self._load_pit_universe()
        # MAJOR-2: 全体分足評価窓は初期化時に1回だけ検証して固定バインドし、
        # 日次・区画遷移の途中で別窓へ差し替える経路を持たない。
        (
            self._minute_window,
            self._minute_window_day_index,
            self._minute_window_code_set,
        ) = self._validate_bound_minute_window(minute_window)

        self._adj_projection_cache: dict[date, dict[str, Decimal]] = {}
        self._limit_flags_projection_cache: dict[
            date, dict[str, tuple[int, int]]
        ] = {}
        self._ex_rt_projection_cache: dict[date, dict[str, int | None]] = {}
        self._presence_index_cache: tuple[
            list[str],
            dict[str, frozenset[str]],
            list[str],
            dict[str, frozenset[str]],
        ] | None = None

    def _load_frozen_json(self, path: Path) -> Any:
        """凍結マニフェスト登録済みファイルだけを sha256 照合して読む。

        初期化後の書き換え・未凍結ファイル追加は、凍結 aux_dataset_digest を
        刻印した正式入力へ混入させず即時 ValueError とする。ハッシュと
        パースは同一バイト列に対して行う。
        """
        try:
            rel = path.relative_to(self._root).as_posix()
        except ValueError as exc:
            raise ValueError(f"aux file outside builder root: {path}") from exc
        entry = self._frozen_files.get(rel)
        if entry is None:
            raise ValueError(f"aux file not in frozen aux manifest: {rel}")
        if not path.is_file():
            raise ValueError(f"required JSON file is missing: {path}")
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ValueError(f"cannot read JSON {path}: {exc}") from exc
        if hashlib.sha256(raw).hexdigest() != entry[1]:
            raise ValueError(f"frozen aux file sha256 mismatch: {rel}")
        return _load_json_strict(path, raw=raw)

    @property
    def root(self) -> Path:
        return self._root

    @property
    def aux_dataset_digest(self) -> str:
        return self._aux_dataset_digest

    @property
    def rolls_digest(self) -> str:
        return self._rolls_digest

    @property
    def trading_days(self) -> tuple[date, ...]:
        return self._trading_days

    def previous_trading_day(self, evaluation_day: date | str) -> date:
        """取引カレンダー (HolDiv=='1') 上で d 自体が営業日であることを検証し d-1 を返す。"""
        d = _as_strict_date(evaluation_day, "evaluation_day")
        idx = self._trading_day_index.get(d)
        if idx is None:
            raise ValueError(
                f"evaluation_day {d.isoformat()} is not a trading day (HolDiv='1')"
            )
        if idx == 0:
            raise ValueError(
                f"no previous trading day exists in calendar before {d.isoformat()}"
            )
        return self._trading_days[idx - 1]

    def _trading_days_after_up_to(
        self, start_exclusive: date, end_inclusive: date
    ) -> tuple[date, ...]:
        if start_exclusive >= end_inclusive:
            raise ValueError(
                f"past_day must be strictly before evaluation_day: "
                f"{start_exclusive.isoformat()} >= {end_inclusive.isoformat()}"
            )
        start_idx = self._trading_day_index.get(start_exclusive)
        end_idx = self._trading_day_index.get(end_inclusive)
        if start_idx is None or end_idx is None:
            raise ValueError(
                f"both past_day ({start_exclusive.isoformat()}) and evaluation_day "
                f"({end_inclusive.isoformat()}) must be trading days"
            )
        bridge = self._trading_days[start_idx + 1 : end_idx + 1]
        if not bridge:
            raise ValueError("empty bridge trading day span")
        return bridge

    def _load_trading_calendar(self) -> tuple[tuple[date, ...], dict[date, int]]:
        cal_path = self._root / "data" / "raw" / "markets_calendar.json"
        cal = self._load_frozen_json(cal_path)
        if not isinstance(cal, Mapping) or not isinstance(cal.get("rows"), list):
            raise ValueError("invalid markets_calendar.json structure")
        seen_dates: set[date] = set()
        business: list[date] = []
        for row in cal["rows"]:
            if not isinstance(row, Mapping):
                raise ValueError("calendar row must be an object")
            d = _as_strict_date(row.get("Date"), "calendar.Date")
            if d in seen_dates:
                raise ValueError(f"duplicate calendar Date: {d.isoformat()}")
            seen_dates.add(d)
            holdiv = row.get("HolDiv")
            if not isinstance(holdiv, str) or holdiv not in _KNOWN_HOLDIV:
                raise ValueError(f"invalid calendar HolDiv on {d.isoformat()}: {holdiv!r}")
            if holdiv == "1":
                business.append(d)
        if not business:
            raise ValueError("calendar contains no trading days (HolDiv='1')")
        business.sort()
        trading_days = tuple(business)
        index = {d: i for i, d in enumerate(trading_days)}
        return trading_days, index

    def _load_pit_universe(self) -> tuple[tuple[PitRoll, ...], frozenset[str]]:
        pit_path = self._root / "data" / "pit_universe.json"
        pit = self._load_frozen_json(pit_path)
        if not isinstance(pit, Mapping):
            raise ValueError("pit_universe.json must be an object")
        raw_union = pit.get("union_codes")
        if not isinstance(raw_union, list) or not raw_union:
            raise ValueError("pit union_codes must be a non-empty list")
        union_tuple = _validate_unique_codes5(raw_union, "pit.union_codes")
        union_set = frozenset(union_tuple)

        raw_rolls = pit.get("rolls")
        if not isinstance(raw_rolls, list) or not raw_rolls:
            raise ValueError("pit rolls must be a non-empty list")
        parsed_rolls: list[PitRoll] = []
        selected_union: set[str] = set()
        prev_roll_date: date | None = None
        for r in raw_rolls:
            if not isinstance(r, Mapping):
                raise ValueError(f"malformed roll entry: {r!r}")
            r_date = _as_strict_date(r.get("roll_date"), "roll.roll_date")
            asof = _as_strict_date(r.get("asof"), "roll.asof")
            if not (asof < r_date):
                raise ValueError(
                    f"roll asof must be < roll_date: {asof.isoformat()} >= {r_date.isoformat()}"
                )
            # 2026-12-15 担当裁定: asof は営業日に限る。これで asof < d の
            # 営業日 asof は必ず直前営業日以下になり、subuniverse の
            # available_at が親入力 ranked より過去になる経路が構造的に消える
            # (build_day 側の max(prev_day, asof) は多重防御として残す)。
            if asof not in self._trading_day_index:
                raise ValueError(
                    f"roll asof must be a trading day (HolDiv='1'): "
                    f"{asof.isoformat()} for roll {r_date.isoformat()}"
                )
            if prev_roll_date is not None and r_date <= prev_roll_date:
                raise ValueError("pit rolls must be strictly ascending by roll_date")
            prev_roll_date = r_date
            raw_sel = r.get("selected")
            if not isinstance(raw_sel, list) or not raw_sel:
                raise ValueError(f"roll {r_date.isoformat()} selected must be non-empty")
            codes = []
            for item in raw_sel:
                if not isinstance(item, Mapping):
                    raise ValueError(f"malformed selected item: {item!r}")
                codes.append(validate_jquants_code5(item.get("code"), "selected.code"))
            sel_tuple = _validate_unique_codes5(codes, f"roll[{r_date.isoformat()}].selected")
            selected_union.update(sel_tuple)
            parsed_rolls.append(PitRoll(r_date, asof, sel_tuple))

        if selected_union != union_set:
            raise ValueError("pit union_codes must match union of rolls selected codes")
        return tuple(parsed_rolls), union_set

    # ------------------------------------------------------------------
    # 日足 OHLCV ローダ (Date <= d-1 ハードカット・再来特徴量再利用可能)
    # ------------------------------------------------------------------
    def load_daily_bars_up_to(
        self,
        target_day: date | str,
        *,
        evaluation_day: date | str,
        codes: Iterable[str] | None = None,
        require_ohlc: bool = False,
    ) -> dict[str, DailyHistoricalBar]:
        """Date <= d-1 ハードカット強制の日足OHLCVローダ (AdjFactorは返さない)。

        target_day >= evaluation_day の呼び出しはファイルアクセスより前に拒否する。
        """
        t_day = _as_strict_date(target_day, "target_day")
        e_day = _as_strict_date(evaluation_day, "evaluation_day")
        if t_day >= e_day:
            raise ValueError(
                f"daily OHLCV access forbidden for Date >= evaluation_day: "
                f"{t_day.isoformat()} >= {e_day.isoformat()}"
            )
        if t_day not in self._trading_day_index:
            raise ValueError(
                f"target_day {t_day.isoformat()} is not a trading day (HolDiv='1')"
            )

        scope_set: set[str]
        if codes is None:
            scope_set = set(self._union_codes)
        else:
            scope_set = {validate_jquants_code5(c, "codes") for c in codes}

        day_iso = t_day.isoformat()
        path = self._root / "data" / "raw" / "daily_all" / f"{day_iso}.json"
        rows = self._load_frozen_json(path)
        if not isinstance(rows, list):
            raise ValueError(f"{path} must contain a JSON array")

        result: dict[str, DailyHistoricalBar] = {}
        seen_in_scope: set[str] = set()
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError(f"{path} row must be an object")
            code = validate_jquants_code5(row.get("Code"), f"{path}.Code")
            if code not in scope_set:
                continue
            if code in seen_in_scope:
                raise ValueError(f"duplicate Code {code} in {path}")
            seen_in_scope.add(code)
            if row.get("Date") != day_iso:
                raise ValueError(
                    f"Date mismatch in {path} for {code}: {row.get('Date')!r} != {day_iso!r}"
                )
            vo = _parse_json_decimal(row.get("Vo"), f"{path}[{code}].Vo", allow_zero=True)
            raw_ohl = {k: row.get(k) for k in ("O", "H", "L")}
            if vo == 0 and all(v is None for v in raw_ohl.values()):
                # 約定なし日: O/H/L欠落は不正値ではなく対象外。Cがあれば
                # 有限正値であることだけ検証し、終値として採用しない。
                if row.get("C") is not None:
                    _parse_json_decimal(
                        row.get("C"), f"{path}[{code}].C", allow_zero=False
                    )
                continue
            close = _parse_json_decimal(row.get("C"), f"{path}[{code}].C", allow_zero=False)
            present_ohl = [k for k, v in raw_ohl.items() if v is not None]
            if present_ohl and len(present_ohl) != 3:
                raise ValueError(
                    f"partial OHLC in {path} for {code}: present={present_ohl}"
                )
            o_val: Decimal | None = None
            h_val: Decimal | None = None
            l_val: Decimal | None = None
            if not present_ohl:
                if require_ohlc:
                    raise ValueError(f"OHLC required in {path} for {code}")
            else:
                o_val = _parse_json_decimal(raw_ohl["O"], f"{path}[{code}].O", allow_zero=False)
                h_val = _parse_json_decimal(raw_ohl["H"], f"{path}[{code}].H", allow_zero=False)
                l_val = _parse_json_decimal(raw_ohl["L"], f"{path}[{code}].L", allow_zero=False)
                if not (l_val <= o_val <= h_val and l_val <= close <= h_val):
                    raise ValueError(
                        f"OHLC inconsistency in {path} for {code}: "
                        f"O={o_val} H={h_val} L={l_val} C={close}"
                    )

            result[code] = DailyHistoricalBar(
                trading_day=t_day,
                code=code,
                open=o_val,
                high=h_val,
                low=l_val,
                close=close,
                volume=vo,
            )
        return result

    def load_daily_history_before(
        self,
        *,
        evaluation_day: date | str,
        lookback_days: int,
        codes: Iterable[str] | None = None,
        require_ohlc: bool = True,
    ) -> tuple[tuple[date, dict[str, DailyHistoricalBar]], ...]:
        """evaluation_day より前の直近 lookback_days 営業日の日足OHLCV履歴を返す (NATR14等再利用用)。"""
        if isinstance(lookback_days, bool) or not isinstance(lookback_days, int) or lookback_days <= 0:
            raise ValueError("lookback_days must be a positive int")
        d = _as_strict_date(evaluation_day, "evaluation_day")
        idx = self._trading_day_index.get(d)
        if idx is None:
            raise ValueError(f"{d.isoformat()} is not a trading day")
        if idx < lookback_days:
            raise ValueError(
                f"insufficient calendar trading days before {d.isoformat()}: "
                f"have {idx}, need {lookback_days}"
            )
        target_days = self._trading_days[idx - lookback_days : idx]
        code_tuple = (
            None
            if codes is None
            else tuple(validate_jquants_code5(c, "codes") for c in codes)
        )
        return tuple(
            (
                day,
                self.load_daily_bars_up_to(
                    day,
                    evaluation_day=d,
                    codes=code_tuple,
                    require_ohlc=require_ohlc,
                ),
            )
            for day in target_days
        )

    def load_prev_closes_for_day(
        self,
        evaluation_day: date | str,
        *,
        extra_codes: Iterable[str] = (),
    ) -> tuple[date, dict[str, Decimal]]:
        """直前営業日 d-1 の有効生値終値 (行実在 ∧ Vo > 0 ∧ 有限正C) を返す。

        欠落銘柄および Vo == 0 銘柄はキーを含めない (UCAP-1対象外)。
        """
        d = _as_strict_date(evaluation_day, "evaluation_day")
        prev_day = self.previous_trading_day(d)
        scope = set(self._union_codes) | {
            validate_jquants_code5(c, "extra_codes") for c in extra_codes
        }
        bars = self.load_daily_bars_up_to(
            prev_day,
            evaluation_day=d,
            codes=scope,
            require_ohlc=False,
        )
        prev_closes = {
            code: bar.close
            for code, bar in bars.items()
            if bar.volume > 0
        }
        return prev_day, prev_closes

    # ------------------------------------------------------------------
    # 月次マスタ (asof < d 必須)
    # ------------------------------------------------------------------
    def _load_master_maps_present(
        self,
        asof: date,
        *,
        evaluation_day: date,
        scope_codes: Sequence[str],
    ) -> tuple[dict[str, str], dict[str, bool]]:
        """asof (< d) マスタに実在する scope_codes 分だけを検証して返す。

        不在銘柄はキーに含めない。不在を例外にするかどうかは呼び出し側
        (厳密経路か持ち越し旧マスタ経路か) が決める。行の5文字・重複・
        Date・S33／ScaleCat 列挙検証は不在の扱いによらず常に行う。
        """
        if not (asof < evaluation_day):
            raise ValueError(
                f"master asof must be strictly before evaluation_day: "
                f"{asof.isoformat()} >= {evaluation_day.isoformat()}"
            )
        asof_iso = asof.isoformat()
        path = self._root / "data" / "raw" / f"master_{asof_iso}.json"
        rows = self._load_frozen_json(path)
        if not isinstance(rows, list):
            raise ValueError(f"{path} must contain a JSON array")

        scope = set(self._union_codes) | set(scope_codes)
        seen_in_scope: set[str] = set()
        raw_s33: dict[str, str] = {}
        raw_scale: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError(f"{path} row must be an object")
            code = validate_jquants_code5(row.get("Code"), f"{path}.Code")
            if code not in scope:
                continue
            if code in seen_in_scope:
                raise ValueError(f"duplicate Code {code} in {path}")
            seen_in_scope.add(code)
            if row.get("Date") != asof_iso:
                raise ValueError(
                    f"Date mismatch in {path} for {code}: {row.get('Date')!r} != {asof_iso!r}"
                )
            s33 = row.get("S33")
            if not isinstance(s33, str) or s33 not in _KNOWN_S33:
                raise ValueError(f"invalid or missing S33 for {code} in {path}: {s33!r}")
            scale_cat = row.get("ScaleCat")
            if not isinstance(scale_cat, str) or scale_cat not in _KNOWN_SCALE_CAT:
                raise ValueError(
                    f"invalid or missing ScaleCat for {code} in {path}: {scale_cat!r}"
                )
            raw_s33[code] = s33
            raw_scale[code] = scale_cat

        present = [c for c in scope_codes if c in seen_in_scope]
        sector_map = {c: raw_s33[c] for c in present}
        topix500 = {c: is_topix500_scale_category(raw_scale[c]) for c in present}
        return sector_map, topix500

    def load_asof_master_maps(
        self,
        asof_date: date | str,
        *,
        evaluation_day: date | str,
        selected_codes: Sequence[str],
    ) -> tuple[dict[str, str], dict[str, bool]]:
        """当月ロールと同一 asof (< d) の月次マスタから sector_map と topix500 を構築する。

        厳密経路: selected_codes が1銘柄でも不在なら例外。持ち越しの
        旧マスタ経路は build_day 専用の
        ``_load_master_maps_with_carryover_fallback`` だけが持つ。
        """
        asof = _as_strict_date(asof_date, "asof_date")
        d = _as_strict_date(evaluation_day, "evaluation_day")
        if not (asof < d):
            raise ValueError(
                f"master asof must be strictly before evaluation_day: "
                f"{asof.isoformat()} >= {d.isoformat()}"
            )
        required_codes = _validate_unique_codes5(selected_codes, "selected_codes")
        if not required_codes:
            raise ValueError("selected_codes must be non-empty")
        sector_map, topix500 = self._load_master_maps_present(
            asof, evaluation_day=d, scope_codes=required_codes
        )
        missing = [c for c in required_codes if c not in sector_map]
        if missing:
            raise ValueError(
                f"selected codes missing from master_{asof.isoformat()}.json: {missing}"
            )
        return sector_map, topix500

    def _load_master_maps_with_carryover_fallback(
        self,
        asof: date,
        *,
        evaluation_day: date,
        ranked_codes: Sequence[str],
        carryover_codes: Sequence[str],
    ) -> tuple[dict[str, str], dict[str, bool], dict[str, date]]:
        """当月マスタ＋持ち越し限定の旧マスタ経路 (2026-12-15 担当裁定)。

        非持ち越しの ranked 銘柄 (新規枠の母集団) が当月 asof マスタに
        無ければ従来どおり全体停止する。持ち越しだけは、凍結在庫の
        asof より厳密に前のマスタを新しい順に探し、最初に実在した
        直近の旧マスタ値で補って出所 asof を返す (asof 以降＝未来の
        マスタは候補にすら入れない)。旧マスタのどこにも無ければ停止。
        ここでは当日日足を一切見ない。旧マスタで補った銘柄が当日行
        実在 (異常) か単調末尾不在の遷移日 (正当) かは、45枠確定後の
        当日AdjFactor直和で build_day が切り分ける。
        """
        ranked = _validate_unique_codes5(ranked_codes, "ranked_codes")
        carryover = _validate_unique_codes5(carryover_codes, "carryover_codes")
        all_codes = tuple(dict.fromkeys((*ranked, *carryover)))
        sector_map, topix500 = self._load_master_maps_present(
            asof, evaluation_day=evaluation_day, scope_codes=all_codes
        )
        carryover_set = set(carryover)
        missing_strict = [
            c for c in ranked if c not in carryover_set and c not in sector_map
        ]
        if missing_strict:
            raise ValueError(
                f"selected codes missing from master_{asof.isoformat()}.json: "
                f"{missing_strict}"
            )
        fallback_asof: dict[str, date] = {}
        missing_carryover = [c for c in carryover if c not in sector_map]
        if missing_carryover:
            prior_master_dates = sorted(
                (
                    date.fromisoformat(Path(rel).stem[len("master_"):])
                    for rel, (category, _sha) in self._frozen_files.items()
                    if category == "master"
                ),
                reverse=True,
            )
            prior_master_dates = [m for m in prior_master_dates if m < asof]
            for code in missing_carryover:
                for old_asof in prior_master_dates:
                    old_sector, old_topix = self._load_master_maps_present(
                        old_asof,
                        evaluation_day=evaluation_day,
                        scope_codes=(code,),
                    )
                    if code in old_sector:
                        sector_map[code] = old_sector[code]
                        topix500[code] = old_topix[code]
                        fallback_asof[code] = old_asof
                        break
                else:
                    raise ValueError(
                        f"carryover code {code} missing from master_"
                        f"{asof.isoformat()}.json and from every prior frozen "
                        f"master; refusing to fabricate sector/topix500"
                    )
        # 出力の並びは ranked＋持ち越しの決定的順序へ戻す。
        sector_map = {c: sector_map[c] for c in all_codes}
        topix500 = {c: topix500[c] for c in all_codes}
        return sector_map, topix500, fallback_asof

    # ------------------------------------------------------------------
    # 列射影専用アクセサ: (Date, Code, AdjFactor) と (Date, Code) 存在射影のみ
    # Date >= d の O/H/L/C/Vo キーには一切アクセスしない。
    # ------------------------------------------------------------------
    def _project_daily_adj_factor_map(
        self,
        day: date,
        *,
        extra_codes: Iterable[str] = (),
    ) -> dict[str, Decimal]:
        """(Date, Code, AdjFactor) 3列のみを読む専用射影アクセサ。他列は一切参照しない。"""
        extras = frozenset(validate_jquants_code5(c, "extra_codes") for c in extra_codes)
        # MINOR-N1: 通常経路の extra_codes は union の部分集合で射影範囲が
        # union と同一のため、union 外の追加が無い限りキャッシュを有効化する。
        # 初回アクセスは _load_frozen_json を通るので改ざん検知は維持される。
        extra_outside_union = extras - self._union_codes
        if not extra_outside_union and day in self._adj_projection_cache:
            return dict(self._adj_projection_cache[day])

        day_iso = day.isoformat()
        path = self._root / "data" / "raw" / "daily_all" / f"{day_iso}.json"
        rows = self._load_frozen_json(path)
        if not isinstance(rows, list):
            raise ValueError(f"{path} must contain a JSON array")

        scope = set(self._union_codes) | set(extras)
        projected: dict[str, Decimal] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError(f"{path} row must be an object")
            # O, H, L, C, Vo には一切触れず Date / Code / AdjFactor のみ射影する。
            code = validate_jquants_code5(row.get("Code"), f"{path}.Code")
            if code not in scope:
                continue
            if code in projected:
                raise ValueError(f"duplicate Code {code} in {path}")
            row_date = row.get("Date")
            if row_date != day_iso:
                raise ValueError(
                    f"Date mismatch in {path} for {code}: {row_date!r} != {day_iso!r}"
                )
            adj = _parse_json_decimal(
                row.get("AdjFactor"), f"{path}[{code}].AdjFactor", allow_zero=False
            )
            projected[code] = adj

        if not extra_outside_union:
            self._adj_projection_cache[day] = dict(projected)
        return projected

    def _project_daily_limit_flags_map(
        self,
        day: date,
        *,
        extra_codes: Iterable[str] = (),
    ) -> dict[str, tuple[int, int]]:
        """(Date, Code, UL, LL) 4列のみを読む専用射影アクセサ (PLM-2 S3)。

        AdjFactor 射影の先例に従い、O/H/L/C/Vo/AdjFactor には一切触れない。
        UL/LL は執行専用の封印値であり、意思決定入力としては使わない
        (DayInput.limit_flags_by_code へ EIN-3 経由でのみ渡る)。
        """
        extras = frozenset(validate_jquants_code5(c, "extra_codes") for c in extra_codes)
        extra_outside_union = extras - self._union_codes
        if not extra_outside_union and day in self._limit_flags_projection_cache:
            return dict(self._limit_flags_projection_cache[day])

        day_iso = day.isoformat()
        path = self._root / "data" / "raw" / "daily_all" / f"{day_iso}.json"
        rows = self._load_frozen_json(path)
        if not isinstance(rows, list):
            raise ValueError(f"{path} must contain a JSON array")

        scope = set(self._union_codes) | set(extras)
        projected: dict[str, tuple[int, int]] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError(f"{path} row must be an object")
            code = validate_jquants_code5(row.get("Code"), f"{path}.Code")
            if code not in scope:
                continue
            if code in projected:
                raise ValueError(f"duplicate Code {code} in {path}")
            row_date = row.get("Date")
            if row_date != day_iso:
                raise ValueError(
                    f"Date mismatch in {path} for {code}: {row_date!r} != {day_iso!r}"
                )
            projected[code] = (
                _parse_limit_flag(row.get("UL"), f"{path}[{code}].UL"),
                _parse_limit_flag(row.get("LL"), f"{path}[{code}].LL"),
            )

        if not extra_outside_union:
            self._limit_flags_projection_cache[day] = dict(projected)
        return projected

    def _project_daily_ex_rt_map(
        self,
        day: date,
        *,
        extra_codes: Iterable[str] = (),
    ) -> dict[str, int | None]:
        """(Date, Code, ExRT) 3列のみを読む専用射影アクセサ (CCA-1 S1)。

        AdjFactor／limit_flags 射影の先例に従い、O/H/L/C/Vo/AdjFactor/UL/LL
        には一切触れない。null は「行実在・CA該当なし」として None で保持し、
        行自体が無い銘柄はマップに含めない (欠損と Null を区別する)。
        ExRT 列自体が欠落した行は ValueError で全体を止める。
        Ein2 欄への配線は S2 で行う (本アクセサ単体では選抜・判定へ接続しない)。
        """
        extras = frozenset(validate_jquants_code5(c, "extra_codes") for c in extra_codes)
        extra_outside_union = extras - self._union_codes
        if not extra_outside_union and day in self._ex_rt_projection_cache:
            return dict(self._ex_rt_projection_cache[day])

        day_iso = day.isoformat()
        path = self._root / "data" / "raw" / "daily_all" / f"{day_iso}.json"
        rows = self._load_frozen_json(path)
        if not isinstance(rows, list):
            raise ValueError(f"{path} must contain a JSON array")

        scope = set(self._union_codes) | set(extras)
        projected: dict[str, int | None] = {}
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError(f"{path} row must be an object")
            code = validate_jquants_code5(row.get("Code"), f"{path}.Code")
            if code not in scope:
                continue
            if code in projected:
                raise ValueError(f"duplicate Code {code} in {path}")
            row_date = row.get("Date")
            if row_date != day_iso:
                raise ValueError(
                    f"Date mismatch in {path} for {code}: {row_date!r} != {day_iso!r}"
                )
            if "ExRT" not in row:
                raise ValueError(f"{path}[{code}].ExRT column is missing")
            projected[code] = _parse_ex_rt(
                row.get("ExRT"), f"{path}[{code}].ExRT"
            )

        if not extra_outside_union:
            self._ex_rt_projection_cache[day] = dict(projected)
        return projected

    def build_limit_flags_table(
        self,
        evaluation_day: date | str,
        codes: Sequence[str],
        *,
        untradable_codes: Sequence[str] = (),
    ) -> dict[str, tuple[int, int]]:
        """PLM-2 S3: 当日 (UL, LL) 封印表を列射影だけで組み立てる。

        対象は45枠確定後の registered を想定する。日足行が実在する銘柄は
        UL/LL の値域 (0/1) を fail-closed で検証して表へ載せる。行自体が
        無い銘柄は、当日 AdjFactor 欠落で untradable と確定した銘柄だけを
        「射影対象外」として表から除外し (裁定4)、それ以外の行不在は
        異常として ValueError で全体を止める。戻り値は codes の引数順
        (行不在の untradable を除く)。
        """
        d = _as_strict_date(evaluation_day, "evaluation_day")
        ordered = _validate_unique_codes5(codes, "codes")
        untradable = _validate_unique_codes5(untradable_codes, "untradable_codes")
        untradable_set = frozenset(untradable)
        outside = [c for c in untradable if c not in frozenset(ordered)]
        if outside:
            raise ValueError(
                f"untradable_codes must be a subset of codes: {outside}"
            )
        projected = self._project_daily_limit_flags_map(d, extra_codes=ordered)
        table: dict[str, tuple[int, int]] = {}
        for code in ordered:
            pair = projected.get(code)
            if pair is not None:
                table[code] = pair
                continue
            if code in untradable_set:
                continue
            raise ValueError(
                f"missing daily row for limit flags of {code} on "
                f"{d.isoformat()} (not an untradable suffix-absent code)"
            )
        return table

    def _project_code_presence_only(
        self, path: Path, *, expected_date_iso: str
    ) -> frozenset[str]:
        """(Date, Code) 2列のみを参照する実在コード射影。価格・出来高・AdjFactorは読まない。"""
        rows = self._load_frozen_json(path)
        if not isinstance(rows, list):
            raise ValueError(f"{path} must contain a JSON array")
        present: set[str] = set()
        for row in rows:
            if not isinstance(row, Mapping):
                raise ValueError(f"{path} row must be an object")
            code = validate_jquants_code5(row.get("Code"), f"{path}.Code")
            if code not in self._union_codes:
                continue
            if code in present:
                raise ValueError(f"duplicate Code {code} in {path}")
            if row.get("Date") != expected_date_iso:
                raise ValueError(
                    f"Date mismatch in {path} for {code}: "
                    f"{row.get('Date')!r} != {expected_date_iso!r}"
                )
            present.add(code)
        return frozenset(present)

    def _get_presence_index(
        self,
    ) -> tuple[
        list[str],
        dict[str, frozenset[str]],
        list[str],
        dict[str, frozenset[str]],
    ]:
        if self._presence_index_cache is not None:
            return self._presence_index_cache
        inventory = [
            {"path": rel, "category": category}
            for rel, (category, _sha) in sorted(self._frozen_files.items())
        ]
        daily_dates: list[str] = []
        daily_codes: dict[str, frozenset[str]] = {}
        master_dates: list[str] = []
        master_codes: dict[str, frozenset[str]] = {}
        for entry in inventory:
            rel_path = self._root / entry["path"]
            if entry["category"] == "daily":
                day_iso = rel_path.stem
                daily_dates.append(day_iso)
                daily_codes[day_iso] = self._project_code_presence_only(
                    rel_path, expected_date_iso=day_iso
                )
            elif entry["category"] == "master":
                day_iso = rel_path.stem[len("master_") :]
                master_dates.append(day_iso)
                master_codes[day_iso] = self._project_code_presence_only(
                    rel_path, expected_date_iso=day_iso
                )
        daily_dates.sort()
        master_dates.sort()
        if not daily_dates or not master_dates:
            raise ValueError("daily and master inventory must be non-empty")
        self._presence_index_cache = (
            daily_dates,
            daily_codes,
            master_dates,
            master_codes,
        )
        return self._presence_index_cache

    def _is_monotone_suffix_absent_transition(
        self,
        code: str,
        *,
        evaluation_day: date,
        prev_trading_day: date,
    ) -> bool:
        """単調末尾不在の遷移日判定 ((Date, Code) 実在集合のみ使用、OHLCVは一切不使用)。"""
        validate_jquants_code5(code, "code")
        if code not in self._union_codes:
            return False
        daily_dates, daily_codes, master_dates, master_codes = self._get_presence_index()
        present_days = {d_iso for d_iso in daily_dates if code in daily_codes[d_iso]}
        span = _span_classification(daily_dates, present_days)
        d_iso = evaluation_day.isoformat()
        prev_iso = prev_trading_day.isoformat()
        return (
            span["all_absent"] == 0
            and span["interior_absent"] == 0
            and span["last"] == prev_iso
            and d_iso not in present_days
            and all(code not in master_codes[m] for m in master_dates if m >= d_iso)
        )

    def resolve_new_code_adj_factors(
        self,
        *,
        evaluation_day: date | str,
        prev_trading_day: date | str,
        new_codes: Sequence[str],
    ) -> tuple[dict[str, Decimal], tuple[str, ...]]:
        """確定済み45枠 (new_codes) に対して当日AdjFactor射影と単調末尾不在直和を確定する。"""
        d = _as_strict_date(evaluation_day, "evaluation_day")
        prev_d = _as_strict_date(prev_trading_day, "prev_trading_day")
        expected_prev = self.previous_trading_day(d)
        if prev_d != expected_prev:
            raise ValueError(
                f"prev_trading_day must be exact previous trading day "
                f"{expected_prev.isoformat()}, got {prev_d.isoformat()}"
            )
        ordered_new = _validate_unique_codes5(new_codes, "new_codes")
        projected = self._project_daily_adj_factor_map(d, extra_codes=ordered_new)

        adj_factors: dict[str, Decimal] = {}
        untradable: list[str] = []
        valid_prev_codes: frozenset[str] | None = None
        for code in ordered_new:
            adj = projected.get(code)
            if adj is not None:
                adj_factors[code] = adj
                continue
            if valid_prev_codes is None:
                # d-1の有効前日終値 (Vo>0、終値はローダで有限正値を強制)
                # だけを遷移日判定に使う。Date>=dのOHLCVは読まない。
                prev_bars = self.load_daily_bars_up_to(
                    prev_d,
                    evaluation_day=d,
                    codes=ordered_new,
                    require_ohlc=False,
                )
                valid_prev_codes = frozenset(
                    c for c, bar in prev_bars.items() if bar.volume > 0
                )
            if code in valid_prev_codes and self._is_monotone_suffix_absent_transition(
                code, evaluation_day=d, prev_trading_day=prev_d
            ):
                untradable.append(code)
            else:
                raise ValueError(
                    f"anomalous AdjFactor absence for {code} on {d.isoformat()} "
                    f"(not a monotone suffix-absent transition)"
                )

        untradable_tuple = tuple(untradable)
        verify_new_codes_adj_partition(ordered_new, adj_factors, untradable_tuple)
        return adj_factors, untradable_tuple

    # ------------------------------------------------------------------
    # RVOL (min_days == lookback_days, 累積AdjFactor必須, EvaluationWindow経由のみ)
    # ------------------------------------------------------------------
    def compute_cumulative_adj_scale(
        self,
        code: str,
        *,
        past_day: date | str,
        evaluation_day: date | str,
    ) -> Decimal:
        """past_day翌営業日〜evaluation_day の累積AdjFactor積を列射影のみで算出する。

        欠落・不正値・past_day >= evaluation_day は全て ValueError (スケール1既定禁止)。
        """
        c = validate_jquants_code5(code, "code")
        p_day = _as_strict_date(past_day, "past_day")
        e_day = _as_strict_date(evaluation_day, "evaluation_day")
        bridge_days = self._trading_days_after_up_to(p_day, e_day)
        product = Decimal("1")
        for b_day in bridge_days:
            adj_map = self._project_daily_adj_factor_map(b_day, extra_codes=(c,))
            if c not in adj_map:
                raise ValueError(
                    f"missing AdjFactor for {c} on bridge trading day "
                    f"{b_day.isoformat()} (past_day={p_day.isoformat()}, "
                    f"evaluation_day={e_day.isoformat()})"
                )
            factor = adj_map[c]
            if not factor.is_finite() or factor <= 0:
                raise ValueError(
                    f"invalid AdjFactor for {c} on {b_day.isoformat()}: {factor!r}"
                )
            product *= factor
        if not product.is_finite() or product <= 0:
            raise ValueError(f"invalid cumulative AdjFactor scale for {c}: {product!r}")
        return product

    @property
    def minute_window(self) -> EvaluationWindow:
        return self._minute_window

    @property
    def minute_dataset_digest(self) -> str:
        return self._minute_window.dataset_digest

    def _validate_bound_minute_window(
        self, minute_window: EvaluationWindow
    ) -> tuple[EvaluationWindow, dict[date, int], frozenset[str]]:
        """全体評価窓の全フィールド自己整合と凍結在庫との横断完全性を検証する。

        開始日はハードコードしない (窓選択は ruling_reference 付き裁定) 代わりに、
        union_codes 全銘柄一致と全PiTロール網羅を強制し、区画スライス窓・
        部分銘柄窓を初期化時点で拒否する。先頭/最終ロール内部の数日
        トリミングは構造上区別不能のため、非先頭区画での
        require_full_rvol_warmup=True と EIN-4 の digest 完全一致で塞ぐ契約。
        """
        if not isinstance(minute_window, EvaluationWindow):
            raise ValueError("minute_window must be an EvaluationWindow")
        if (
            not isinstance(minute_window.ruling_reference, str)
            or not minute_window.ruling_reference.strip()
        ):
            raise ValueError(
                "minute_window.ruling_reference must be a non-empty string"
            )
        if (
            not isinstance(minute_window.dataset_digest, str)
            or not _SHA256_RE.match(minute_window.dataset_digest)
        ):
            raise ValueError(
                "minute_window.dataset_digest must be a 64-char lowercase hex sha256"
            )
        if not isinstance(minute_window.codes, tuple):
            raise ValueError("minute_window.codes must be a tuple")
        window_codes = _validate_unique_codes5(
            minute_window.codes, "minute_window.codes"
        )
        if not window_codes:
            raise ValueError("minute_window.codes must be non-empty")
        union_code_set = frozenset(self._union_codes)
        window_code_set = frozenset(window_codes)
        if window_code_set != union_code_set:
            raise ValueError(
                "minute_window.codes must match pit_universe union_codes exactly "
                f"(missing={sorted(union_code_set - window_code_set)}, "
                f"extra={sorted(window_code_set - union_code_set)})"
            )
        if not isinstance(minute_window.days, tuple):
            raise ValueError("minute_window.days must be a tuple")
        if not minute_window.days:
            raise ValueError("minute_window.days must be non-empty")
        for what, val in (("start", minute_window.start), ("end", minute_window.end)):
            if isinstance(val, datetime) or not isinstance(val, date):
                raise ValueError(f"minute_window.{what} must be a date")
        prev_d: date | None = None
        day_index: dict[date, int] = {}
        for idx, w_day in enumerate(minute_window.days):
            if isinstance(w_day, datetime) or not isinstance(w_day, date):
                raise ValueError(f"invalid date in minute_window.days: {w_day!r}")
            if w_day not in self._trading_day_index:
                raise ValueError(
                    f"minute_window contains non-trading day {w_day.isoformat()}"
                )
            if prev_d is not None and w_day <= prev_d:
                raise ValueError("minute_window.days must be strictly ascending")
            prev_d = w_day
            day_index[w_day] = idx
        if (
            minute_window.start != minute_window.days[0]
            or minute_window.end != minute_window.days[-1]
        ):
            raise ValueError(
                "minute_window.start/end must match minute_window.days[0]/days[-1]"
            )
        start_idx = self._trading_day_index[minute_window.days[0]]
        end_idx = self._trading_day_index[minute_window.days[-1]]
        if minute_window.days != self._trading_days[start_idx : end_idx + 1]:
            raise ValueError(
                "minute_window.days does not match contiguous calendar trading days"
            )
        expected_pairs = len(window_codes) * len(minute_window.days)
        if (
            isinstance(minute_window.pair_count, bool)
            or not isinstance(minute_window.pair_count, int)
            or minute_window.pair_count != expected_pairs
        ):
            raise ValueError(
                "minute_window.pair_count must equal len(codes) * len(days) "
                f"({expected_pairs}), got {minute_window.pair_count!r}"
            )
        if (
            isinstance(minute_window.zero_bar_days, bool)
            or not isinstance(minute_window.zero_bar_days, int)
            or not 0 <= minute_window.zero_bar_days <= expected_pairs
        ):
            raise ValueError(
                f"minute_window.zero_bar_days must be an int in 0..{expected_pairs}, "
                f"got {minute_window.zero_bar_days!r}"
            )
        if not self._rolls:
            raise ValueError("pit_universe rolls must be non-empty")
        for roll_idx, roll in enumerate(self._rolls):
            next_roll_date = (
                self._rolls[roll_idx + 1].roll_date
                if roll_idx + 1 < len(self._rolls)
                else None
            )
            if not any(
                roll.roll_date <= w_day
                and (next_roll_date is None or w_day < next_roll_date)
                for w_day in minute_window.days
            ):
                raise ValueError(
                    f"minute_window ({minute_window.start.isoformat()}.."
                    f"{minute_window.end.isoformat()}) does not cover PiT roll "
                    f"{roll.roll_date.isoformat()}; partition-sliced "
                    "EvaluationWindow is forbidden"
                )
        return minute_window, day_index, window_code_set

    def _require_day_in_minute_window(self, evaluation_day: date) -> int:
        day_idx = self._minute_window_day_index.get(evaluation_day)
        if day_idx is None:
            raise ValueError(
                f"evaluation_day {evaluation_day.isoformat()} is outside minute_window"
            )
        return day_idx

    @staticmethod
    def _validate_loaded_minute_bars(
        bars: object, *, code: str, expected_day: date
    ) -> tuple[MinuteBar, ...]:
        if isinstance(bars, (str, bytes)) or not isinstance(bars, Sequence):
            raise ValueError(
                f"load_evaluation_day must return a sequence of MinuteBar for {code}"
            )
        out = tuple(bars)
        for bar in out:
            if not isinstance(bar, MinuteBar):
                raise ValueError(f"expected MinuteBar for {code}, got {bar!r}")
            bar_dt = bar.ts.astimezone(_JST) if bar.ts.tzinfo is not None else bar.ts
            if bar_dt.date() != expected_day:
                raise ValueError(
                    f"MinuteBar date mismatch for {code}: "
                    f"{bar_dt.date().isoformat()} != {expected_day.isoformat()}"
                )
        return out

    # ------------------------------------------------------------------
    # NATR14表 (SP-18 S3): 15営業日遡り・過去日AdjFactor明示供給・当日係数不参照
    # ------------------------------------------------------------------
    def build_natr_table(
        self,
        *,
        evaluation_day: date | str,
        codes: Sequence[str],
    ) -> tuple[
        dict[str, Decimal | None],
        tuple[date, ...],
        dict[str, CausalTimestamp],
    ]:
        """営業日 d の寄付き前に確定する銘柄別 NATR14 表を組み立てる。

        履歴は load_daily_history_before (d より前の直近 ATR_PERIOD + 1 営業日、
        生値のみ) 経由だけで読み、カレンダー先頭不足の ValueError はそのまま
        伝播させる (日全体を止める fail-closed)。過去日の AdjFactor は日ごとに
        _project_daily_adj_factor_map から1回だけ取得して DailyBar.adj_factor へ
        明示的に入れ、バー実在の (code, day) で係数が射影に無ければ ValueError
        とする。当日係数を含む累積スケール算出器は使わない。
        約定なし等でバーが無い日はその銘柄の列から欠落させ、TR 不足なら None。
        戻り値は ({code: NATR14 | None} (引数順), past_days, {code: PREOPEN(d)})。
        """
        d = _as_strict_date(evaluation_day, "evaluation_day")
        if d not in self._trading_day_index:
            raise ValueError(
                f"evaluation_day {d.isoformat()} is not a trading day (HolDiv='1')"
            )
        self._require_day_in_minute_window(d)
        ordered = _validate_unique_codes5(codes, "codes")
        if not ordered:
            raise ValueError("codes must be non-empty")
        missing_from_window = [
            c for c in ordered if c not in self._minute_window_code_set
        ]
        if missing_from_window:
            raise ValueError(
                f"minute_window.codes missing NATR codes: {missing_from_window}"
            )

        history = self.load_daily_history_before(
            evaluation_day=d,
            lookback_days=ATR_PERIOD + 1,
            codes=ordered,
            require_ohlc=True,
        )
        past_days = tuple(day for day, _ in history)
        for day in past_days:
            if not (day < d):
                # 多重防御: ローダが d 以降を返す退行を表の組み立て前に止める。
                raise ValueError(
                    f"NATR history day must be strictly before evaluation_day: "
                    f"{day.isoformat()} >= {d.isoformat()}"
                )

        bars_by_code: dict[str, list[NatrDailyBar]] = {c: [] for c in ordered}
        for day, day_bars in history:
            # 過去日 day の (Date, Code, AdjFactor) 射影を日ごとに1回だけ取る。
            adj_map = self._project_daily_adj_factor_map(day, extra_codes=ordered)
            for code in ordered:
                bar = day_bars.get(code)
                if bar is None:
                    # 約定なし・行不在の日はその銘柄の列から単に欠落させる。
                    continue
                if bar.high is None or bar.low is None:
                    raise ValueError(
                        f"OHLC required for NATR history: {code} on {day.isoformat()}"
                    )
                adj = adj_map.get(code)
                if adj is None:
                    raise ValueError(
                        f"missing AdjFactor for {code} on {day.isoformat()} in NATR "
                        f"history (daily bar present; default 1 is forbidden)"
                    )
                bars_by_code[code].append(
                    NatrDailyBar(
                        day=day,
                        high=bar.high,
                        low=bar.low,
                        close=bar.close,
                        adj_factor=adj,
                    )
                )

        natr_table: dict[str, Decimal | None] = {
            code: natr14(bars_by_code[code], trade_date=d) for code in ordered
        }
        preopen_ts = CausalTimestamp.preopen(d)
        natr_available_at = {code: preopen_ts for code in ordered}
        return natr_table, past_days, natr_available_at

    def compute_rvol_for_new_codes(
        self,
        *,
        evaluation_day: date | str,
        new_codes: Sequence[str],
        tradable_adj_factors: Mapping[str, Decimal],
        untradable_adj_absent_codes: Sequence[str],
        minute_cache_dir: Path | str,
        range_minutes: int,
        lookback_days: int,
        explicit_past_days: Sequence[date | str] | None = None,
        require_full_rvol_warmup: bool = False,
    ) -> tuple[
        dict[str, Decimal | None],
        dict[str, CausalTimestamp],
        tuple[date, ...],
    ]:
        """45枠・当日Adj確定後にのみ実行されるRVOL算出器。

        untradable_adj_absent_codes 銘柄は当日分足も過去分足も読まず RVOL None (キー実在) とする。
        """
        if isinstance(range_minutes, bool) or not isinstance(range_minutes, int) or range_minutes <= 0:
            raise ValueError("range_minutes must be a positive int")
        if isinstance(lookback_days, bool) or not isinstance(lookback_days, int) or lookback_days <= 0:
            raise ValueError("lookback_days must be a positive int")

        if not isinstance(require_full_rvol_warmup, bool):
            raise ValueError("require_full_rvol_warmup must be a bool")
        d = _as_strict_date(evaluation_day, "evaluation_day")
        window_day_idx = self._require_day_in_minute_window(d)
        ordered_new = _validate_unique_codes5(new_codes, "new_codes")
        verify_new_codes_adj_partition(
            ordered_new, tradable_adj_factors, untradable_adj_absent_codes
        )
        # untradable銘柄も分足を読まないだけで凍結窓の網羅対象である。
        missing_from_window = [
            c for c in ordered_new if c not in self._minute_window_code_set
        ]
        if missing_from_window:
            raise ValueError(
                f"minute_window.codes missing new codes: {missing_from_window}"
            )
        untradable_set = frozenset(untradable_adj_absent_codes)

        # 区画引数を持たず固定バインド済み全体窓から d より前の直近連続 L 営業日を取る。
        prior_days = self._minute_window.days[:window_day_idx]
        if explicit_past_days is not None:
            past_days = validate_strict_past_days(
                d, explicit_past_days, lookback_days=lookback_days
            )
            # 明示指定でも直近連続 L 営業日との完全一致だけを許す
            # (0バー日を飛ばして L+1 日前で補充する経路を遮断)。
            if len(prior_days) < lookback_days or past_days != prior_days[
                -lookback_days:
            ]:
                raise ValueError(
                    "explicit_past_days must equal the contiguous "
                    f"{lookback_days} trading days immediately before "
                    f"{d.isoformat()}"
                )
            has_full_lookback = True
        else:
            if len(prior_days) < lookback_days:
                if require_full_rvol_warmup:
                    raise ValueError(
                        f"RVOL warmup shortfall on {d.isoformat()}: "
                        f"need {lookback_days} prior window trading days, "
                        f"got {len(prior_days)}"
                    )
                past_days = ()
                has_full_lookback = False
            else:
                past_days = validate_strict_past_days(
                    d,
                    prior_days[-lookback_days:],
                    lookback_days=lookback_days,
                )
                has_full_lookback = True

        rvol_map: dict[str, Decimal | None] = {}
        rvol_available_at: dict[str, CausalTimestamp] = {}
        morning_cutoff_ts = CausalTimestamp.intraday(d, MORNING_CLOSE)

        for code in ordered_new:
            if code in untradable_set:
                # 当日AdjFactor欠落のため当日株数スケールが定義不能かつ取引不能確定済み。
                # 当日分足0本検証はEIN-3責務のため本モジュールでは当該銘柄の分足を読まない。
                rvol_map[code] = None
                rvol_available_at[code] = morning_cutoff_ts
                continue

            today_raw = load_evaluation_day(self._minute_window, minute_cache_dir, code, d)
            today_bars = self._validate_loaded_minute_bars(
                today_raw, code=code, expected_day=d
            )
            opening = extract_opening_window(today_bars, range_minutes)
            if opening is None:
                rvol_available_at[code] = morning_cutoff_ts
                cropped_today_bars: tuple[MinuteBar, ...] = ()
            else:
                end_ts = CausalTimestamp.from_datetime(opening.t_end)
                if end_ts.trading_day != d:
                    raise ValueError(
                        f"opening window t_end date mismatch for {code}: {opening.t_end}"
                    )
                rvol_available_at[code] = end_ts
                # t_end 以降の当日バーが下流計算に触れないようレンジ窓終端未満で切り詰める。
                cropped_today_bars = tuple(
                    b for b in today_bars if b.ts < opening.t_end
                )

            if not has_full_lookback:
                rvol_map[code] = None
                continue

            # min_days == lookback_days 充足時は当日窓不成立でも過去累積Adjと過去分足の整合を検証する。
            explicit_scales: list[Decimal] = [
                self.compute_cumulative_adj_scale(
                    code, past_day=p_day, evaluation_day=d
                )
                for p_day in past_days
            ]
            if any(
                not isinstance(s, Decimal) or not s.is_finite() or s <= 0
                for s in explicit_scales
            ):
                raise ValueError(f"non-explicit RVOL scale generated for {code}")

            past_bars_per_day: list[tuple[MinuteBar, ...]] = []
            for p_day in past_days:
                # 0バー日は空タプルのまま1日として算入し、L+1日前へ遡らない。
                raw_past = load_evaluation_day(
                    self._minute_window, minute_cache_dir, code, p_day
                )
                past_bars_per_day.append(
                    self._validate_loaded_minute_bars(
                        raw_past, code=code, expected_day=p_day
                    )
                )

            if opening is None:
                rvol_map[code] = None
            else:
                rvol_map[code] = compute_rvol(
                    cropped_today_bars,
                    past_bars_per_day,
                    range_minutes,
                    past_volume_scales=explicit_scales,
                )

        return rvol_map, rvol_available_at, past_days

    # ------------------------------------------------------------------
    # CAND1 売買代金入力 (SP-19 N3): 当日 + 直前連続 L_RVOL 窓営業日の TurnoverBar
    # ------------------------------------------------------------------
    def _load_cand1_turnover_day(
        self, minute_cache_dir: Path | str, code: str, day: date
    ) -> tuple[TurnoverBar, ...]:
        """(code, day) の TurnoverBar 列を、検証済み MinuteBar との OHLCV 一致付きで返す。"""
        verified_raw = load_evaluation_day(
            self._minute_window, minute_cache_dir, code, day
        )
        verified = self._validate_loaded_minute_bars(
            verified_raw, code=code, expected_day=day
        )
        path = day_file_path(Path(minute_cache_dir), code, day)
        converted: list[TurnoverBar] = []
        with gzip.open(path, "rt", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                record = json.loads(line)
                if not isinstance(record, dict) or record.get("code") != code:
                    raise ValueError(
                        f"turnover record does not match {code}/{day.isoformat()}: "
                        f"{record!r}"
                    )
                # Va 欠損・null・不正はここで ValueError (銘柄・日を飛ばさず全体停止)。
                converted.append(turnover_bar_from_record(record))
        converted.sort(key=lambda b: b.ts)
        verified_sorted = sorted(verified, key=lambda b: b.ts)
        if len(converted) != len(verified_sorted):
            raise ValueError(
                f"OHLCV mismatch for {code} on {day.isoformat()}: turnover bars "
                f"{len(converted)} != verified bars {len(verified_sorted)}"
            )
        for t_bar, v_bar in zip(converted, verified_sorted):
            v_ts = v_bar.ts.astimezone(_JST) if v_bar.ts.tzinfo is not None else None
            tb = t_bar.bar
            if (
                v_ts is None
                or tb.ts.astimezone(_JST) != v_ts
                or tb.open != v_bar.open
                or tb.high != v_bar.high
                or tb.low != v_bar.low
                or tb.close != v_bar.close
                or tb.volume != v_bar.volume
            ):
                raise ValueError(
                    f"OHLCV mismatch for {code} on {day.isoformat()} at "
                    f"{tb.ts.isoformat()}: turnover-side bar {tb!r} != "
                    f"verified bar {v_bar!r}"
                )
        return tuple(converted)

    def build_cand1_turnover_inputs(
        self,
        *,
        evaluation_day: date | str,
        new_codes: Sequence[str],
        tradable_codes: Sequence[str],
        minute_cache_dir: Path | str,
    ) -> dict[str, Cand1TurnoverDayInput]:
        """CAND1 用の当日・過去 L_RVOL 窓営業日 TurnoverBar を封印入力として返す。

        検証は全てファイルアクセスより前に行う。untradable 銘柄 (new_codes のうち
        tradable_codes に無いもの) は一切読まない。過去日は d 直前の連続 L_RVOL
        窓営業日 (窓先頭で不足なら窓内の前日群のみ、例外にしない)。
        戻り値は {code: Cand1TurnoverDayInput} (tradable_codes の引数順)。
        """
        d = _as_strict_date(evaluation_day, "evaluation_day")
        window_day_idx = self._require_day_in_minute_window(d)
        ordered_new = _validate_unique_codes5(new_codes, "new_codes")
        if not ordered_new:
            raise ValueError("new_codes must be non-empty")
        ordered_tradable = _validate_unique_codes5(tradable_codes, "tradable_codes")
        new_set = frozenset(ordered_new)
        not_in_new = [c for c in ordered_tradable if c not in new_set]
        if not_in_new:
            raise ValueError(f"tradable_codes must be a subset of new_codes: {not_in_new}")
        missing_from_window = [
            c for c in ordered_new if c not in self._minute_window_code_set
        ]
        if missing_from_window:
            raise ValueError(
                f"minute_window.codes missing new codes: {missing_from_window}"
            )

        # 窓先頭では窓開始前へ遡らない (L+1 日前での補充もしない)。
        start = max(0, window_day_idx - L_RVOL)
        past_days = tuple(self._minute_window.days[start:window_day_idx])
        for p_day in past_days:
            if not (p_day < d):
                raise ValueError(
                    f"CAND1 past day must be strictly before evaluation_day: "
                    f"{p_day.isoformat()} >= {d.isoformat()}"
                )

        digest = self._minute_window.dataset_digest
        out: dict[str, Cand1TurnoverDayInput] = {}
        for code in ordered_tradable:
            today_bars = self._load_cand1_turnover_day(minute_cache_dir, code, d)
            past_map: dict[date, tuple[TurnoverBar, ...]] = {}
            for p_day in past_days:
                # 0バー日は空タプルのまま1日として算入する。
                past_map[p_day] = self._load_cand1_turnover_day(
                    minute_cache_dir, code, p_day
                )
            out[code] = Cand1TurnoverDayInput(
                evaluation_day=d,
                code=code,
                today_bars=today_bars,
                past_days=past_map,
                past_day_dates=past_days,
                minute_dataset_digest=digest,
                _seal=_OFFICIAL_BUILDER_SEAL,
            )
        return out

    # ------------------------------------------------------------------
    # 単一評価日ビルド入口
    # ------------------------------------------------------------------
    def build_day(
        self,
        evaluation_day: date | str,
        *,
        minute_cache_dir: Path | str,
        pmax: Decimal,
        range_minutes: int,
        rvol_lookback_days: int,
        rvol_min_days: int | None = None,
        carryover_codes: Sequence[str] = (),
        require_full_rvol_warmup: bool = False,
    ) -> Ein2EvaluationDayInputs:
        """営業日 d の評価入力一式を因果順序に従って構築する。

        非先頭区画 (IS-Validation / Locked OOS) の呼び出し側は
        require_full_rvol_warmup=True を指定し、ウォームアップ欠損0日を
        fail-closed で強制すること (全体窓先頭L日の正当な None と区別)。
        """
        if isinstance(pmax, bool) or not isinstance(pmax, Decimal):
            raise ValueError(f"pmax must be Decimal, got {pmax!r}")
        if not pmax.is_finite() or pmax <= 0:
            raise ValueError(f"pmax must be finite and > 0, got {pmax!r}")
        if isinstance(rvol_lookback_days, bool) or not isinstance(rvol_lookback_days, int) or rvol_lookback_days <= 0:
            raise ValueError("rvol_lookback_days must be a positive int")
        if rvol_min_days is not None:
            if isinstance(rvol_min_days, bool) or not isinstance(rvol_min_days, int):
                raise ValueError("rvol_min_days must be an int when specified")
            if rvol_min_days != rvol_lookback_days:
                raise ValueError(
                    f"RVOL requires min_days == lookback_days "
                    f"({rvol_min_days} != {rvol_lookback_days})"
                )

        if not isinstance(require_full_rvol_warmup, bool):
            raise ValueError("require_full_rvol_warmup must be a bool")
        d = _as_strict_date(evaluation_day, "evaluation_day")
        if d not in self._trading_day_index:
            raise ValueError(
                f"evaluation_day {d.isoformat()} is not a trading day (HolDiv='1')"
            )
        window_day_idx = self._require_day_in_minute_window(d)
        if require_full_rvol_warmup and window_day_idx < rvol_lookback_days:
            raise ValueError(
                f"RVOL warmup shortfall on {d.isoformat()}: "
                f"need {rvol_lookback_days} prior window trading days, "
                f"got {window_day_idx}"
            )
        carryover = _validate_unique_codes5(carryover_codes, "carryover_codes")

        # Phase 1: Date <= d-1 / asof < d の事前確定情報のみで45枠までを確定する。
        active_roll = select_pit_roll_for_day(self._rolls, d)
        ranked_codes = active_roll.selected_codes
        prev_day, prev_closes = self.load_prev_closes_for_day(
            d, extra_codes=carryover
        )
        subuniverse = select_preopen_subuniverse(
            ranked_codes,
            prev_closes,
            pmax,
            carryover_codes=carryover,
        )
        # 非持ち越しは当月asofマスタ完全性を強制し、持ち越しだけは
        # 直近の旧マスタ値で補う (当日日足はまだ一切見ない。正当か異常かは
        # Phase 2 の当日AdjFactor直和で切り分ける)。
        (
            sector_map,
            topix500,
            carryover_master_fallback_asof,
        ) = self._load_master_maps_with_carryover_fallback(
            active_roll.asof,
            evaluation_day=d,
            ranked_codes=ranked_codes,
            carryover_codes=carryover,
        )
        missing_registered = [
            c for c in subuniverse.registered if c not in self._minute_window_code_set
        ]
        if missing_registered:
            raise ValueError(
                f"minute_window.codes missing registered codes: {missing_registered}"
            )

        # Phase 2: 45枠確定後に初めて当日 (Date, Code, AdjFactor) 列射影を参照する。
        # 直和の対象は持ち越し(close_only)を含む45枠全体で、持ち越しの
        # 当日分割係数欠落・異常欠落検査スキップを許さない。
        adj_factors, untradable_codes = self.resolve_new_code_adj_factors(
            evaluation_day=d,
            prev_trading_day=prev_day,
            new_codes=subuniverse.registered,
        )
        # EIN-1確定規則との整合: 旧マスタで補った持ち越しが通るのは、
        # 当日AdjFactor欠落が単調末尾不在の遷移日として untradable に
        # なった場合だけ (非単調な欠落は上の直和解決が既に止めている)。
        # 当日行が実在するのに当月マスタに無いのは在庫の異常であり、
        # 旧値で黙って取引させず全体停止する。
        for code, old_asof in carryover_master_fallback_asof.items():
            if code not in untradable_codes:
                raise ValueError(
                    f"anomalous master absence for carryover {code} on "
                    f"{d.isoformat()}: absent from master_"
                    f"{active_roll.asof.isoformat()}.json (fallback "
                    f"{old_asof.isoformat()}) but present in today's "
                    f"AdjFactor projection"
                )

        # CCA-1 S2 (裁定 D2): ExRT も45枠確定後に初めて (Date, Code, ExRT)
        # 列射影で参照する (Phase 1 の選抜は ExRT を一切見ない)。被覆は
        # adj_factors と同一の registered − untradable で、untradable
        # 以外の行不在は異常として全体を止める。
        ex_rt_projected = self._project_daily_ex_rt_map(
            d, extra_codes=subuniverse.registered
        )
        untradable_set = frozenset(untradable_codes)
        ex_rt: dict[str, int | None] = {}
        for code in subuniverse.registered:
            if code in untradable_set:
                continue
            if code not in ex_rt_projected:
                raise ValueError(
                    f"missing daily row for ExRT of {code} on "
                    f"{d.isoformat()} (not an untradable suffix-absent code)"
                )
            ex_rt[code] = ex_rt_projected[code]

        # Phase 3: 45枠・Adj確定後に初めて凍結EvaluationWindow経由で分足を参照しRVOLを算出する。
        # RVOLは新規枠のみが対象のため、枠全体の直和から新規分だけを渡す。
        new_set = frozenset(subuniverse.new_codes)
        rvol_map, rvol_available_at, rvol_past_days = self.compute_rvol_for_new_codes(
            evaluation_day=d,
            new_codes=subuniverse.new_codes,
            tradable_adj_factors={
                c: v for c, v in adj_factors.items() if c in new_set
            },
            untradable_adj_absent_codes=tuple(
                c for c in untradable_codes if c in new_set
            ),
            minute_cache_dir=minute_cache_dir,
            range_minutes=range_minutes,
            lookback_days=rvol_lookback_days,
            require_full_rvol_warmup=require_full_rvol_warmup,
        )

        group_rvol_available_at = (
            max(rvol_available_at.values())
            if rvol_available_at
            else CausalTimestamp.intraday(d, MORNING_CLOSE)
        )
        available_at = {
            "prev_closes": CausalTimestamp.post_close(prev_day),
            "master": CausalTimestamp.post_close(active_roll.asof),
            "ranked": CausalTimestamp.post_close(active_roll.asof),
            # MINOR-N2: subuniverse は ranked (asof) と prev_closes (prev_day)
            # の双方に依存するため、遅い方を available_at とする。
            "subuniverse": CausalTimestamp.post_close(
                max(prev_day, active_roll.asof)
            ),
            "adj_factors": CausalTimestamp.preopen(d),
            "ex_rt": CausalTimestamp.preopen(d),
            "untradable_adj_absent_codes": CausalTimestamp.preopen(d),
            "rvol": group_rvol_available_at,
        }

        return Ein2EvaluationDayInputs(
            evaluation_day=d,
            prev_trading_day=prev_day,
            roll_date=active_roll.roll_date,
            asof_date=active_roll.asof,
            ranked_codes=ranked_codes,
            prev_closes=prev_closes,
            sector_map=sector_map,
            topix500=topix500,
            subuniverse=subuniverse,
            adj_factors=adj_factors,
            ex_rt=ex_rt,
            untradable_adj_absent_codes=untradable_codes,
            rvol=rvol_map,
            rvol_lookback_days=rvol_lookback_days,
            rvol_past_days=rvol_past_days,
            range_minutes=range_minutes,
            available_at=available_at,
            rvol_available_at=rvol_available_at,
            minute_dataset_digest=self._minute_window.dataset_digest,
            aux_dataset_digest=self._aux_dataset_digest,
            rolls_digest=self._rolls_digest,
            carryover_master_fallback_asof=carryover_master_fallback_asof,
            _seal=_OFFICIAL_BUILDER_SEAL,
        )


def build_evaluation_day_inputs(
    root: Path | str,
    aux_manifest: Mapping[str, Any],
    evaluation_day: date | str,
    *,
    minute_window: EvaluationWindow,
    minute_cache_dir: Path | str,
    pmax: Decimal,
    range_minutes: int,
    rvol_lookback_days: int,
    rvol_min_days: int | None = None,
    carryover_codes: Sequence[str] = (),
    require_full_rvol_warmup: bool = False,
) -> Ein2EvaluationDayInputs:
    """単発呼び出し用ラッパー (複数日ループ時は Ein2EvaluationInputBuilder を使い回すこと)。"""
    builder = Ein2EvaluationInputBuilder(root, aux_manifest, minute_window=minute_window)
    return builder.build_day(
        evaluation_day,
        minute_cache_dir=minute_cache_dir,
        pmax=pmax,
        range_minutes=range_minutes,
        rvol_lookback_days=rvol_lookback_days,
        rvol_min_days=rvol_min_days,
        carryover_codes=carryover_codes,
        require_full_rvol_warmup=require_full_rvol_warmup,
    )
