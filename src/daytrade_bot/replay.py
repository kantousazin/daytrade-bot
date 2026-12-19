"""HistoricalReplay — 分足リプレイ本体 (REPLAY_DESIGN.md の実装).

設計の正は REPLAY_DESIGN.md。要点:
  - 壁時計1分イベント駆動 (R-1追補1): 確定時刻 T を 09:01..11:31 / 12:31..15:31 と
    進め、バー欠落銘柄でも時刻イベント (時間ゲート等) は必ず発火する。
  - 因果律: バー t の終値で確定したシグナルは次バー以降 (ts >= T) でのみ約定判定する。
    同一バー内約定は構造的に起きない。
  - ORB は現物ロングのみ。下抜け (売り) シグナルは生成しない。
  - レンジ窓 (RW-1): 初値成立足時刻 t_open (>=09:00 の当日最初の実在バー) 起点の
    実時間半開区間 [t_open, t_open+range_minutes) の実在バーから算出し (行数スライス禁止)、
    t_end=t_open+range_minutes が 11:30 超なら対象外。シグナル判定は銘柄ごとに t_now > t_end。
    avg_volume の分母は実在バー数ではなく range_minutes (壁時計分数)。
  - ストップ価格 = or_high - stop_fraction * or_width (REPLAY_DESIGN 前半 §4.3)。
    同一バーでストップと利確が両方当たれば Stop-First + 曖昧フラグ。
  - 時間ゲート: 15:18 新規停止 / 15:20 強制決済 / 15:23 ノーポジ確認。
    強制決済は 15:20 以降の最初に出現する実在バーの open で約定し、
    15:30 バーでの約定は FORCE_CLOSE_1530_FALLBACK、決済不能は OVERNIGHT_ANOMALY
    として異常隔離し通常の成績統計から除外する。
  - エグジット変種 E4 (EngineConfig.exit_variant="E4"、タスク E-2): 前場引け
    11:30 の10分前 11:20 を固定ゲートとし、15:20 ゲートと対称に扱う。
    t_now=11:20 で未約定エントリーを全取消し (理由は 15:18 ゲートと同規則、
    非キャップ分は AFTER_ENTRY_CUTOFF_1120_E4)、以後は新規発注を行わない。
    保有玉は 11:20 以降の最初の実在バーの open で FORCE_CLOSE_1120 決済する。
    そのバーの open がストップ以下ならギャップストップとして STOP_LOSS で
    処理する (Stop-First: 成行は足の先頭で約定するため、open より後の足内
    安値によるストップは発生しない。E0 の 15:20 バーと同一の時間優先)。
    11:20 バー欠落時は次に出現する実在バー (12:30 等) の open で決済し、
    欠落を理由に日跨ぎさせない。既定の E0 では従来挙動と完全一致する。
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
  - 最小ストップ幅フロア (CM-2, 2026-12-08 コスト前提レビューで確定):
    エントリー前段で初期ストップ幅 (entry_ref - stop_price) が
    max(2 x 往復コスト M1, entry_ref x 20bps) 未満のシグナルを約定前に
    スキップするハードガード。等しい場合は通過する。往復コスト M1 は
    エントリー価格とストップ価格それぞれの片道コスト (one_way_cost) の合計。
    これにより全約定で 1R (ストップ幅) あたりコスト比率が 50% 以下になる。
    スキップは rejected_counts の min_stop_width_cm2 に記録し、件数と
    評価件数に対する比率を ReplayResult.min_stop_width_skip_count /
    min_stop_width_skip_ratio として Stage1/2 診断へ出す。
  - 33業種クラスター上限 (PH-3): 新規発注の直前 (PH-1 ヒート判定の前) に、
    建玉+未約定買いを業種別に集計し、同一業種の件数 ≦ max(1, Npos//2)・
    業種ヒート ≦ max(R, 0.5 x H_max) を超える候補を sector_cluster_limit_reached
    で棄却する。候補は RVOL 降順・コード昇順で走査し、棄却しても枠を閉じず
    次点候補 (異業種) へ進む。業種は DayInput.sector_map から sector33.sector_for
    規約で引く (既定の空マップでは全銘柄が独立業種となり従来挙動と一致)。
  - 現金不足時の挙動 (仕様明記, agy volcap-fix-review MINOR-3): キャップ無効
    (rate=None) 時は全量買えなければ0株取消 (All-or-Nothing)、キャップ有効時は
    キャップ未発動でも買える単元まで切り下げて部分約定し残は終端破棄する。
    両モードの比較では現金制約が効くケースで差分が生じうる点に注意。
  - IMP-1 フィルター (EngineConfig.apply_imp1_filter, 既定 False で従来挙動と
    完全一致): True のとき、ブレイク判定を「初期レンジ陽線 (is_bullish 厳密
    不等号) かつ RVOL >= imp1_rvol_threshold」へ置き換える (従来の当日バー
    出来高倍率条件は使わない)。RVOL は DayInput.rvol_by_code で呼び出し側が
    過去日のみから算出して渡す PiT 値 (imp1_filter.compute_rvol_map) で、
    欠落・None は fail-closed で不発火。棄却理由は銘柄×日で初回のみ
    rejected_counts へ記録する。候補の優先順序は RVOL 降順→コード昇順に
    なる。固定利確 (take_profit_rr) との併用は廃止規約として ValueError。
  - NATR フィルター (EngineConfig.apply_natr_filter, 既定 False で従来挙動と
    完全一致, SP-18): True のとき、内部ORB経路でブレイク成立後・stop 計算と
    CM-2 の前に「NATR14 >= natr_theta」のエントリー時点判定を行う。NATR14 は
    DayInput.natr_by_code で呼び出し側が前営業日までの確定日足のみから算出して
    渡す PiT 値で、欠落・None は fail-closed で不許可 (natr_missing)、θ未満は
    natr_below_threshold として銘柄×日で初回のみ rejected_counts へ記録する。
    当日ユニバースからは除外しない (45枠はベースラインと共通・繰り上げなし)。
    IMP-1・external_intents との併用は ValueError。
  - CA ガード・日跨ぎ繰越再現 (EngineConfig.apply_ev1_guards, 既定 False で
    従来挙動と完全一致, EV-1): True のとき (a) corporate_action.is_corporate_action_day
    が True の銘柄 (DayInput.adj_factors で判定、欠落は 1.0 とみなす) はその日の
    新規シグナルを skip する (保有ポジションの決済は妨げない) (b) エントリー
    約定判定で約定バーの open が price_limit_guard.upper_limit(prev_close) 以上
    (ストップ高張り付き) なら約定させず次バーへ繰り越す (c) ポジションの決済
    判定 (ストップ/利確・強制決済のいずれも) でそのバーが O=H=L=C=
    lower_limit(prev_close) の「ストップ安張り付き」なら決済せず次の実在バーへ
    読み飛ばす。prev_close 欠損時は (b)(c) とも判定不能として従来どおり
    約定/決済させる (fail-open)。営業日終了時に決済できなかったポジションは
    (最終日を除き) OVERNIGHT_ANOMALY にせず翌営業日へ持ち越し、持ち越し日の
    最初の約定可能バー (張り付きでない実在バー) の open で強制決済する
    (ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE。ただしその約定可能バーの open が
    ストップ以下なら STOP_LOSS を優先する)。翌日も約定可能バーが無ければ
    さらに持ち越す。日跨ぎ回数は ReplayResult.limit_down_carryover_count へ
    ポジション×跨ぎ日数で加算し、最終日に未決済のまま終わった分も
    eod_leak_days/OVERNIGHT_ANOMALY 記録と並行してここに含める。
    E4 (11:20 前場ゲート) でも同じ張り付き回避を forced-exit 判定に適用するが、
    E4 固有の同日中繰越は実装しない (持ち越しが起きれば E0 と同じ日跨ぎ機構に
    委ねる。テスト対象外)。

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
from .corporate_action import is_corporate_action_day
from .heat_audit import (HeatAuditRecord, MtmLeg, concentration_reject_summary,
                         count_sector_duplicates, open_heat_mtm_yen)
from .portfolio_heat import HeatLeg, allows_new_buy, heat_limits, open_heat_capital_yen
from .price_limit_guard import lower_limit, upper_limit
from .range_window import extract_opening_window
from .sector33 import sector_for
from .sector_cluster import allows_sector_entry
from .strategy_orb import MinuteBar, OrbParams
from .subuniverse_selector import SubuniverseSelection, select_preopen_subuniverse

JST = ZoneInfo("Asia/Tokyo")
LOT_SIZE = 100

# CM-2: 最小ストップ幅の価格比フロア (20bps)。必要ストップ幅は
# max(2 x 往復コスト M1, entry_ref x MIN_STOP_WIDTH_FLOOR_RATE)。
# 片道コスト M1 には 5.0bps フロアがあるため 2 x 往復は通常 20bps 以上に
# なるが、ストップ側の片道コストが小さい場合でも 20bps を下限として保証する
MIN_STOP_WIDTH_FLOOR_RATE: Decimal = Decimal("0.0020")


def roundtrip_cost_m1(cost_model: CostModel, entry_ref: Decimal,
                      stop_price: Decimal, *, is_topix500: bool = False,
                      on_date: date | None = None) -> Decimal:
    """往復コスト M1 (円/株) = 片道コスト (entry_ref) + 片道コスト (stop_price)。"""
    kw = {"is_topix500": is_topix500, "on_date": on_date}
    return cost_model.one_way_cost(entry_ref, **kw) + cost_model.one_way_cost(stop_price, **kw)


def min_stop_width_required(cost_model: CostModel, entry_ref: Decimal,
                            stop_price: Decimal, *, is_topix500: bool = False,
                            on_date: date | None = None) -> Decimal:
    """CM-2 で要求される最小ストップ幅 (円/株)。"""
    roundtrip = roundtrip_cost_m1(cost_model, entry_ref, stop_price,
                                  is_topix500=is_topix500, on_date=on_date)
    return max(2 * roundtrip, entry_ref * MIN_STOP_WIDTH_FLOOR_RATE)


def passes_min_stop_width(cost_model: CostModel, entry_ref: Decimal,
                          stop_price: Decimal, *, is_topix500: bool = False,
                          on_date: date | None = None) -> bool:
    """CM-2 ガード: ストップ幅が必要幅以上 (等しい場合も通過) なら True。"""
    return (entry_ref - stop_price) >= min_stop_width_required(
        cost_model, entry_ref, stop_price, is_topix500=is_topix500, on_date=on_date)


def stop_width_cost_ratio(cost_model: CostModel, entry_ref: Decimal,
                          stop_price: Decimal, *, is_topix500: bool = False,
                          on_date: date | None = None) -> Decimal:
    """1R (ストップ幅) あたりコスト比率 = 往復コスト M1 / ストップ幅。"""
    width = entry_ref - stop_price
    if width <= 0:
        raise ValueError("stop width must be positive")
    return roundtrip_cost_m1(cost_model, entry_ref, stop_price,
                             is_topix500=is_topix500, on_date=on_date) / width


class CashOnlyViolationError(RuntimeError):
    """現物限定 (ロングのみ) に反する注文が要求された場合の異常終了。"""


class AmbiguityFlag(StrEnum):
    NONE = "none"
    BOTH_HIT_STOP_ASSUMED = "both_hit_stop_assumed"
    ENTRY_BAR_STOP_HIT = "entry_bar_stop_hit"


class ExitReason(StrEnum):
    STOP_LOSS = "stop_loss"
    STOP_LOSS_CLOSE_CONFIRM = "stop_loss_close_confirm"   # SP-19 N6: 終値確定ストップ
    TAKE_PROFIT = "take_profit"
    FORCE_CLOSE_1520 = "force_close_1520"
    FORCE_CLOSE_1530_FALLBACK = "force_close_1530_fallback"
    FORCE_CLOSE_1120 = "force_close_1120"
    LIMIT_DOWN_CARRYOVER_CLOSE = "limit_down_carryover_close"   # EV-1
    CA_FRACTIONAL_LIQUIDATION = "ca_fractional_liquidation"   # CCA-2: 寄前0円強制精算


class RejectReason(StrEnum):
    SAME_DAY_REENTRY_C1 = "same_day_reentry_c1"
    RISK_OVER_R_TRADE = "risk_over_r_trade"
    INSUFFICIENT_CASH = "insufficient_cash"
    MAX_POSITIONS_REACHED = "max_positions_reached"
    AFTER_ENTRY_CUTOFF_1518 = "after_entry_cutoff_1518"
    AFTER_ENTRY_CUTOFF_1120_E4 = "after_entry_cutoff_1120_e4"
    OVER_PMAX = "over_pmax"
    VOLUME_CAP_UNFILLED = "volume_cap_unfilled"
    VOLUME_CAP_PARTIAL_UNFILLED = "volume_cap_partial_unfilled"
    STOP_ALREADY_BREACHED = "stop_already_breached"
    MIN_STOP_WIDTH_CM2 = "min_stop_width_cm2"
    PORTFOLIO_HEAT_LIMIT_REACHED = "portfolio_heat_limit_reached"   # PH-1
    DAILY_RISK_BUDGET_INSUFFICIENT = "daily_risk_budget_insufficient"   # PH-4
    SECTOR_CLUSTER_LIMIT_REACHED = "sector_cluster_limit_reached"   # PH-3
    NOT_BULLISH_IMP1 = "not_bullish_imp1"                           # IMP-1
    RVOL_MISSING_IMP1 = "rvol_missing_imp1"                         # IMP-1
    RVOL_BELOW_THRESHOLD_IMP1 = "rvol_below_threshold_imp1"         # IMP-1
    NATR_MISSING = "natr_missing"                                   # SP-18
    NATR_BELOW_THRESHOLD = "natr_below_threshold"                   # SP-18
    CORPORATE_ACTION_DAY_SKIP = "corporate_action_day_skip"         # EV-1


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
    # 互換のため残す (無効)。RW-1 で t_open 起点の窓定義に置き換えたため、09:00 バー
    # 欠落だけでは対象外にしない (range_window.extract_opening_window が正)
    require_open_bar: bool = True
    take_profit_rr: Decimal | None = None       # 利確 = entry_ref + rr*(entry_ref-stop)。既定は利確なし
    # G1出来高参加率キャップ (前実在バー出来高に対する上限)。None は無効化 (A/B比較用)
    volume_participation_rate: Decimal | None = Decimal("0.10")
    # エグジット変種 (E-1 事前登録): "E0"=ストップ+15:20強制決済 (既定・従来挙動)、
    # "E4"=11:20新規停止・前場強制決済。決済時刻は制度境界の固定定数でパラメータ化しない
    exit_variant: str = "E0"
    # TOPIX500 呼値区分の銘柄別適用 (R-1追補3)。False (既定) は全銘柄「その他の銘柄」の
    # 呼値で評価し従来挙動と完全一致 (保守側)。True の時だけ DayInput.topix500_codes の
    # 銘柄に TOPIX500 列の呼値を使う。執行コスト基盤の配線であり戦略パラメータではない
    apply_topix500_ticks: bool = False
    # IMP-1 フィルター (既定 False は従来挙動と完全一致)。True のとき陽線条件と
    # RVOL 閾値でブレイクを絞り、候補順序は RVOL 降順になる。固定利確との併用は
    # IMP-1 の固定利確廃止規約により禁止 (fail-closed)
    apply_imp1_filter: bool = False
    imp1_rvol_threshold: Decimal = Decimal("1.5")
    # SP-18 NATR フィルター (既定 False は従来挙動と完全一致)。True のとき内部ORB
    # 経路のブレイク成立後に DayInput.natr_by_code の NATR14 >= natr_theta で
    # エントリーを絞る。natr_theta はフラグ有効時のみ検証する。IMP-1 との併用は禁止
    apply_natr_filter: bool = False
    natr_theta: Decimal | None = None
    # EV-1 (既定 False は従来挙動と完全一致): True のとき CA 日の新規エントリー
    # 除外・ストップ高張り付きでの約定抑止・ストップ安張り付きでの決済抑止と
    # 翌営業日繰越決済を有効化する
    apply_ev1_guards: bool = False
    # 診断専用 (既定 False は従来挙動・メモリ使用と完全一致)。True の時だけ
    # rejected_counts の各1件を銘柄・時刻付きで観測記録する。判定には接続しない
    collect_rejection_records: bool = False
    # EIN-3 正式モード (既定 False は従来挙動と完全一致)。True の時だけ
    # DayInput の補助マップ完全性 (ranked_codes 明示・sector_map／adj_factors／
    # rvol_by_code のキー完全一致) を日次処理開始時に fail-closed 検証し、
    # 素通り既定 (adj欠落=1.0・sector欠落=UNKNOWN・ranked=None フォールバック・
    # rvol欠落=不発火) を正式評価経路で廃止する
    require_complete_day_inputs: bool = False

    def __post_init__(self) -> None:
        if self.exit_variant not in ("E0", "E4"):
            raise ValueError("exit_variant must be 'E0' or 'E4'")
        if self.imp1_rvol_threshold <= 0:
            raise ValueError("imp1_rvol_threshold must be positive")
        if self.apply_imp1_filter and self.take_profit_rr is not None:
            raise ValueError("IMP-1 abolishes fixed take-profit: "
                             "take_profit_rr must be None when apply_imp1_filter")
        if self.apply_natr_filter:
            theta = self.natr_theta
            if (isinstance(theta, bool) or not isinstance(theta, Decimal)
                    or not theta.is_finite() or theta <= 0):
                raise ValueError("natr_theta must be a positive finite Decimal "
                                 "when apply_natr_filter")
            if self.apply_imp1_filter:
                raise ValueError("apply_natr_filter cannot be combined with "
                                 "apply_imp1_filter")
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
    # その営業日時点で TOPIX500 構成の銘柄コード集合 (時点適用: 呼び出し側が日ごとに渡す)。
    # EngineConfig.apply_topix500_ticks=True の時だけ参照する
    topix500_codes: frozenset[str] = frozenset()
    # PH-3: {local_code: 東証33業種コード or None}。既定 (空) は全銘柄が
    # UNKNOWN:<code> の独立業種となり、クラスター上限は実質無効 (従来挙動と一致)。
    # 正式モード (EngineConfig.require_complete_day_inputs=True) ではキー欠落は
    # fail-closed (値 None の明示的業種不明は正当)
    sector_map: Mapping[str, str | None] = field(default_factory=dict)
    # IMP-1: {local_code: RVOL or None}。呼び出し側が過去日のみから
    # imp1_filter.compute_rvol_map で算出して渡す PiT 値。
    # EngineConfig.apply_imp1_filter=True の時だけ参照し、欠落・None は不発火
    rvol_by_code: Mapping[str, Decimal | None] = field(default_factory=dict)
    # SP-18: {local_code: NATR14 or None}。呼び出し側が前営業日までの確定日足
    # のみから算出して渡す PiT 値。EngineConfig.apply_natr_filter=True の時だけ
    # 参照し、欠落・None は不許可 (fail-closed)
    natr_by_code: Mapping[str, Decimal | None] = field(default_factory=dict)
    # EV-1: {local_code: その営業日の AdjFactor}。欠落は 1.0 とみなす。
    # EngineConfig.apply_ev1_guards=True の時だけ参照する。
    # 正式モード (require_complete_day_inputs=True) ではキー欠落は fail-closed
    # (untradable_codes に明示された当日欠落銘柄だけは対象外)
    adj_factors: Mapping[str, Decimal] = field(default_factory=dict)
    # CCA-1: {local_code: ExRT (1/2/3) or None}。当日CA種別。寄付き前に
    # 確定する定数であり、CCA-2 で持ち越し変換の判断材料になる (参照は
    # 寄前変換と診断のみ。執行封印欄ではない)。既定は空で従来挙動と
    # 完全一致 (持ち越しが無ければ消費されない)
    ex_rt_by_code: Mapping[str, int | None] = field(default_factory=dict)
    # UCAP-1: 当月 PiT ランキング順。None は互換経路として bars_by_code の
    # 挿入順を使う。実データ経路は当日バー有無と独立に必ず明示すること。
    # 正式モード (require_complete_day_inputs=True) では None は fail-closed
    ranked_codes: Sequence[str] | None = None
    # EIN-3 ステップE: 当日 AdjFactor 欠落で取引不能な銘柄 (EIN-2 の
    # untradable_adj_absent_codes)。該当銘柄は当日0バーが前提で adj_factors
    # には現れないのが正規の形であり、正式モードの adj 完全性検証からだけ
    # 除外する (sector_map 等の対象からは外さない)。既定は空で従来挙動と
    # 完全一致
    untradable_codes: tuple[str, ...] = ()
    # PLM-2: {local_code: (UL, LL)} 当日制限値段フラグ (0/1)。
    # 執行専用の封印欄: 当日確定値であり意思決定 (シグナル/サイジング/
    # サブユニバース/戦略/price_limit_guard) へは渡さない。S2で執行判定
    # (_is_limit_down_locked/_is_limit_up_locked_open と G5 診断) だけが
    # 参照する。既定は空で従来挙動と完全一致 (S5: 保守判定は表が空でなく
    # 当該銘柄が欠けた時だけ発動する)
    limit_flags_by_code: Mapping[str, tuple[int, int]] = field(default_factory=dict)
    # PLM-2 S5: {local_code: (P_up, P_down)} 執行封印定数 (制限値段)。
    # 寄付き前に決まっている定数の代わりとして、フラグ有り経路の判定は
    # 日内極値でなくこの定数と照合する。正式経路では常に空で、値を入れる
    # のは CA-1 の因果切断 (truncate_day_causal) だけとする。既定は空で、
    # その場合は derive_execution_limit_prices で当日バーから導出する
    limit_prices_by_code: Mapping[str, tuple[Decimal | None, Decimal | None]] = field(default_factory=dict)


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
class ReplayRejection:
    """診断専用の棄却1件。金額項目は棄却判定時に replay が実際に
    計算していた場合だけ入り、後から推測で補わない。"""
    code: str
    trading_date: date
    at: datetime
    reason: RejectReason
    signal_bar_time: datetime | None = None
    reference_price: Decimal | None = None
    stop_price: Decimal | None = None
    estimated_lot_loss_yen: Decimal | None = None
    r_trade_yen: Decimal | None = None


@dataclass(frozen=True)
class DailySubuniverseDiagnostic:
    """UCAP-1 診断: 寄付き前選択と、登録枠を消費した当日0バー銘柄。"""
    trading_date: date
    selection: SubuniverseSelection
    zero_bar_registered: tuple[str, ...]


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
    # CM-2 診断 (Stage1/2 ログ用): スキップ件数とガード評価件数に対する比率
    min_stop_width_skip_count: int = 0
    min_stop_width_skip_ratio: Decimal = Decimal("0")
    # PH-3 診断 (Stage1 ログ用): 業種クラスター棄却件数と判定評価件数に対する比率
    sector_cluster_reject_count: int = 0
    sector_cluster_reject_ratio: Decimal = Decimal("0")
    # PH-4 監査: ヒート判定ごとの二系統ヒート記録、集中棄却3コード集計
    # (3キー常時存在)、同時保有33業種重複件数 (不変条件監査・通常0)
    heat_audit_records: tuple[HeatAuditRecord, ...] = ()
    concentration_reject_counts: Mapping[str, int] = field(default_factory=dict)
    sector_duplicate_holding_count: int = 0
    # EV-1 診断: ストップ安張り付き等で日跨ぎ繰越決済になった回数
    # (ポジション×跨ぎ日数。最終日に未決済で終わった分も含む)
    limit_down_carryover_count: int = 0
    # PLM-2 S2 (G5): フラグとバーの整合診断カウンタ (合否・約定へ非接続)
    limit_flag_diagnostics: Mapping[str, int] = field(default_factory=dict)
    subuniverse_diagnostics: tuple[DailySubuniverseDiagnostic, ...] = ()
    # collect_rejection_records=True の時だけ rejected_counts と1対1で入る
    rejection_records: tuple[ReplayRejection, ...] = ()
    # CCA-2 診断: 寄前CA変換の分類別件数 (ex_rt_1/ex_rt_2/ex_rt_3_rights/
    # fractional_truncation/sub_lot/fractional_liquidation) と分類別損益寄与、
    # 0円評価した端数の理論参考額 (端数株数 x 変換後取得単価)
    ca_carryover_counts: Mapping[str, int] = field(default_factory=dict)
    ca_carryover_pnl: Mapping[str, Decimal] = field(default_factory=dict)
    ca_fractional_reference_yen: Decimal = Decimal("0")


def heat_reject_reason(open_heat: Decimal, new_risk: Decimal,
                       limits) -> RejectReason:
    """PH-4: ヒート棄却の主因コード。静的上限 H_max 内なのに日次残余予算
    H_eff が binding の場合は daily_risk_budget_insufficient、それ以外
    (H_max 自体の超過) は portfolio_heat_limit_reached。"""
    if open_heat + new_risk <= limits.h_max:
        return RejectReason.DAILY_RISK_BUDGET_INSUFFICIENT
    return RejectReason.PORTFOLIO_HEAT_LIMIT_REACHED


# ---------------------------------------------------------------- CCA-2 寄前CA変換

_CA_SNAP_TOLERANCE = Decimal("0.001")


def _convert_carryover_position_ca(pos: "_Position", adj_factor: Decimal,
                                   ex_rt) -> dict | None:
    """CCA-2: 持ち越しポジションへ当日CA (ExRT/AdjFactor) の寄前変換を適用する。

    仕様の正は daytrade-bot-improve/2026-12-13-carryover-ca.md 論点2/3。
    - ex_rt は int の 1/2/3 または None のみ受理 (bool・float・文字列は
      ValueError で fail-closed。CCA-1 S5 の型検査統一もここで実施)
    - AdjFactor != 1 かつ ex_rt が None は不整合として ValueError
    - ex_rt == 3 (ライツイシュー): 株数・価格は無調整 (権利価値0円の保守側)。
      分類だけを返し、決済は当日の生値で行う
    - ex_rt in (1, 2) かつ AdjFactor != 1: 理論株数 Q_raw = qty / f を
      誤差 1e-3 以内で整数へスナップ (J-Quants 6桁丸め吸収)、真の端数は
      切り捨てて 0円評価。entry_cost_total / entry_commission は不変、
      entry_exec_price は原価残留が漏れない形 (総原価 / 新株数)、
      entry_ref / stop_price / tp_price は実効係数 f_eff で変換する
    戻り値: 変換・分類が起きた場合は診断 dict (category / fractional_shares /
    fractional_reference_yen / sub_lot / liquidate)、何も起きなければ None。
    liquidate=True の場合は呼び出し側が寄前に売却額0円で精算する。
    """
    if ex_rt is not None and (isinstance(ex_rt, bool)
                              or not isinstance(ex_rt, int)
                              or ex_rt not in (1, 2, 3)):
        raise ValueError(f"invalid ExRT for {pos.code}: {ex_rt!r}")
    if not (isinstance(adj_factor, Decimal) and adj_factor.is_finite()
            and adj_factor > 0):
        raise ValueError(f"invalid AdjFactor for {pos.code}: {adj_factor!r}")
    if adj_factor != Decimal("1") and ex_rt is None:
        raise ValueError(
            f"AdjFactor != 1 but ExRT missing for {pos.code}: "
            f"adj_factor={adj_factor}")
    if ex_rt == 3:
        pos.ca_category = "ex_rt_3_rights"
        return {"category": "ex_rt_3_rights",
                "fractional_shares": Decimal("0"),
                "fractional_reference_yen": Decimal("0"),
                "sub_lot": False, "liquidate": False}
    if ex_rt not in (1, 2) or adj_factor == Decimal("1"):
        return None
    category = f"ex_rt_{ex_rt}"
    qty_old = pos.qty
    q_raw = Decimal(qty_old) / adj_factor
    nearest = q_raw.to_integral_value(rounding="ROUND_HALF_UP")
    if abs(q_raw - nearest) <= _CA_SNAP_TOLERANCE:
        q_int = int(nearest)
        frac = Decimal("0")
        f_eff = (Decimal(qty_old) / Decimal(q_int)) if q_int >= 1 else adj_factor
    else:
        q_int = int((q_raw + _CA_SNAP_TOLERANCE).to_integral_value(
            rounding="ROUND_FLOOR"))
        frac = q_raw - Decimal(q_int)
        f_eff = adj_factor
    pos.ca_category = category
    pos.ca_fractional_shares = frac
    if q_int == 0:
        return {"category": category, "fractional_shares": frac,
                "fractional_reference_yen": Decimal("0"),
                "sub_lot": False, "liquidate": True}
    new_exec_price = (Decimal(qty_old) * pos.entry_exec_price) / Decimal(q_int)
    pos.qty = q_int
    pos.entry_exec_price = new_exec_price
    pos.entry_ref = pos.entry_ref * f_eff
    pos.stop_price = pos.stop_price * f_eff
    if pos.tp_price is not None:
        pos.tp_price = pos.tp_price * f_eff
    return {"category": category, "fractional_shares": frac,
            "fractional_reference_yen": frac * new_exec_price,
            "sub_lot": (q_int % LOT_SIZE) != 0, "liquidate": False}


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
    close_confirm_stop: bool = False  # SP-19 N6: 終値確定ストップ (外部インテント由来)
    stop_width: Decimal | None = None  # SP-19 N6: オフセット型ストップ幅 W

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
    close_confirm_stop: bool = False  # SP-19 N6: 終値確定ストップ
    stop_exit_pending: bool = False   # SP-19 N6: 終値で確定済み。次実在バーの open で決済
    carryover_pending: bool = False   # EV-1: 前営業日からの持ち越し。約定可能な
                                       # 最初の実在バーで強制決済する (ストップ優先)
    ca_category: str | None = None    # CCA-2: 寄前CA変換の診断分類
                                       # ("ex_rt_1" / "ex_rt_2" / "ex_rt_3_rights")
    ca_fractional_shares: Decimal = Decimal("0")  # CCA-2: 0円評価した1株未満端数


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
                   cfg: EngineConfig) -> tuple[Decimal, Decimal, Decimal, datetime, bool] | None:
    """RW-1 窓 [t_open, t_open+range_minutes) の実在バーからレンジを算出する。

    戻り値は (high, low, avg_volume, t_end, is_bullish)。t_end > 11:30・窓不成立は None。
    min_or_bars は窓内実在バー数に適用し、avg_volume の分母は実在バー数ではなく
    range_minutes (壁時計) を使う。通常日 (t_open=09:00) は従来の
    [09:00, 09:00+range_minutes) と一致する。
    """
    window = extract_opening_window(bars, params.range_minutes)
    if window is None:
        return None
    if len(window.bars) < cfg.min_or_bars:
        return None
    if window.width <= 0:
        return None
    avg_volume = Decimal(window.cumulative_volume) / Decimal(params.range_minutes)
    if avg_volume <= 0:
        return None
    return window.high, window.low, avg_volume, window.t_end, window.is_bullish


def _is_single_price(bar: MinuteBar) -> bool:
    return bar.open == bar.high == bar.low == bar.close


def _is_limit_down_locked(bar: MinuteBar, prev_close: Decimal | None,
                          flags: tuple[int, int] | None = None,
                          day_low: Decimal | None = None,
                          *, conservative_cum_low: Decimal | None = None) -> bool:
    """EV-1／PLM-2 S2・S5: バーがストップ安に張り付いているか (決済スキップ判定)。

    フラグがある銘柄は標準下限を使わず新式のみ (LL==1 かつ 単一価格 かつ
    その価格==定数 P_down。LL==0 はロックでない)。フラグが無い銘柄は
    従来式 (標準下限での単一価格) のみが既定で、経路③ (フラグ表は空で
    なく当該銘柄だけ欠落) の場合だけ呼び出し側が conservative_cum_low
    (そのバーまでの累積安値) を渡し、単一価格==累積安値の保守判定を
    併用する (S5裁定: 既定経路は従来挙動と完全一致)。"""
    if flags is not None:
        if flags[1] != 1:
            return False
        return (_is_single_price(bar) and day_low is not None
                and bar.open == day_low)
    legacy = False
    if prev_close is not None:
        try:
            ll = lower_limit(prev_close)
            legacy = (bar.open == ll and bar.high == ll
                      and bar.low == ll and bar.close == ll)
        except ValueError:
            legacy = False
    if legacy:
        return True
    if conservative_cum_low is None:
        return False
    return (_is_single_price(bar) and bar.open == conservative_cum_low)


def _is_limit_up_locked_open(bar: MinuteBar, prev_close: Decimal | None,
                             flags: tuple[int, int] | None = None,
                             day_high: Decimal | None = None) -> bool:
    """EV-1／PLM-2 S2: 約定バーがストップ高に張り付いているか (繰越判定)。

    PLM-2: フラグがある銘柄は新式のみ (UL==1 かつ 単一価格 かつ その価格
    ==日内High。バー内で剥がれた場合は単一価格でないため始値約定成立)。
    フラグが無い銘柄は従来式 (open >= 標準上限)。"""
    if flags is not None:
        if flags[0] != 1:
            return False
        return (_is_single_price(bar) and day_high is not None
                and bar.open == day_high)
    if prev_close is None:
        return False
    try:
        return bar.open >= upper_limit(prev_close)
    except ValueError:
        return False


def derive_execution_limit_prices(
        day: DayInput,
        sorted_bars: Mapping[str, Sequence[MinuteBar]] | None = None
        ) -> dict[str, tuple[Decimal | None, Decimal | None]]:
    """PLM-2 S5: 執行封印定数 (P_up, P_down) を当日バーから導出する。

    UL==1 の銘柄は当日分足の最高値、LL==1 の銘柄は当日分足の最安値を
    制限値段の定数とする (PLM-1 の恒等一致が根拠)。供給値
    (limit_prices_by_code) がある銘柄はそちらを優先する。バーが無い
    銘柄・フラグ0の側は None。意思決定系へは渡さない執行専用ヘルパー。
    """
    flags = day.limit_flags_by_code
    supplied = day.limit_prices_by_code
    out: dict[str, tuple[Decimal | None, Decimal | None]] = {}
    for code, pair in flags.items():
        if code in supplied:
            out[code] = supplied[code]
            continue
        if sorted_bars is not None:
            bars = sorted_bars.get(code) or ()
        else:
            bars = tuple(sorted(day.bars_by_code.get(code) or (),
                                key=lambda b: b.ts))
        if not bars:
            out[code] = (None, None)
            continue
        out[code] = (
            max(b.high for b in bars) if pair[0] == 1 else None,
            min(b.low for b in bars) if pair[1] == 1 else None,
        )
    return out


def _validate_limit_prices_values(
        day: DayInput,
        sorted_bars: Mapping[str, Sequence[MinuteBar]]) -> None:
    """PLM-2 S5: 執行封印定数の値域・整合を検証する (fail-closed、常時実行)。

    キーはフラグ表のキーに含まれること、P_up が非Noneなのは UL==1 の
    時だけ (P_down と LL も同様)、有限で正の Decimal であること、
    当日のどのバーの高値も P_up を超えないこと (安値側も同様)。
    """
    supplied = day.limit_prices_by_code
    if not isinstance(supplied, Mapping):
        raise ValueError(
            f"PLM-2: DayInput.limit_prices_by_code must be a Mapping on {day.trading_date}")
    flags = day.limit_flags_by_code
    for code, pair in supplied.items():
        if code not in flags:
            raise ValueError(
                f"PLM-2: limit_prices key {code!r} not in flags on {day.trading_date}")
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2):
            raise ValueError(
                f"PLM-2: limit_prices[{code!r}] must be (P_up, P_down) on {day.trading_date}")
        p_up, p_down = pair
        for value, flag in ((p_up, flags[code][0]), (p_down, flags[code][1])):
            if value is None:
                if flag == 1:
                    raise ValueError(
                        f"PLM-2: limit_prices[{code!r}] is None despite flag=1 "
                        f"on {day.trading_date}")
                continue
            if flag != 1:
                raise ValueError(
                    f"PLM-2: limit_prices[{code!r}] set despite flag=0 "
                    f"on {day.trading_date}")
            if (not isinstance(value, Decimal) or not value.is_finite()
                    or value <= 0):
                raise ValueError(
                    f"PLM-2: limit_prices[{code!r}] must be a finite positive "
                    f"Decimal on {day.trading_date}")
        bars = sorted_bars.get(code) or ()
        if p_up is not None and any(b.high > p_up for b in bars):
            raise ValueError(
                f"PLM-2: a bar high exceeds P_up for {code!r} on {day.trading_date}")
        if p_down is not None and any(b.low < p_down for b in bars):
            raise ValueError(
                f"PLM-2: a bar low is below P_down for {code!r} on {day.trading_date}")


class _ExecutionLimitLock:
    """PLM-2 S5: 1営業日分の張り付き判定を封じ込める執行専用オブジェクト。

    本体はこのクラスを作る箇所でのみ封印欄へ触れ、判定は is_up_locked /
    is_down_locked / diagnostics 経由でのみ使う。経路は裁定の3分岐:
    ①フラグ有り=定数 P で判定、②フラグ表が空=従来式のみ、
    ③表は空でなく当該銘柄だけ欠落=従来式＋下側のみ累積安値の保守判定
    (発動は diagnostics の missing_flag_conservative_skip で計数)。
    """

    def __init__(self, day: DayInput,
                 sorted_bars: Mapping[str, Sequence[MinuteBar]],
                 diagnostics: dict[str, int] | None = None) -> None:
        self._flags = day.limit_flags_by_code
        self._prev_closes = day.prev_closes
        self._prices = derive_execution_limit_prices(day, sorted_bars)
        self._diagnostics = diagnostics if diagnostics is not None else {}
        self._cum_low: dict[str, list[tuple[datetime, Decimal]]] = {}
        for code, bars in sorted_bars.items():
            seq: list[tuple[datetime, Decimal]] = []
            cur: Decimal | None = None
            for b in bars:
                cur = b.low if cur is None else min(cur, b.low)
                seq.append((b.ts, cur))
            self._cum_low[code] = seq

    @property
    def diagnostics(self) -> dict[str, int]:
        return self._diagnostics

    def _cum_low_at(self, code: str, bar: MinuteBar) -> Decimal | None:
        seq = self._cum_low.get(code) or ()
        out: Decimal | None = None
        for ts, value in seq:
            if ts > bar.ts:
                break
            out = value
        return out

    def is_up_locked(self, code: str, bar: MinuteBar) -> bool:
        flags = self._flags.get(code)
        if flags is not None:
            p_up = self._prices.get(code, (None, None))[0]
            return _is_limit_up_locked_open(
                bar, self._prev_closes.get(code), flags, p_up)
        return _is_limit_up_locked_open(
            bar, self._prev_closes.get(code), None, None)

    def is_down_locked(self, code: str, bar: MinuteBar) -> bool:
        flags = self._flags.get(code)
        if flags is not None:
            p_down = self._prices.get(code, (None, None))[1]
            return _is_limit_down_locked(
                bar, self._prev_closes.get(code), flags, p_down)
        if not self._flags:
            return _is_limit_down_locked(
                bar, self._prev_closes.get(code), None, None)
        cum = self._cum_low_at(code, bar)
        locked = _is_limit_down_locked(
            bar, self._prev_closes.get(code), None, None,
            conservative_cum_low=cum)
        # 従来式だけで True の場合は保守判定の発動として数えない
        if locked and not _is_limit_down_locked(
                bar, self._prev_closes.get(code), None, None):
            key = "missing_flag_conservative_skip"
            self._diagnostics[key] = self._diagnostics.get(key, 0) + 1
        return locked


def _limit_flag_diagnostics(day: DayInput,
                            sorted_bars: Mapping[str, Sequence[MinuteBar]]
                            ) -> dict[str, int]:
    """PLM-2 S2／裁定5 (G5): フラグとバーの整合を数える診断カウンタ。

    合否・約定判定には接続しない。単一価格バーについて、フラグ=1 で
    日内極値に一致／不一致、フラグ=0 で日内極値に一致、を銘柄×日で数える。
    """
    counts: dict[str, int] = {}
    derived = derive_execution_limit_prices(day, sorted_bars)
    for code, pair in day.limit_flags_by_code.items():
        bars = sorted_bars.get(code) or ()
        if not bars:
            continue
        # S5: 診断も定数 P (供給値優先・無ければ導出) 基準で数える。
        # フラグ0側は P が無いため従来どおり日内極値を使う
        p_up, p_down = derived.get(code, (None, None))
        day_high = p_up if pair[0] == 1 else max(b.high for b in bars)
        day_low = p_down if pair[1] == 1 else min(b.low for b in bars)
        for b in bars:
            if not _is_single_price(b):
                continue
            if pair[0] == 1:
                key = ("ul_single_at_day_high" if b.open == day_high
                       else "ul_single_not_at_day_high")
                counts[key] = counts.get(key, 0) + 1
            elif b.open == day_high:
                counts["ul0_single_at_day_high"] = counts.get("ul0_single_at_day_high", 0) + 1
            if pair[1] == 1:
                key = ("ll_single_at_day_low" if b.open == day_low
                       else "ll_single_not_at_day_low")
                counts[key] = counts.get(key, 0) + 1
            elif b.open == day_low:
                counts["ll0_single_at_day_low"] = counts.get("ll0_single_at_day_low", 0) + 1
    return counts


# ---------------------------------------------------------------- エンジン

def _validate_limit_flags_values(day: DayInput) -> None:
    """PLM-2 S1: limit_flags_by_code の値域だけを検証する (fail-closed)。

    被覆 (キー存在) は検証しない: 決済完走のため、replay内部では
    値域外フラグだけを止める。被覆検証は正式ランナー入口側の
    validate_limit_flags_coverage が担う。
    """
    if not isinstance(day.limit_flags_by_code, Mapping):
        raise ValueError(
            f"PLM-2: DayInput.limit_flags_by_code must be a Mapping on {day.trading_date}")
    for code, pair in day.limit_flags_by_code.items():
        if (not isinstance(pair, (tuple, list)) or len(pair) != 2
                or any(isinstance(v, bool) or not isinstance(v, int) or v not in (0, 1) for v in pair)):
            raise ValueError(
                f"PLM-2: DayInput.limit_flags_by_code[{code!r}] must be (UL,LL) each 0/1 "
                f"on {day.trading_date}: {pair!r}")


def validate_limit_flags_coverage(day: DayInput,
                                  carryover_codes: Iterable[str] = (),
                                  exempt_codes: Iterable[str] = ()) -> None:
    """PLM-2 S1: 正式ランナー入口側の事前被覆検証 (fail-closed)。

    bars_by_code ∪ 持ち越し銘柄の全コードについて limit_flags_by_code
    のキー存在と値域 (0/1) を要求する。replay内部からは呼ばない
    (入口を通った入力では決済が必ず完走する裁定6)。

    PLM-2 S3: exempt_codes (既定は空＝従来挙動と完全一致) は、当日日足行
    自体が無く列射影の対象外と確定した銘柄 (untradable) だけを被覆対象
    から外すための明示引数。値域検証は exempt 銘柄を含む全キーに適用する。
    """
    _validate_limit_flags_values(day)
    target = (set(day.bars_by_code) | set(carryover_codes)) - set(exempt_codes)
    missing = sorted(c for c in target if c not in day.limit_flags_by_code)
    if missing:
        raise ValueError(
            f"PLM-2: DayInput.limit_flags_by_code missing keys "
            f"on {day.trading_date}: {missing}")


def _validate_complete_day_inputs(day: DayInput,
                                  carryover_codes: Iterable[str]) -> None:
    """EIN-3 正式モードの日次入力完全性検証 (fail-closed)。

    require_complete_day_inputs=True の時だけ日次処理の冒頭で呼ぶ。
    対象コード集合はマップが実際に参照される範囲とする (ステップA
    アダプタの被覆規約と一致): sector_map は bars_by_code のキー ∪
    持ち越し銘柄 (決済・ヒート判定でも参照される)、adj_factors は同集合
    から untradable_codes (当日 AdjFactor 欠落で取引不能・0バー前提の
    銘柄。adj が無いのが正規の形で、エントリー判定でも参照されない) を
    除いた範囲、rvol_by_code は bars_by_code のキーから持ち越し銘柄
    (新規エントリー候補でなく RVOL を参照しない) を除いた範囲のキーを
    必須とする (sector=None の明示的業種不明・rvol=None の正当な
    不発火は通す)。untradable_codes の重複・対象外コード・adj_factors
    との重なりは矛盾として拒否する。
    adj_factors の値は Decimal・有限・>0 を必須とする。
    """
    _validate_limit_flags_values(day)
    if day.ranked_codes is None:
        raise ValueError(
            "EIN-3 formal mode: DayInput.ranked_codes must be explicit "
            f"(got None) on {day.trading_date}")
    codes = set(day.bars_by_code) | set(carryover_codes)
    untradable = tuple(day.untradable_codes)
    if len(set(untradable)) != len(untradable):
        raise ValueError(
            "EIN-3 formal mode: DayInput.untradable_codes contains "
            f"duplicates on {day.trading_date}")
    unknown_untradable = sorted(set(untradable) - codes)
    if unknown_untradable:
        raise ValueError(
            "EIN-3 formal mode: DayInput.untradable_codes outside "
            f"bars/carryover on {day.trading_date}: {unknown_untradable}")
    contradicted = sorted(set(untradable) & set(day.adj_factors))
    if contradicted:
        raise ValueError(
            "EIN-3 formal mode: DayInput.untradable_codes present in "
            f"adj_factors on {day.trading_date}: {contradicted}")
    adj_target = codes - set(untradable)
    for name, mapping, target in (
            ("sector_map", day.sector_map, codes),
            ("adj_factors", day.adj_factors, adj_target),
            ("rvol_by_code", day.rvol_by_code,
             set(day.bars_by_code) - set(carryover_codes))):
        missing = sorted(c for c in target if c not in mapping)
        if missing:
            raise ValueError(
                f"EIN-3 formal mode: DayInput.{name} missing keys "
                f"on {day.trading_date}: {missing}")
    for code in sorted(adj_target):
        value = day.adj_factors[code]
        if (isinstance(value, bool) or not isinstance(value, Decimal)
                or not value.is_finite() or value <= 0):
            raise ValueError(
                f"EIN-3 formal mode: DayInput.adj_factors[{code}] must be "
                f"a positive finite Decimal on {day.trading_date}: {value!r}")


def run_historical_replay(
    days: Iterable[DayInput],
    orb_params: OrbParams = OrbParams(),
    cost_cfg: CostConfig = CostConfig(),
    risk_cfg: RiskConfig | None = None,
    math_cfg: G1MathConfig | None = None,
    locked: LockedSizingParams | None = None,
    engine_cfg: EngineConfig = EngineConfig(),
    external_intents=None,
) -> ReplayResult:
    """external_intents (S-1配線, 既定 None は従来挙動と完全一致):
    Mapping[date, Sequence[PluginOrderIntent]] を渡すと、その実行は全日とも
    外部インテント駆動になる (マッピングに無い日はインテントなし=新規なし)。
    インテントは ts+1分 (シグナルバーの確定時刻) に候補化し、entry_ref /
    stop_price はインテントの値をそのまま使う (エンジン内部ORBのストップ
    定義 or_high-stop_fraction*width とは定義が異なる場合がある。どちらが
    正かは候補側の事前登録が決め、エンジンは勝手に寄せない)。
    CM-2・サイジング・ヒート・業種クラスター・最大保有数・C-1・サブ
    ユニバース (Pmax) 等の不変制約は従来経路と同一コードで適用する。
    不正なインテント (buy以外・stop>=ref・日付不一致・(銘柄,ts) 重複・
    対象外の日付) は ValueError で fail-closed に遮断する。
    SP-19 N6: 同一銘柄の後続インテントは許可する (ロックは約定時点。
    約定済み銘柄は C-1 で止まる)。インテントの stop_trigger="close_confirm"
    は終値確定ストップ、stop_width はオフセット型ストップ幅として扱う。"""
    if not CASH_ONLY:
        raise CashOnlyViolationError("CASH_ONLY must be True")
    risk_cfg = risk_cfg or RiskConfig()
    if math_cfg is None or locked is None:
        raise ValueError("math_cfg and locked sizing params are required")
    cost_model = CostModel(cost_cfg)

    cash = math_cfg.capital_c2
    trades: list[ReplayTrade] = []
    rejected: dict[str, int] = {}
    cm2_evaluated = 0   # CM-2 ガード評価件数 (通過+スキップ)
    cm2_skipped = 0
    ph3_evaluated = 0   # PH-3 クラスター判定評価件数 (通過+棄却)
    ph3_rejected = 0
    heat_audit_records: list[HeatAuditRecord] = []   # PH-4 監査記録
    events: list[ReplayEvent] = []
    shortage_days: list[date] = []
    subuniverse_diagnostics: list[DailySubuniverseDiagnostic] = []
    leak_days: list[date] = []
    limit_down_carryover_count = 0   # EV-1: ポジション×跨ぎ日数
    ca_counts: dict[str, int] = {}   # CCA-2: 寄前CA変換の分類別件数
    ca_pnl: dict[str, Decimal] = {}   # CCA-2: 分類別損益寄与
    ca_fractional_reference = Decimal("0")   # CCA-2: 端数の理論参考額
    limit_flag_diag: dict[str, int] = {}   # PLM-2 S2 (G5): 全日集計
    carryover: dict[str, _Position] = {}   # EV-1: 翌営業日へ持ち越すポジション

    rejection_records: list[ReplayRejection] = []
    current_date: date | None = None

    def reject(reason: RejectReason, *, code: str, at: datetime,
               signal_bar_time: datetime | None = None,
               reference_price: Decimal | None = None,
               stop_price: Decimal | None = None,
               estimated_lot_loss_yen: Decimal | None = None,
               r_trade_yen: Decimal | None = None) -> None:
        rejected[reason.value] = rejected.get(reason.value, 0) + 1
        if engine_cfg.collect_rejection_records:
            if current_date is None:
                raise RuntimeError("rejection recorded outside a trading day")
            rejection_records.append(ReplayRejection(
                code=code, trading_date=current_date, at=at, reason=reason,
                signal_bar_time=signal_bar_time,
                reference_price=reference_price, stop_price=stop_price,
                estimated_lot_loss_yen=estimated_lot_loss_yen,
                r_trade_yen=r_trade_yen))

    days = list(days)
    external_by_date: dict[date, dict[str, object]] | None = None
    if external_intents is not None and engine_cfg.apply_natr_filter:
        # SP-18: NATR 判定は内部ORB経路専用。外部インテント駆動との併用は禁止
        raise ValueError("external_intents cannot be combined with apply_natr_filter")
    if external_intents is not None:
        external_by_date = {}
        _day_dates = {day.trading_date for day in days}
        for _d, _intents in external_intents.items():
            if _d not in _day_dates:
                raise ValueError(f"external_intents date outside replay days: {_d}")
            _m: dict[str, list] = {}
            _seen_keys: set[tuple[str, object]] = set()
            for _it in _intents:
                if getattr(_it, "side", None) != "buy":
                    raise ValueError("external intents must be cash long buys")
                # SP-19 N6: 同一銘柄の後続インテントを許可する (ロックは約定時点)。
                # (銘柄, ts) の完全重複だけを fail-closed で拒否する
                if (_it.symbol, _it.ts) in _seen_keys:
                    raise ValueError(f"duplicate external intent: {_it.symbol} {_it.ts}")
                _seen_keys.add((_it.symbol, _it.ts))
                if _it.ts.tzinfo is None or _it.ts.astimezone(JST).date() != _d:
                    raise ValueError(f"external intent date mismatch: {_it.symbol}")
                if not (_it.stop_price.is_finite() and _it.ref_price.is_finite()
                        and Decimal("0") < _it.stop_price < _it.ref_price):
                    raise ValueError(f"external intent prices invalid: {_it.symbol}")
                _trig = getattr(_it, "stop_trigger", "intrabar_low")
                if _trig not in ("intrabar_low", "close_confirm"):
                    raise ValueError(f"external intent stop_trigger invalid: {_it.symbol}")
                _w = getattr(_it, "stop_width", None)
                if _w is not None and not (
                        isinstance(_w, Decimal) and _w.is_finite()
                        and Decimal("0") < _w < _it.ref_price
                        and _it.stop_price == _it.ref_price - _w):
                    raise ValueError(f"external intent stop_width invalid: {_it.symbol}")
                _m.setdefault(_it.symbol, []).append(_it)
            for _lst in _m.values():
                _lst.sort(key=lambda i: i.ts)
            external_by_date[_d] = _m
    for day_idx, day in enumerate(days):
        d = day.trading_date
        current_date = d
        is_last_day = day_idx == len(days) - 1
        # PLM-2 S5 (MINOR-1): フラグ値域は正式モード以外でも常時検証する
        _validate_limit_flags_values(day)
        if engine_cfg.require_complete_day_inputs:
            # EIN-3 正式モード: 素通り既定を廃止し入力完全性を冒頭で検証する
            _validate_complete_day_inputs(day, tuple(carryover))
        if engine_cfg.apply_natr_filter:
            # SP-18 入力防御 (fail-closed): その日の処理開始前に NATR 値を検証する。
            # None は「不許可」として判定側で扱うためここでは通す
            for _code, _v in day.natr_by_code.items():
                if _v is None:
                    continue
                if (isinstance(_v, bool) or not isinstance(_v, Decimal)
                        or not _v.is_finite() or _v < 0):
                    raise ValueError(f"invalid natr value for {_code} on {d}: {_v!r}")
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
        # EV-1: 持ち越しポジションの銘柄がその日の day.bars_by_code に無い場合でも
        # KeyError にせず欠落 (バーなし) として扱う
        for code in carryover:
            bars_by_code.setdefault(code, {})
        sorted_bars: dict[str, list[MinuteBar]] = {
            code: sorted(bars, key=lambda b: b.ts) for code, bars in cleaned_bars.items()
        }
        # PLM-2 S5: 封印定数の整合を常時検証し、張り付き判定は
        # _ExecutionLimitLock へ封じ込める (診断カウンタは共有 dict へ直書き)
        _validate_limit_prices_values(day, sorted_bars)
        limit_lock = _ExecutionLimitLock(day, sorted_bars, limit_flag_diag)
        for _k, _v in _limit_flag_diagnostics(day, sorted_bars).items():
            limit_flag_diag[_k] = limit_flag_diag.get(_k, 0) + _v
        # UCAP-1: d-1 確定情報だけで最大45銘柄を選ぶ。当日バー実在は
        # 条件にしないため、当日0バー銘柄も枠を消費し次点は繰り上がらない。
        # Pmax の生値バインドは共通セレクタ側で担保する
        selection = select_preopen_subuniverse(
            tuple(day.bars_by_code) if day.ranked_codes is None else day.ranked_codes,
            day.prev_closes, locked.p_max,
            carryover_codes=tuple(carryover))
        eligible = selection.new_codes
        for code in selection.registered:
            cleaned_bars.setdefault(code, [])
            bars_by_code.setdefault(code, {})
            sorted_bars.setdefault(code, [])
        subuniverse_diagnostics.append(DailySubuniverseDiagnostic(
            trading_date=d, selection=selection,
            zero_bar_registered=tuple(c for c in selection.registered
                                      if not cleaned_bars[c])))
        if len(selection.eligible_before_cap) < math_cfg.min_subuniverse_size:
            shortage_days.append(d)
            events.append(ReplayEvent("SUBUNIVERSE_SHORTAGE", d, None, None))

        ranges: dict[str, tuple[Decimal, Decimal, Decimal, datetime] | None] = {
            code: _opening_range(sorted_bars[code], orb_params, engine_cfg)
            for code in sorted_bars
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
        ext_consumed: set[tuple[str, object]] = set()  # SP-19 N6: 候補評価を開始した外部インテント (銘柄, ts)
        imp1_recorded: set[str] = set()   # IMP-1: 棄却理由を銘柄×日で初回のみ記録
        natr_recorded: set[str] = set()   # SP-18: NATR 棄却を銘柄×日で初回のみ記録
        ca_skip_recorded: set[str] = set()   # EV-1: CA日スキップを銘柄×日で初回のみ記録
        pending: dict[str, _PendingEntry] = {}
        # EV-1: 前営業日からの持ち越しポジションを引き継ぐ (既定は空で従来挙動と一致)
        positions: dict[str, _Position] = carryover
        carryover = {}
        delayed_recorded = False
        day_realized = Decimal("0")   # PH-1: 当日確定損益 (日ごとにリセット)
        is_e4 = engine_cfg.exit_variant == "E4"
        e4_cutoff = datetime.combine(d, time(11, 20), tzinfo=JST)  # E4固定ゲート
        topix500_today: frozenset[str] = (frozenset(day.topix500_codes)
                                          if engine_cfg.apply_topix500_ticks else frozenset())

        def tick_kw(code: str) -> dict:
            # 呼値表の選択: 銘柄の当日時点の TOPIX500 区分と、当該営業日 (制度境界判定)
            return {"is_topix500": code in topix500_today, "on_date": d}

        def close_position(pos: _Position, exit_time: datetime, exit_ref: Decimal,
                           reason: ExitReason, ambiguity: AmbiguityFlag) -> None:
            nonlocal cash, day_realized
            exit_exec = cost_model.market_fill_price("sell", exit_ref, **tick_kw(pos.code))
            exit_commission = cost_model.commission(1)
            # entry_exec_price (加重平均) の Decimal 除算丸めで cash と乖離しないよう
            # 累積取得原価ベースで厳密に算出する (sum(net_pnl) == cash 変動)
            net = exit_exec * pos.qty - pos.entry_cost_total - pos.entry_commission - exit_commission
            cash += exit_exec * pos.qty - exit_commission
            day_realized += net
            if pos.ca_category is not None:
                ca_pnl[pos.ca_category] = ca_pnl.get(pos.ca_category, Decimal("0")) + net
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
                reject(RejectReason.VOLUME_CAP_PARTIAL_UNFILLED, code=pos.code, at=exit_time, reference_price=pos.entry_ref, stop_price=pos.stop_price)
                events.append(ReplayEvent("CANCELLED_UNFILLED", d, pos.code, exit_time))

        # CCA-2: 寄前CA変換。当日最初のバー評価より前に、持ち越しポジション
        # へだけ当日 ExRT/AdjFactor を適用する (新規エントリー・当日玉は対象外。
        # positions はこの時点では持ち越し分のみ)。整数株0件は売却額0円で
        # 寄前に強制精算し、原価全額を損失として記録する (売却ではないため
        # 決済手数料は取らない)
        for code in sorted(list(positions)):
            pos = positions[code]
            info = _convert_carryover_position_ca(
                pos, day.adj_factors.get(code, Decimal("1")),
                day.ex_rt_by_code.get(code))
            if info is None:
                continue
            ca_counts[info["category"]] = ca_counts.get(info["category"], 0) + 1
            if info["fractional_shares"] > 0:
                ca_counts["fractional_truncation"] = (
                    ca_counts.get("fractional_truncation", 0) + 1)
                ca_fractional_reference += info["fractional_reference_yen"]
            if info["sub_lot"]:
                ca_counts["sub_lot"] = ca_counts.get("sub_lot", 0) + 1
            if info["liquidate"]:
                ca_counts["fractional_liquidation"] = (
                    ca_counts.get("fractional_liquidation", 0) + 1)
                net = -pos.entry_cost_total - pos.entry_commission
                day_realized += net
                ca_pnl[info["category"]] = (
                    ca_pnl.get(info["category"], Decimal("0")) + net)
                trades.append(ReplayTrade(
                    code=code, trading_date=d, qty=pos.qty,
                    entry_time=pos.entry_time,
                    exit_time=datetime.combine(d, time(9, 0), tzinfo=JST),
                    entry_ref=pos.entry_ref, exit_ref=Decimal("0"),
                    entry_exec_price=pos.entry_exec_price,
                    exit_exec_price=Decimal("0"), net_pnl=net,
                    exit_reason=ExitReason.CA_FRACTIONAL_LIQUIDATION,
                    ambiguity=AmbiguityFlag.NONE))
                del positions[code]
                events.append(ReplayEvent("CA_FRACTIONAL_LIQUIDATION", d, code,
                                          datetime.combine(d, time(9, 0), tzinfo=JST)))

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
                if is_e4 and bar_ts >= e4_cutoff:
                    continue  # E4: 11:20 以降のバーでは新規約定させない (ゲートで取消し)
                if (engine_cfg.apply_ev1_guards
                        and limit_lock.is_up_locked(code, bar)):
                    continue  # EV-1: ストップ高張り付きの open では約定させず次バーへ繰り越す
                existing = positions.get(code)
                if existing is not None and bar.open <= existing.stop_price:
                    continue  # 寄りギャップダウン: 買い増しせずステップ3のストップ決済に委ねる
                if (existing is not None and existing.tp_price is not None
                        and bar.open >= existing.tp_price):
                    continue  # 利確水準超え始値: 買い増しせずステップ3の利確決済に委ねる (往復損失防止)
                if existing is None and bar.open <= order.stop_price:
                    # 未約定のままストップ水準を割った始値では新規約定しない
                    # (約定と同時に即ストップ決済になる往復損失を構造的に防ぐ)
                    reject(RejectReason.STOP_ALREADY_BREACHED, code=code, at=bar_ts, signal_bar_time=order.effective_from - timedelta(minutes=1), reference_price=order.entry_ref, stop_price=order.stop_price)
                    if order.was_volume_capped:
                        events.append(ReplayEvent("CANCELLED_UNFILLED", d, code, bar_ts))
                    del pending[code]
                    continue
                if existing is None and order.stop_width is not None \
                        and bar.open - order.stop_width <= 0:
                    # SP-19 N6: オフセット型は実ストップ (open - W) が正でなければ約定しない
                    reject(RejectReason.STOP_ALREADY_BREACHED, code=code, at=bar_ts, signal_bar_time=order.effective_from - timedelta(minutes=1), reference_price=order.entry_ref, stop_price=order.stop_price)
                    if order.was_volume_capped:
                        events.append(ReplayEvent("CANCELLED_UNFILLED", d, code, bar_ts))
                    del pending[code]
                    continue
                entry_exec = cost_model.market_fill_price("buy", bar.open, **tick_kw(code))
                rate = engine_cfg.volume_participation_rate
                discard_remainder = False
                if rate is None:
                    fill_qty = order.qty
                    if entry_exec * fill_qty + cost_model.commission(1) > cash:
                        reject(RejectReason.INSUFFICIENT_CASH, code=code, at=bar_ts, signal_bar_time=order.effective_from - timedelta(minutes=1), reference_price=order.entry_ref, stop_price=order.stop_price)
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
                        reject(RejectReason.INSUFFICIENT_CASH, code=code, at=bar_ts, signal_bar_time=order.effective_from - timedelta(minutes=1), reference_price=order.entry_ref, stop_price=order.stop_price)
                        if order.was_volume_capped:
                            events.append(ReplayEvent("CANCELLED_UNFILLED", d, code, bar_ts))
                        del pending[code]
                        continue
                entry_commission = cost_model.commission(1)
                cash -= entry_exec * fill_qty + entry_commission
                order.filled_qty += fill_qty
                order.qty -= fill_qty
                if existing is None:
                    # SP-19 N6: オフセット型の実ストップは初回約定バーの open - W で固定
                    actual_stop = (bar.open - order.stop_width
                                   if order.stop_width is not None
                                   else order.stop_price)
                    tp_price = None
                    if engine_cfg.take_profit_rr is not None:
                        tp_price = order.entry_ref + engine_cfg.take_profit_rr * (order.entry_ref - actual_stop)
                    positions[code] = _Position(
                        code=code, qty=fill_qty, entry_time=bar_ts,
                        entry_ref=bar.open, entry_exec_price=entry_exec,
                        stop_price=actual_stop, tp_price=tp_price,
                        entry_commission=entry_commission,
                        entry_cost_total=entry_exec * fill_qty,
                        close_confirm_stop=order.close_confirm_stop)
                else:
                    existing.qty += fill_qty
                    existing.entry_cost_total += entry_exec * fill_qty
                    existing.entry_exec_price = existing.entry_cost_total / existing.qty
                    existing.entry_commission += entry_commission
                entered_today.add(code)
                if discard_remainder and order.qty > 0:
                    # 現金不足で切り下げた残は終端破棄 (記録なしの消滅を禁止)
                    reject(RejectReason.INSUFFICIENT_CASH, code=code, at=bar_ts, signal_bar_time=order.effective_from - timedelta(minutes=1), reference_price=order.entry_ref, stop_price=order.stop_price)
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
                if pos.forced_exit and not (pos.close_confirm_stop
                                            and pos.stop_exit_pending):
                    continue  # 強制決済注文が優先 (ステップ2の強制約定で処理)。
                    # ただし SP-19 N6 の終値確定ストップ (pending) は理由優先のため
                    # 強制決済ステップより前にここで処理する
                bar = bars_by_code[code].get(bar_ts)
                if bar is None or bar_ts < pos.entry_time:
                    continue
                if (engine_cfg.apply_ev1_guards
                        and limit_lock.is_down_locked(code, bar)):
                    continue  # EV-1: ストップ安張り付きのバーでは決済せず次の実在バーへ
                tp_hit = (pos.tp_price is not None
                          and bar.high >= pos.tp_price + tick_size(pos.tp_price,
                                                                   **tick_kw(code)))
                if pos.close_confirm_stop:
                    # SP-19 N6: 終値確定ストップ。安値タッチでは決済せず、
                    # 終値 <= stop で pending を立て、次実在バーの open で決済する
                    if pos.stop_exit_pending:
                        close_position(pos, bar_ts, bar.open,
                                       ExitReason.STOP_LOSS_CLOSE_CONFIRM,
                                       AmbiguityFlag.NONE)
                    elif bar.close <= pos.stop_price:
                        pos.stop_exit_pending = True
                    elif tp_hit:
                        close_position(pos, bar_ts, pos.tp_price,
                                       ExitReason.TAKE_PROFIT, AmbiguityFlag.NONE)
                    elif pos.carryover_pending:
                        close_position(pos, bar_ts, bar.open,
                                       ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE,
                                       AmbiguityFlag.NONE)
                    continue
                stop_hit = bar.low <= pos.stop_price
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
                elif pos.carryover_pending:
                    # EV-1: 持ち越しポジションの最初の約定可能バー。ストップ/利確に
                    # 該当しなければ open で強制決済する
                    close_position(pos, bar_ts, bar.open,
                                   ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE, AmbiguityFlag.NONE)

            # 強制決済の約定判定 (ゲート以降の最初に出現する実在バーの open)
            for code in sorted(positions):
                pos = positions[code]
                if not pos.forced_exit:
                    continue
                bar = bars_by_code[code].get(bar_ts)
                if is_e4:
                    if bar is None or bar_ts < e4_cutoff:
                        continue
                    if (engine_cfg.apply_ev1_guards
                            and limit_lock.is_down_locked(code, bar)):
                        continue  # EV-1: 張り付きバーは読み飛ばす (日跨ぎは汎用機構に委ねる)
                    if bar.open <= pos.stop_price:
                        # Stop-First: 11:20 バーの open がストップ以下なら
                        # ギャップストップとして処理する (E0 の step3 と同規則)
                        flag = (AmbiguityFlag.ENTRY_BAR_STOP_HIT
                                if bar_ts == pos.entry_time else AmbiguityFlag.NONE)
                        close_position(pos, bar_ts, bar.open,
                                       ExitReason.STOP_LOSS, flag)
                    elif pos.carryover_pending:
                        close_position(pos, bar_ts, bar.open,
                                       ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE, AmbiguityFlag.NONE)
                    else:
                        close_position(pos, bar_ts, bar.open,
                                       ExitReason.FORCE_CLOSE_1120, AmbiguityFlag.NONE)
                    continue
                if bar is None or bar_ts < gate_force:
                    continue
                if (engine_cfg.apply_ev1_guards
                        and limit_lock.is_down_locked(code, bar)):
                    continue  # EV-1: 張り付きバーは読み飛ばし次の実在バーを試す
                if pos.carryover_pending:
                    if bar.open <= pos.stop_price:
                        close_position(pos, bar_ts, bar.open, ExitReason.STOP_LOSS,
                                       AmbiguityFlag.NONE)
                    else:
                        close_position(pos, bar_ts, bar.open,
                                       ExitReason.LIMIT_DOWN_CARRYOVER_CLOSE, AmbiguityFlag.NONE)
                    continue
                reason = (ExitReason.FORCE_CLOSE_1530_FALLBACK
                          if bar_ts.time() == time(15, 30) else ExitReason.FORCE_CLOSE_1520)
                close_position(pos, bar_ts, bar.open, reason, AmbiguityFlag.NONE)

            # 4) 時間ゲート
            if is_e4 and t_now == e4_cutoff:
                # E4: 11:20 で未約定エントリーを全取消し、保有玉へ強制決済を立てる
                for code in sorted(pending):
                    order = pending[code]
                    if order.was_volume_capped:
                        reject(RejectReason.VOLUME_CAP_UNFILLED
                               if order.filled_qty == 0
                               else RejectReason.VOLUME_CAP_PARTIAL_UNFILLED, code=code, at=t_now, signal_bar_time=order.effective_from - timedelta(minutes=1), reference_price=order.entry_ref, stop_price=order.stop_price)
                        events.append(ReplayEvent("CANCELLED_UNFILLED", d, code, t_now))
                    else:
                        reject(RejectReason.AFTER_ENTRY_CUTOFF_1120_E4, code=code, at=t_now, signal_bar_time=order.effective_from - timedelta(minutes=1), reference_price=order.entry_ref, stop_price=order.stop_price)
                pending.clear()
                for pos in positions.values():
                    pos.forced_exit = True
            if t_now == gate_close:
                for code in sorted(pending):
                    order = pending[code]
                    if order.was_volume_capped:
                        reject(RejectReason.VOLUME_CAP_UNFILLED
                               if order.filled_qty == 0
                               else RejectReason.VOLUME_CAP_PARTIAL_UNFILLED, code=code, at=t_now, signal_bar_time=order.effective_from - timedelta(minutes=1), reference_price=order.entry_ref, stop_price=order.stop_price)
                        events.append(ReplayEvent("CANCELLED_UNFILLED", d, code, t_now))
                    else:
                        reject(RejectReason.AFTER_ENTRY_CUTOFF_1518, code=code, at=t_now, signal_bar_time=order.effective_from - timedelta(minutes=1), reference_price=order.entry_ref, stop_price=order.stop_price)
                pending.clear()
            if t_now == gate_force:
                for pos in positions.values():
                    pos.forced_exit = True
            if t_now == gate_flat and positions and not delayed_recorded:
                delayed_recorded = True
                for code in sorted(positions):
                    events.append(ReplayEvent("FORCED_EXIT_DELAYED", d, code, t_now))

            # 5)+6) シグナル判定と新規発注 (15:18 未満のみ。E4 は 11:20 未満のみ)
            if t_now >= gate_close:
                continue
            if is_e4 and t_now >= e4_cutoff:
                continue
            candidates: list[tuple[Decimal, str, _PendingEntry]] = []
            for code in eligible:
                if code in entered_today or code in pending or code in positions:
                    continue  # C-1: 当日約定済み銘柄は同日再エントリー禁止
                if engine_cfg.apply_ev1_guards:
                    adj = day.adj_factors.get(code, Decimal("1"))
                    if is_corporate_action_day(adj):
                        if code not in ca_skip_recorded:
                            ca_skip_recorded.add(code)
                            reject(RejectReason.CORPORATE_ACTION_DAY_SKIP, code=code, at=t_now, signal_bar_time=bar_ts)
                        continue  # EV-1: CA 当日は新規シグナル対象外 (保有決済は妨げない)
                bar = bars_by_code[code].get(bar_ts)
                if bar is None:
                    continue
                intent = None
                if external_by_date is not None:
                    # SP-19 N6: 未消費インテントのうち確定時刻 (ts+1分) が一致する
                    # 最初の1件だけを候補化する。消費は候補評価の開始時点で
                    # 行い、棄却されたインテントは後続を妨げない (ロックは約定時点)
                    for _cand in external_by_date.get(d, {}).get(code, []):
                        if (code, _cand.ts) in ext_consumed:
                            continue
                        if _cand.ts + timedelta(minutes=1) < t_now:
                            # 確定時刻に候補化できなかったインテントは失効として
                            # 消費し、後続インテントを妨げない
                            ext_consumed.add((code, _cand.ts))
                            continue
                        if t_now == _cand.ts + timedelta(minutes=1):
                            intent = _cand
                            ext_consumed.add((code, _cand.ts))
                        break
                    if intent is None:
                        continue
                    ref_price = intent.ref_price
                    ext_stop_price = intent.stop_price
                    rvol = None
                    # CM-2 以降の共通制約へ合流する (下の分岐で使用)
                    stop_price = ext_stop_price
                    if stop_price >= ref_price:
                        continue
                    cm2_evaluated += 1
                    if not passes_min_stop_width(cost_model, ref_price, stop_price,
                                                 **tick_kw(code)):
                        cm2_skipped += 1
                        reject(RejectReason.MIN_STOP_WIDTH_CM2, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=ref_price, stop_price=stop_price)
                        continue
                    entry_est = cost_model.market_fill_price("buy", ref_price, **tick_kw(code))
                    exit_at_stop = cost_model.market_fill_price("sell", stop_price,
                                                                **tick_kw(code))
                    loss_per_share = entry_est - exit_at_stop
                    if loss_per_share <= 0:
                        continue
                    lot_loss = loss_per_share * LOT_SIZE + cost_model.commission(2)
                    if lot_loss > locked.r_trade:
                        reject(RejectReason.RISK_OVER_R_TRADE, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=ref_price, stop_price=stop_price, estimated_lot_loss_yen=lot_loss, r_trade_yen=locked.r_trade)
                        continue
                    lots_by_risk = int(locked.r_trade // lot_loss)
                    lots_by_cash = int(cash // (entry_est * LOT_SIZE + cost_model.commission(1)))
                    lots = min(lots_by_risk, lots_by_cash)
                    if lots <= 0:
                        reject(RejectReason.INSUFFICIENT_CASH, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=ref_price, stop_price=stop_price, estimated_lot_loss_yen=lot_loss, r_trade_yen=locked.r_trade)
                        continue
                    if len(set(positions) | set(pending)) >= math_cfg.max_positions_npos:
                        reject(RejectReason.MAX_POSITIONS_REACHED, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=ref_price, stop_price=stop_price, estimated_lot_loss_yen=lot_loss, r_trade_yen=locked.r_trade)
                        continue
                    order = _PendingEntry(
                        code=code, effective_from=t_now,
                        stop_price=stop_price, entry_ref=ref_price,
                        qty=lots * LOT_SIZE,
                        close_confirm_stop=(
                            getattr(intent, "stop_trigger", "intrabar_low")
                            == "close_confirm"),
                        stop_width=getattr(intent, "stop_width", None))
                    candidates.append((Decimal("0"), code, order))
                    continue
                rng = ranges[code]
                if rng is None:
                    continue
                or_high, _or_low, avg_volume, t_end, is_bullish = rng
                if t_now <= t_end:
                    continue  # RW-1: 銘柄ごとのレンジ窓終端を過ぎるまで判定しない
                rvol: Decimal | None = None
                if engine_cfg.apply_imp1_filter:
                    # IMP-1: ブレイク (Close > or_high) 自体が成立した場合に限り、
                    # 陽線→RVOL欠落→RVOL未満の順で判定し、棄却は銘柄×日で初回のみ記録
                    if not (bar.close > or_high):
                        continue
                    if not is_bullish:
                        if code not in imp1_recorded:
                            imp1_recorded.add(code)
                            reject(RejectReason.NOT_BULLISH_IMP1, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=bar.close)
                        continue
                    rvol = day.rvol_by_code.get(code)
                    if rvol is None:
                        if code not in imp1_recorded:
                            imp1_recorded.add(code)
                            reject(RejectReason.RVOL_MISSING_IMP1, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=bar.close)
                        continue
                    if rvol < engine_cfg.imp1_rvol_threshold:
                        if code not in imp1_recorded:
                            imp1_recorded.add(code)
                            reject(RejectReason.RVOL_BELOW_THRESHOLD_IMP1, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=bar.close)
                        continue
                elif not (bar.close > or_high
                        and Decimal(bar.volume) >= avg_volume * orb_params.volume_multiplier):
                    continue
                if engine_cfg.apply_natr_filter:
                    # SP-18: エントリー時点 NATR フィルター。ブレイク成立後・stop 計算と
                    # CM-2 の前に値の比較だけで判定し、棄却は銘柄×日で初回のみ記録
                    natr_v = day.natr_by_code.get(code)
                    if natr_v is None or natr_v < engine_cfg.natr_theta:
                        if code not in natr_recorded:
                            natr_recorded.add(code)
                            reject(RejectReason.NATR_MISSING if natr_v is None
                                   else RejectReason.NATR_BELOW_THRESHOLD,
                                   code=code, at=t_now, signal_bar_time=bar_ts,
                                   reference_price=bar.close)
                        continue
                stop_price = or_high - orb_params.stop_fraction * (or_high - _or_low)
                if stop_price >= bar.close:
                    continue
                # CM-2: 最小ストップ幅フロア。幅が max(2x往復M1, 20bps) 未満の
                # シグナルは約定前にスキップする (1Rあたりコスト比率50%超の防止)
                cm2_evaluated += 1
                if not passes_min_stop_width(cost_model, bar.close, stop_price,
                                             **tick_kw(code)):
                    cm2_skipped += 1
                    reject(RejectReason.MIN_STOP_WIDTH_CM2, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=bar.close, stop_price=stop_price)
                    continue
                # サイジング: 1単元の想定最大損失 (コスト込み) で判定する
                entry_est = cost_model.market_fill_price("buy", bar.close, **tick_kw(code))
                exit_at_stop = cost_model.market_fill_price("sell", stop_price,
                                                            **tick_kw(code))
                loss_per_share = entry_est - exit_at_stop
                if loss_per_share <= 0:
                    continue
                lot_loss = loss_per_share * LOT_SIZE + cost_model.commission(2)
                if lot_loss > locked.r_trade:
                    reject(RejectReason.RISK_OVER_R_TRADE, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=bar.close, stop_price=stop_price, estimated_lot_loss_yen=lot_loss, r_trade_yen=locked.r_trade)
                    continue
                lots_by_risk = int(locked.r_trade // lot_loss)
                lots_by_cash = int(cash // (entry_est * LOT_SIZE + cost_model.commission(1)))
                lots = min(lots_by_risk, lots_by_cash)
                if lots <= 0:
                    reject(RejectReason.INSUFFICIENT_CASH, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=bar.close, stop_price=stop_price, estimated_lot_loss_yen=lot_loss, r_trade_yen=locked.r_trade)
                    continue
                if len(set(positions) | set(pending)) >= math_cfg.max_positions_npos:
                    reject(RejectReason.MAX_POSITIONS_REACHED, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=bar.close, stop_price=stop_price, estimated_lot_loss_yen=lot_loss, r_trade_yen=locked.r_trade)
                    continue
                order = _PendingEntry(code=code, effective_from=t_now,
                                      stop_price=stop_price, entry_ref=bar.close,
                                      qty=lots * LOT_SIZE)
                # IMP-1 有効時は RVOL を優先キーにする (同時ブレイク時のRVOL順割当)。
                # 無効時は従来の当日出来高倍率がキー (挙動不変)
                sort_key = (rvol if (engine_cfg.apply_imp1_filter and rvol is not None)
                            else Decimal(bar.volume) / avg_volume)
                candidates.append((sort_key, code, order))
            # 決定論的順序: 出来高倍率降順 → コード昇順
            candidates.sort(key=lambda c: (-c[0], c[1]))
            h_limits = None
            if candidates:
                h_limits = heat_limits(r_trade=locked.r_trade, npos=math_cfg.max_positions_npos,
                                       capital=math_cfg.capital_c2,
                                       day_realized_pnl=day_realized)
            for _ratio, code, order in candidates:
                if len(set(positions) | set(pending)) >= math_cfg.max_positions_npos:
                    reject(RejectReason.MAX_POSITIONS_REACHED, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=order.entry_ref, stop_price=order.stop_price, r_trade_yen=locked.r_trade)
                    continue
                # PH-3: 33業種クラスター上限 (件数・業種ヒート)。棄却しても枠は閉じず
                # 次点RVOLの候補へ進む (異業種フォールスルー割当)。件数は銘柄数ベース
                # (部分約定の建玉と未約定残は同一銘柄で1件)
                sec_legs: dict[str, list[HeatLeg]] = {}
                sec_codes: dict[str, set[str]] = {}
                for p in positions.values():
                    k = sector_for(day.sector_map, p.code)
                    sec_legs.setdefault(k, []).append(HeatLeg(
                        qty=p.qty, avg_price=p.entry_exec_price, stop_price=p.stop_price))
                    sec_codes.setdefault(k, set()).add(p.code)
                for o in pending.values():
                    if o.qty <= 0:
                        continue
                    k = sector_for(day.sector_map, o.code)
                    sec_legs.setdefault(k, []).append(HeatLeg(
                        qty=o.qty, avg_price=o.entry_ref, stop_price=o.stop_price))
                    sec_codes.setdefault(k, set()).add(o.code)
                sector = sector_for(day.sector_map, code)
                ph3_evaluated += 1
                if not allows_sector_entry(
                        sector=sector, open_legs_by_sector=sec_legs,
                        new_risk=order.qty * max(Decimal("0"), order.entry_ref - order.stop_price),
                        npos=math_cfg.max_positions_npos, r_trade=locked.r_trade,
                        open_counts_by_sector={k: len(v) for k, v in sec_codes.items()}):
                    ph3_rejected += 1
                    reject(RejectReason.SECTOR_CLUSTER_LIMIT_REACHED, code=code, at=t_now, signal_bar_time=bar_ts, reference_price=order.entry_ref, stop_price=order.stop_price, r_trade_yen=locked.r_trade)
                    continue
                # PH-1: 元本基準ヒートを現在状態から毎回再計算する
                # (約定済み: 実約定平均単価基準 / 未約定残: 予約参照価格基準)
                legs = [HeatLeg(qty=p.qty, avg_price=p.entry_exec_price,
                                stop_price=p.stop_price) for p in positions.values()]
                legs += [HeatLeg(qty=o.qty, avg_price=o.entry_ref, stop_price=o.stop_price)
                         for o in pending.values() if o.qty > 0]
                new_risk = order.qty * max(Decimal("0"), order.entry_ref - order.stop_price)
                open_heat = open_heat_capital_yen(legs)
                # PH-4: 判定前の二系統ヒートと業種重複を監査記録する (観測専用。
                # 現在値 = bar_ts バーの close、バー欠落時は約定単価/予約参照価格)
                def _current_price(code_: str, fallback: Decimal) -> Decimal:
                    b = bars_by_code[code_].get(bar_ts)
                    return b.close if b is not None else fallback
                mtm_legs = [MtmLeg(qty=p.qty,
                                   current_price=_current_price(p.code, p.entry_exec_price),
                                   stop_price=p.stop_price) for p in positions.values()]
                mtm_legs += [MtmLeg(qty=o.qty,
                                    current_price=_current_price(o.code, o.entry_ref),
                                    stop_price=o.stop_price)
                             for o in pending.values() if o.qty > 0]
                open_codes = list({p.code for p in positions.values()}
                                  | {o.code for o in pending.values() if o.qty > 0})
                heat_audit_records.append(HeatAuditRecord(
                    trading_date=d, at=t_now, candidate_code=code,
                    open_heat_capital_yen=open_heat,
                    open_heat_mtm_yen=open_heat_mtm_yen(mtm_legs),
                    sector_duplicate_count=count_sector_duplicates(
                        [sector_for(day.sector_map, c) for c in open_codes])))
                if not allows_new_buy(open_heat=open_heat,
                                      new_risk=new_risk, h_eff=h_limits.h_eff):
                    # PH-4: 主因コードで記録する (判定結果自体は PH-1 と不変)
                    reject(heat_reject_reason(open_heat, new_risk, h_limits), code=code, at=t_now, signal_bar_time=bar_ts, reference_price=order.entry_ref, stop_price=order.stop_price, r_trade_yen=locked.r_trade)
                    continue
                pending[code] = order

        # 日跨ぎ: 残存ポジションは異常隔離 (統計から除外)。EV-1 有効時は
        # 最終日以外は翌営業日へ持ち越し、最終日の残存のみ従来どおり記録する
        # (持ち越しカウントには最終日残存分も含める)
        if positions:
            if engine_cfg.apply_ev1_guards and not is_last_day:
                for code in sorted(positions):
                    limit_down_carryover_count += 1
                    pos = positions[code]
                    pos.forced_exit = False
                    pos.carryover_pending = True
                carryover = positions
            else:
                leak_days.append(d)
                for code in sorted(positions):
                    if engine_cfg.apply_ev1_guards:
                        limit_down_carryover_count += 1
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
    cm2_ratio = (Decimal(cm2_skipped) / Decimal(cm2_evaluated)) if cm2_evaluated else Decimal("0")
    ph3_ratio = (Decimal(ph3_rejected) / Decimal(ph3_evaluated)) if ph3_evaluated else Decimal("0")
    return ReplayResult(
        trades=tuple(trades), rejected_counts=rejected, events=tuple(events),
        subuniverse_shortage_days=tuple(shortage_days), eod_leak_days=tuple(leak_days),
        ambiguous_ratio=ratio, net_profit=sum((t.net_pnl for t in trades), Decimal("0")),
        profit_factor=pf, max_drawdown=max_dd,
        min_stop_width_skip_count=cm2_skipped, min_stop_width_skip_ratio=cm2_ratio,
        sector_cluster_reject_count=ph3_rejected, sector_cluster_reject_ratio=ph3_ratio,
        heat_audit_records=tuple(heat_audit_records),
        concentration_reject_counts=concentration_reject_summary(rejected),
        sector_duplicate_holding_count=sum(r.sector_duplicate_count
                                           for r in heat_audit_records),
        limit_down_carryover_count=limit_down_carryover_count,
        limit_flag_diagnostics=dict(limit_flag_diag),
        subuniverse_diagnostics=tuple(subuniverse_diagnostics),
        rejection_records=tuple(rejection_records),
        ca_carryover_counts=dict(ca_counts),
        ca_carryover_pnl=dict(ca_pnl),
        ca_fractional_reference_yen=ca_fractional_reference)
