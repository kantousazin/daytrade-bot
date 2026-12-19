"""P-4: Paper/Live モード二重物理遮断＋kabu API 明示エラーコードの保守的分類。

フェーズ1。perkin のモード判定事故 (Paper/Live を実行時に切り替えて実発注が
漏れる) と、発注エラーの場当たりリトライ (数量変更リトライ等) への対策。

設計不変条件:
  - モードは起動時環境で決まるプロセス不変の単一値 (SHADOW_PAPER / LIVE) のみ。
    銘柄別・戦略別・実行時の切替 API は存在しない。未設定・不正値は fail-closed。
  - SHADOW_PAPER では bot 内アダプタを仮想シンクへ差し替えるのに加え、
    localhost 中継ゲートウェイ側でも POST /sendorder・PUT /cancelorder を
    HTTP 403 で物理遮断し、下流 (kabuステーション) へ到達させない。
  - 明示エラーは保守的に分類し、いかなる分類でも自動再送・自動数量変更は
    一切しない (may_resend / may_change_quantity は常に False)。
      通信不定・5xx      -> GET /orders 突合 (RECONCILE_ORDERS)
      トークン失効       -> 未発注確認後の単発再認証のみ (REAUTH_ONCE, 1回限り)
      業務拒否           -> 当該銘柄を当日ロック (LOCK_SYMBOL_DAY)
      不変条件違反       -> 即 HARD_STOP (信用/空売り系パラメータ拒否等)

本モジュールは実口座・実発注には一切接続しない。
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Mapping
from urllib.parse import unquote


class ExecutionMode(str, Enum):
    SHADOW_PAPER = "SHADOW_PAPER"
    LIVE = "LIVE"


ENV_KEY = "DAYTRADE_EXECUTION_MODE"


def resolve_execution_mode(env: Mapping[str, str] | None = None) -> ExecutionMode:
    """起動時環境から単一モードを確定する。未設定・不正は ValueError。"""
    source = os.environ if env is None else env
    raw = source.get(ENV_KEY)
    if raw is None or not str(raw).strip():
        raise ValueError(f"{ENV_KEY} is not set; mode must be fixed at startup (fail-closed)")
    try:
        return ExecutionMode(str(raw).strip())
    except ValueError:
        raise ValueError(f"unknown execution mode: {raw!r}") from None


@dataclass(frozen=True)
class ModeGuard:
    """プロセス不変のモード保持。frozen のため実行時変更は構造的に不可。"""

    mode: ExecutionMode

    def __post_init__(self) -> None:
        if not isinstance(self.mode, ExecutionMode):
            raise ValueError("mode must be an ExecutionMode")

    @property
    def is_shadow(self) -> bool:
        return self.mode is ExecutionMode.SHADOW_PAPER


def select_order_adapter(mode: ExecutionMode, *, live_client=None, paper_sink=None):
    """モードに応じて発注アダプタを一元選択する。必要側の欠落は ValueError。"""
    if not isinstance(mode, ExecutionMode):
        raise ValueError("mode must be an ExecutionMode")
    if mode is ExecutionMode.SHADOW_PAPER:
        if paper_sink is None:
            raise ValueError("SHADOW_PAPER requires a paper sink adapter")
        return paper_sink
    if live_client is None:
        raise ValueError("LIVE requires a live client adapter")
    return live_client


@dataclass
class VirtualPaperSink:
    """SHADOW_PAPER 用の仮想シンク。下流クライアントは保持せず到達不能。"""

    sent: list = field(default_factory=list)
    cancelled: list = field(default_factory=list)
    _seq: int = 0

    def send_order(self, request) -> str:
        self._seq += 1
        self.sent.append(request)
        return f"PAPER-{self._seq:06d}"

    def cancel_order(self, order_id: str) -> None:
        self.cancelled.append(order_id)


# --- ゲートウェイ側の物理遮断 ---

_BLOCKED_SEGMENTS = {"sendorder", "cancelorder"}
_METHOD_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]*$")


@dataclass(frozen=True)
class GatewayResponse:
    status: int
    body: object
    downstream_called: bool


def _normalized_segments(path: str) -> list[str]:
    if not isinstance(path, str) or not path.strip():
        raise ValueError("path must be a non-blank string")
    decoded = path
    for _ in range(8):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    else:
        if unquote(decoded) != decoded:
            raise ValueError("path percent-encoding is nested too deeply")
    if any(ord(c) < 32 or ord(c) == 127 or c.isspace() for c in decoded):
        raise ValueError("path must not contain whitespace or control characters")
    decoded = decoded.split("#", 1)[0].split("?", 1)[0].replace("\\", "/")
    segments = [s.lower() for s in decoded.split("/") if s]
    if not segments:
        raise ValueError("path must contain at least one segment")
    return segments


def gateway_guard(
    mode: ExecutionMode,
    method: str,
    path: str,
    downstream: Callable[[], tuple[int, object]],
) -> GatewayResponse:
    """ゲートウェイ中継の入口。SHADOW では発注系を 403 で遮断し下流を呼ばない。"""
    if not isinstance(mode, ExecutionMode):
        raise ValueError("mode must be an ExecutionMode")
    if not callable(downstream):
        raise ValueError("downstream must be callable")
    if not isinstance(method, str) or not _METHOD_RE.fullmatch(method):
        raise ValueError("method must be a well-formed HTTP method token")
    segments = _normalized_segments(path)
    if mode is ExecutionMode.SHADOW_PAPER and _BLOCKED_SEGMENTS.intersection(segments):
        return GatewayResponse(status=403, body={"error": "shadow_paper_blocked"}, downstream_called=False)
    status, body = downstream()
    return GatewayResponse(status=int(status), body=body, downstream_called=True)


# --- kabu API 明示エラーの保守的分類 ---

RECONCILE_ORDERS = "reconcile_orders"
REAUTH_ONCE = "reauth_once"
LOCK_SYMBOL_DAY = "lock_symbol_day"
HARD_STOP = "hard_stop"

TOKEN_CODES = {"TOKEN_EXPIRED", "TOKEN_INVALID", "UNAUTHORIZED", "400100", "401"}
TOKEN_KEYWORDS = ("token", "トークン", "認証", "unauthorized")
INVARIANT_CODES = {
    "MARGIN_PROHIBITED", "SHORT_SELLING_PROHIBITED",
    "CASH_MARGIN_VIOLATION", "INVARIANT_VIOLATION",
}
INVARIANT_KEYWORDS = (
    "cashmargin", "cash_margin", "margin_trade", "信用", "空売", "売り建て", "short",
)
BUSINESS_CODES = {
    "INSUFFICIENT_FUNDS", "PRICE_LIMIT", "TRADING_HALTED", "INVALID_LOT_SIZE",
    "INVALID_UNIT", "INVALID_PRICE", "MARKET_CLOSED", "ORDER_NOT_ACCEPTED",
    "INSUFFICIENT_CASH",
}
BUSINESS_KEYWORDS = (
    "余力", "値幅", "売買停止", "単元", "価格", "insufficient", "halt", "lot", "limit",
)


@dataclass(frozen=True)
class KabuErrorInfo:
    http_status: int | None = None
    error_code: str | None = None
    message: str | None = None
    symbol: str | None = None
    timed_out: bool = False

    def __post_init__(self) -> None:
        if self.http_status is not None and (
            not isinstance(self.http_status, int) or not (100 <= self.http_status <= 599)
        ):
            raise ValueError("http_status must be an int in [100, 599] or None")


@dataclass(frozen=True)
class ErrorDecision:
    category: str
    symbol: str | None
    may_resend: bool = False
    may_change_quantity: bool = False
    may_reauth: bool = False
    requires_unfilled_check: bool = False


def classify_kabu_error(info: KabuErrorInfo) -> ErrorDecision:
    """明示エラーを分類する。再送・数量変更はいかなる場合も許可しない。"""
    if not isinstance(info, KabuErrorInfo):
        raise ValueError("info must be a KabuErrorInfo")
    code = (info.error_code or "").strip().upper()
    text = f"{info.error_code or ''} {info.message or ''}".lower()

    # 不変条件違反は他の何より優先して全体停止 (現物限定の恒常ルール)。
    if code in INVARIANT_CODES or any(k in text for k in INVARIANT_KEYWORDS):
        return ErrorDecision(category=HARD_STOP, symbol=info.symbol)
    # 通信不定: 応答なし・タイムアウト・5xx は発注成否が不明なので突合のみ。
    if info.timed_out or info.http_status is None or info.http_status >= 500:
        return ErrorDecision(category=RECONCILE_ORDERS, symbol=info.symbol, requires_unfilled_check=True)
    # トークン失効: 未発注確認のうえ単発再認証のみ。再送はしない。
    if info.http_status == 401 or code in TOKEN_CODES or any(k in text for k in TOKEN_KEYWORDS):
        return ErrorDecision(
            category=REAUTH_ONCE, symbol=info.symbol,
            may_reauth=True, requires_unfilled_check=True,
        )
    # 業務拒否 (既知コード/キーワード、およびその他の明示 4xx) は当日ロック。
    if (
        code in BUSINESS_CODES
        or any(k in text for k in BUSINESS_KEYWORDS)
        or 400 <= info.http_status < 500
    ):
        return ErrorDecision(category=LOCK_SYMBOL_DAY, symbol=info.symbol)
    # ここに来るのは 2xx/3xx 等の非エラー。エラー分類の対象外として fail-closed にロック側へ倒す。
    return ErrorDecision(category=LOCK_SYMBOL_DAY, symbol=info.symbol)


@dataclass
class ErrorActionTracker:
    """分類結果を当日状態へ適用する。ロック・全体停止・再認証回数を保持する。"""

    locked_symbols: set = field(default_factory=set)
    hard_stop: bool = False
    reauth_used: bool = False

    def apply(self, decision: ErrorDecision) -> ErrorDecision:
        if not isinstance(decision, ErrorDecision):
            raise ValueError("decision must be an ErrorDecision")
        if decision.category == HARD_STOP:
            self.hard_stop = True
            return decision
        if decision.category == LOCK_SYMBOL_DAY:
            if decision.symbol:
                self.locked_symbols.add(decision.symbol)
            return decision
        if decision.category == REAUTH_ONCE:
            if self.reauth_used:
                # 単発再認証を使い切った後の再失効は再認証を許可せず突合へ倒す。
                return ErrorDecision(
                    category=RECONCILE_ORDERS, symbol=decision.symbol,
                    requires_unfilled_check=True,
                )
            self.reauth_used = True
            return decision
        return decision

    def is_locked(self, symbol: str) -> bool:
        return symbol in self.locked_symbols
