"""TOK-2: エラー分類の推測コード・部分一致撤去と銘柄なし4xxのfail-closed化。

確定仕様 (PLAN TOK-2 / 2026-12-13 日次自己改善・agy Carbon High 判定):
- 推測エラーコード (例 "400100") とキーワード部分一致
  (TOKEN/INVARIANT/BUSINESS_KEYWORDS) は全撤去する。分類は
  error_code / message の文字列を一切読まない。
  "通信用"⊃"信用"、"cash shortage"⊃"short"、"token bucket"⊃"token"
  のような文言で HARD_STOP / REAUTH_ONCE へ誤爆しない。
- 不変条件違反 (現物限定・空売り禁止・除外銘柄) は送信前/スキーマ層の
  型付き構造化フラグ (invariant_violation: bool) だけで最優先 HARD_STOP。
  送信後の通信不定と重なった場合は requires_unfilled_check=True を併存させる。
- /kabusapi/token 自体の失敗は HARD_AUTH_HALT とし、REAUTH_ONCE へ
  絶対に入れない (再認証ループ禁止)。
- 外部応答は確認済みプロトコル事実だけで判定する:
    timed_out / http_status is None / >=500 -> RECONCILE_ORDERS (突合必須)
    非 /token の http_status == 401        -> REAUTH_ONCE
    symbol 付き 4xx                        -> LOCK_SYMBOL_DAY
    symbol なし 4xx (429含む)              -> CLOSE_ONLY
      ただし突合系エンドポイント自体の4xx、または突合不能が明示された
      場合は HARD_STOP (fail-closed)。
- 分類の適用 (apply) では reauth_used を早期消費しない。再認証の消費は
  実際に再認証を実行する側 (TOK-3) が世代付きで明示記録する。
- 自動再送・数量変更は全分岐で恒常禁止 (may_resend /
  may_change_quantity は常に False)。

既存 p4_mode_guard.classify_kabu_error は変更しない。本モジュールは
その後継分類であり、実配線 (imp4 等への接続) は Pre-G2 で行う。
標準ライブラリのみ。現物限定・ブラックリストには触れない。
新規戦略パラメータ 0 個・DSR 計上 0 試行。
"""
from __future__ import annotations

from dataclasses import dataclass, field

__all__ = [
    "RECONCILE_ORDERS",
    "REAUTH_ONCE",
    "LOCK_SYMBOL_DAY",
    "HARD_STOP",
    "HARD_AUTH_HALT",
    "CLOSE_ONLY",
    "ENDPOINT_KINDS",
    "RECONCILE_ENDPOINT_KINDS",
    "Tok2ErrorInfo",
    "Tok2Decision",
    "Tok2ActionTracker",
    "classify_tok2_error",
]

RECONCILE_ORDERS = "reconcile_orders"
REAUTH_ONCE = "reauth_once"
LOCK_SYMBOL_DAY = "lock_symbol_day"
HARD_STOP = "hard_stop"
HARD_AUTH_HALT = "hard_auth_halt"
CLOSE_ONLY = "close_only"

# エンドポイント種別は呼び出し側が型付きで渡す。パス文字列の推測はしない。
ENDPOINT_KINDS = frozenset({
    "token", "order", "cancel", "orders", "positions", "wallet",
    "board", "register", "other",
})
# 口座正本の突合に使うエンドポイント。これ自体が4xxで使えない場合は
# 突合不能として HARD_STOP へ倒す。
RECONCILE_ENDPOINT_KINDS = frozenset({"orders", "positions", "wallet"})


@dataclass(frozen=True)
class Tok2ErrorInfo:
    """分類への型付き入力。error_code / message は保持のみで分類に使わない。"""

    http_status: int | None = None
    endpoint_kind: str = "other"
    symbol: str | None = None
    timed_out: bool = False
    invariant_violation: bool = False
    reconcile_possible: bool = True
    error_code: str | None = None
    message: str | None = None

    def __post_init__(self) -> None:
        if self.http_status is not None:
            if isinstance(self.http_status, bool) or not isinstance(self.http_status, int):
                raise ValueError("http_status must be an int or None")
            if not (100 <= self.http_status <= 599):
                raise ValueError("http_status must be in [100, 599]")
        if self.endpoint_kind not in ENDPOINT_KINDS:
            raise ValueError(f"unknown endpoint_kind: {self.endpoint_kind!r}")
        if self.symbol is not None:
            if not isinstance(self.symbol, str) or not self.symbol.strip():
                raise ValueError("symbol must be a non-blank string or None")
        for name in ("timed_out", "invariant_violation", "reconcile_possible"):
            if not isinstance(getattr(self, name), bool):
                raise ValueError(f"{name} must be a bool")
        if self.error_code is not None and not isinstance(self.error_code, str):
            raise ValueError("error_code must be a string or None")
        if self.message is not None and not isinstance(self.message, str):
            raise ValueError("message must be a string or None")


