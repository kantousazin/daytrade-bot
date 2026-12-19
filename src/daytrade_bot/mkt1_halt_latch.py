"""MKT-1: 銘柄別／全体 Close-Only 当日ラッチと再開時即時保護決済。

立会中の売買停止 (kabu_board_parser の trading_halted) を観測した銘柄を、
当日大引けまで不可逆に Close-Only (新規禁止・決済のみ) へラッチする
純粋な判定モジュール。実運用 (板サイクル／EV-4) への配線は Pre-G2。

設計不変条件 (PLAN MKT-1 / 2026-12-13 agy Carbon High 判定):
  - ラッチに閾値パラメータは無い (新規戦略パラメータ 0 個)。1 回でも
    trading_halted を観測した銘柄は当日中ずっと新規買い禁止であり、
    再開 (halted でない観測) でもラッチは解除されない。
  - 全監視銘柄がラッチされたら口座全体の market_halt_close_only も
    ラッチする (全体停止時の自動全銘柄封鎖)。こちらも当日不可逆。
  - 決済優越: ラッチは新規買いだけを塞ぎ、保有現物の決済売りは
    ラッチ中・口座全体ラッチ中でも常時通過する。
  - 再開時即時保護決済: 建玉保有銘柄の停止解除を検知したら、15:20 を
    待たず即時決済へ移行する。ただし発注前に注文照合 (実保有・未約定
    注文との突合) が成功していることが前提で、照合が未了／不一致の
    間は発注せず pending のまま保持する (推測で売らない)。
  - 現物限定。売りは照合で実在が確認できた保有現物に対してのみ出す。
    空売りの概念は持たない。
  - 不正入力 (監視外銘柄・bool でない halted・非正数量等) は全て
    ValueError で fail-closed。監視外銘柄を黙って通す経路は無い。
  - ラッチは営業日単位のインスタンスに閉じる。翌営業日は新しい
    インスタンスを作る (当日ラッチを持ち越す reset 経路は持たない)。

本モジュールは標準ライブラリのみを使い、実口座・実発注・ネットワーク・
壁時計には一切触れない (ブローカーは Protocol で注入する境界のみ、
時刻は呼び出し側が観測事実として渡す)。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Dict, List, Mapping, Optional, Protocol, Tuple

REASON_CODE_LATCHED = "code_close_only_latched"
REASON_MARKET_LATCHED = "market_halt_close_only_latched"
REASON_RESUME_EXIT = "immediate_exit_on_resume"
REASON_RECONCILIATION_PENDING = "reconciliation_pending"
REASON_RECONCILIATION_FAILED = "reconciliation_failed"


def _require_code(value, name: str = "code") -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"{name} must be a non-blank string without surrounding whitespace")
    return value


def _require_bool(value, name: str) -> bool:
    if not isinstance(value, bool):
        raise ValueError(f"{name} must be a bool")
    return value


def _require_qty(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int")
    return value


@dataclass(frozen=True)
class ObservationResult:
    code: str
    latched: bool               # この銘柄が Close-Only ラッチ済みか
    market_latched: bool        # 口座全体ラッチ済みか
    resumed: bool               # 今回の観測で停止解除を検知したか
    exit_pending: bool          # 照合待ちの即時決済が pending か


@dataclass(frozen=True)
class EntryDecision:
    code: str
    allowed: bool
    reasons: Tuple[str, ...]    # 拒否時は必ず理由コードを持つ (無言破棄禁止)


@dataclass(frozen=True)
class ExitDirective:
    code: str
    qty: int
    order_id: Optional[str]
    reason: str = REASON_RESUME_EXIT


class SellBroker(Protocol):
    """再開時保護決済の最小面。呼ぶのは保有現物の成行売りのみ。"""

    def place_market_sell(self, symbol: str, qty: int, *, reason: str) -> str: ...


class HaltLatch:
    """1 営業日分の Close-Only ラッチ。当日中は解除経路を持たない。"""

    def __init__(self, trading_date: str, monitored_codes) -> None:
        if not isinstance(trading_date, str) or not trading_date.strip():
            raise ValueError("trading_date must be a non-blank string")
        codes = tuple(monitored_codes)
        if not codes:
            raise ValueError("monitored_codes must not be empty")
        for c in codes:
            _require_code(c, "monitored code")
        if len(set(codes)) != len(codes):
            raise ValueError("monitored_codes must be unique")
        self.trading_date = trading_date
        self.monitored_codes: Tuple[str, ...] = codes
        self._monitored = frozenset(codes)
        self._latched: set = set()
        self._market_latched = False
        self._halted_now: set = set()
        self._positions: Dict[str, int] = {}
        self._exit_pending: set = set()
        self._exit_issued: List[ExitDirective] = []

    # --- 状態参照 ---------------------------------------------------
    @property
    def latched_codes(self) -> Tuple[str, ...]:
        return tuple(c for c in self.monitored_codes if c in self._latched)

    @property
    def market_latched(self) -> bool:
        return self._market_latched

    @property
    def exit_pending_codes(self) -> Tuple[str, ...]:
        return tuple(c for c in self.monitored_codes if c in self._exit_pending)

    @property
    def exit_directives(self) -> Tuple[ExitDirective, ...]:
        return tuple(self._exit_issued)

    def _check_code(self, code) -> str:
        _require_code(code)
        if code not in self._monitored:
            raise ValueError(f"code is not monitored: {code!r}")
        return code

    # --- 建玉の登録 ---------------------------------------------------
    def set_position(self, code, qty: int) -> None:
        """保有現物の数量を登録する (0 は建玉なしとして登録解除)。"""
        self._check_code(code)
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 0:
            raise ValueError("qty must be a non-negative int")
        if qty == 0:
            self._positions.pop(code, None)
            self._exit_pending.discard(code)
        else:
            self._positions[code] = qty

    # --- 観測 ---------------------------------------------------------
    def observe(self, code, *, trading_halted: bool,
                has_position: Optional[bool] = None) -> ObservationResult:
        """板観測 1 件を取り込む。halted なら即ラッチ (不可逆)。"""
        self._check_code(code)
        _require_bool(trading_halted, "trading_halted")
        if has_position is not None:
            _require_bool(has_position, "has_position")
            if not has_position:
                self._positions.pop(code, None)
                self._exit_pending.discard(code)
        resumed = False
        if trading_halted:
            self._latched.add(code)
            self._halted_now.add(code)
            if self._monitored <= self._latched:
                self._market_latched = True
        else:
            if code in self._halted_now:
                resumed = True
                self._halted_now.discard(code)
                # 建玉がある銘柄だけが即時保護決済の対象。建玉なしの
                # 再開はラッチ継続のみ (新規は当日の残りも禁止)。
                if code in self._positions:
                    self._exit_pending.add(code)
        return ObservationResult(
            code=code,
            latched=code in self._latched,
            market_latched=self._market_latched,
            resumed=resumed,
            exit_pending=code in self._exit_pending,
        )

    def observe_market_halt(self) -> None:
        """市場全体停止の観測。口座全体ラッチ＋全銘柄ラッチ。"""
        self._latched |= self._monitored
        self._halted_now |= self._monitored
        self._market_latched = True

    # --- 新規可否 (決済優越) ------------------------------------------
    def check_new_entry(self, code) -> EntryDecision:
        self._check_code(code)
        reasons: List[str] = []
        if code in self._latched:
            reasons.append(REASON_CODE_LATCHED)
        if self._market_latched:
            reasons.append(REASON_MARKET_LATCHED)
        return EntryDecision(code, not reasons, tuple(reasons))

    def allow_new_entry(self, code) -> bool:
        return self.check_new_entry(code).allowed

    def allow_exit(self, code) -> bool:
        """決済売りはラッチ状態によらず常時通過する (決済優越)。"""
        self._check_code(code)
        return True

    # --- 再開時即時保護決済 -------------------------------------------
    def execute_resume_exit(self, code, *, reconciled: bool,
                            broker: SellBroker) -> Optional[ExitDirective]:
        """照合成功時に限り pending 中の建玉を即時成行売りする。

        pending でない銘柄・照合未成功では発注しない (None を返す)。
        ブローカー例外はそのまま伝播させる (再試行しない)。
        """
        self._check_code(code)
        _require_bool(reconciled, "reconciled")
        if broker is None:
            raise ValueError("broker is required")
        if code not in self._exit_pending:
            return None
        if not reconciled:
            return None
        qty = self._positions.get(code)
        if qty is None:
            self._exit_pending.discard(code)
            return None
        _require_qty(qty, "position qty")
        order_id = broker.place_market_sell(code, qty, reason=REASON_RESUME_EXIT)
        if not isinstance(order_id, str) or not order_id.strip():
            raise ValueError("broker returned an invalid order id")
        directive = ExitDirective(code, qty, order_id)
        self._exit_issued.append(directive)
        self._exit_pending.discard(code)
        self._positions.pop(code, None)
        return directive
