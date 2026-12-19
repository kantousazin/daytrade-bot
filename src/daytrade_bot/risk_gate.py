"""Pre-Trade Risk Gate — 発注前に必ず通す独立チェック層 (実際に動く中核ロジック).

全チェックを通った注文だけが次段 (Paper / Broker) に進める。
決済注文 (is_exit=True) は、損失上限による新規停止中でも通す (逃げ道を塞がない)。
ただしブラックリスト銘柄は決済含め一切通さない (裁定: 恒久除外)。
現物限定 (2026-12-07 裁定) も同様に恒常ブロックであり、信用区分・信用取引区分付き・
売り建て (空売り) は、決済名目でも理由を問わず通さない。設定では解除できない。
C-1 差金決済ガード (2026-12-07 組み込み): 当日に往復が完了した銘柄への再買付も
恒常ブロックとする (三菱UFJ eスマート証券 公式取引ルール §12、VERIFY.md ⑥)。
"""
from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, time
from decimal import Decimal

from .blacklist import Blacklist, load_blacklist
from .portfolio_heat import allows_new_buy, heat_limits
from .sector33 import sector_for
from .sector_cluster import allows_sector_entry_by_totals
from .config import (
    CASH_MARGIN_SPOT,
    CASH_ONLY,
    RiskConfig,
)


@dataclass(frozen=True)
class OrderIntent:
    symbol: str
    side: str                     # "buy" | "sell"
    qty: int
    ref_price: Decimal            # 想定約定価格 (名目計算用)
    stop_price: Decimal | None    # エントリー時は必須。None は無防備として弾く
    is_exit: bool = False         # 保有現物の売却など、建玉の決済注文か
    limit_price: Decimal | None = None
    # kabu API の CashMargin 相当 (1=現物 / 2=信用新規 / 3=信用返済)。
    # 現物限定の恒常ブロックを発注直前に判定するため、区分を必ずここで保持する。
    cash_margin: int = CASH_MARGIN_SPOT
    margin_trade_type: int | None = None  # 信用取引区分。現物では常に None でなければならない
    opens_short: bool = False     # 売り建て (空売り) であることの明示フラグ
    # PH-3: 東証33業種コード。None/空は UNKNOWN:<symbol> (他銘柄とクラスターを共有しない)
    sector33: str | None = None

    @property
    def notional(self) -> Decimal:
        return self.ref_price * self.qty


@dataclass
class AccountState:
    day_pnl: Decimal = Decimal("0")       # 当日 実現+含み損益 (マイナスが損失)
    month_pnl: Decimal = Decimal("0")
    gross_notional: Decimal = Decimal("0")  # 現在の建玉総額
    consecutive_losses: int = 0
    consecutive_api_errors: int = 0
    # C-1 (差金決済制限): 当日買い建てて当日中に1回以上売却 (部分売却を含む)
    # した銘柄。この銘柄への同日の再買付は禁止 (買い→売り→買いは同一資金では
    # 差金決済に該当しうる。全量売却でなくても成立する)。
    # 前日保有分の売却は含めない (売り→買いの買戻しは可)。
    # 呼び出し側が約定のたびに更新し、日次で新しい AccountState を作ってリセットする。
    # 必須 (デフォルト None): 渡し忘れでガードが無言で無効化されないよう、
    # check() は None や set/frozenset 以外を fail-closed で拒否する。
    exited_today: frozenset[str] | None = None
    # 自己約定防止用: 銘柄 -> (side, limit_price or None)
    open_orders: dict[str, list[tuple[str, Decimal | None]]] = field(default_factory=dict)
    # PH-1: 元本基準ヒート (約定済建玉 + 未約定買い残注文の予約リスク合計)。
    # 呼び出し側が portfolio_heat.open_heat_capital_yen で現在状態から算出して渡す。
    open_heat_capital_yen: Decimal = Decimal("0")
    # PH-1: 当日確定損益 (決済済みトレードのみ。含み損益は含めない)
    day_realized_pnl: Decimal = Decimal("0")
    # PH-3: 業種キー -> 同時保有件数 / 元本基準ヒート (約定済建玉 + 未約定買い残注文)。
    # 業種キーは sector33.sector_for 規約 (未知銘柄は UNKNOWN:<code>)。
    # 呼び出し側が現在状態から算出して渡す (open_heat_capital_yen と同じ作法)
    open_sector_counts: Mapping[str, int] = field(default_factory=dict)
    open_sector_heat_yen: Mapping[str, Decimal] = field(default_factory=dict)


@dataclass(frozen=True)
class Decision:
    allowed: bool
    reasons: tuple[str, ...] = ()
    kill_switch_engaged: bool = False


