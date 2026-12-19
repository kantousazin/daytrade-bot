"""SOR-3: 非東証呼値刻み (サブティック) 約定の照合・型点検。

SOR 約定は PTS / MS プール等で東証呼値の倍数でない価格 (小数・サブ
ティック) で成立しうる。SOR-2 で確定したとおり、kabu API の約定価格は
number/double で小数許容であり、実執行先フィールドは提供されない。
したがって本モジュールは「実約定価格の受入専用」であり:

  - 実約定価格が東証呼値 (config.tick_size) の倍数でなくても、拒否・
    丸め・整数化を一切しない。Decimal のまま正確に保持する。
  - 呼値倍数かどうかは診断分類 (is_subtick) としてだけ記録し、合否や
    照合エラーには接続しない。
  - 発注価格の呼値検証とは分離する。本モジュールは発注価格を検証
    しない (発注側は broker_kabu.KabuOrderRequest.validate が担い、
    本モジュールはそちらへ干渉しない)。指値発注価格にサブティックを
    許す変更ではない。
  - 損益・スリッページ・部分約定の加重平均・残数量導出
    (OrderQty - CumQty、SOR-2 確定) は全て Decimal で計算し、
    float 経由の二進誤差を持ち込まない (float 入力は str 経由で変換)。
  - 不正入力 (bool・None・NaN/Inf・0以下・数量の不正・CumQty の
    OrderQty 超過) は ValueError で fail-closed。推測で補正しない。
  - 新規戦略パラメータ 0 個、DSR 計上なし。現物限定は呼び出し側の
    既存ガードが担い、本モジュールは売買判断を持たない。

本モジュールは標準ライブラリのみを使い、実口座・実発注・ネット
ワークには一切触れない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Iterable, Optional, Tuple

from .config import tick_size

REASON_SUBTICK = "subtick_fill_price"
REASON_QTY_MISMATCH = "cum_qty_mismatch"
REASON_PRICE_DEVIATION = "fill_price_differs_from_expected"


def parse_fill_price(value, name: str = "fill_price") -> Decimal:
    """実約定価格を Decimal へ変換する。呼値倍数であることは要求しない。

    受理: Decimal / int (bool 除外) / float (str 経由) / 数値文字列。
    拒否: bool・None・NaN/Inf・0以下・非数値は ValueError。
    """
    if isinstance(value, bool) or value is None:
        raise ValueError(f"{name} must be a positive finite Decimal, got {value!r}")
    if isinstance(value, Decimal):
        price = value
    elif isinstance(value, int):
        price = Decimal(value)
    elif isinstance(value, float):
        try:
            price = Decimal(str(value))
        except InvalidOperation as exc:
            raise ValueError(f"{name} must be numeric, got {value!r}") from exc
    elif isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{name} must not be blank")
        try:
            price = Decimal(text)
        except InvalidOperation as exc:
            raise ValueError(f"{name} must be numeric, got {value!r}") from exc
    else:
        raise ValueError(f"{name} must be Decimal/int/float/str, got {type(value).__name__}")
    if not price.is_finite() or price <= 0:
        raise ValueError(f"{name} must be a positive finite Decimal, got {price!r}")
    return price


def _require_qty(value, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{name} must be a positive int, got {value!r}")
    return value


def _require_code(value) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise ValueError(f"code must be a non-blank string, got {value!r}")
    return value


def is_subtick_price(price, *, is_topix500: bool = False, on_date=None) -> bool:
    """東証呼値を参照基準とした診断分類のみ。True でも拒否理由にはならない。

    参照呼値は価格帯で決まる tick_size(price) を使い、price がその
    整数倍でない場合に True。執行先は SOR-2 で UNAVAILABLE と確定して
    いるため、これは東証基準での分類であって約定の不正ではない。
    """
    p = parse_fill_price(price, "price")
    tick = tick_size(p, is_topix500=is_topix500, on_date=on_date)
    return (p % tick) != 0


@dataclass(frozen=True)
class FillRecord:
    """実約定 1 件 (部分約定の RecType=8 レコード 1 件に対応)。"""

    code: str
    side: str  # "buy" / "sell" (現物の買い・保有現物の売りのみを想定)
    qty: int
    price: Decimal
    is_topix500: bool = False

    def __post_init__(self):
        _require_code(self.code)
        if self.side not in ("buy", "sell"):
            raise ValueError(f"side must be 'buy' or 'sell', got {self.side!r}")
        _require_qty(self.qty, "qty")
        object.__setattr__(self, "price", parse_fill_price(self.price))
        if not isinstance(self.is_topix500, bool):
            raise ValueError("is_topix500 must be a bool")

    @property
    def is_subtick(self) -> bool:
        return is_subtick_price(self.price, is_topix500=self.is_topix500)

    @property
    def notional(self) -> Decimal:
        return self.price * self.qty


def accept_fill(code, side, qty, price, *, is_topix500: bool = False) -> FillRecord:
    """実約定を受け入れる。サブティック価格でも拒否・丸めをしない。"""
    return FillRecord(code=code, side=side, qty=qty,
                      price=parse_fill_price(price), is_topix500=is_topix500)


def weighted_average_price(fills: Iterable[FillRecord]) -> Decimal:
    """部分約定列の数量加重平均価格。量子化せず Decimal のまま返す。"""
    items = tuple(fills)
    if not items:
        raise ValueError("fills must not be empty")
    for f in items:
        if not isinstance(f, FillRecord):
            raise ValueError("fills must contain FillRecord only")
    total_qty = sum(f.qty for f in items)
    total = sum((f.notional for f in items), Decimal("0"))
    return total / Decimal(total_qty)


def round_trip_pnl(*, entry_price, exit_price, qty: int) -> Decimal:
    """現物ロング往復の実現損益 (手数料・コストは含めない素の価格差)。

    サブティック価格でも Decimal 精度でそのまま計算する。
    """
    _require_qty(qty, "qty")
    entry = parse_fill_price(entry_price, "entry_price")
    exit_ = parse_fill_price(exit_price, "exit_price")
    return (exit_ - entry) * qty


@dataclass(frozen=True)
class SlippageResult:
    per_share: Decimal       # 符号付き (buy: fill-ref / sell: ref-fill。正=不利)
    yen: Decimal             # per_share * qty
    bps: Decimal             # per_share / ref * 10000
    adverse: bool            # per_share > 0


def compute_slippage(*, side: str, ref_price, fill_price, qty: int) -> SlippageResult:
    """想定価格と実約定価格の乖離。サブティック約定でもそのまま算出する。"""
    if side not in ("buy", "sell"):
        raise ValueError(f"side must be 'buy' or 'sell', got {side!r}")
    _require_qty(qty, "qty")
    ref = parse_fill_price(ref_price, "ref_price")
    fill = parse_fill_price(fill_price, "fill_price")
    per_share = (fill - ref) if side == "buy" else (ref - fill)
    return SlippageResult(
        per_share=per_share,
        yen=per_share * qty,
        bps=(per_share / ref) * Decimal("10000"),
        adverse=per_share > 0,
    )


@dataclass(frozen=True)
class ReconciliationResult:
    matched: bool
    cum_qty: int
    residual_qty: int        # OrderQty - CumQty (SOR-2 確定の導出)
    avg_price: Optional[Decimal]
    reasons: Tuple[str, ...]  # 診断理由コード (サブティックは不一致理由にしない)


def reconcile_fills(*, order_qty: int, fills: Iterable[FillRecord],
                    reported_cum_qty=None,
                    expected_price=None) -> ReconciliationResult:
    """注文照合: 数量の一致だけを合否とし、価格は診断に分離する。

    - cum_qty は RecType=8 約定レコードの数量合計。reported_cum_qty が
      与えられればそれと一致しなければ不一致 (捏造しない)。
    - 残数量は専用フィールドが無いため OrderQty - CumQty で導出する
      (SOR-2)。CumQty > OrderQty は構造異常として ValueError。
    - サブティック約定が含まれても matched は変わらない。期待価格との
      差は REASON_PRICE_DEVIATION として診断記録するだけに留める。
    """
    _require_qty(order_qty, "order_qty")
    items = tuple(fills)
    for f in items:
        if not isinstance(f, FillRecord):
            raise ValueError("fills must contain FillRecord only")
    cum_qty = sum(f.qty for f in items)
    if cum_qty > order_qty:
        raise ValueError(f"cum_qty {cum_qty} exceeds order_qty {order_qty}")
    reasons = []
    matched = True
    if reported_cum_qty is not None:
        if isinstance(reported_cum_qty, bool) or not isinstance(reported_cum_qty, int) \
                or reported_cum_qty < 0:
            raise ValueError(f"reported_cum_qty must be a non-negative int, got {reported_cum_qty!r}")
        if reported_cum_qty != cum_qty:
            matched = False
            reasons.append(REASON_QTY_MISMATCH)
    if any(f.is_subtick for f in items):
        reasons.append(REASON_SUBTICK)
    avg_price = weighted_average_price(items) if items else None
    if expected_price is not None and avg_price is not None:
        expected = parse_fill_price(expected_price, "expected_price")
        if avg_price != expected:
            reasons.append(REASON_PRICE_DEVIATION)
    return ReconciliationResult(
        matched=matched,
        cum_qty=cum_qty,
        residual_qty=order_qty - cum_qty,
        avg_price=avg_price,
        reasons=tuple(reasons),
    )
