"""P0-NONORB-03 候補1: RVOL×VWAP押し目ロング (CAND1-E0 / CAND1-E4) の因果シグナル生成。

出典: daytrade-bot-improve/2026-12-08-candidates.md 第0節 (共通特徴量) と候補1 事前登録スペック。
事前登録: nonorb_preregistry の CAND1-E0 / CAND1-E4。
  固定: L_rvol=20 (営業日) / N_warm=15 (バー)
  IS探索: theta_rvol in {2.0, 3.0, 4.0} x m_stop in {1.0, 1.5, 2.0} = 9 通り/ID、2ID で 18 組。
  本モジュールは 18 組を決定論的に列挙するだけで、実行・計上はしない。

範囲 (重要):
  - Stage1 の実行・試行 (trial) の計上・台帳/墓場記録の書き込みは U-4 完了まで対象外。
    本モジュールはファイル・ネットワーク・市場データ・口座に一切触れない純粋関数群である。
  - 約定 (次実在バー open)・決済 (E0/E4)・サイジング・同日1回ロック・ORB との先着調停は
    replay / runner 側の責務。本モジュールは「先着1件」等の日次ロック方針を決めず、
    1日の生シグナルを全て時刻昇順で返す。
  - 現物ロングのみ。空売りの概念は持たない。ブラックリスト・現物ガードは変更しない。

入力の不変条件 (違反は ValueError で fail-closed):
  - 実在バーのみ (出来高 V>0)。欠落分を合成・補完しない。
  - 各バーは TurnoverBar = MinuteBar + 実売買代金 Va (Decimal, 有限・正)。
    出典「Va が存在する場合は TP*V を Va に置換して Stage1 開始前に単一固定」に従い、
    Va 欠損時に TP*V へフォールバックする経路は持たない。
  - タイムスタンプは tz-aware・分境界 (秒/マイクロ秒 0) で、JST に正規化する。
  - 価格は Decimal・有限・正、OHLC 整合。出来高は正の int (bool 不可)。
  - 1日内の時刻重複なし。各バーは申告日 (JST) に属する。過去日は全て当日より前。
  - 入力順に依存しない (内部で時刻昇順に整列)。

特徴量 (シグナル判定バー t、確定済み 1 分足):
  事前集合 P(t) = { 当日実在バー tau : tau <= t - 1分 }。VWAP・sigma・tau* は P(t) のみから算出。
  VWAP(t-1) = sum(Va) / sum(V)                         (P(t) 上、実売買代金)
  sigma(t-1) = sqrt( sum V*(TP - VWAP)^2 / sum V ),  TP = (H+L+C)/3   (出典式どおり)
    丸め誤差を減らすため内部では sum V*(H+L+C - 3*VWAP)^2 / (9*sum V) で計算する (数学的に同値)。
  C1: |P(t)| >= N_warm かつ sigma > 0
  C2: 当日累積 Va (tau <= t、t を含む) を、供給された過去日のうち直近 L_rvol 日について
      「JST 時計時刻 <= t の時計時刻」のバーだけを累積した Va の平均で割った RVOL >= theta_rvol。
      過去日が L_rvol 日未満、または平均 <= 0 ならシグナルなし (C2 不成立)。
      閾値比較は除算丸めを避け today*L >= theta*sum(past) で行う。
  C3: tau* = P(t) で終値最大を取る最も遅いバー。C_tau* >= VWAP + m_stop*sigma
  C4: min{ L_tau : tau* < tau <= t } > VWAP - m_stop*sigma
  C5: L_t <= VWAP < C_t <= VWAP + m_stop*sigma かつ C_t > O_t かつ C_t > C_prev
      (C_prev = P(t) の最終実在バー終値。欠落分は飛ばし直前の実在バーを使う)
  生シグナル = C1〜C5 全成立。参照価格 = C_t、固定ストップ = VWAP - m_stop*sigma。
  当日の日次集計値 (当日終値・当日確定売買代金等) は一切使わない。t より後のバーは
  特徴量に影響しない。過去日の t 時計時刻より後のバーも RVOL に影響しない。

エントリー適格性 (生シグナルは捨てずに理由付きで保持する):
  - シグナル時刻ガード: E4 は t < 11:20、E0 は t < 15:19 (それ以外は signal_after_entry_cutoff)。
    t_next 側のガードは replay の責務。
  - 参加率キャップ: Q_max = floor(0.10*V_t/100)*100。Q_max < 100 (V_t < 1000) は qmax_below_lot。
  - 数学的ストップ <= 0 は stop_not_positive (不正な PluginOrderIntent を作らない)。
  適格シグナルのみ PluginOrderIntent (現物ロング buy) へ変換でき、不適格の変換は ValueError。

算術は全て Decimal (固定精度コンテキスト、sqrt も Decimal)。標準ライブラリのみ。
"""
from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from decimal import (ROUND_FLOOR, ROUND_HALF_EVEN, Context, Decimal,
                     InvalidOperation, localcontext)
