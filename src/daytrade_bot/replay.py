"""HistoricalReplay — 分足リプレイ本体 (REPLAY_DESIGN.md の実装).

設計の正は REPLAY_DESIGN.md。要点:
  - 壁時計1分イベント駆動 (R-1追補1): 確定時刻 T を 09:01..11:31 / 12:31..15:31 と
    進め、バー欠落銘柄でも時刻イベント (時間ゲート等) は必ず発火する。
  - 因果律: バー t の終値で確定したシグナルは次バー以降 (ts >= T) でのみ約定判定する。
    同一バー内約定は構造的に起きない。
  - ORB は現物ロングのみ。下抜け (売り) シグナルは生成しない。
  - レンジは壁時計区間 [09:00, 09:00+range_minutes) の実在バーから算出し、
    avg_volume の分母は実在バー数ではなく range_minutes (壁時計分数)。
  - ストップ価格 = or_high - stop_fraction * or_width (REPLAY_DESIGN 前半 §4.3)。
    同一バーでストップと利確が両方当たれば Stop-First + 曖昧フラグ。
  - 時間ゲート: 15:18 新規停止 / 15:20 強制決済 / 15:23 ノーポジ確認。
    強制決済は 15:20 以降の最初に出現する実在バーの open で約定し、
    15:30 バーでの約定は FORCE_CLOSE_1530_FALLBACK、決済不能は OVERNIGHT_ANOMALY
    として異常隔離し通常の成績統計から除外する。
  - C-1 (差金決済制限): 当日約定した銘柄は同日再エントリー禁止。
    売却代金は同日の別銘柄の買付に再利用できる。
  - サイジング (G1数理連立): R_trade = min(0.005*C2, 15000/k)。
    alpha_stop は IS 区間でロックし Pmax を固定する。日次サブユニバースは
    前営業日終値 <= Pmax の銘柄のみ (当日終値での判定は未来参照のため禁止)。
    1単元 (100株) の想定最大損失 (コスト込み) が R_trade を超えれば見送る。
  - 出来高参加率キャップ (G1要件, 2026-12-07 agy Carbon High 設計で確定):
    エントリー約定のみに適用し、エグジット (ストップ/強制決済) には適用しない
    (決済優越)。キャップは「同日の前実在バーの出来高 x 参加率」を100株単位へ
    切り下げて算出する。当バーの出来高は約定判定 (open) 時点で未確定のため
    参照しない (未来参照防止)。超過分は翌実在バーへ繰り越し、部分約定は
    ポジションへ累積加算する (取得価格は株数加重平均, entry_time は初回約定
    バーを維持)。ストップ成立・15:18ゲートで未約定残は取消し、キャップ起因の
    失効は rejected_counts に volume_cap_* として終端記録する。
  - 現金不足時の挙動 (仕様明記, agy volcap-fix-review MINOR-3): キャップ無効
    (rate=None) 時は全量買えなければ0株取消 (All-or-Nothing)、キャップ有効時は
    キャップ未発動でも買える単元まで切り下げて部分約定し残は終端破棄する。
    両モードの比較では現金制約が効くケースで差分が生じうる点に注意。

現物限定 (CASH_ONLY) は config.py の恒常ルールに従い、本モジュールでも
BUY 以外の新規注文を一切生成しない。
"""
from __future__ import annotations

from dataclasses import dataclass, field, replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from enum import StrEnum
from typing import Iterable, Mapping, Sequence
from zoneinfo import ZoneInfo

from .backtester import CostModel
from .config import CASH_ONLY, CostConfig, RiskConfig, tick_size
from .strategy_orb import MinuteBar, OrbParams

JST = ZoneInfo("Asia/Tokyo")
LOT_SIZE = 100


class CashOnlyViolationError(RuntimeError):
    """現物限定 (ロングのみ) に反する注文が要求された場合の異常終了。"""


class AmbiguityFlag(StrEnum):
    NONE = "none"
    BOTH_HIT_STOP_ASSUMED = "both_hit_stop_assumed"
    ENTRY_BAR_STOP_HIT = "entry_bar_stop_hit"


class ExitReason(StrEnum):
    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"
    FORCE_CLOSE_1520 = "force_close_1520"
    FORCE_CLOSE_1530_FALLBACK = "force_close_1530_fallback"


