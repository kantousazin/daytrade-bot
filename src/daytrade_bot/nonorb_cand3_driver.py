"""SP-19 N2: CAND3 (前場→後場セッション継続モメンタム) の純粋シグナルドライバ。

SP-19 技術裁定 N2 だけを実装する。リプレイの DayInput (1営業日分) から、
CAND3-E0 のシグナル条件を満たした銘柄ごとに「オフセット型ストップ」の
意図 (Cand3OffsetIntent) を作る。

なぜ専用の意図型が要るか:
  session_momentum の CAND3-E0 ではストップは P_stop = P_entry - k_stop*(H_AM-L_AM)
  であり、シグナル時点で確定しているのは絶対価格ではなくオフセット幅
  W = k_stop*(H_AM-L_AM) だけである (絶対価格は約定時点で初めて決まる)。
  絶対ストップ価格を持つ PluginOrderIntent では表現できないため、幅 W を
  運ぶ意図型を本モジュールで定義する。

責務の範囲:
  - 本ドライバはシグナル層だけを担う。数量 (サイジング)・約定・決済・
    出来高参加率キャップ・ポートフォリオ制約 (ヒート、業種、C-1 等) は
    すべてリプレイ側 (N6 で配線) の責務であり、ここでは扱わない。
  - 純粋関数のみ。リプレイ本体の実行・市場データ・試行台帳 (ledger)・
    ファイル・ネットワークに一切触れない。DayInput から読むのは
    trading_date と bars_by_code の2フィールドだけ。
  - 判定はシグナルバー (後場最初の実在バー) までのバーだけを見る
    (シグナルバーより後のバーは判定に使わない = 未来参照なし)。
    ただし fail-closed のバー検証 (session_momentum._validate_bars) は当日
    全バーに対して行い、不正があればその日全体を ValueError で止める
    (SP-18 S3 の前例と同じ)。

session_momentum (自己シミュレータ) との差異:
  session_momentum の執行層スキップ (signal_volume_below_min / qty_zero /
  no_entry_bar_before_1520 / overnight_anomaly) は本ドライバでは適用しない。
  N6 経路では数量・エントリー・決済がリプレイ側の責務になるためである。
  したがってシグナル条件 (1)-(4) を満たしたがそれらの理由で自己シミュレータが
  見送る日も、本ドライバは意図を出す。Stage1 粗利判定の正と、等価性検証の
  参照実装は引き続き session_momentum の自己シミュレータである。

シグナル条件・スキップ理由・判定順序は session_momentum と完全に同じ
(前場バー数 -> レンジ -> r_AM -> VWAP (出来高ゼロ含む) -> 後場バー有無/窓 ->
ブレイク)。時刻定数とスキップ理由定数は session_momentum のものを再利用する。

Replay への配線 (N6) は範囲外。replay.py ほか既存ファイルは変更しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal

from . import session_momentum as sm
from .nonorb_binding import NonOrbBinding
from .replay import DayInput
from .session_momentum import SessionMomentumParams
from .strategy_plugin import PluginOrderIntent


def to_order_intent(intent: Cand3OffsetIntent) -> PluginOrderIntent:
    """SP-19 N6: オフセット意図を replay の外部インテントへ変換する。

    stop_price は約定前推定 (ref - W)、stop_width に W を載せ、実際の
    ストップは replay が初回約定バーの open - W で固定する。ストップ
    規約は CAND3 登録どおり終値確定→次実在バーの open (close_confirm)。
    """
    if not isinstance(intent, Cand3OffsetIntent):
        raise ValueError(f"intent must be Cand3OffsetIntent: "
                         f"{type(intent).__name__}")
    return PluginOrderIntent(
        symbol=intent.code, ref_price=intent.ref_price,
        stop_price=intent.stop_estimate, ts=intent.signal_time, side="buy",
        reason=f"{intent.candidate_id} session momentum",
        stop_trigger="close_confirm", stop_width=intent.stop_width)


def _finite_positive(name: str, v) -> None:
    if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
        raise ValueError(f"{name} must be finite positive Decimal: {v!r}")


# ---------------------------------------------------------------- types

@dataclass(frozen=True)
class Cand3OffsetIntent:
    """CAND3-E0 のシグナル確定1件 (オフセット型ストップ)。

    stop_width は W = k_stop*(H_AM-L_AM)。実際のストップは N6 で約定時点に
    entry_open - stop_width として固定する。
    """
    candidate_id: str
    code: str
    trading_date: date
    signal_time: datetime
    ref_price: Decimal      # シグナルバー終値 C_t
    stop_width: Decimal     # W = k_stop*(H_AM-L_AM)
    am_high: Decimal
    am_low: Decimal

    def __post_init__(self) -> None:
        if self.candidate_id != sm.CANDIDATE_ID:
            raise ValueError(f"candidate_id must be {sm.CANDIDATE_ID!r}: "
                             f"{self.candidate_id!r}")
        if not isinstance(self.code, str) or not self.code:
            raise ValueError(f"code must be non-empty str: {self.code!r}")
        if not isinstance(self.trading_date, date) or isinstance(self.trading_date,
                                                                 datetime):
            raise ValueError(f"trading_date must be date: {self.trading_date!r}")
        if (not isinstance(self.signal_time, datetime)
                or self.signal_time.tzinfo is None
                or self.signal_time.tzinfo.utcoffset(self.signal_time) is None):
            raise ValueError(f"signal_time must be timezone-aware datetime: "
                             f"{self.signal_time!r}")
        _finite_positive("ref_price", self.ref_price)
        _finite_positive("am_high", self.am_high)
        _finite_positive("am_low", self.am_low)
        if not self.am_high > self.am_low:
            raise ValueError(f"am_high must be > am_low: {self.am_high} <= {self.am_low}")
        if not isinstance(self.stop_width, Decimal) or not self.stop_width.is_finite():
            raise ValueError(f"stop_width must be finite Decimal: {self.stop_width!r}")
        if not (Decimal("0") < self.stop_width < self.ref_price):
            raise ValueError(f"stop_width must satisfy 0 < stop_width < ref_price: "
                             f"stop_width={self.stop_width} ref_price={self.ref_price}")

    @property
    def stop_estimate(self) -> Decimal:
        """約定前のストップ推定値 = ref_price - stop_width (CM-2・サイジング用)。

        実際のストップは N6 で約定時点に entry_open - stop_width として固定する。
        """
        return self.ref_price - self.stop_width


@dataclass(frozen=True)
class Cand3Skip:
    code: str
    trading_date: date
    reason: str
    detail: str = ""


@dataclass(frozen=True)
class Cand3DriverResult:
    intents: tuple[Cand3OffsetIntent, ...]
    skips: tuple[Cand3Skip, ...]


# ---------------------------------------------------------------- core

def _signal_for_code(code: str, day: date, bars,
                     params: SessionMomentumParams
                     ) -> Cand3OffsetIntent | Cand3Skip:
    seq = sm._validate_bars(code, day, bars)

    def skip(reason: str, detail: str = "") -> Cand3Skip:
        return Cand3Skip(code=code, trading_date=day, reason=reason, detail=detail)

    am = [b for b in seq if sm.AM_START <= b.ts.time() <= sm.AM_END]
    pm = [b for b in seq if b.ts.time() >= sm.PM_START]

    # (1) 前場バー数>=2 かつ H_AM>L_AM
    if len(am) < 2:
        return skip(sm.SKIP_NO_AM_BARS, f"n_am={len(am)}")
    o_am = am[0].open
    c_am = am[-1].close
    h_am = max(b.high for b in am)
    l_am = min(b.low for b in am)
    if not h_am > l_am:
        return skip(sm.SKIP_AM_RANGE_ZERO, f"H_AM={h_am} L_AM={l_am}")

    # (2) theta_min <= r_AM <= theta_max (除算なしの等価比較)
    move = c_am - o_am
    if not (params.theta_min * o_am <= move <= params.theta_max * o_am):
        return skip(sm.SKIP_R_AM_OUT, f"O_AM={o_am} C_AM={c_am}")

    # (3) C_AM > VWAP_AM (出来高ゼロバーは重み0 = 除外)
    sum_v = sum(b.volume for b in am)
    if sum_v == 0:
        return skip(sm.SKIP_AM_VOLUME_ZERO, "sum(volume)=0 in AM")
    sum_tpv3 = sum(((b.high + b.low + b.close) * b.volume for b in am), Decimal("0"))
    if not (3 * c_am * sum_v > sum_tpv3):
        return skip(sm.SKIP_BELOW_VWAP,
                    f"C_AM={c_am} VWAP_AM={sum_tpv3 / (3 * sum_v)}")

    # シグナルバー = 後場最初の実在バー (窓内にある場合のみ)
    if not pm:
        return skip(sm.SKIP_NO_PM_BAR, "no PM bar")
    t = pm[0]
    window_end = (datetime.combine(day, sm.PM_START, tzinfo=sm.JST)
                  + timedelta(minutes=params.window_pm_minutes))
    if t.ts > window_end:
        return skip(sm.SKIP_NO_PM_BAR, f"first PM bar {t.ts.time()} > window end")
    if t.ts.time() >= sm.FORCE_CLOSE:
        return skip(sm.SKIP_NO_PM_BAR, f"first PM bar {t.ts.time()} >= 15:20")

    # (4) 終値確定で C_t > H_AM かつ C_t >= O_PM (O_PM = t.open)
    if not (t.close > h_am and t.close >= t.open):
        return skip(sm.SKIP_NO_BREAKOUT, f"C_t={t.close} H_AM={h_am} O_PM={t.open}")

    # シグナル確定。t より後のバーは参照しない。
    return Cand3OffsetIntent(
        candidate_id=sm.CANDIDATE_ID,
        code=code,
        trading_date=day,
        signal_time=t.ts,
        ref_price=t.close,
        stop_width=params.k_stop * (h_am - l_am),
        am_high=h_am,
        am_low=l_am,
    )


def cand3_intents_for_day(day_input: DayInput,
                          params: SessionMomentumParams) -> Cand3DriverResult:
    """DayInput 1営業日分から CAND3-E0 のオフセット意図とスキップを返す。

    銘柄コード昇順に処理し、1銘柄につき意図またはスキップをちょうど1件出す。
    バー検証の失敗は ValueError としてその日全体に伝播する (fail-closed)。
    """
    if not isinstance(day_input, DayInput):
        raise ValueError(f"day_input must be replay.DayInput: "
                         f"{type(day_input).__name__}")
    if not isinstance(params, SessionMomentumParams):
        raise ValueError(f"params must be SessionMomentumParams: "
                         f"{type(params).__name__}")
    day = day_input.trading_date
    if not isinstance(day, date) or isinstance(day, datetime):
        raise ValueError(f"trading_date must be date: {day!r}")
    bars_by_code = day_input.bars_by_code
    codes = list(bars_by_code)
    for code in codes:
        if not isinstance(code, str) or not code:
            raise ValueError(f"bars_by_code keys must be non-empty str: {code!r}")

    intents: list[Cand3OffsetIntent] = []
    skips: list[Cand3Skip] = []
    for code in sorted(codes):
        out = _signal_for_code(code, day, bars_by_code[code], params)
        if isinstance(out, Cand3OffsetIntent):
            intents.append(out)
        else:
            skips.append(out)
    return Cand3DriverResult(intents=tuple(intents), skips=tuple(skips))


def cand3_intents_for_binding(day_input: DayInput,
                              binding: NonOrbBinding) -> Cand3DriverResult:
    """N1 バインディング (CAND3-E0) 経由の入口。cand3_intents_for_day へ委譲する。"""
    if not isinstance(binding, NonOrbBinding):
        raise ValueError(f"binding must be NonOrbBinding: {type(binding).__name__}")
    if binding.candidate_id != sm.CANDIDATE_ID:
        raise ValueError(f"binding candidate_id must be {sm.CANDIDATE_ID!r}: "
                         f"{binding.candidate_id!r}")
    if not isinstance(binding.params, SessionMomentumParams):
        raise ValueError(f"binding params must be SessionMomentumParams: "
                         f"{type(binding.params).__name__}")
    return cand3_intents_for_day(day_input, binding.params)