from itertools import product
from zoneinfo import ZoneInfo

from .minute_pipeline import record_to_bar
from .nonorb_preregistry import (NONORB_REGISTRY, NonOrbCandidateSpec,
                                  validate_nonorb_registry)
from .strategy_orb import MinuteBar
from .strategy_plugin import PluginOrderIntent

JST = ZoneInfo("Asia/Tokyo")

ENTRY_SYSTEM = "RVOL_VWAP_PULLBACK_LONG"
CANDIDATE_IDS: tuple[str, str] = ("CAND1-E0", "CAND1-E4")

# 事前登録値 (台帳と文字列レベルで一致しなければ fail-closed)
L_RVOL = 20
N_WARM = 15
THETA_RVOL_GRID: tuple[str, ...] = ("2.0", "3.0", "4.0")
M_STOP_GRID: tuple[str, ...] = ("1.0", "1.5", "2.0")
_EXPECTED_FIXED: tuple[tuple[str, str], ...] = (("L_rvol", "20"), ("N_warm", "15"))
_EXPECTED_GRID: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("theta_rvol", THETA_RVOL_GRID),
    ("m_stop", M_STOP_GRID),
)

# 新規シグナル時刻ガード (t < cutoff)
SIGNAL_CUTOFF: dict[str, time] = {"E4": time(11, 20), "E0": time(15, 19)}

PARTICIPATION_RATE = Decimal("0.10")
LOT = 100

# 不適格理由 (この順で列挙する)
INELIGIBLE_AFTER_CUTOFF = "signal_after_entry_cutoff"
INELIGIBLE_QMAX_BELOW_LOT = "qmax_below_lot"
INELIGIBLE_STOP_NOT_POSITIVE = "stop_not_positive"

# RVOL 算出状態
RVOL_OK = "ok"
RVOL_INSUFFICIENT_HISTORY = "insufficient_history"
RVOL_NONPOSITIVE_BASELINE = "nonpositive_baseline"

_ONE_MINUTE = timedelta(minutes=1)
_CTX = Context(prec=50, rounding=ROUND_HALF_EVEN)


# ---------------------------------------------------------------- params / grid

def _cand1_spec(candidate_id: str,
                registry: tuple[NonOrbCandidateSpec, ...]) -> NonOrbCandidateSpec:
    """台帳を検証し、candidate_id の CAND1 仕様が事前登録値と一致することを確認する。"""
    if candidate_id not in CANDIDATE_IDS:
        raise ValueError(f"candidate_id must be one of {CANDIDATE_IDS}: {candidate_id!r}")
    validate_nonorb_registry(registry)
    specs = [s for s in registry if s.candidate_id == candidate_id]
    if len(specs) != 1:
        raise ValueError(f"{candidate_id} must appear exactly once in registry")
    spec = specs[0]
    if spec.entry_system != ENTRY_SYSTEM:
        raise ValueError(f"{candidate_id}: entry_system {spec.entry_system!r} "
                         f"!= {ENTRY_SYSTEM!r}")
    if tuple(spec.fixed_params) != _EXPECTED_FIXED:
        raise ValueError(f"{candidate_id}: fixed params drifted from preregistration: "
                         f"{spec.fixed_params}")
    if tuple((n, tuple(v)) for n, v in spec.grid_params) != _EXPECTED_GRID:
        raise ValueError(f"{candidate_id}: grid drifted from preregistration: "
                         f"{spec.grid_params}")
    return spec


