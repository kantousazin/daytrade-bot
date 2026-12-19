"""Pre-G2: kabuステーションAPI 情報系・取引余力系のクライアント側流量制限。

公式OpenAPI v1.5 (kabu_STATION_API.yaml) のタグ説明を 2026-12-11 に一次確認:
- order (発注系): 秒間10件の流量制限
- wallet (取引余力): 秒間10件ほどの流量制限
- info (情報系): 秒間10件ほどの流量制限
- auth / register: 流量制限の数値記載なし

PLAN Pre-G2 規約は「発注系・情報系とも公式上限の半分以下」。発注系は
IMP-4 (imp4_execution_resilience.RateControlledQueue) が秒間5件以下・
決済予約枠付きで既に担うため、ここでは重複させず情報系と取引余力系だけを
扱う。取引余力は PLAN の文言に無いが、公式に同水準の制限が明記されている
ため同じ半分以下を適用する (緩める理由がない)。

「10件ほど」は近似表記であり、正確な境界は公式未公表。よって名目10件の
半分である5件を設定可能な天井とし、実際の本番値は呼び出し側が明示する
(既定値なし)。auth / register は公式数値が無いため、推測した上限を作らず
カテゴリ自体を受け付けない (登録は preg2_registration_client が最大2呼び出し・
リトライなしに構造的に制限済み)。

トークンバケットは満タンからのバースト＋補充で任意の1秒窓に天井超を
許しうるため、IMP-4 と同じスライディングウィンドウ (now-1秒, now] で数える。
カテゴリごとに独立 (公式制限がタグ別のため)。拒否された要求は枠を消費せず、
実行された要求は例外で終わっても消費する (上流へ届いた可能性を消さない)。
リトライ・sleep・壁時計・ネットワークは持たない。時刻は tz-aware の明示引数。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable, Optional, TypeVar

# 公式OpenAPI v1.5 タグ説明。wallet/info は「10件ほど」の近似表記。
OFFICIAL_NOMINAL_LIMIT_PER_SECOND = 10
MAX_CONFIGURABLE_PER_SECOND = 5  # 名目上限の半分 (PLAN Pre-G2)

INFO = "info"
WALLET = "wallet"
_CATEGORIES = (INFO, WALLET)

REASON_OK = "ok"
REASON_RATE_LIMITED = "client_rate_limited"

T = TypeVar("T")


@dataclass(frozen=True)
class RateDecision:
    allowed: bool
    category: str
    reason: str
    # 拒否時、最古の枠内要求が窓から外れる時刻。許可時は None。
    retry_at: Optional[datetime] = None


class RateLimitedError(RuntimeError):
    """run() が枠不足で呼び出し自体を行わなかった。"""

    def __init__(self, decision: RateDecision) -> None:
        super().__init__(
            f"{decision.category} client rate limit reached; "
            f"retry at {decision.retry_at!r}")
        self.decision = decision


def _require_limit(name: str, value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{name} must be a positive int: {value!r}")
    if value > MAX_CONFIGURABLE_PER_SECOND:
        raise ValueError(
            f"{name} must be <= {MAX_CONFIGURABLE_PER_SECOND} "
            "(half the official nominal 10/s limit, PLAN Pre-G2)")
    return value


class KabuReadRateLimiter:
    """情報系・取引余力系をカテゴリ別スライディングウィンドウで制限する。"""

    def __init__(self, *, info_per_second: int, wallet_per_second: int) -> None:
        self._limits = {
            INFO: _require_limit("info_per_second", info_per_second),
            WALLET: _require_limit("wallet_per_second", wallet_per_second),
        }
        self._times: dict[str, list[datetime]] = {c: [] for c in _CATEGORIES}
        self._last: dict[str, Optional[datetime]] = {c: None for c in _CATEGORIES}

    def _check(self, category: str, now: datetime) -> None:
        if category not in _CATEGORIES:
            raise ValueError(
                f"category must be one of {_CATEGORIES} (order is IMP-4's "
                f"queue; auth/register have no official numeric limit): "
                f"{category!r}")
        if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
            raise ValueError("now must be a tz-aware datetime")
        last = self._last[category]
        if last is not None and now < last:
            raise ValueError(f"{category} time went backwards")

    def acquire(self, category: str, now: datetime) -> RateDecision:
        """枠があれば1件消費して許可、無ければ消費せず拒否を返す。"""
        self._check(category, now)
        self._last[category] = now
        window_start = now - timedelta(seconds=1)
        recent = [t for t in self._times[category] if window_start < t <= now]
        self._times[category] = recent
        if len(recent) >= self._limits[category]:
            return RateDecision(
                allowed=False, category=category,
                reason=REASON_RATE_LIMITED,
                retry_at=recent[0] + timedelta(seconds=1))
        recent.append(now)
        return RateDecision(allowed=True, category=category, reason=REASON_OK)

    def run(self, category: str, now: datetime, call: Callable[[], T]) -> T:
        """枠がある時だけ call をちょうど1回実行する。

        枠不足では call を一切呼ばず RateLimitedError。call の例外は
        再送せず伝播し、消費した枠は戻さない (要求が上流へ届いた可能性)。
        """
        if not callable(call):
            raise ValueError("call must be callable")
        decision = self.acquire(category, now)
        if not decision.allowed:
            raise RateLimitedError(decision)
        return call()