class RiskGate:
    def __init__(self, config: RiskConfig, blacklist: Blacklist | None = None):
        self.config = config
        self.blacklist = blacklist if blacklist is not None else load_blacklist()
        self._killed_reason: str | None = None

    # --- キルスイッチ ---
    def engage_kill(self, reason: str) -> None:
        self._killed_reason = reason
        if self.config.kill_file:
            with open(self.config.kill_file, "w", encoding="utf-8") as f:
                f.write(reason + "\n")

    def kill_switch_active(self) -> bool:
        if self._killed_reason is not None:
            return True
        if self.config.kill_file and os.path.exists(self.config.kill_file):
            return True
        return False

    # --- 強制決済タイマー概念 ---
    def force_close_due(self, now: datetime) -> bool:
        """15:20 (設定値) を過ぎたら全建玉を決済すべき状態。"""
        return now.time() >= self.config.force_close_at

    def flat_confirm_due(self, now: datetime) -> bool:
        return now.time() >= self.config.flat_confirm_at

    # --- メインチェック ---
    def check(self, intent: OrderIntent, state: AccountState, now: datetime) -> Decision:
        reasons: list[str] = []
        cfg = self.config

        # ブラックリストは決済含め全面禁止 (二重防御の2層目)
        if self.blacklist.contains(intent.symbol):
            return Decision(False, (f"blacklisted symbol: {intent.symbol}",))

        # 現物限定ハードブロック (恒常・設定で解除不可)。
        # 信用区分や信用取引区分が付いた注文、売り建ては、is_exit でも例外にしない。
        if not CASH_ONLY or not cfg.cash_only:
            return Decision(False, ("cash-only policy is not active",))
        if intent.cash_margin != CASH_MARGIN_SPOT:
            return Decision(
                False,
                (f"cash-only policy: CashMargin={intent.cash_margin} is prohibited; spot only",),
            )
        if intent.margin_trade_type is not None:
            return Decision(False, ("cash-only policy: margin_trade_type must be None",))
        if intent.side not in ("buy", "sell"):
            return Decision(False, (f"unknown order side: {intent.side}",))
        if intent.opens_short or (intent.side == "sell" and not intent.is_exit):
            return Decision(False, ("cash-only policy: short selling is prohibited",))

        # キルスイッチ発動中は新規を全停止。決済のみ通す。
        # C-1 より前に置く (停止状態が理由から隠れないようにする)。
        killed = self.kill_switch_active()
        if killed and not intent.is_exit:
            return Decision(False, ("kill switch engaged",), kill_switch_engaged=True)

        # C-1 差金決済ガード (恒常・制度ブロック): 当日に売却 (部分売却含む) した
        # 当日買い銘柄への再買付 (買い→売り→買い) は、別の現金での例外も実装せず
        # 一律に通さない。建て増し (売りを挟まない買い→買い) と別銘柄は対象外。
        # 対象外 (オーバーナイト設計を持たないため): 売り→買い→売り／当日買付分を
        # 含む合算売却の現金要件 (VERIFY.md ⑥ 例2・例3)。
        if not isinstance(state.exited_today, (set, frozenset)):
            return Decision(
                False,
                ("C-1 settlement rule: exited_today state is missing or invalid",),
            )
        if intent.side == "buy" and intent.symbol in state.exited_today:
            return Decision(
                False,
                ("C-1 settlement rule: same-day re-entry is prohibited for this symbol",),
            )

        # 日次・月次損失上限に達していたら新規停止 + キルスイッチ
        if not intent.is_exit:
            if -state.day_pnl >= cfg.daily_loss_yen:
                self.engage_kill("daily loss limit reached")
                return Decision(False, ("daily loss limit reached",), kill_switch_engaged=True)
            if -state.month_pnl >= cfg.monthly_loss_yen:
                self.engage_kill("monthly loss limit reached")
                return Decision(False, ("monthly loss limit reached",), kill_switch_engaged=True)
            if state.consecutive_losses >= cfg.max_consecutive_losses:
                reasons.append("consecutive losses limit")
            if state.consecutive_api_errors >= cfg.max_consecutive_api_errors:
                reasons.append("consecutive api errors limit")

        # 時間帯ゲート: 新規は 15:18 以降禁止。決済は 15:25 プレ・クロージング前まで可
        t = now.time()
        if not intent.is_exit and t >= cfg.no_new_orders_after:
            reasons.append(f"no new orders after {cfg.no_new_orders_after}")
        if intent.is_exit and t >= time(15, 25):
            reasons.append("exit after pre-closing start (15:25)")

        if not intent.is_exit:
            # ストップ必須
            if intent.stop_price is None:
                reasons.append("entry requires stop_price")
            else:
                # 1トレードリスク = 数量 × |想定価格 - ストップ|
                per_share_risk = abs(intent.ref_price - intent.stop_price)
                trade_risk = per_share_risk * intent.qty
                if trade_risk > cfg.per_trade_risk_yen:
                    reasons.append(
                        f"per-trade risk {trade_risk} exceeds limit {cfg.per_trade_risk_yen}"
                    )
                # ストップ方向の妥当性 (買いなのにストップが上、等は設定ミス)
                if intent.side == "buy" and intent.stop_price >= intent.ref_price:
                    reasons.append("buy stop must be below ref_price")
                if intent.side == "sell" and intent.stop_price <= intent.ref_price:
                    reasons.append("sell stop must be above ref_price")
                if intent.side == "buy":
                    heat_reason = self._portfolio_heat_reason(intent, state)
                    if heat_reason is not None:
                        reasons.append(heat_reason)
                    sector_reason = self._sector_cluster_reason(intent, state)
                    if sector_reason is not None:
                        reasons.append(sector_reason)

            # 1注文の名目上限
            if intent.notional > cfg.max_single_order_yen:
                reasons.append("single order notional exceeds limit")
            # 同時保有総額の上限
            if state.gross_notional + intent.notional > cfg.max_gross_yen:
                reasons.append("gross notional would exceed limit")

            # 自己約定防止 (STP): 同一銘柄に逆方向の未約定注文がある価格帯への発注を弾く
            for open_side, open_limit in state.open_orders.get(intent.symbol, []):
                if open_side != intent.side:
                    # 指値同士で価格が交差する場合は自己約定の恐れ
                    if (
                        intent.limit_price is not None
                        and open_limit is not None
                        and (
                            (intent.side == "buy" and intent.limit_price >= open_limit)
                            or (intent.side == "sell" and intent.limit_price <= open_limit)
                        )
                    ):
                        reasons.append("self-trade prevention: crossing open opposite order")
                    elif intent.limit_price is None or open_limit is None:
                        reasons.append("self-trade prevention: opposite open order exists")

        return Decision(allowed=not reasons, reasons=tuple(reasons))

    def _portfolio_heat_reason(self, intent: OrderIntent, state: AccountState) -> str | None:
        """PH-1 ヒートゲート。新規買い (stop_price あり) のみ対象。拒否理由または None。

        状態値の不正 (非 Decimal・非有限・負のヒート) や上限算出の失敗は fail-closed。
        """
        cfg = self.config
        heat = state.open_heat_capital_yen
        realized = state.day_realized_pnl
        if not isinstance(heat, Decimal) or not heat.is_finite() or heat < 0:
            return f"portfolio_heat_limit_reached: invalid open_heat_capital_yen {heat!r}"
        if not isinstance(realized, Decimal) or not realized.is_finite():
            return f"portfolio_heat_limit_reached: invalid day_realized_pnl {realized!r}"
        try:
            limits = heat_limits(
                r_trade=cfg.per_trade_risk_yen, npos=cfg.max_positions_npos,
                capital=cfg.equity, day_realized_pnl=realized,
                daily_loss_rate=cfg.daily_loss_rate)
            new_risk = intent.qty * max(Decimal("0"), intent.ref_price - intent.stop_price)
        except (ValueError, TypeError, ArithmeticError) as exc:
            return f"portfolio_heat_limit_reached: heat limits unavailable ({exc})"
        if not allows_new_buy(open_heat=heat, new_risk=new_risk, h_eff=limits.h_eff):
            return (f"portfolio_heat_limit_reached: open_heat {heat} + new_risk {new_risk}"
                    f" > H_eff {limits.h_eff}")
        return None

    def _sector_cluster_reason(self, intent: OrderIntent, state: AccountState) -> str | None:
        """PH-3 33業種クラスターゲート。新規買い (stop_price あり) のみ対象。

        状態値の不正 (Mapping でない・負/非 int の件数・非有限/負/非 Decimal のヒート)
        や上限算出の失敗は fail-closed。決済売りはこの判定を通らない。
        """
        cfg = self.config
        prefix = "sector_cluster_limit_reached"
        counts = state.open_sector_counts
        heats = state.open_sector_heat_yen
        if not isinstance(counts, Mapping) or not isinstance(heats, Mapping):
            return f"{prefix}: invalid open_sector_counts/open_sector_heat_yen state"
        for key, n in counts.items():
            if isinstance(n, bool) or not isinstance(n, int) or n < 0:
                return f"{prefix}: invalid open_sector_counts[{key!r}] {n!r}"
        for key, h in heats.items():
            if not isinstance(h, Decimal) or not h.is_finite() or h < 0:
                return f"{prefix}: invalid open_sector_heat_yen[{key!r}] {h!r}"
        sector = sector_for({intent.symbol: intent.sector33}, intent.symbol)
        count = counts.get(sector, 0)
        heat = heats.get(sector, Decimal("0"))
        try:
            new_risk = intent.qty * max(Decimal("0"), intent.ref_price - intent.stop_price)
            ok = allows_sector_entry_by_totals(
                open_count=count, open_heat=heat, new_risk=new_risk,
                npos=cfg.max_positions_npos, r_trade=cfg.per_trade_risk_yen)
        except (ValueError, TypeError, ArithmeticError) as exc:
            return f"{prefix}: sector limits unavailable ({exc})"
        if not ok:
            return (f"{prefix}: sector {sector} open_count {count} heat {heat}"
                    f" + new_risk {new_risk} exceeds cluster limit")
        return None