def _registered_decimal(name: str, value, grid: tuple[str, ...]) -> Decimal:
    """登録グリッド値と数値一致するものだけ受け付け、登録表現の Decimal を返す。"""
    if isinstance(value, bool) or isinstance(value, float):
        raise ValueError(f"{name} must be Decimal or str, not {type(value).__name__}")
    if isinstance(value, str):
        try:
            value = Decimal(value)
        except InvalidOperation as e:
            raise ValueError(f"{name}: not a number: {value!r}") from e
    if not isinstance(value, Decimal) or not value.is_finite():
        raise ValueError(f"{name} must be a finite Decimal: {value!r}")
    for raw in grid:
        if Decimal(raw) == value:
            return Decimal(raw)
    raise ValueError(f"{name}={value} not in registered grid {grid}")


@dataclass(frozen=True)
class VwapPullbackParams:
    """1 グリッド点。構築時に台帳 (NONORB_REGISTRY) と事前登録値を検証する。"""

    candidate_id: str
    theta_rvol: Decimal
    m_stop: Decimal
    l_rvol: int = L_RVOL
    n_warm: int = N_WARM

    def __post_init__(self) -> None:
        _cand1_spec(self.candidate_id, NONORB_REGISTRY)
        for name, expected in (("l_rvol", L_RVOL), ("n_warm", N_WARM)):
            v = getattr(self, name)
            if isinstance(v, bool) or not isinstance(v, int) or v != expected:
                raise ValueError(f"{name} is fixed at {expected} by preregistration: {v!r}")
        object.__setattr__(self, "theta_rvol", _registered_decimal(
            "theta_rvol", self.theta_rvol, THETA_RVOL_GRID))
        object.__setattr__(self, "m_stop", _registered_decimal(
            "m_stop", self.m_stop, M_STOP_GRID))

    @property
    def exit_variant(self) -> str:
        return self.candidate_id.split("-", 1)[1]

    @property
    def signal_cutoff(self) -> time:
        return SIGNAL_CUTOFF[self.exit_variant]

    @property
    def grid_key(self) -> str:
        return f"{self.candidate_id}|theta_rvol={self.theta_rvol}|m_stop={self.m_stop}"

    @classmethod
    def from_registry(cls, candidate_id: str, theta_rvol, m_stop,
                      registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY,
                      ) -> VwapPullbackParams:
        _cand1_spec(candidate_id, registry)
        return cls(candidate_id=candidate_id, theta_rvol=theta_rvol, m_stop=m_stop)

    def as_dict(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "exit_variant": self.exit_variant,
            "L_rvol": self.l_rvol,
            "N_warm": self.n_warm,
            "theta_rvol": str(self.theta_rvol),
            "m_stop": str(self.m_stop),
        }


def grid_points(candidate_id: str,
                registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY,
                ) -> tuple[VwapPullbackParams, ...]:
    """1 ID の 9 グリッド点を登録順 (theta_rvol 外側, m_stop 内側) で列挙する。実行・計上はしない。"""
    spec = _cand1_spec(candidate_id, registry)
    grid = dict(spec.grid_params)
    return tuple(VwapPullbackParams.from_registry(candidate_id, th, m, registry)
                 for th, m in product(grid["theta_rvol"], grid["m_stop"]))


def all_grid_points(registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY,
                    ) -> tuple[VwapPullbackParams, ...]:
    """2 ID x 9 = 18 組を candidate_id 昇順→登録順で列挙する。実行・計上はしない。"""
    out: list[VwapPullbackParams] = []
    for cid in sorted(CANDIDATE_IDS):
        out.extend(grid_points(cid, registry))
    return tuple(out)


# ---------------------------------------------------------------- input bars

def _require_price(name: str, v) -> None:
    if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
        raise ValueError(f"{name} must be a finite positive Decimal: {v!r}")


