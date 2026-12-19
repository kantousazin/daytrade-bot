"""戦略プラグイン基盤 (S-1): 戦略非依存インターフェースと ORB アダプタ。

規約 (PLAN.md タスク S-1、agy 反映案4で確定):
  - バックテスト実行基盤は ORB 専用にせず、戦略は
    ``DailyContext + IntradayBarView + PortfolioView -> PluginOrderIntent[]``
    という戦略非依存インターフェースで受ける。
  - 不変制約 (現物限定・ブラックリスト・C-1・ヒート・呼値等) は全て
    risk_gate / replay エンジン側に集約する。本モジュールは売買判断の
    入出力の型と未来参照防止だけを担い、制約を緩める経路は持たない。
  - プラグインへ渡す IntradayBarView は「確定済みバー」だけを返す:
    バー [ts, ts+1分) が cutoff 以前に閉じたものだけが見える。cutoff より
    後のバーを入力に混ぜてもプラグインの観測は変わらない (構造的防止)。
  - エントリーは現物ロングのみ。PluginOrderIntent は side="buy" 以外を
    型レベルで拒否し、売り (空売り) インテントは生成できない。
  - G1 判定レポート生成は戦略のパラメータ定義マニフェスト
    (StrategyManifest) 駆動とする。パラメータ数は識別子込み4個以内
    (E-1 の上限と同一) を fail-closed で強制する。

本モジュールは replay エンジン本体には接続しない (ORB の約定・決済の
正は replay.py のまま)。プラグインは候補シグナルの生成責務だけを持ち、
サイジング・約定・決済はエンジン側の不変条件として残る。
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Mapping, Protocol, runtime_checkable

from .strategy_orb import MinuteBar, OrbParams, generate_signal

SequenceBars = Sequence[MinuteBar]

MAX_PARAMS_INCLUDING_IDENTIFIER = 4
_PARAMETER_KINDS = ("continuous", "discrete", "identifier")


def _require_finite_positive(name: str, value: Decimal) -> None:
    if not isinstance(value, Decimal):
        raise ValueError(f"{name} must be Decimal")
    if not value.is_finite() or value <= 0:
        raise ValueError(f"{name} must be positive and finite")


@dataclass(frozen=True)
class ParameterSpec:
    """マニフェスト内のパラメータ定義1件。kind は continuous/discrete/
    identifier のいずれか。不正値は ValueError (fail-closed)。"""

    name: str
    kind: str
    default: str

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("parameter name must be non-empty")
        if self.kind not in _PARAMETER_KINDS:
            raise ValueError(f"unknown parameter kind: {self.kind}")
        if self.kind in ("continuous", "discrete"):
            # 既定値は数値として解釈できること (マニフェスト駆動の前提)
            try:
                Decimal(self.default)
            except Exception as exc:
                raise ValueError(
                    f"parameter default must be numeric: {self.name}"
                ) from exc


@dataclass(frozen=True)
class StrategyManifest:
    """戦略のパラメータ定義マニフェスト。G1 レポートはこれを駆動源とする。"""

    strategy_id: str
    family: str
    parameter_specs: tuple[ParameterSpec, ...] = ()

    def __post_init__(self) -> None:
        if not self.strategy_id:
            raise ValueError("strategy_id must be non-empty")
        if not self.family:
            raise ValueError("family must be non-empty")
        names = [s.name for s in self.parameter_specs]
        if len(names) != len(set(names)):
            raise ValueError("duplicate parameter name in manifest")
        # 識別子 (strategy_id) 込みで上限4個 (E-1 と同一規約)
        if len(self.parameter_specs) + 1 > MAX_PARAMS_INCLUDING_IDENTIFIER:
            raise ValueError(
                f"param count including identifier exceeds "
                f"{MAX_PARAMS_INCLUDING_IDENTIFIER}: {self.strategy_id}")

    @property
    def param_count_including_identifier(self) -> int:
        return len(self.parameter_specs) + 1

    def parameter_values(self) -> dict[str, str]:
        return {s.name: s.default for s in self.parameter_specs}

    def as_dict(self) -> dict:
        return {
            "strategy_id": self.strategy_id,
            "family": self.family,
            "parameters": [
                {"name": s.name, "kind": s.kind, "default": s.default}
                for s in self.parameter_specs
            ],
            "param_count_including_identifier":
                self.param_count_including_identifier,
        }


@dataclass(frozen=True)
class DailyContext:
    """その営業日の開始時点で確定している日次文脈 (当日確定値は含めない)。"""

    trade_date: date
    symbols: tuple[str, ...]
    prev_close_by_code: Mapping[str, Decimal] = field(default_factory=dict)

    def __post_init__(self) -> None:
        symbols = tuple(self.symbols)
        if list(symbols) != sorted(set(symbols)):
            raise ValueError("symbols must be sorted and unique")
        for code, price in self.prev_close_by_code.items():
            if code not in symbols:
                raise ValueError(f"prev_close for unknown symbol: {code}")
            _require_finite_positive(f"prev_close[{code}]", price)


class IntradayBarView:
    """確定済みバーだけを公開する読み取り専用ビュー。

    bars(code) は ts + 1分 <= cutoff のバー (その分が閉じて確定したバー)
    だけを時刻昇順で返す。cutoff 後のバーは入力に存在しても観測できない。
    """

    def __init__(self, bars_by_code: Mapping[str, SequenceBars],
                 cutoff: datetime) -> None:
        if cutoff.tzinfo is None:
            raise ValueError("cutoff must be timezone-aware")
        self._cutoff = cutoff
        self._bars: dict[str, tuple[MinuteBar, ...]] = {}
        for code, bars in bars_by_code.items():
            confirmed = tuple(sorted(
                (b for b in bars if b.ts + timedelta(minutes=1) <= cutoff),
                key=lambda b: b.ts))
            for prev, cur in zip(confirmed, confirmed[1:]):
                if prev.ts == cur.ts:
                    raise ValueError(f"duplicate bar ts for {code}: {cur.ts}")
            self._bars[code] = confirmed

    @property
    def cutoff(self) -> datetime:
        return self._cutoff

    def symbols(self) -> tuple[str, ...]:
        return tuple(sorted(self._bars))

    def bars(self, code: str) -> tuple[MinuteBar, ...]:
        return self._bars.get(code, ())


@dataclass(frozen=True)
class PortfolioView:
    """プラグインへ渡すポートフォリオの不変スナップショット。"""

    cash: Decimal
    open_symbols: tuple[str, ...] = ()
    exited_today: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.cash, Decimal) or not self.cash.is_finite() \
                or self.cash < 0:
            raise ValueError("cash must be a finite non-negative Decimal")
        if list(self.open_symbols) != sorted(set(self.open_symbols)):
            raise ValueError("open_symbols must be sorted and unique")


STOP_TRIGGERS = ("intrabar_low", "close_confirm")


@dataclass(frozen=True)
class PluginOrderIntent:
    """プラグインが返すエントリー意図。現物ロングのみ (side は buy 固定)。

    SP-19 N6: stop_trigger は "intrabar_low" (既定・従来挙動: 安値タッチで
    同一バー stop 価格決済) か "close_confirm" (終値確定→次実在バーの open
    決済)。stop_width はオフセット型ストップの幅 W で、指定時は
    stop_price == ref_price - stop_width (約定前推定) を要求し、実際の
    ストップは replay が初回約定バーの open - W で固定する。
    """

    symbol: str
    ref_price: Decimal
    stop_price: Decimal
    ts: datetime
    side: str = "buy"
    reason: str = ""
    stop_trigger: str = "intrabar_low"
    stop_width: Decimal | None = None

    def __post_init__(self) -> None:
        if self.side != "buy":
            raise ValueError(
                "plugin intents are cash-only long entries: side must be "
                f"'buy', got {self.side!r}")
        if not self.symbol:
            raise ValueError("symbol must be non-empty")
        _require_finite_positive("ref_price", self.ref_price)
        _require_finite_positive("stop_price", self.stop_price)
        if self.stop_price >= self.ref_price:
            raise ValueError("stop_price must be below ref_price for longs")
        if self.ts.tzinfo is None:
            raise ValueError("intent ts must be timezone-aware")
        if self.stop_trigger not in STOP_TRIGGERS:
            raise ValueError(f"unknown stop_trigger: {self.stop_trigger!r}")
        if self.stop_width is not None:
            _require_finite_positive("stop_width", self.stop_width)
            if self.stop_width >= self.ref_price:
                raise ValueError("stop_width must be below ref_price")
            if self.stop_price != self.ref_price - self.stop_width:
                raise ValueError(
                    "offset intent requires stop_price == ref_price - stop_width")


@runtime_checkable
class StrategyPlugin(Protocol):
    """戦略プラグインのインターフェース。"""

    manifest: StrategyManifest

    def generate(self, daily: DailyContext, view: IntradayBarView,
                 portfolio: PortfolioView) -> tuple[PluginOrderIntent, ...]:
        ...


def run_plugin(plugin: StrategyPlugin, daily: DailyContext,
               view: IntradayBarView,
               portfolio: PortfolioView) -> tuple[PluginOrderIntent, ...]:
    """プラグインを実行し、返却インテントをエンジン境界で再検証する。

    検証: マニフェスト妥当性 (構築時に検証済みのものを再確認)、インテントは
    DailyContext.symbols 内の銘柄のみ、同一銘柄の重複なし、ts <= cutoff。
    違反は ValueError で fail-closed に遮断する。
    """
    manifest = plugin.manifest
    if not isinstance(manifest, StrategyManifest):
        raise ValueError("plugin.manifest must be a StrategyManifest")
    # 再構築して不変条件 (パラメータ上限・重複) を再検証する
    StrategyManifest(manifest.strategy_id, manifest.family,
                     manifest.parameter_specs)
    intents = plugin.generate(daily, view, portfolio)
    seen: set[str] = set()
    for intent in intents:
        if not isinstance(intent, PluginOrderIntent):
            raise ValueError("plugin must return PluginOrderIntent items")
        if intent.symbol not in daily.symbols:
            raise ValueError(
                f"intent symbol outside daily universe: {intent.symbol}")
        if intent.symbol in seen:
            raise ValueError(
                f"duplicate intent for symbol: {intent.symbol}")
        if intent.ts > view.cutoff:
            raise ValueError(
                f"intent ts after cutoff (future reference): {intent.ts}")
        seen.add(intent.symbol)
    return tuple(intents)


class PluginRegistry:
    """strategy_id をキーとするプラグイン登録表。重複登録は fail-closed。"""

    def __init__(self) -> None:
        self._plugins: dict[str, StrategyPlugin] = {}

    def register(self, plugin: StrategyPlugin) -> StrategyPlugin:
        strategy_id = plugin.manifest.strategy_id
        if strategy_id in self._plugins:
            raise ValueError(f"duplicate strategy_id: {strategy_id}")
        self._plugins[strategy_id] = plugin
        return plugin

    def get(self, strategy_id: str) -> StrategyPlugin:
        return self._plugins[strategy_id]

    def strategy_ids(self) -> tuple[str, ...]:
        return tuple(sorted(self._plugins))

    def manifests(self) -> list[dict]:
        return [self._plugins[sid].manifest.as_dict()
                for sid in self.strategy_ids()]


@dataclass(frozen=True)
class OrbPlugin:
    """既存 ORB シグナル (strategy_orb) のプラグインアダプタ。

    現物限定のため generate_signal の売りシグナルは破棄し、買いのみを
    PluginOrderIntent 化する。バーは IntradayBarView の確定済みバーだけを
    使うため、cutoff より後のブレイクは観測できない。
    """

    params: OrbParams = OrbParams()
    exit_variant: str = "E0"

    @property
    def manifest(self) -> StrategyManifest:
        p = self.params
        return StrategyManifest(
            strategy_id=f"ORB-{self.exit_variant}",
            family="ORB",
            parameter_specs=(
                ParameterSpec("range_minutes", "discrete",
                              str(p.range_minutes)),
                ParameterSpec("volume_multiplier", "continuous",
                              str(p.volume_multiplier)),
                ParameterSpec("stop_fraction", "continuous",
                              str(p.stop_fraction)),
            ),
        )

    def generate(self, daily: DailyContext, view: IntradayBarView,
                 portfolio: PortfolioView) -> tuple[PluginOrderIntent, ...]:
        intents: list[PluginOrderIntent] = []
        for code in daily.symbols:
            if code in portfolio.exited_today:
                continue  # C-1: 同日再エントリーはエンジン側でも遮断するが候補も出さない
            signal = generate_signal(code, list(view.bars(code)), self.params)
            if signal is None or signal.side != "buy":
                continue
            intents.append(PluginOrderIntent(
                symbol=code, ref_price=signal.ref_price,
                stop_price=signal.stop_price, ts=signal.ts,
                reason=signal.reason))
        return tuple(intents)
