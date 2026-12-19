"""RG-2: 前日確定 NATR14 下限フィルター派生候補 (ORB-NATR14-E0/E4).

確定仕様 (2026-12-08 レジーム調査・agy Carbon High 判定, PLAN RG-2):
  - 取引当日 d の寄付き前に、前営業日 d-1 までの確定日足のみから
    NATR14 = ATR14 / Close_{d-1} を算出し、NATR14 >= THETA_ATR の銘柄のみ許可。
  - ATR期間 14 は実証準拠の定数 (探索禁止)。ATR は直近14本の True Range の
    単純平均 (決定的・テスト可能) とする。
  - 閾値 THETA_ATR は事前固定の単一水準 0.010 (1.0%)。グリッド探索は禁止。
    Stage2 では ±20% (0.008 / 0.012) を感度としてのみ使う (中心の差し替えは
    trial_ledger への candidate_eval 強制計上の対象)。
  - 当日 d の価格・未確定の分割調整係数は一切参照しない: 入力は生値日足のみで、
    trade_date 以降の日足は計算から物理的に除外する (毒入れ不変をテストで保証)。
  - データ不足 (TR が14本未満) は None を返し、許可判定は fail-closed で不許可。
  - 制限値幅の残余値幅ガード (EV-2) とは別モジュール (本モジュールは値幅を扱わない)。

パラメータ規約: 派生候補の自由パラメータは range_minutes / stop_fraction /
theta_atr の3個とし、volume_multiplier はベースライン既定 1.5 を定数固定する
(自由パラメータから外す)。識別子 (exit_variant) 込みで候補あたり4個以内を厳守。
ベースライン ORB 台帳 (preregistry.py / candidate_registry.json) は無変更で、
派生候補は natr_candidate_registry.json に分離凍結する。DSR 予定計上は
E0/E4 各1試行 = 合計2試行 (実行時に trial_ledger へ candidate_eval で記録する。
本モジュール自体は台帳へ書かない)。

SP-18 S2 (登録仕様 -> 実行パラメータの結び付け):
  NatrCandidateSpec.orb_params() / theta() と binding_for() は、凍結済みの
  登録仕様から OrbParams と θ を「導出する」だけの純粋関数である。導出前に
  当該 spec を validate_registry と同等の検証に通し、通らない spec からは
  何も導かない (fail-closed)。θ は将来 EngineConfig.natr_theta へ渡すための
  導出であり、replay への配線は S4 以降で行う (本ステップでは replay を
  変更しない)。rule_spec / rule_spec_hash は一切変えない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from .strategy_orb import OrbParams
from .trial_ledger import compute_rule_spec_hash

ATR_PERIOD = 14
THETA_ATR = Decimal("0.010")
FIXED_VOLUME_MULTIPLIER = Decimal("1.5")
EXIT_VARIANTS = ("E0", "E4")
MAX_PARAMS_INCLUDING_IDENTIFIER = 4
DERIVED_FAMILY = "ORB-NATR14"


def _dec(value, name: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, Decimal):
        raise ValueError(f"{name} must be Decimal: {value!r}")
    if not value.is_finite():
        raise ValueError(f"{name} must be finite: {value!r}")
    return value


@dataclass(frozen=True)
class DailyBar:
    """生値日足 (調整済み系列は型として受け付けない)。

    adj_factor はその営業日に発生したコーポレートアクション係数
    (J-Quants AdjFactor。通常日は1)。R-1追補2 のブリッジ専用で、
    当日 (trade_date) の係数は参照しない (prior バー列内でのみ使う)。
    """
    day: date
    high: Decimal
    low: Decimal
    close: Decimal
    adj_factor: Decimal = Decimal("1")

    def __post_init__(self) -> None:
        if isinstance(self.day, datetime) or not isinstance(self.day, date):
            raise ValueError("day must be a date (not datetime)")
        for name in ("high", "low", "close"):
            _dec(getattr(self, name), name)
        if self.low <= 0 or self.high < self.low:
            raise ValueError("daily bar requires 0 < low <= high")
        if not (self.low <= self.close <= self.high):
            raise ValueError("close must be within [low, high]")
        _dec(self.adj_factor, "adj_factor")
        if self.adj_factor <= 0:
            raise ValueError("adj_factor must be positive")


def _prior_bars(bars, trade_date: date) -> list[DailyBar]:
    if isinstance(trade_date, datetime) or not isinstance(trade_date, date):
        raise ValueError("trade_date must be a date (not datetime)")
    seen: set[date] = set()
    out: list[DailyBar] = []
    for b in bars:
        if not isinstance(b, DailyBar):
            raise ValueError(f"bars must contain DailyBar only: {type(b).__name__}")
        if b.day in seen:
            raise ValueError(f"duplicate daily bar date: {b.day}")
        seen.add(b.day)
        if b.day < trade_date:  # 当日以降は物理的に除外 (先読み防止の核心)
            out.append(b)
    out.sort(key=lambda b: b.day)
    return out


def true_ranges(bars: list[DailyBar]) -> list[Decimal]:
    """連続する日足列の True Range 列 (先頭バーは prev close が無いため除外)。"""
    out: list[Decimal] = []
    for prev, cur in zip(bars, bars[1:]):
        out.append(max(cur.high - cur.low,
                       abs(cur.high - prev.close),
                       abs(cur.low - prev.close)))
    return out


def _bridge_prior(prior: list[DailyBar]) -> list[DailyBar]:
    """prior バー列を最終 prior バー時点の価格スケールへ揃える (R-1追補2)。

    各バー i の scale は corporate_action.bridge_daily_rows と同一規約:
    バー i+1 〜最終バーの adj_factor の積。価格は ×scale。全て1なら不変。
    """
    out: list[DailyBar] = []
    suffix = Decimal("1")
    scales = [Decimal("1")] * len(prior)
    for i in range(len(prior) - 1, -1, -1):
        scales[i] = suffix
        suffix *= prior[i].adj_factor
    for b, scale in zip(prior, scales):
        if scale == 1:
            out.append(b)
        else:
            out.append(DailyBar(day=b.day, high=b.high * scale,
                                low=b.low * scale, close=b.close * scale,
                                adj_factor=Decimal("1")))
    return out


def natr14(bars, trade_date: date) -> Decimal | None:
    """trade_date 前日までの確定日足だけから NATR14 を返す。不足時は None。

    分割・併合を跨ぐ場合は prior 内の adj_factor で価格スケールを最終
    prior バーへ揃えてから TR を計算する (R-1追補2)。trade_date 当日
    以降のバーと係数は一切参照しない。
    """
    prior = _bridge_prior(_prior_bars(bars, trade_date))
    trs = true_ranges(prior)
    if len(trs) < ATR_PERIOD:
        return None
    atr = sum(trs[-ATR_PERIOD:], Decimal("0")) / Decimal(ATR_PERIOD)
    return atr / prior[-1].close


def allows_entry(bars, trade_date: date, theta: Decimal = THETA_ATR) -> bool:
    """NATR14 >= theta のときのみ許可。算出不能は fail-closed で不許可。"""
    _dec(theta, "theta")
    if theta <= 0:
        raise ValueError("theta must be positive")
    value = natr14(bars, trade_date)
    return value is not None and value >= theta


def sensitivity_thetas(theta: Decimal = THETA_ATR) -> tuple[Decimal, Decimal]:
    """Stage2 ±20% 感度水準 (中心の差し替えではなく感度専用)。"""
    _dec(theta, "theta")
    return theta * Decimal("0.8"), theta * Decimal("1.2")


# ---------------------------------------------------------- 派生候補の事前登録

@dataclass(frozen=True)
class NatrCandidateSpec:
    candidate_id: str
    entry_system: str
    exit_variant: str
    continuous_params: tuple[tuple[str, str], ...]
    fixed_constants: tuple[tuple[str, str], ...]
    dsr_counted: bool = True

    @property
    def param_count_including_identifier(self) -> int:
        return len(self.continuous_params) + 1

    def rule_spec(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "entry_system": self.entry_system,
            "exit_variant": self.exit_variant,
            "continuous_params": dict(self.continuous_params),
            "fixed_constants": dict(self.fixed_constants),
            "atr_period": ATR_PERIOD,
        }

    def rule_spec_hash(self) -> str:
        return compute_rule_spec_hash(self.rule_spec())

    def orb_params(self) -> OrbParams:
        """検証済み登録仕様から OrbParams を導く (SP-18 S2)。

        range_minutes / stop_fraction は continuous_params から、
        volume_multiplier は fixed_constants の固定値から取る
        (preregistry.CandidateSpec.orb_params の前例どおり)。
        検証を通らない spec は ValueError (fail-closed)。
        """
        _validate_spec(self)
        params = dict(self.continuous_params)
        raw_range = params.get("range_minutes")
        if not isinstance(raw_range, str):
            raise ValueError(
                f"range_minutes missing or not str: {self.candidate_id}")
        try:
            range_minutes = int(raw_range)
        except ValueError as exc:
            raise ValueError(
                f"range_minutes must be an integer string: {raw_range!r}"
            ) from exc
        return OrbParams(
            range_minutes=range_minutes,
            volume_multiplier=_param_decimal(
                dict(self.fixed_constants), "volume_multiplier",
                self.candidate_id),
            stop_fraction=_param_decimal(params, "stop_fraction",
                                         self.candidate_id),
        )

    def theta(self) -> Decimal:
        """検証済み登録仕様から θ (theta_atr) を Decimal で導く (SP-18 S2)。

        将来 EngineConfig.natr_theta へ渡すための導出 (replay 配線は S4 以降)。
        欠落・不正・事前固定水準からの逸脱は ValueError (fail-closed)。
        """
        _validate_spec(self)
        return _param_decimal(dict(self.continuous_params), "theta_atr",
                              self.candidate_id)

    def as_dict(self) -> dict:
        return {
            **self.rule_spec(),
            "param_count_including_identifier":
                self.param_count_including_identifier,
            "dsr_counted": self.dsr_counted,
            "rule_spec_hash": self.rule_spec_hash(),
        }


def _spec(exit_variant: str) -> NatrCandidateSpec:
    return NatrCandidateSpec(
        candidate_id=f"{DERIVED_FAMILY}-{exit_variant}",
        entry_system=DERIVED_FAMILY,
        exit_variant=exit_variant,
        continuous_params=(
            ("range_minutes", "15"),
            ("stop_fraction", "0.5"),
            ("theta_atr", str(THETA_ATR)),
        ),
        fixed_constants=(
            ("volume_multiplier", str(FIXED_VOLUME_MULTIPLIER)),
            ("atr_period", str(ATR_PERIOD)),
        ),
    )


REGISTRY: tuple[NatrCandidateSpec, ...] = tuple(_spec(v) for v in EXIT_VARIANTS)


def planned_dsr_trials(registry: tuple[NatrCandidateSpec, ...] = REGISTRY) -> int:
    """実行時に trial_ledger へ計上する予定試行数 (E0/E4 各1 = 2)。"""
    return sum(1 for c in registry if c.dsr_counted)


def _param_decimal(params: dict, name: str, candidate_id: str) -> Decimal:
    """登録仕様の str 値を有限 Decimal へ。欠落・非str・不正は ValueError。"""
    raw = params.get(name)
    if not isinstance(raw, str):
        raise ValueError(f"{name} missing or not str: {candidate_id}")
    try:
        value = Decimal(raw)
    except (InvalidOperation, ValueError) as exc:
        raise ValueError(f"{name} is not a decimal string: {raw!r}") from exc
    if not value.is_finite():
        raise ValueError(f"{name} must be finite: {raw!r}")
    return value


def _validate_spec(c: NatrCandidateSpec) -> None:
    """spec 単体の不変条件 (validate_registry の候補ごと検証と同一)。"""
    if not isinstance(c, NatrCandidateSpec):
        raise ValueError(f"not a NatrCandidateSpec: {type(c).__name__}")
    if c.exit_variant not in EXIT_VARIANTS:
        raise ValueError(f"unknown exit_variant: {c.exit_variant}")
    if c.candidate_id != f"{c.entry_system}-{c.exit_variant}":
        raise ValueError(f"candidate_id mismatch: {c.candidate_id}")
    if c.param_count_including_identifier > MAX_PARAMS_INCLUDING_IDENTIFIER:
        raise ValueError(f"param count exceeds limit: {c.candidate_id}")
    params = dict(c.continuous_params)
    if _param_decimal(params, "theta_atr", c.candidate_id) != THETA_ATR:
        raise ValueError("theta_atr must stay at the pre-fixed single level")
    if dict(c.fixed_constants).get("volume_multiplier") != str(FIXED_VOLUME_MULTIPLIER):
        raise ValueError("volume_multiplier must remain a fixed constant")


def validate_registry(registry: tuple[NatrCandidateSpec, ...] = REGISTRY) -> None:
    ids = [c.candidate_id for c in registry]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate candidate_id in NATR registry")
    for c in registry:
        _validate_spec(c)
    if {c.exit_variant for c in registry} != set(EXIT_VARIANTS):
        raise ValueError("both E0 and E4 variants must be registered")


def binding_for(candidate_id: str,
                registry: tuple[NatrCandidateSpec, ...] = REGISTRY
                ) -> tuple[NatrCandidateSpec, OrbParams, Decimal]:
    """登録仕様から (spec, OrbParams, θ) を導く結び付け関数 (SP-18 S2)。

    台帳全体を validate_registry に通してから candidate_id で spec を引く。
    未知 id・非str は ValueError。θ は将来 EngineConfig.natr_theta へ
    渡すための導出であり、replay への配線は S4 以降 (本ステップでは replay
    を変更しない)。rule_spec / rule_spec_hash は変更しないため、
    natr_candidate_registry.json の rule_spec_hash と一致し続ける。
    """
    if not isinstance(candidate_id, str):
        raise ValueError(f"candidate_id must be str: {candidate_id!r}")
    validate_registry(registry)
    for spec in registry:
        if spec.candidate_id == candidate_id:
            return spec, spec.orb_params(), spec.theta()
    raise ValueError(f"unknown NATR candidate_id: {candidate_id}")


def registry_as_dicts(registry: tuple[NatrCandidateSpec, ...] = REGISTRY) -> list[dict]:
    validate_registry(registry)
    return [c.as_dict() for c in registry]


validate_registry()