@dataclass(frozen=True)
class TurnoverBar:
    """実在 1 分足 + 実売買代金 Va。構築時に検証し ts を JST に正規化する。"""

    bar: MinuteBar
    turnover: Decimal

    def __post_init__(self) -> None:
        b = self.bar
        if not isinstance(b, MinuteBar):
            raise ValueError(f"bar must be a MinuteBar: {b!r}")
        ts = b.ts
        if not isinstance(ts, datetime) or ts.tzinfo is None or ts.utcoffset() is None:
            raise ValueError(f"bar ts must be timezone-aware datetime: {ts!r}")
        if ts.second != 0 or ts.microsecond != 0:
            raise ValueError(f"bar ts must be minute-aligned: {ts.isoformat()}")
        for name in ("open", "high", "low", "close"):
            _require_price(f"{name} at {ts.isoformat()}", getattr(b, name))
        if (b.high < b.low or b.high < b.open or b.high < b.close
                or b.low > b.open or b.low > b.close):
            raise ValueError(f"inconsistent OHLC at {ts.isoformat()}")
        if isinstance(b.volume, bool) or not isinstance(b.volume, int) or b.volume <= 0:
            raise ValueError(f"volume must be positive int (actual bar) at "
                             f"{ts.isoformat()}: {b.volume!r}")
        if isinstance(self.turnover, bool) or not isinstance(self.turnover, Decimal):
            raise ValueError(f"turnover (Va) must be Decimal at {ts.isoformat()}: "
                             f"{self.turnover!r}")
        if not self.turnover.is_finite() or self.turnover <= 0:
            raise ValueError(f"turnover (Va) must be finite positive at "
                             f"{ts.isoformat()}: {self.turnover!r}")
        object.__setattr__(self, "bar", MinuteBar(
            ts=ts.astimezone(JST), open=b.open, high=b.high, low=b.low,
            close=b.close, volume=b.volume))

    @property
    def ts(self) -> datetime:
        return self.bar.ts


def turnover_bar_from_record(record: Mapping) -> TurnoverBar:
    """minute_pipeline の保存レコードを TurnoverBar にする。

    OHLCV は record_to_bar で検証する。turnover は必須 (欠損・null・非正・非有限・
    float は ValueError)。TP*V へのフォールバックはしない。
    """
    if not isinstance(record, Mapping):
        raise ValueError(f"record must be a mapping: {record!r}")
    bar = record_to_bar(dict(record))
    if "turnover" not in record:
        raise ValueError(f"record has no turnover (Va) field: ts={record.get('ts')!r}")
    raw = record["turnover"]
    if raw is None:
        raise ValueError(f"turnover (Va) is null: ts={record.get('ts')!r}")
    if isinstance(raw, (bool, float)) or not isinstance(raw, (str, int, Decimal)):
        raise ValueError(f"turnover (Va) must be str/int/Decimal: {raw!r}")
    try:
        va = Decimal(raw) if isinstance(raw, Decimal) else Decimal(str(raw).strip())
    except InvalidOperation as e:
        raise ValueError(f"turnover (Va) is not numeric: {raw!r}") from e
    return TurnoverBar(bar=bar, turnover=va)


def _prepare_bars(label: str, day: date,
                  bars: Iterable[TurnoverBar]) -> tuple[TurnoverBar, ...]:
    if isinstance(bars, (str, bytes, Mapping)):
        raise ValueError(f"{label} {day}: bars must be a sequence of TurnoverBar")
    seen: set[datetime] = set()
    out: list[TurnoverBar] = []
    for b in bars:
        if not isinstance(b, TurnoverBar):
            raise ValueError(f"{label} {day}: not a TurnoverBar: {b!r}")
        ts = b.ts.astimezone(JST)
        if ts.date() != day:
            raise ValueError(f"{label} {day}: bar belongs to another date: {ts.isoformat()}")
        if ts in seen:
            raise ValueError(f"{label} {day}: duplicate bar ts: {ts.isoformat()}")
        seen.add(ts)
        out.append(b)
    out.sort(key=lambda x: x.ts)
    return tuple(out)


def _require_date(name: str, d) -> None:
    if not isinstance(d, date) or isinstance(d, datetime):
        raise ValueError(f"{name} must be a date (not datetime): {d!r}")


@dataclass(frozen=True)
class _PastDay:
    day: date
    clock: tuple[time, ...]          # JST 時計時刻 (昇順)
    cum: tuple[Decimal, ...]         # 対応する累積 Va


@dataclass(frozen=True)
class _PreparedDay:
    code: str
    trade_date: date
    today: tuple[TurnoverBar, ...]
    rvol_days: tuple[_PastDay, ...]  # 直近 L_rvol 日 (不足時は供給分)
    n_past_days: int


