"""設定 (割合ベースのリスク上限・時間帯ゲート・コスト前提).

金額はすべて「口座資金に対する割合」で持ち、実額は equity を掛けて算出する。
フェーズ3の資金額が未決定でもコードが動くようにするための設計。
上限には設定ミスを防ぐハードシーリング (コード定数) を二重に持つ。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, time
from decimal import Decimal

# --- 現物限定 (2026-12-07 ユーザー裁定・恒常ルール) ---
# 借金なしを絶対条件とするため、全フェーズで信用取引・売り建て・空売りを禁止し、
# 現物買いと保有現物の売却だけを許可する。これは通常の設定項目ではなくコード定数であり、
# RiskConfig・設定ファイル・環境変数では解除できない。変更にはコード変更とユーザーの再裁定が必要。
CASH_ONLY = True
CASH_MARGIN_SPOT = 1                         # kabu API CashMargin: 現物
CASH_MARGIN_MARGIN_NEW = 2                   # kabu API CashMargin: 信用新規 (禁止対象の識別用)
CASH_MARGIN_MARGIN_REPAY = 3                 # kabu API CashMargin: 信用返済 (禁止対象の識別用)

# --- ハードシーリング (設定ファイルでもこれを超えられない) ---
HARD_MAX_PER_TRADE_RISK = Decimal("0.01")    # 1トレード最大損失: 資金の1%が絶対上限
HARD_MAX_DAILY_LOSS = Decimal("0.03")        # 日次最大損失: 3%
HARD_MAX_MONTHLY_LOSS = Decimal("0.10")      # 月次最大損失: 10%
HARD_MAX_SINGLE_ORDER_NOTIONAL = Decimal("1.0")   # 1注文の最大名目: 資金の100%
HARD_MAX_GROSS_NOTIONAL = Decimal("1.5")     # 同時保有総額: 資金の150% (初期は実効レバ1.0想定)
HARD_NO_NEW_ORDERS_AFTER = time(15, 18)      # 新規発注停止の最遅時刻
HARD_FORCE_CLOSE_AT = time(15, 20)           # 強制決済開始の最遅時刻


def _d(x: str) -> Decimal:
    return Decimal(x)


@dataclass(frozen=True)
class RiskConfig:
    # 明示用フラグ。True 固定であり、False を渡すと __post_init__ で拒否する (解除不可)。
    cash_only: bool = True
    equity: Decimal = _d("500000")            # 口座資金 (円)。フェーズ2までは仮想/マイクロ前提、後決め可能
    per_trade_risk_rate: Decimal = _d("0.005")   # 1トレード 0.5%
    daily_loss_rate: Decimal = _d("0.015")       # 日次 1.5%
    monthly_loss_rate: Decimal = _d("0.05")      # 月次 5%
    max_single_order_rate: Decimal = _d("0.5")   # 1注文 名目50%
    max_gross_rate: Decimal = _d("1.0")          # 同時保有総額 100%
    max_consecutive_losses: int = 5
    max_consecutive_api_errors: int = 3
    no_new_orders_after: time = time(15, 18)
    force_close_at: time = time(15, 20)
    flat_confirm_at: time = time(15, 23)     # 15:25プレ・クロージング前にノーポジ確認完了
    kill_file: str | None = None             # 指定時、このファイルが存在すれば全発注停止
    # PH-1: 同時保有上限 Npos (ポートフォリオヒート H_max = min(Npos×R, 2R) の算出に使う)
    max_positions_npos: int = 2

    def __post_init__(self) -> None:
        if not CASH_ONLY or not self.cash_only:
            raise ValueError("cash_only is permanently enforced and cannot be disabled")
        if self.equity <= 0:
            raise ValueError("equity must be positive")
        if (isinstance(self.max_positions_npos, bool)
                or not isinstance(self.max_positions_npos, int)
                or self.max_positions_npos < 1):
            raise ValueError("max_positions_npos must be an int >= 1")
        checks = [
            (self.per_trade_risk_rate, HARD_MAX_PER_TRADE_RISK, "per_trade_risk_rate"),
            (self.daily_loss_rate, HARD_MAX_DAILY_LOSS, "daily_loss_rate"),
            (self.monthly_loss_rate, HARD_MAX_MONTHLY_LOSS, "monthly_loss_rate"),
            (self.max_single_order_rate, HARD_MAX_SINGLE_ORDER_NOTIONAL, "max_single_order_rate"),
            (self.max_gross_rate, HARD_MAX_GROSS_NOTIONAL, "max_gross_rate"),
        ]
        for value, ceiling, name in checks:
            if value <= 0 or value > ceiling:
                raise ValueError(f"{name}={value} is outside (0, {ceiling}]")
        if self.no_new_orders_after > HARD_NO_NEW_ORDERS_AFTER:
            raise ValueError("no_new_orders_after is later than hard ceiling 15:18")
        if self.force_close_at > HARD_FORCE_CLOSE_AT:
            raise ValueError("force_close_at is later than hard ceiling 15:20")
        if not (self.no_new_orders_after < self.force_close_at < self.flat_confirm_at):
            raise ValueError("time gates must satisfy no_new < force_close < flat_confirm")

    # 実額換算
    @property
    def per_trade_risk_yen(self) -> Decimal:
        return self.equity * self.per_trade_risk_rate

    @property
    def daily_loss_yen(self) -> Decimal:
        return self.equity * self.daily_loss_rate

    @property
    def monthly_loss_yen(self) -> Decimal:
        return self.equity * self.monthly_loss_rate

    @property
    def max_single_order_yen(self) -> Decimal:
        return self.equity * self.max_single_order_rate

    @property
    def max_gross_yen(self) -> Decimal:
        return self.equity * self.max_gross_rate


# CM-1 / コストモデル M1: 片道コストの下限率 (5.0bps)。
# 片道コスト = max(tick_size × slippage_ticks, price × ONE_WAY_COST_FLOOR_RATE) × cost_multiplier。
# TOPIX500 の細かい呼値 (例: 1000円以下で0.1円) ではティック基準だけだと片道コストが
# 価格比で過小になるため、価格比 5.0bps を下限として保守側に寄せる。
ONE_WAY_COST_FLOOR_RATE: Decimal = _d("0.0005")


@dataclass(frozen=True)
class CostConfig:
    """バックテスト用コスト前提 (VERIFY/REPORT準拠)."""
    slippage_ticks: int = 2                  # 往復ではなく片道あたりの想定スリッページ (ティック)
    commission_per_order_yen: Decimal = _d("0")  # SOR前提0円。ただし設定可能
    cost_multiplier: Decimal = _d("1")       # G1判定時は 2 を指定して2倍負荷で評価する
    # CM-1 / M1: 片道コストの価格比下限 (既定 5.0bps = ONE_WAY_COST_FLOOR_RATE)
    one_way_cost_floor_rate: Decimal = ONE_WAY_COST_FLOOR_RATE


# J-Quants 銘柄マスタの ScaleCat のうち TOPIX500 構成銘柄（TOPIX100 + TOPIX Mid400）に該当する区分
TOPIX500_SCALE_CATEGORIES: frozenset[str] = frozenset(
    {
        "TOPIX Core30",
        "TOPIX Large70",
        "TOPIX Mid400",
    }
)

# JPX公式「呼値の単位 | 内国株の売買制度」（2026-12-07確認、ETF等は対象外）
# 各タプルは (値段の上限[以下], TOPIX500構成銘柄の呼値, その他の銘柄の呼値)
# 注: 2027年3月1日から流動性指標ベースの呼値制度へ変更予定（現時点では未実装）
_JPX_TICK_TABLE: tuple[tuple[Decimal, Decimal, Decimal], ...] = (
    (_d("1000"), _d("0.1"), _d("1")),
    (_d("3000"), _d("0.5"), _d("1")),
    (_d("5000"), _d("1"), _d("5")),
    (_d("10000"), _d("1"), _d("10")),
    (_d("30000"), _d("5"), _d("10")),
    (_d("50000"), _d("10"), _d("50")),
    (_d("100000"), _d("10"), _d("100")),
    (_d("300000"), _d("50"), _d("100")),
    (_d("500000"), _d("100"), _d("500")),
    (_d("1000000"), _d("100"), _d("1000")),
    (_d("3000000"), _d("500"), _d("1000")),
    (_d("5000000"), _d("1000"), _d("5000")),
    (_d("10000000"), _d("1000"), _d("10000")),
    (_d("30000000"), _d("5000"), _d("10000")),
    (_d("50000000"), _d("10000"), _d("50000")),
)
_JPX_TICK_OVER_50M_TOPIX500: Decimal = _d("10000")
_JPX_TICK_OVER_50M_OTHER: Decimal = _d("100000")


# 2027-03-01 から呼値制度が流動性指標ベースへ変更予定。新制度表は未確定のため未登録で、
# この日以後の on_date を指定した tick_size は旧表へ黙って倒さず ValueError で fail-closed する。
TICK_REGIME_SWITCH_DATE: date = date(2027, 3, 1)


def is_topix500_scale_category(scale_cat: str | None) -> bool:
    """J-Quants の ScaleCat が TOPIX500 構成銘柄か判定する。"""
    return scale_cat is not None and scale_cat in TOPIX500_SCALE_CATEGORIES


def tick_size(price: Decimal, *, is_topix500: bool = False,
              on_date: date | None = None) -> Decimal:
    """東証（内国株）の呼値の単位を JPX 公式表に基づき返す。

    既定は「その他の銘柄」（is_topix500=False）とし、従来の1引数呼び出しとの
    後方互換および保守的なコスト評価を維持する。
    on_date: 評価対象の営業日。TICK_REGIME_SWITCH_DATE (2027-03-01) 以後は新制度表が
    未登録のため ValueError (fail-closed)。None または境界前は現行表を使う。
    """
    if on_date is not None and on_date >= TICK_REGIME_SWITCH_DATE:
        raise ValueError(
            f"tick regime for {on_date.isoformat()} is not registered "
            f"(new JPX tick rules from {TICK_REGIME_SWITCH_DATE.isoformat()})")
    if not price.is_finite() or price <= 0:
        raise ValueError(f"price must be a finite positive Decimal, got {price!r}")

    for upper, topix500_tick, other_tick in _JPX_TICK_TABLE:
        if price <= upper:
            return topix500_tick if is_topix500 else other_tick

    return _JPX_TICK_OVER_50M_TOPIX500 if is_topix500 else _JPX_TICK_OVER_50M_OTHER