@dataclass(frozen=True)
class Tok2Decision:
    category: str
    symbol: str | None = None
    may_resend: bool = False
    may_change_quantity: bool = False
    may_reauth: bool = False
    requires_unfilled_check: bool = False

    def __post_init__(self) -> None:
        if self.may_resend or self.may_change_quantity:
            raise ValueError("resend / quantity change are permanently prohibited")


def _is_communication_indeterminate(info: Tok2ErrorInfo) -> bool:
    return info.timed_out or info.http_status is None or info.http_status >= 500


def classify_tok2_error(info: Tok2ErrorInfo) -> Tok2Decision:
    """型付き入力だけで分類する。文字列 (code/message) は一切読まない。"""
    if not isinstance(info, Tok2ErrorInfo):
        raise ValueError("info must be a Tok2ErrorInfo")
    symbol = info.symbol.strip() if isinstance(info.symbol, str) else None
    indeterminate = _is_communication_indeterminate(info)

    # 1. 型付き不変条件違反だけが最優先 HARD_STOP。通信不定が重なれば
    #    突合必須を併存させる (突合を飛ばして止めない)。
    if info.invariant_violation:
        return Tok2Decision(
            category=HARD_STOP, symbol=symbol,
            requires_unfilled_check=indeterminate,
        )
    # 2. /token 自体の失敗は再認証ループに入れない。
    if info.endpoint_kind == "token":
        return Tok2Decision(category=HARD_AUTH_HALT, symbol=symbol)
    # 3. 通信不定・5xx は成否不明なので突合のみ。
    if indeterminate:
        return Tok2Decision(
            category=RECONCILE_ORDERS, symbol=symbol,
            requires_unfilled_check=True,
        )
    # 4. 非 /token の 401 だけが単発再認証。401単独で未発注とは断定せず
    #    突合必須を併存させる (再認証後の突合は TOK-3 の順序)。
    if info.http_status == 401:
        return Tok2Decision(
            category=REAUTH_ONCE, symbol=symbol,
            may_reauth=True, requires_unfilled_check=True,
        )
    # 5. 4xx: 銘柄付きは当日ロック、銘柄なしは fail-closed。
    if info.http_status is not None and 400 <= info.http_status < 500:
        if symbol is not None:
            return Tok2Decision(category=LOCK_SYMBOL_DAY, symbol=symbol)
        if info.endpoint_kind in RECONCILE_ENDPOINT_KINDS or not info.reconcile_possible:
            return Tok2Decision(
                category=HARD_STOP, symbol=None,
                requires_unfilled_check=True,
            )
        return Tok2Decision(
            category=CLOSE_ONLY, symbol=None,
            requires_unfilled_check=True,
        )
    # 2xx/3xx 等はエラーではない。分類対象外を fail-closed で弾く。
    raise ValueError(f"http_status {info.http_status} is not an error status")


@dataclass
class Tok2ActionTracker:
    """分類結果の当日適用。reauth の早期消費はしない。

    reauth_consumed は record_reauth_executed(generation) の明示記録
    でのみ立つ。apply() で REAUTH_ONCE を何回適用しても消費されない
    (同一旧世代の並行401は TOK-3 の単一フライトが合流させる)。
    """

    locked_symbols: set = field(default_factory=set)
    close_only: bool = False
    hard_stop: bool = False
    hard_auth_halt: bool = False
    reauth_consumed_generation: int | None = None

    @property
    def reauth_consumed(self) -> bool:
        return self.reauth_consumed_generation is not None

    def apply(self, decision: Tok2Decision) -> Tok2Decision:
        if not isinstance(decision, Tok2Decision):
            raise ValueError("decision must be a Tok2Decision")
        if decision.category == HARD_STOP:
            self.hard_stop = True
        elif decision.category == HARD_AUTH_HALT:
            self.hard_auth_halt = True
        elif decision.category == CLOSE_ONLY:
            self.close_only = True
        elif decision.category == LOCK_SYMBOL_DAY:
            if decision.symbol:
                self.locked_symbols.add(decision.symbol)
        elif decision.category == REAUTH_ONCE:
            # 早期消費しない。分類だけでは再認証枠を使わない。
            pass
        elif decision.category == RECONCILE_ORDERS:
            pass
        else:
            raise ValueError(f"unknown category: {decision.category!r}")
        return decision

    def record_reauth_executed(self, generation: int) -> bool:
        """再認証を実際に実行した世代を明示記録する。同世代の再記録は False。"""
        if isinstance(generation, bool) or not isinstance(generation, int) or generation < 1:
            raise ValueError("generation must be a positive int")
        if self.reauth_consumed_generation is not None:
            return False
        self.reauth_consumed_generation = generation
        return True

    def is_locked(self, symbol: str) -> bool:
        return symbol in self.locked_symbols