def _prepare(params: VwapPullbackParams, code: str, trade_date: date,
             today_bars: Iterable[TurnoverBar],
             past_days: Mapping[date, Iterable[TurnoverBar]]) -> _PreparedDay:
    if not isinstance(params, VwapPullbackParams):
        raise ValueError("params must be VwapPullbackParams")
    if not isinstance(code, str) or not code.strip():
        raise ValueError(f"code must be non-empty str: {code!r}")
    _require_date("trade_date", trade_date)
    if not isinstance(past_days, Mapping):
        raise ValueError("past_days must be a Mapping[date, bars]")
    today = _prepare_bars(f"{code} today", trade_date, today_bars)
    for d in past_days:  # 整列前に検証 (date と datetime の混在比較を避ける)
        _require_date("past day", d)
        if d >= trade_date:
            raise ValueError(f"{code}: past day {d} is not before trade_date {trade_date}")
    prepared_past: list[_PastDay] = []
    for d in sorted(past_days):
        bars = _prepare_bars(f"{code} past", d, past_days[d])
        clock: list[time] = []
        cum: list[Decimal] = []
        acc = Decimal(0)
        with localcontext(_CTX):
            for b in bars:
                acc = acc + b.turnover
                clock.append(b.ts.time())
                cum.append(acc)
        prepared_past.append(_PastDay(day=d, clock=tuple(clock), cum=tuple(cum)))
    latest = tuple(prepared_past[-params.l_rvol:]) if prepared_past else ()
    return _PreparedDay(code=code, trade_date=trade_date, today=today,
                        rvol_days=latest, n_past_days=len(prepared_past))


# ---------------------------------------------------------------- features / signals

@dataclass(frozen=True)
class VwapPullbackFeatures:
    """バー t における全特徴量と条件成否 (Stage1 診断用。不成立でも返す)。"""

    candidate_id: str
    theta_rvol: Decimal
    m_stop: Decimal
    code: str
    trade_date: date
    signal_ts: datetime
    prior_bar_count: int
    prev_ts: datetime | None
    vwap: Decimal | None
    sigma: Decimal | None
    tau_star: datetime | None
    tau_star_close: Decimal | None
    upper_band: Decimal | None
    stop_price: Decimal | None
    today_cum_turnover: Decimal
    past_cum_turnover_mean: Decimal | None
    rvol: Decimal | None
    rvol_status: str
    rvol_history_days: int
    c1: bool
    c2: bool
    c3: bool
    c4: bool
    c5: bool

    @property
    def is_raw_signal(self) -> bool:
        return self.c1 and self.c2 and self.c3 and self.c4 and self.c5


@dataclass(frozen=True)
class VwapPullbackSignal:
    """C1〜C5 成立の生シグナル。適格性は entry_eligible / ineligible_reasons で示す。"""

    candidate_id: str
    exit_variant: str
    theta_rvol: Decimal
    m_stop: Decimal
    l_rvol: int
    n_warm: int
    code: str
    trade_date: date
    signal_ts: datetime
    vwap: Decimal
    sigma: Decimal
    rvol: Decimal
    tau_star: datetime
    tau_star_close: Decimal
    ref_price: Decimal
    stop_price: Decimal
    signal_volume: int
    q_max: int
    entry_eligible: bool
    ineligible_reasons: tuple[str, ...]

    def as_dict(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "exit_variant": self.exit_variant,
            "theta_rvol": str(self.theta_rvol),
            "m_stop": str(self.m_stop),
            "L_rvol": self.l_rvol,
            "N_warm": self.n_warm,
            "code": self.code,
            "trade_date": self.trade_date.isoformat(),
            "signal_ts": self.signal_ts.isoformat(),
            "vwap": str(self.vwap),
            "sigma": str(self.sigma),
            "rvol": str(self.rvol),
            "tau_star": self.tau_star.isoformat(),
            "tau_star_close": str(self.tau_star_close),
            "ref_price": str(self.ref_price),
            "stop_price": str(self.stop_price),
            "signal_volume": self.signal_volume,
            "q_max": self.q_max,
            "entry_eligible": self.entry_eligible,
            "ineligible_reasons": list(self.ineligible_reasons),
        }


def q_max_for_volume(volume: int) -> int:
    """Q_max = floor(0.10*V/100)*100 (Decimal で厳密計算)。"""
    if isinstance(volume, bool) or not isinstance(volume, int) or volume <= 0:
        raise ValueError(f"volume must be positive int: {volume!r}")
    with localcontext(_CTX):
        lots = (PARTICIPATION_RATE * Decimal(volume) / LOT).to_integral_value(
            rounding=ROUND_FLOOR)
    return int(lots) * LOT


def _past_cum_at(day: _PastDay, clock: time) -> Decimal:
    idx = bisect_right(day.clock, clock)
    return day.cum[idx - 1] if idx > 0 else Decimal(0)


