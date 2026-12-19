"""P0-NONORB-02 候補3-E0: 前場→後場セッション継続モメンタム・ロング (現物ロングのみ)。

事前登録: nonorb_preregistry の CAND3-E0 (固定パラメータ4個、IS探索なし)。
  theta_min=0.015 / theta_max=0.060 / W_PM=30 (分) / k_stop=0.50

定義 (出典 daytrade-bot-improve/2026-12-08-candidates.md 第2部 候補3、PLAN.md P0-NONORB-02):
  前場バー = 時刻 09:00 <= t <= 11:30 の実在バー。後場バー = 12:30 <= t の実在バー。
  (11:30 < t < 12:30 の昼休み帯バーは特徴量・シグナル判定に使わない)
  O_AM = 最初の前場バーの open、C_AM = 最後の前場バーの close、
  H_AM = 前場 max(high)、L_AM = 前場 min(low)、r_AM = C_AM/O_AM - 1。
  VWAP_AM = sum(typical*volume) / sum(volume)、typical = (H+L+C)/3。
    出来高ゼロのバーは重み0なので分子・分母とも寄与しない (= VWAP 計算から除外)。
    前場の出来高合計が 0 の場合は VWAP 未定義としてシグナルなし (am_volume_zero)。
  判定は除算の丸めを避けるため等価な整数倍比較で行う:
    theta_min <= r_AM <= theta_max  <=>  theta_min*O_AM <= C_AM-O_AM <= theta_max*O_AM
    C_AM > VWAP_AM                  <=>  3*C_AM*sum(v) > sum((H+L+C)*v)

エントリー: 後場の最初の実在バー t が 12:30 <= t <= 12:30+W_PM 分 にあり、その終値確定時点で
  (1) 前場バー数>=2 かつ H_AM>L_AM (2) theta_min<=r_AM<=theta_max (3) C_AM>VWAP_AM
  (4) C_t > H_AM かつ C_t >= O_PM (O_PM = 後場最初の実在バーの open = t.open)
  を全て満たせばシグナル確定。満たさなければその日の機会は終了 (窓内の後続バーで再判定しない)。
約定: t の次の実在バー t_next (t_next < 15:20) の open で成行買い。同一バー内約定は禁止。
  1日1銘柄1回まで (決済後の再エントリーなし)。
数量: Q_max = floor(0.10*V_t/100)*100 (V_t = シグナルバー出来高)。V_t < 1000 は約定スキップ。
  qty = min(Q_max, max_qty) (max_qty=None なら Q_max)。現金・R_trade サイジングは責務外。
ストップ: P_stop = P_entry - k_stop*(H_AM-L_AM) を約定時点で固定。保有中の実在バー tau
  (t_next 自身を含む、tau < 15:20) の終値 C_tau <= P_stop でストップ確定 → 次実在バー open で決済。
  バー内安値タッチだけでは決済しない (終値確定規約)。
強制決済 (E0): 15:20 <= t < 15:30 の最初の実在バー open ("force_close_1520")。
  それが無ければ 15:30 バー open ("force_close_1530_fallback")。それも無ければ決済不能として
  "overnight_anomaly" をスキップとして記録し、損益に含めない。
  ストップ確定済みで次バーが 15:20 以降になる場合はその open で決済し、理由はストップを優先。
コスト: このモジュールはコスト0の粗利 (gross) のみ。価格は全て Decimal、出来高は int。

I/Oなし。同一入力には同一出力を返す。
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from zoneinfo import ZoneInfo

from .nonorb_preregistry import NONORB_REGISTRY, NonOrbCandidateSpec
from .strategy_orb import MinuteBar

JST = ZoneInfo("Asia/Tokyo")

CANDIDATE_ID = "CAND3-E0"

AM_START = time(9, 0)
AM_END = time(11, 30)  # 含む
PM_START = time(12, 30)
FORCE_CLOSE = time(15, 20)
CLOSE_AUCTION = time(15, 30)

PARTICIPATION_RATE = Decimal("0.10")
LOT = 100
MIN_SIGNAL_VOLUME = 1000

EXIT_STOP = "stop_loss_close_confirm"
EXIT_FORCE_1520 = "force_close_1520"
EXIT_FORCE_1530 = "force_close_1530_fallback"
OVERNIGHT_ANOMALY = "overnight_anomaly"

# スキップ理由 (シグナル不成立も含めて全て記録する)
SKIP_NO_AM_BARS = "insufficient_am_bars"
SKIP_AM_RANGE_ZERO = "am_range_zero"
SKIP_AM_VOLUME_ZERO = "am_volume_zero"
SKIP_R_AM_OUT = "r_am_out_of_range"
SKIP_BELOW_VWAP = "am_close_not_above_vwap"
SKIP_NO_PM_BAR = "no_pm_bar_in_window"
SKIP_NO_BREAKOUT = "no_breakout"
SKIP_LOW_VOLUME = "signal_volume_below_min"
SKIP_QTY_ZERO = "qty_zero"
SKIP_NO_ENTRY_BAR = "no_entry_bar_before_1520"

_REQUIRED_PARAM_NAMES = ("theta_min", "theta_max", "W_PM", "k_stop")


# ---------------------------------------------------------------- params

@dataclass(frozen=True)
class SessionMomentumParams:
    theta_min: Decimal
    theta_max: Decimal
    window_pm_minutes: int
    k_stop: Decimal

    def __post_init__(self) -> None:
        for name in ("theta_min", "theta_max", "k_stop"):
            v = getattr(self, name)
            if not isinstance(v, Decimal) or not v.is_finite() or v <= 0:
                raise ValueError(f"{name} must be finite positive Decimal: {v!r}")
        if self.theta_min > self.theta_max:
            raise ValueError("theta_min must be <= theta_max")
        if (isinstance(self.window_pm_minutes, bool)
                or not isinstance(self.window_pm_minutes, int)
                or self.window_pm_minutes <= 0):
            raise ValueError("window_pm_minutes must be positive int")

    @classmethod
    def from_registry(
            cls,
            registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY,
    ) -> SessionMomentumParams:
        """事前登録台帳 CAND3-E0 の fixed_params (文字列表現) から構築する。"""
        specs = [s for s in registry if s.candidate_id == CANDIDATE_ID]
        if len(specs) != 1:
            raise ValueError(f"{CANDIDATE_ID} must appear exactly once in registry")
        spec = specs[0]
        if spec.grid_params:
            raise ValueError(f"{CANDIDATE_ID} must have no grid params")
        fixed = dict(spec.fixed_params)
        if sorted(fixed) != sorted(_REQUIRED_PARAM_NAMES):
            raise ValueError(f"{CANDIDATE_ID} fixed params mismatch: {sorted(fixed)}")

        def dec(name: str) -> Decimal:
            try:
                return Decimal(fixed[name])
            except (InvalidOperation, TypeError) as e:
                raise ValueError(f"param {name}: not a number: {fixed[name]!r}") from e

        w_raw = fixed["W_PM"]
        if not w_raw.isdigit():
            raise ValueError(f"param W_PM must be integer minutes: {w_raw!r}")
        return cls(
            theta_min=dec("theta_min"),
            theta_max=dec("theta_max"),
            window_pm_minutes=int(w_raw),
            k_stop=dec("k_stop"),
        )


# ---------------------------------------------------------------- results

@dataclass(frozen=True)
class SessionTrade:
    code: str
    day: date
    signal_time: datetime
    entry_time: datetime
    entry_price: Decimal
    qty: int
    stop_price: Decimal
    exit_time: datetime
    exit_price: Decimal
    exit_reason: str
    gross_pnl: Decimal
    gross_bps: Decimal | None


@dataclass(frozen=True)
class SessionSkip:
    code: str
    day: date
    reason: str
    detail: str


@dataclass(frozen=True)
class SessionResult:
    trades: tuple[SessionTrade, ...]
    skips: tuple[SessionSkip, ...]
    n_trades: int = field(init=False)
    total_gross_pnl: Decimal = field(init=False)
    mean_gross_bps: Decimal | None = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "n_trades", len(self.trades))
        object.__setattr__(self, "total_gross_pnl",
                           sum((t.gross_pnl for t in self.trades), Decimal("0")))
        object.__setattr__(self, "mean_gross_bps", _mean_bps(self.trades))


def _mean_bps(trades: Sequence[SessionTrade]) -> Decimal | None:
    vals = [t.gross_bps for t in trades if t.gross_bps is not None]
    if not vals:
        return None
    return sum(vals, Decimal("0")) / Decimal(len(vals))


# ---------------------------------------------------------------- validation

def _validate_bars(code: str, day: date,
                   bars: Sequence[MinuteBar]) -> list[MinuteBar]:
    """fail-closed 検証。tz-aware 必須・JST 正規化・当日のみ・重複なし・有限正価格・OHLC 整合。"""
    seen: set[datetime] = set()
    out: list[MinuteBar] = []
    for b in bars:
        if not isinstance(b, MinuteBar):
            raise ValueError(f"{code} {day}: not a MinuteBar: {b!r}")
        if b.ts.tzinfo is None or b.ts.tzinfo.utcoffset(b.ts) is None:
            raise ValueError(f"{code} {day}: bar ts must be timezone-aware: {b.ts}")
        prices = (b.open, b.high, b.low, b.close)
        if any(not isinstance(p, Decimal) for p in prices):
            raise ValueError(f"{code} {day}: prices must be Decimal: {b.ts}")
        if any(not p.is_finite() or p <= 0 for p in prices):
            raise ValueError(f"{code} {day}: non-finite/non-positive price: {b.ts}")
        if (isinstance(b.volume, bool) or not isinstance(b.volume, int)
                or b.volume < 0):
            raise ValueError(f"{code} {day}: volume must be non-negative int: {b.ts}")
        if (b.high < b.low or b.high < b.open or b.high < b.close
                or b.low > b.open or b.low > b.close):
            raise ValueError(f"{code} {day}: inconsistent OHLC: {b.ts}")
        ts = b.ts.astimezone(JST)
        if ts.date() != day:
            raise ValueError(f"{code} {day}: bar from another day: {b.ts}")
        if ts in seen:
            raise ValueError(f"{code} {day}: duplicate bar ts: {b.ts}")
        seen.add(ts)
        out.append(MinuteBar(ts=ts, open=b.open, high=b.high, low=b.low,
                             close=b.close, volume=b.volume))
    out.sort(key=lambda x: x.ts)
    return out


def _validate_max_qty(max_qty: int | None) -> None:
    if max_qty is None:
        return
    if (isinstance(max_qty, bool) or not isinstance(max_qty, int)
            or max_qty < 0 or max_qty % LOT != 0):
        raise ValueError(f"max_qty must be None or non-negative multiple of {LOT}: "
                         f"{max_qty!r}")


# ---------------------------------------------------------------- core

def run_session_momentum_day(
        code: str,
        day: date,
        bars: Sequence[MinuteBar],
        params: SessionMomentumParams,
        max_qty: int | None = None,
) -> tuple[SessionTrade | None, list[SessionSkip]]:
    """1銘柄1日分を処理する。トレードは最大1件 (同日再エントリーなし)。"""
    _validate_max_qty(max_qty)
    seq = _validate_bars(code, day, bars)

    def skip(reason: str, detail: str = "") -> tuple[None, list[SessionSkip]]:
        return None, [SessionSkip(code=code, day=day, reason=reason, detail=detail)]

    am = [b for b in seq if AM_START <= b.ts.time() <= AM_END]
    pm = [b for b in seq if b.ts.time() >= PM_START]

    # (1) 前場バー数>=2 かつ H_AM>L_AM
    if len(am) < 2:
        return skip(SKIP_NO_AM_BARS, f"n_am={len(am)}")
    o_am = am[0].open
    c_am = am[-1].close
    h_am = max(b.high for b in am)
    l_am = min(b.low for b in am)
    if not h_am > l_am:
        return skip(SKIP_AM_RANGE_ZERO, f"H_AM={h_am} L_AM={l_am}")

    # (2) theta_min <= r_AM <= theta_max  (除算なしの等価比較)
    move = c_am - o_am
    if not (params.theta_min * o_am <= move <= params.theta_max * o_am):
        return skip(SKIP_R_AM_OUT, f"O_AM={o_am} C_AM={c_am}")

    # (3) C_AM > VWAP_AM  (出来高ゼロバーは重み0 = 除外)
    sum_v = sum(b.volume for b in am)
    if sum_v == 0:
        return skip(SKIP_AM_VOLUME_ZERO, "sum(volume)=0 in AM")
    sum_tpv3 = sum(((b.high + b.low + b.close) * b.volume for b in am), Decimal("0"))
    if not (3 * c_am * sum_v > sum_tpv3):
        return skip(SKIP_BELOW_VWAP,
                    f"C_AM={c_am} VWAP_AM={sum_tpv3 / (3 * sum_v)}")

    # シグナルバー = 後場最初の実在バー (窓内にある場合のみ)
    if not pm:
        return skip(SKIP_NO_PM_BAR, "no PM bar")
    t = pm[0]
    window_end = (datetime.combine(day, PM_START, tzinfo=JST)
                  + timedelta(minutes=params.window_pm_minutes))
    if t.ts > window_end:
        return skip(SKIP_NO_PM_BAR, f"first PM bar {t.ts.time()} > window end")
    if t.ts.time() >= FORCE_CLOSE:
        return skip(SKIP_NO_PM_BAR, f"first PM bar {t.ts.time()} >= 15:20")

    # (4) 終値確定で C_t > H_AM かつ C_t >= O_PM (O_PM = t.open)
    o_pm = t.open
    if not (t.close > h_am and t.close >= o_pm):
        return skip(SKIP_NO_BREAKOUT, f"C_t={t.close} H_AM={h_am} O_PM={o_pm}")

    # 数量 (参加率キャップはシグナルバー出来高)
    v_t = t.volume
    if v_t < MIN_SIGNAL_VOLUME:
        return skip(SKIP_LOW_VOLUME, f"V_t={v_t}")
    q_max = (v_t * 10 // 100 // LOT) * LOT  # floor(0.10*V_t/100)*100 (整数演算)
    qty = q_max if max_qty is None else min(q_max, max_qty)
    if qty <= 0:
        return skip(SKIP_QTY_ZERO, f"Q_max={q_max} max_qty={max_qty}")

    # 約定: 次の実在バー open (同一バー内約定禁止)
    idx_t = seq.index(t)
    after = seq[idx_t + 1:]
    if not after or after[0].ts.time() >= FORCE_CLOSE:
        return skip(SKIP_NO_ENTRY_BAR, f"signal={t.ts.time()}")
    entry_bar = after[0]
    p_entry = entry_bar.open
    p_stop = p_entry - params.k_stop * (h_am - l_am)

    # 保有中: entry_bar 以降、15:20 未満のバーの終値でストップ判定
    holding = after  # entry_bar から
    exit_bar: MinuteBar | None = None
    exit_reason: str | None = None
    for i, tau in enumerate(holding):
        if tau.ts.time() >= FORCE_CLOSE:
            break
        if tau.close <= p_stop:
            nxt = holding[i + 1] if i + 1 < len(holding) else None
            if nxt is not None:
                exit_bar, exit_reason = nxt, EXIT_STOP
            break
    if exit_bar is None:
        # ストップ確定後に次バー無し、またはストップ不成立 → 強制決済
        stop_pending = exit_reason is None and any(
            tau.ts.time() < FORCE_CLOSE and tau.close <= p_stop for tau in holding)
        fc = [b for b in holding if FORCE_CLOSE <= b.ts.time() < CLOSE_AUCTION]
        fb = [b for b in holding if b.ts.time() == CLOSE_AUCTION]
        if fc:
            exit_bar = fc[0]
            exit_reason = EXIT_STOP if stop_pending else EXIT_FORCE_1520
        elif fb:
            exit_bar = fb[0]
            exit_reason = EXIT_STOP if stop_pending else EXIT_FORCE_1530
        else:
            return skip(OVERNIGHT_ANOMALY,
                        f"entry_time={entry_bar.ts.isoformat()} entry_price={p_entry} "
                        f"qty={qty} stop_price={p_stop} stop_pending={stop_pending}")

    assert exit_reason is not None
    p_exit = exit_bar.open
    gross_pnl = (p_exit - p_entry) * qty
    gross_bps = (p_exit - p_entry) / p_entry * Decimal("10000")
    trade = SessionTrade(
        code=code, day=day,
        signal_time=t.ts, entry_time=entry_bar.ts, entry_price=p_entry, qty=qty,
        stop_price=p_stop, exit_time=exit_bar.ts, exit_price=p_exit,
        exit_reason=exit_reason, gross_pnl=gross_pnl, gross_bps=gross_bps,
    )
    return trade, []


def run_session_momentum(
        days: Mapping[tuple[str, date], Sequence[MinuteBar]],
        params: SessionMomentumParams,
        max_qty: int | None = None,
) -> SessionResult:
    """(code, day) 昇順で決定論的に処理する (入力 Mapping の反復順に依存しない)。"""
    _validate_max_qty(max_qty)
    trades: list[SessionTrade] = []
    skips: list[SessionSkip] = []
    for key in sorted(days):
        code, day = key
        trade, sk = run_session_momentum_day(code, day, days[key], params, max_qty)
        if trade is not None:
            trades.append(trade)
        skips.extend(sk)
    return SessionResult(trades=tuple(trades), skips=tuple(skips))


# ---------------------------------------------------------------- Stage1

def stage1_verdict(result: SessionResult, roundtrip_cost_bps: Decimal) -> dict:
    """Stage1 粗利判定: 平均 gross_bps > 往復コスト×2 なら pass。

    トレード0件なら pass_stage1=False・数値は None とし、理由を明示する (捏造しない)。
    """
    if (not isinstance(roundtrip_cost_bps, Decimal)
            or not roundtrip_cost_bps.is_finite() or roundtrip_cost_bps < 0):
        raise ValueError(f"roundtrip_cost_bps must be finite non-negative Decimal: "
                         f"{roundtrip_cost_bps!r}")
    threshold = roundtrip_cost_bps * 2
    trades = result.trades
    n = len(trades)
    anomalies = sum(1 for s in result.skips if s.reason == OVERNIGHT_ANOMALY)
    skip_counts: dict[str, int] = {}
    for s in result.skips:
        skip_counts[s.reason] = skip_counts.get(s.reason, 0) + 1

    by_reason: dict[str, dict] = {}
    for reason in sorted({t.exit_reason for t in trades}):
        sub = [t for t in trades if t.exit_reason == reason]
        by_reason[reason] = {"count": len(sub), "mean_gross_bps": _mean_bps(sub)}

    base = {
        "candidate_id": CANDIDATE_ID,
        "n_trades": n,
        "threshold_bps": threshold,
        "roundtrip_cost_bps": roundtrip_cost_bps,
        "exit_reason_breakdown": by_reason,
        "skip_reason_counts": dict(sorted(skip_counts.items())),
        "overnight_anomaly_count": anomalies,
    }
    if n == 0:
        base.update({
            "pass_stage1": False,
            "reason": "not_evaluated: no trades",
            "mean_gross_bps": None,
            "stop_exit_ratio": None,
            "total_gross_pnl": None,
        })
        return base
    mean_bps = result.mean_gross_bps
    n_stop = sum(1 for t in trades if t.exit_reason == EXIT_STOP)
    passed = mean_bps is not None and mean_bps > threshold
    base.update({
        "pass_stage1": passed,
        "reason": ("mean_gross_bps > 2*roundtrip_cost" if passed
                   else "mean_gross_bps <= 2*roundtrip_cost"),
        "mean_gross_bps": mean_bps,
        "stop_exit_ratio": Decimal(n_stop) / Decimal(n),
        "total_gross_pnl": result.total_gross_pnl,
    })
    return base