class RejectReason(StrEnum):
    SAME_DAY_REENTRY_C1 = "same_day_reentry_c1"
    RISK_OVER_R_TRADE = "risk_over_r_trade"
    INSUFFICIENT_CASH = "insufficient_cash"
    MAX_POSITIONS_REACHED = "max_positions_reached"
    AFTER_ENTRY_CUTOFF_1518 = "after_entry_cutoff_1518"
    OVER_PMAX = "over_pmax"
    VOLUME_CAP_UNFILLED = "volume_cap_unfilled"
    VOLUME_CAP_PARTIAL_UNFILLED = "volume_cap_partial_unfilled"
    STOP_ALREADY_BREACHED = "stop_already_breached"


# ---------------------------------------------------------------- G1 数理連立

@dataclass(frozen=True)
class G1MathConfig:
    capital_c2: Decimal
    loss_streak_k: int = 6           # k >= 6 (推奨10)
    max_positions_npos: int = 2      # Npos >= 2
    min_subuniverse_size: int = 20

    def __post_init__(self) -> None:
        if self.capital_c2 <= 0:
            raise ValueError("capital_c2 must be positive")
        if self.loss_streak_k < 6:
            raise ValueError("k must be >= 6")
        if self.max_positions_npos < 2:
            raise ValueError("Npos must be >= 2")

    @property
    def r_trade(self) -> Decimal:
        return min(Decimal("0.005") * self.capital_c2,
                   Decimal("15000") / Decimal(self.loss_streak_k))


@dataclass(frozen=True)
class LockedSizingParams:
    """IS 区間で確定し OOS へ不変のまま渡すサイジング定数。"""
    r_trade: Decimal
    alpha_stop_p75: Decimal
    p_max: Decimal


def lock_sizing_from_is(is_stop_ratios: Sequence[Decimal],
                        math_cfg: G1MathConfig) -> LockedSizingParams:
    """IS 区間のストップ幅比率から alpha_stop (75パーセンタイル) と Pmax をロックする。

    OOS 区間のデータで再計算することは未来リークになるため、この関数に渡す
    系列は IS 区間のものだけに限る (呼び出し側の規律)。
    """
    if not is_stop_ratios:
        raise ValueError("is_stop_ratios must not be empty")
    ordered = sorted(is_stop_ratios)
    # nearest-rank 法
    rank = (3 * len(ordered) + 3) // 4  # ceil(0.75 * n), 1-indexed
    alpha = ordered[min(rank, len(ordered)) - 1]
    if alpha <= 0:
        raise ValueError("alpha_stop must be positive")
    p_max = min(math_cfg.r_trade / (Decimal(LOT_SIZE) * alpha),
                math_cfg.capital_c2 / (Decimal(LOT_SIZE) * math_cfg.max_positions_npos))
    return LockedSizingParams(r_trade=math_cfg.r_trade, alpha_stop_p75=alpha, p_max=p_max)


# ---------------------------------------------------------------- 入出力型

@dataclass(frozen=True)
class EngineConfig:
    min_or_bars: int = 10                       # 寄付きレンジ成立に必要な実在バー数
    require_open_bar: bool = True               # 09:00 バー欠落の日は対象外
    take_profit_rr: Decimal | None = None       # 利確 = entry_ref + rr*(entry_ref-stop)。既定は利確なし
    # G1出来高参加率キャップ (前実在バー出来高に対する上限)。None は無効化 (A/B比較用)
    volume_participation_rate: Decimal | None = Decimal("0.10")

    def __post_init__(self) -> None:
        if self.volume_participation_rate is not None:
            if not (Decimal("0") < self.volume_participation_rate <= Decimal("1")):
                raise ValueError("volume_participation_rate must be in (0, 1] or None")