def _features_at(params: VwapPullbackParams, prep: _PreparedDay,
                 idx: int) -> VwapPullbackFeatures:
    today = prep.today
    t = today[idx]
    t_ts = t.ts
    cutoff = t_ts - _ONE_MINUTE
    with localcontext(_CTX):
        # 事前集合 P(t): tau <= t - 1分 (明示的なカットオフ)
        prior = tuple(b for b in today if b.ts <= cutoff)
        vwap = sigma = upper = stop = None
        tau = None
        if prior:
            w = sum((Decimal(b.bar.volume) for b in prior), Decimal(0))
            va = sum((b.turnover for b in prior), Decimal(0))
            vwap = va / w
            three_vwap = 3 * vwap
            num = sum((Decimal(b.bar.volume)
                       * (b.bar.high + b.bar.low + b.bar.close - three_vwap) ** 2
                       for b in prior), Decimal(0))
            sigma = (num / (9 * w)).sqrt(_CTX)
            upper = vwap + params.m_stop * sigma
            stop = vwap - params.m_stop * sigma
            max_close = max(b.bar.close for b in prior)
            tau = [b for b in prior if b.bar.close == max_close][-1]  # 最も遅い argmax

        c1 = len(prior) >= params.n_warm and sigma is not None and sigma > 0

        # C2: 時刻整合累積実売買代金 RVOL
        today_cum = sum((b.turnover for b in today if b.ts <= t_ts), Decimal(0))
        clock = t_ts.time()
        n_hist = len(prep.rvol_days)
        past_mean = rvol = None
        c2 = False
        if n_hist < params.l_rvol:
            rvol_status = RVOL_INSUFFICIENT_HISTORY
        else:
            past_sum = sum((_past_cum_at(d, clock) for d in prep.rvol_days), Decimal(0))
            if past_sum <= 0:
                rvol_status = RVOL_NONPOSITIVE_BASELINE
            else:
                rvol_status = RVOL_OK
                L = Decimal(params.l_rvol)
                past_mean = past_sum / L
                rvol = today_cum * L / past_sum
                c2 = today_cum * L >= params.theta_rvol * past_sum

        c3 = c4 = c5 = False
        if prior:
            assert tau is not None and upper is not None and stop is not None
            c3 = tau.bar.close >= upper
            after_peak_lows = [b.bar.low for b in today if tau.ts < b.ts <= t_ts]
            c4 = bool(after_peak_lows) and min(after_peak_lows) > stop
            prev = prior[-1]
            bt = t.bar
            c5 = (bt.low <= vwap < bt.close <= upper
                  and bt.close > bt.open and bt.close > prev.bar.close)

    return VwapPullbackFeatures(
        candidate_id=params.candidate_id, theta_rvol=params.theta_rvol,
        m_stop=params.m_stop, code=prep.code, trade_date=prep.trade_date,
        signal_ts=t_ts, prior_bar_count=len(prior),
        prev_ts=prior[-1].ts if prior else None,
        vwap=vwap, sigma=sigma,
        tau_star=tau.ts if tau else None,
        tau_star_close=tau.bar.close if tau else None,
        upper_band=upper, stop_price=stop,
        today_cum_turnover=today_cum, past_cum_turnover_mean=past_mean,
        rvol=rvol, rvol_status=rvol_status, rvol_history_days=n_hist,
        c1=c1, c2=c2, c3=c3, c4=c4, c5=c5,
    )


def _signal_from(params: VwapPullbackParams, f: VwapPullbackFeatures,
                 t: TurnoverBar) -> VwapPullbackSignal:
    assert f.is_raw_signal
    assert (f.vwap is not None and f.sigma is not None and f.rvol is not None
            and f.tau_star is not None and f.tau_star_close is not None
            and f.stop_price is not None)
    q_max = q_max_for_volume(t.bar.volume)
    reasons: list[str] = []
    if not t.ts.time() < params.signal_cutoff:
        reasons.append(INELIGIBLE_AFTER_CUTOFF)
    if q_max < LOT:
        reasons.append(INELIGIBLE_QMAX_BELOW_LOT)
    if f.stop_price <= 0:
        reasons.append(INELIGIBLE_STOP_NOT_POSITIVE)
    return VwapPullbackSignal(
        candidate_id=params.candidate_id, exit_variant=params.exit_variant,
        theta_rvol=params.theta_rvol, m_stop=params.m_stop,
        l_rvol=params.l_rvol, n_warm=params.n_warm,
        code=f.code, trade_date=f.trade_date, signal_ts=f.signal_ts,
        vwap=f.vwap, sigma=f.sigma, rvol=f.rvol,
        tau_star=f.tau_star, tau_star_close=f.tau_star_close,
        ref_price=t.bar.close, stop_price=f.stop_price,
        signal_volume=t.bar.volume, q_max=q_max,
        entry_eligible=not reasons, ineligible_reasons=tuple(reasons),
    )


def _index_of(prep: _PreparedDay, signal_ts: datetime) -> int:
    if (not isinstance(signal_ts, datetime) or signal_ts.tzinfo is None
            or signal_ts.utcoffset() is None):
        raise ValueError(f"signal_ts must be timezone-aware datetime: {signal_ts!r}")
    target = signal_ts.astimezone(JST)
    for i, b in enumerate(prep.today):
        if b.ts == target:
            return i
    raise ValueError(f"{prep.code} {prep.trade_date}: no actual bar at "
                     f"{target.isoformat()} (missing bars are not synthesized)")


def compute_features(params: VwapPullbackParams, code: str, trade_date: date,
                     signal_ts: datetime, today_bars: Iterable[TurnoverBar],
                     past_days: Mapping[date, Iterable[TurnoverBar]],
                     ) -> VwapPullbackFeatures:
    """実在バー signal_ts における特徴量と C1〜C5 の成否を返す。"""
    prep = _prepare(params, code, trade_date, today_bars, past_days)
    return _features_at(params, prep, _index_of(prep, signal_ts))


def evaluate_bar(params: VwapPullbackParams, code: str, trade_date: date,
                 signal_ts: datetime, today_bars: Iterable[TurnoverBar],
                 past_days: Mapping[date, Iterable[TurnoverBar]],
                 ) -> VwapPullbackSignal | None:
    """実在バー signal_ts の生シグナル (C1〜C5 全成立時のみ) を返す。"""
    prep = _prepare(params, code, trade_date, today_bars, past_days)
    idx = _index_of(prep, signal_ts)
    f = _features_at(params, prep, idx)
    return _signal_from(params, f, prep.today[idx]) if f.is_raw_signal else None


def evaluate_day(params: VwapPullbackParams, code: str, trade_date: date,
                 today_bars: Iterable[TurnoverBar],
                 past_days: Mapping[date, Iterable[TurnoverBar]],
                 ) -> tuple[VwapPullbackSignal, ...]:
    """1銘柄1日の生シグナルを全て時刻昇順で返す (先着・日次ロック方針は決めない)。"""
    prep = _prepare(params, code, trade_date, today_bars, past_days)
    out: list[VwapPullbackSignal] = []
    for idx, t in enumerate(prep.today):
        f = _features_at(params, prep, idx)
        if f.is_raw_signal:
            out.append(_signal_from(params, f, t))
    return tuple(out)


def to_order_intent(signal: VwapPullbackSignal) -> PluginOrderIntent:
    """適格シグナルを現物ロング buy の PluginOrderIntent に変換する。不適格は ValueError。"""
    if not isinstance(signal, VwapPullbackSignal):
        raise ValueError("signal must be a VwapPullbackSignal")
    if not signal.entry_eligible or signal.ineligible_reasons:
        raise ValueError(f"signal not entry-eligible: {signal.ineligible_reasons}")
    # フィールド改竄に備えて適格条件を再確認する (fail-closed)
    if signal.q_max < LOT:
        raise ValueError(f"q_max {signal.q_max} < {LOT}")
    if not signal.stop_price > 0:
        raise ValueError(f"stop_price must be positive: {signal.stop_price}")
    if (signal.signal_ts.tzinfo is None
            or not signal.signal_ts.astimezone(JST).time()
            < SIGNAL_CUTOFF[signal.exit_variant]):
        raise ValueError(f"signal_ts after entry cutoff: {signal.signal_ts}")
    return PluginOrderIntent(
        symbol=signal.code, ref_price=signal.ref_price,
        stop_price=signal.stop_price, ts=signal.signal_ts, side="buy",
        reason=f"{signal.candidate_id} VWAP pullback "
               f"theta_rvol={signal.theta_rvol} m_stop={signal.m_stop}")