def _volume_cap_qty(prev_volume: int, rate: Decimal) -> int:
    """前実在バー出来高 x 参加率を100株単位へ切り下げた約定上限株数。"""
    if prev_volume <= 0:
        return 0
    lots = int((Decimal(prev_volume) * rate) // Decimal(LOT_SIZE))
    return max(0, lots * LOT_SIZE)


@dataclass(frozen=True)
class DayInput:
    trading_date: date
    bars_by_code: Mapping[str, Sequence[MinuteBar]]
    prev_closes: Mapping[str, Decimal]          # 前営業日終値 (生値)。当日終値は渡さない


@dataclass(frozen=True)
class ReplayTrade:
    code: str
    trading_date: date
    qty: int
    entry_time: datetime
    exit_time: datetime
    entry_ref: Decimal
    exit_ref: Decimal
    entry_exec_price: Decimal
    exit_exec_price: Decimal
    net_pnl: Decimal
    exit_reason: ExitReason
    ambiguity: AmbiguityFlag


@dataclass(frozen=True)
class ReplayEvent:
    kind: str            # FORCED_EXIT_DELAYED / OVERNIGHT_ANOMALY / SUBUNIVERSE_SHORTAGE
    trading_date: date
    code: str | None
    at: datetime | None


@dataclass(frozen=True)
class ReplayResult:
    trades: tuple[ReplayTrade, ...]
    rejected_counts: Mapping[str, int]
    events: tuple[ReplayEvent, ...]
    subuniverse_shortage_days: tuple[date, ...]
    eod_leak_days: tuple[date, ...]
    ambiguous_ratio: Decimal
    net_profit: Decimal
    profit_factor: Decimal | None
    max_drawdown: Decimal


# ---------------------------------------------------------------- 内部状態

@dataclass
class _PendingEntry:
    code: str
    effective_from: datetime     # この時刻以降のバー (ts >= effective_from) で約定判定
    stop_price: Decimal
    entry_ref: Decimal           # シグナルバーの終値 (サイジング推定用)
    qty: int                     # 未約定残株数 (100株の正整数倍、部分約定ごとに減算)
    initial_qty: int = 0         # 発注時の当初株数 (0 の場合は qty で初期化)
    filled_qty: int = 0          # 累積約定済み株数
    was_volume_capped: bool = False  # 一度でも出来高キャップ制限を受けたか

    def __post_init__(self) -> None:
        if self.initial_qty == 0:
            self.initial_qty = self.qty


@dataclass
class _Position:
    code: str
    qty: int
    entry_time: datetime         # 初回約定バーの時刻 (部分約定の加算でも不変)
    entry_ref: Decimal
    entry_exec_price: Decimal    # 株数加重平均の取得価格
    stop_price: Decimal
    tp_price: Decimal | None
    entry_commission: Decimal    # 累積 (部分約定ごとに加算)
    entry_cost_total: Decimal = Decimal("0")  # 加重平均算出用の累積取得原価
    forced_exit: bool = False    # 15:20 強制決済注文が有効


def _clock_times(day: date) -> list[datetime]:
    """確定時刻 T の列: 09:01..11:31 と 12:31..15:31 (バー ts = T-1分)。"""
    out: list[datetime] = []
    for start, end in ((time(9, 1), time(11, 31)), (time(12, 31), time(15, 31))):
        t = datetime.combine(day, start, tzinfo=JST)
        last = datetime.combine(day, end, tzinfo=JST)
        while t <= last:
            out.append(t)
            t += timedelta(minutes=1)
    return out


def _opening_range(bars: Sequence[MinuteBar], params: OrbParams,
                   cfg: EngineConfig) -> tuple[Decimal, Decimal, Decimal] | None:
    """壁時計区間 [09:00, 09:00+range_minutes) の実在バーからレンジを算出する。

    avg_volume の分母は実在バー数ではなく range_minutes (壁時計) を使う。
    """
    if not bars:
        return None
    day = bars[0].ts.date()
    start = datetime.combine(day, time(9, 0), tzinfo=JST)
    end = start + timedelta(minutes=params.range_minutes)
    window = [b for b in bars if start <= b.ts < end]
    if cfg.require_open_bar and not any(b.ts == start for b in window):
        return None
    if len(window) < cfg.min_or_bars:
        return None
    high = max(b.high for b in window)
    low = min(b.low for b in window)
    if high - low <= 0:
        return None
    avg_volume = Decimal(sum(b.volume for b in window)) / Decimal(params.range_minutes)
    if avg_volume <= 0:
        return None
    return high, low, avg_volume


# ---------------------------------------------------------------- エンジン

def run_historical_replay(
    days: Iterable[DayInput],
    orb_params: OrbParams = OrbParams(),
    cost_cfg: CostConfig = CostConfig(),
    risk_cfg: RiskConfig | None = None,
    math_cfg: G1MathConfig | None = None,
    locked: LockedSizingParams | None = None,
    engine_cfg: EngineConfig = EngineConfig(),
) -> ReplayResult:
    if not CASH_ONLY:
        raise CashOnlyViolationError("CASH_ONLY must be True")
    risk_cfg = risk_cfg or RiskConfig()
    if math_cfg is None or locked is None:
        raise ValueError("math_cfg and locked sizing params are required")
    cost_model = CostModel(cost_cfg)

    cash = math_cfg.capital_c2
    trades: list[ReplayTrade] = []
    rejected: dict[str, int] = {}
    events: list[ReplayEvent] = []
    shortage_days: list[date] = []
    leak_days: list[date] = []

    def reject(reason: RejectReason) -> None:
        rejected[reason.value] = rejected.get(reason.value, 0) + 1

    for day in days:
        d = day.trading_date
        # 入力防御 (fail-closed): 当日以外のバーは除外し、同一 ts の重複バーは
        # 辞書上書きで当バー出来高が前バー参照へ混入する (未来参照) ため例外にする
        cleaned_bars: dict[str, list[MinuteBar]] = {}
        for code, bars in day.bars_by_code.items():
            seen_ts: set[datetime] = set()
            lst: list[MinuteBar] = []
            for b in bars:
                # tzなし/値域異常のバーはサイレント無視や ZeroDivision を招くため fail-closed
                # (agy volcap-fix2-review MINOR-2/3: OHLC 全項目・有限性・整合性と
                #  utcoffset まで検証し、ts は JST へ正規化して格納する)
                if b.ts.tzinfo is None or b.ts.tzinfo.utcoffset(b.ts) is None:
                    raise ValueError(f"bar ts must be timezone-aware for {code}: {b.ts}")
                prices = (b.open, b.high, b.low, b.close)
                if (any(not p.is_finite() for p in prices)
                        or any(p <= 0 for p in prices) or b.volume < 0
                        or b.high < b.low
                        or b.high < b.open or b.high < b.close
                        or b.low > b.open or b.low > b.close):
                    raise ValueError(f"invalid bar values for {code}: {b.ts}")
                ts_jst = b.ts.astimezone(JST)
                if ts_jst.date() != d:
                    continue
                if ts_jst in seen_ts:
                    raise ValueError(f"duplicate bar ts for {code}: {b.ts}")
                seen_ts.add(ts_jst)
                lst.append(replace(b, ts=ts_jst))
            cleaned_bars[code] = lst
        bars_by_code: dict[str, dict[datetime, MinuteBar]] = {
            code: {b.ts: b for b in bars} for code, bars in cleaned_bars.items()
        }
        sorted_bars: dict[str, list[MinuteBar]] = {
            code: sorted(bars, key=lambda b: b.ts) for code, bars in cleaned_bars.items()
        }
        # 日次サブユニバース: 前営業日終値 <= Pmax のみ (当日終値は使わない)
        eligible: set[str] = set()
        for code in day.bars_by_code:
            if not cleaned_bars[code]:
                continue  # 当日バーが全て除外された銘柄は母数に含めない
            prev = day.prev_closes.get(code)
            if prev is not None and prev <= locked.p_max:
                eligible.add(code)
        if len(eligible) < math_cfg.min_subuniverse_size:
            shortage_days.append(d)
            events.append(ReplayEvent("SUBUNIVERSE_SHORTAGE", d, None, None))

        ranges: dict[str, tuple[Decimal, Decimal, Decimal] | None] = {
            code: _opening_range(sorted_bars[code], orb_params, engine_cfg)
            for code in day.bars_by_code
        }
        # 出来高キャップ参照用: 各バーについて同日の前実在バーの出来高 (因果参照)
        prev_volume_by_code: dict[str, dict[datetime, int | None]] = {}
        for code, bars in sorted_bars.items():
            mapping: dict[datetime, int | None] = {}
            prev_vol: int | None = None
            for b in bars:
                mapping[b.ts] = prev_vol
                prev_vol = b.volume
            prev_volume_by_code[code] = mapping
        entered_today: set[str] = set()   # C-1: 当日約定した銘柄
        pending: dict[str, _PendingEntry] = {}
        positions: dict[str, _Position] = {}
        delayed_recorded = False

        def close_position(pos: _Position, exit_time: datetime, exit_ref: Decimal,
                           reason: ExitReason, ambiguity: AmbiguityFlag) -> None:
            nonlocal cash
            exit_exec = cost_model.market_fill_price("sell", exit_ref)
            exit_commission = cost_model.commission(1)
            # entry_exec_price (加重平均) の Decimal 除算丸めで cash と乖離しないよう
            # 累積取得原価ベースで厳密に算出する (sum(net_pnl) == cash 変動)
            net = exit_exec * pos.qty - pos.entry_cost_total - pos.entry_commission - exit_commission
            cash += exit_exec * pos.qty - exit_commission
            trades.append(ReplayTrade(
                code=pos.code, trading_date=d, qty=pos.qty,
                entry_time=pos.entry_time, exit_time=exit_time,
                entry_ref=pos.entry_ref, exit_ref=exit_ref,
                entry_exec_price=pos.entry_exec_price, exit_exec_price=exit_exec,
                net_pnl=net, exit_reason=reason, ambiguity=ambiguity))
            del positions[pos.code]
            # 決済成立で同一注文の未約定残 (出来高キャップ繰り越し分) は即時取消す
            remainder = pending.pop(pos.code, None)
            if remainder is not None and remainder.was_volume_capped:
                reject(RejectReason.VOLUME_CAP_PARTIAL_UNFILLED)
                events.append(ReplayEvent("CANCELLED_UNFILLED", d, pos.code, exit_time))

        for t_now in _clock_times(d):
            bar_ts = t_now - timedelta(minutes=1)
            gate_close = datetime.combine(d, risk_cfg.no_new_orders_after, tzinfo=JST)
            gate_force = datetime.combine(d, risk_cfg.force_close_at, tzinfo=JST)
            gate_flat = datetime.combine(d, risk_cfg.flat_confirm_at, tzinfo=JST)

            # 2) 既存注文の約定判定 (エントリーは ts >= effective_from の実在バーのみ)
            for code in sorted(pending):
                order = pending[code]
                if bar_ts < order.effective_from:
                    continue
                bar = bars_by_code[code].get(bar_ts)
                if bar is None:
                    continue  # 欠落分は約定しない (次の実在バーへ繰り越し)
                if bar_ts >= gate_close:
                    continue  # 15:18 以降のバーでは新規約定させない (ゲートで取消し)
                existing = positions.get(code)
                if existing is not None and bar.open <= existing.stop_price:
                    continue  # 寄りギャップダウン: 買い増しせずステップ3のストップ決済に委ねる
                if (existing is not None and existing.tp_price is not None
                        and bar.open >= existing.tp_price):
                    continue  # 利確水準超え始値: 買い増しせずステップ3の利確決済に委ねる (往復損失防止)
                if existing is None and bar.open <= order.stop_price:
                    # 未約定のままストップ水準を割った始値では新規約定しない
                    # (約定と同時に即ストップ決済になる往復損失を構造的に防ぐ)
                    reject(RejectReason.STOP_ALREADY_BREACHED)
                    if order.was_volume_capped:
                        events.append(ReplayEvent("CANCELLED_UNFILLED", d, code, bar_ts))
                    del pending[code]
                    continue
                entry_exec = cost_model.market_fill_price("buy", bar.open)
                rate = engine_cfg.volume_participation_rate
                discard_remainder = False
                if rate is None:
                    fill_qty = order.qty
                    if entry_exec * fill_qty + cost_model.commission(1) > cash:
                        reject(RejectReason.INSUFFICIENT_CASH)
                        del pending[code]
                        continue
                else:
                    prev_vol = prev_volume_by_code[code].get(bar_ts)
                    cap_qty = 0 if prev_vol is None else _volume_cap_qty(prev_vol, rate)
                    if cap_qty < order.qty:
                        order.was_volume_capped = True
                    fill_qty = min(order.qty, cap_qty)
                    if fill_qty == 0:
                        events.append(ReplayEvent("VOLUME_CAP_CARRYOVER", d, code, bar_ts))
                        continue  # 約定0株で翌実在バーへ繰り越し
                    # 現金で買える単元まで切り下げる (O(1) 算出)。
                    # 切り下げが発生したら残は繰り越さずその場で破棄する
                    # (設計7: 残のみ破棄し既約定ポジションは維持)。
                    # キャップ未発動の初回注文でも同じ規則で統一し、
                    # 残のサイレント消滅・15:18での誤分類を防ぐ
                    affordable = int(
                        (cash - cost_model.commission(1)) // entry_exec
                        // Decimal(LOT_SIZE)) * LOT_SIZE
                    if affordable < fill_qty:
                        discard_remainder = True
                        fill_qty = max(0, affordable)
                    if fill_qty < LOT_SIZE:
                        reject(RejectReason.INSUFFICIENT_CASH)
                        if order.was_volume_capped:
                            events.append(ReplayEvent("CANCELLED_UNFILLED", d, code, bar_ts))
                        del pending[code]
                        continue
                entry_commission = cost_model.commission(1)
                cash -= entry_exec * fill_qty + entry_commission
                order.filled_qty += fill_qty
                order.qty -= fill_qty
                if existing is None:
                    tp_price = None
                    if engine_cfg.take_profit_rr is not None:
                        tp_price = order.entry_ref + engine_cfg.take_profit_rr * (order.entry_ref - order.stop_price)
                    positions[code] = _Position(
                        code=code, qty=fill_qty, entry_time=bar_ts,
                        entry_ref=bar.open, entry_exec_price=entry_exec,
                        stop_price=order.stop_price, tp_price=tp_price,
                        entry_commission=entry_commission,
                        entry_cost_total=entry_exec * fill_qty)
                else:
                    existing.qty += fill_qty
                    existing.entry_cost_total += entry_exec * fill_qty
                    existing.entry_exec_price = existing.entry_cost_total / existing.qty
                    existing.entry_commission += entry_commission
                entered_today.add(code)
                if discard_remainder and order.qty > 0:
                    # 現金不足で切り下げた残は終端破棄 (記録なしの消滅を禁止)
                    reject(RejectReason.INSUFFICIENT_CASH)
                    if order.was_volume_capped:
                        events.append(ReplayEvent("CANCELLED_UNFILLED", d, code, bar_ts))
                    del pending[code]
                elif order.qty == 0:
                    del pending[code]
                else:
                    events.append(ReplayEvent("ENTRY_PARTIAL_FILL", d, code, bar_ts))

            # 3) ストップ / 利確判定 (既存ポジション + この時刻に約定したポジション)
            for code in sorted(positions):
                pos = positions[code]
                if pos.forced_exit:
                    continue  # 強制決済注文が優先 (ステップ2の強制約定で処理)
                bar = bars_by_code[code].get(bar_ts)
                if bar is None or bar_ts < pos.entry_time:
                    continue
                stop_hit = bar.low <= pos.stop_price
                tp_hit = (pos.tp_price is not None
                          and bar.high >= pos.tp_price + tick_size(pos.tp_price))
                if stop_hit:
                    exit_ref = bar.open if bar.open <= pos.stop_price else pos.stop_price
                    if tp_hit:
                        flag = AmbiguityFlag.BOTH_HIT_STOP_ASSUMED
                    elif bar_ts == pos.entry_time:
                        flag = AmbiguityFlag.ENTRY_BAR_STOP_HIT
                    else:
                        flag = AmbiguityFlag.NONE
                    close_position(pos, bar_ts, exit_ref, ExitReason.STOP_LOSS, flag)
                elif tp_hit:
                    close_position(pos, bar_ts, pos.tp_price, ExitReason.TAKE_PROFIT,
                                   AmbiguityFlag.NONE)

            # 強制決済の約定判定 (15:20 以降の最初に出現する実在バーの open)
            for code in sorted(positions):
                pos = positions[code]
                if not pos.forced_exit:
                    continue
                bar = bars_by_code[code].get(bar_ts)
                if bar is None or bar_ts < gate_force:
                    continue
                reason = (ExitReason.FORCE_CLOSE_1530_FALLBACK
                          if bar_ts.time() == time(15, 30) else ExitReason.FORCE_CLOSE_1520)
                close_position(pos, bar_ts, bar.open, reason, AmbiguityFlag.NONE)

            # 4) 時間ゲート
            if t_now == gate_close:
                for code in sorted(pending):
                    order = pending[code]
                    if order.was_volume_capped:
                        reject(RejectReason.VOLUME_CAP_UNFILLED
                               if order.filled_qty == 0
                               else RejectReason.VOLUME_CAP_PARTIAL_UNFILLED)
                        events.append(ReplayEvent("CANCELLED_UNFILLED", d, code, t_now))
                    else:
                        reject(RejectReason.AFTER_ENTRY_CUTOFF_1518)
                pending.clear()
            if t_now == gate_force:
                for pos in positions.values():
                    pos.forced_exit = True
            if t_now == gate_flat and positions and not delayed_recorded:
                delayed_recorded = True
                for code in sorted(positions):
                    events.append(ReplayEvent("FORCED_EXIT_DELAYED", d, code, t_now))

            # 5)+6) シグナル判定と新規発注 (15:18 未満のみ)
            if t_now >= gate_close:
                continue
            range_end = datetime.combine(d, time(9, 0), tzinfo=JST) + timedelta(
                minutes=orb_params.range_minutes)
            if t_now <= range_end:
                continue
            candidates: list[tuple[Decimal, str, _PendingEntry]] = []
            for code in sorted(eligible):
                if code in entered_today or code in pending or code in positions:
                    continue  # C-1: 当日約定済み銘柄は同日再エントリー禁止
                rng = ranges[code]
                if rng is None:
                    continue
                or_high, _or_low, avg_volume = rng
                bar = bars_by_code[code].get(bar_ts)
                if bar is None:
                    continue
                if not (bar.close > or_high
                        and Decimal(bar.volume) >= avg_volume * orb_params.volume_multiplier):
                    continue
                stop_price = or_high - orb_params.stop_fraction * (or_high - _or_low)
                if stop_price >= bar.close:
                    continue
                # サイジング: 1単元の想定最大損失 (コスト込み) で判定する
                entry_est = cost_model.market_fill_price("buy", bar.close)
                exit_at_stop = cost_model.market_fill_price("sell", stop_price)
                loss_per_share = entry_est - exit_at_stop
                if loss_per_share <= 0:
                    continue
                lot_loss = loss_per_share * LOT_SIZE + cost_model.commission(2)
                if lot_loss > locked.r_trade:
                    reject(RejectReason.RISK_OVER_R_TRADE)
                    continue
                lots_by_risk = int(locked.r_trade // lot_loss)
                lots_by_cash = int(cash // (entry_est * LOT_SIZE + cost_model.commission(1)))
                lots = min(lots_by_risk, lots_by_cash)
                if lots <= 0:
                    reject(RejectReason.INSUFFICIENT_CASH)
                    continue
                if len(set(positions) | set(pending)) >= math_cfg.max_positions_npos:
                    reject(RejectReason.MAX_POSITIONS_REACHED)
                    continue
                order = _PendingEntry(code=code, effective_from=t_now,
                                      stop_price=stop_price, entry_ref=bar.close,
                                      qty=lots * LOT_SIZE)
                candidates.append((Decimal(bar.volume) / avg_volume, code, order))
            # 決定論的順序: 出来高倍率降順 → コード昇順
            candidates.sort(key=lambda c: (-c[0], c[1]))
            for _ratio, code, order in candidates:
                if len(set(positions) | set(pending)) >= math_cfg.max_positions_npos:
                    reject(RejectReason.MAX_POSITIONS_REACHED)
                    continue
                pending[code] = order

        # 日跨ぎ: 残存ポジションは異常隔離 (統計から除外)
        if positions:
            leak_days.append(d)
            for code in sorted(positions):
                events.append(ReplayEvent("OVERNIGHT_ANOMALY", d, code, None))

    gross_profit = sum((t.net_pnl for t in trades if t.net_pnl > 0), Decimal("0"))
    gross_loss = -sum((t.net_pnl for t in trades if t.net_pnl < 0), Decimal("0"))
    # PF: 損失ゼロで利益ありなら +Infinity (全勝)。利益も損失もゼロなら None。
    # g1_runner.compute_metrics と定義を一致させること (一致検証で担保)。
    if gross_loss > 0:
        pf = gross_profit / gross_loss
    elif gross_profit > 0:
        pf = Decimal("Infinity")
    else:
        pf = None
    equity = Decimal("0")
    peak = Decimal("0")
    max_dd = Decimal("0")
    for t in trades:
        equity += t.net_pnl
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    ambiguous = sum(1 for t in trades if t.ambiguity != AmbiguityFlag.NONE)
    ratio = (Decimal(ambiguous) / Decimal(len(trades))) if trades else Decimal("0")
    return ReplayResult(
        trades=tuple(trades), rejected_counts=rejected, events=tuple(events),
        subuniverse_shortage_days=tuple(shortage_days), eod_leak_days=tuple(leak_days),
        ambiguous_ratio=ratio, net_profit=sum((t.net_pnl for t in trades), Decimal("0")),
        profit_factor=pf, max_drawdown=max_dd)
