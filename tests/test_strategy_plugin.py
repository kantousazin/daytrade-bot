"""S-1 戦略プラグイン基盤のテスト。

各テストには「どの退行で赤になるか」を1行コメントで明記する。
"""
from __future__ import annotations

import sys
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.strategy_orb import MinuteBar
from daytrade_bot.strategy_plugin import (
    DailyContext,
    IntradayBarView,
    OrbPlugin,
    ParameterSpec,
    PluginOrderIntent,
    PluginRegistry,
    PortfolioView,
    StrategyManifest,
    run_plugin,
)

JST = timezone(timedelta(hours=9))
DAY = date(2026, 12, 7)


def _bar(hour: int, minute: int, o: str, h: str, lo: str, c: str,
         volume: int) -> MinuteBar:
    return MinuteBar(
        ts=datetime(2026, 12, 7, hour, minute, tzinfo=JST),
        open=Decimal(o), high=Decimal(h), low=Decimal(lo),
        close=Decimal(c), volume=volume)


def _range_bars(volume: int = 100) -> list[MinuteBar]:
    # 09:00-09:14 の15本: 高値1010・安値1000・出来高は一定
    return [
        _bar(9, m, "1005", "1010", "1000", "1005", volume) for m in range(15)
    ]


def _daily(symbols=("72030",)) -> DailyContext:
    return DailyContext(
        trade_date=DAY, symbols=tuple(symbols),
        prev_close_by_code={symbols[0]: Decimal("1000")})


def _portfolio() -> PortfolioView:
    return PortfolioView(cash=Decimal("1000000"))


class _StubPlugin:
    def __init__(self, manifest: StrategyManifest, intents) -> None:
        self.manifest = manifest
        self._intents = intents

    def generate(self, daily, view, portfolio):
        return self._intents


def _manifest(strategy_id: str = "STUB-E0") -> StrategyManifest:
    return StrategyManifest(
        strategy_id=strategy_id, family="STUB",
        parameter_specs=(ParameterSpec("p1", "continuous", "1.5"),))


class TestManifest(unittest.TestCase):
    def test_param_count_over_limit_rejected(self) -> None:
        # 退行: 識別子込み4個上限を外すと過剰パラメータ候補が台帳に混入する
        specs = tuple(
            ParameterSpec(f"p{i}", "continuous", "1") for i in range(4))
        with self.assertRaises(ValueError):
            StrategyManifest(strategy_id="X-E0", family="X",
                             parameter_specs=specs)

    def test_duplicate_parameter_name_rejected(self) -> None:
        # 退行: 同名パラメータの重複を許すとマニフェスト駆動の感度実行が壊れる
        specs = (ParameterSpec("p", "continuous", "1"),
                 ParameterSpec("p", "continuous", "2"))
        with self.assertRaises(ValueError):
            StrategyManifest(strategy_id="X-E0", family="X",
                             parameter_specs=specs)

    def test_unknown_kind_and_nonnumeric_default_rejected(self) -> None:
        # 退行: 不正な kind/既定値を受けると G1 レポート生成が暗黙に壊れる
        with self.assertRaises(ValueError):
            ParameterSpec("p", "weird", "1")
        with self.assertRaises(ValueError):
            ParameterSpec("p", "continuous", "abc")

    def test_as_dict_shape(self) -> None:
        # 退行: as_dict の形が変わるとマニフェスト駆動レポートが参照を失う
        d = _manifest().as_dict()
        self.assertEqual(d["strategy_id"], "STUB-E0")
        self.assertEqual(d["param_count_including_identifier"], 2)
        self.assertEqual(d["parameters"][0]["name"], "p1")


class TestIntradayBarView(unittest.TestCase):
    def test_only_confirmed_bars_visible(self) -> None:
        # 退行: 未確定バー (ts+1分 > cutoff) が見えると未来参照リークになる
        bars = _range_bars() + [
            _bar(9, 15, "1005", "1020", "1005", "1015", 300)]
        view = IntradayBarView({"72030": bars},
                               datetime(2026, 12, 7, 9, 15, tzinfo=JST))
        visible = view.bars("72030")
        self.assertEqual(len(visible), 15)
        self.assertEqual(visible[-1].ts.minute, 14)

    def test_future_bars_do_not_change_view(self) -> None:
        # 退行: cutoff 後のバーの有無で観測が変わると切断再計算と矛盾する
        base = _range_bars()
        poisoned = base + [
            _bar(10, 0, "2000", "2000", "2000", "2000", 999999)]
        cutoff = datetime(2026, 12, 7, 9, 30, tzinfo=JST)
        self.assertEqual(
            IntradayBarView({"72030": base}, cutoff).bars("72030"),
            IntradayBarView({"72030": poisoned}, cutoff).bars("72030"))

    def test_naive_cutoff_rejected(self) -> None:
        # 退行: naive な cutoff を許すと時刻比較が暗黙にずれてリークする
        with self.assertRaises(ValueError):
            IntradayBarView({}, datetime(2026, 12, 7, 9, 30))


class TestPluginOrderIntent(unittest.TestCase):
    def test_sell_intent_rejected(self) -> None:
        # 退行: 売りインテントが作れると現物限定 (空売り禁止) が崩れる
        with self.assertRaises(ValueError):
            PluginOrderIntent(
                symbol="72030", ref_price=Decimal("100"),
                stop_price=Decimal("90"),
                ts=datetime(2026, 12, 7, 9, 20, tzinfo=JST), side="sell")

    def test_stop_not_below_ref_rejected(self) -> None:
        # 退行: stop >= ref のロングを許すと即時損切り前提の意図が通る
        with self.assertRaises(ValueError):
            PluginOrderIntent(
                symbol="72030", ref_price=Decimal("100"),
                stop_price=Decimal("100"),
                ts=datetime(2026, 12, 7, 9, 20, tzinfo=JST))


class TestOrbPlugin(unittest.TestCase):
    def test_long_breakout_yields_intent(self) -> None:
        # 退行: ORB 買いブレイクがインテント化されないとプラグイン経路が死ぬ
        bars = _range_bars() + [
            _bar(9, 15, "1005", "1020", "1005", "1015", 300)]
        view = IntradayBarView({"72030": bars},
                               datetime(2026, 12, 7, 9, 16, tzinfo=JST))
        intents = run_plugin(OrbPlugin(), _daily(), view, _portfolio())
        self.assertEqual(len(intents), 1)
        self.assertEqual(intents[0].symbol, "72030")
        self.assertEqual(intents[0].side, "buy")
        # ストップ = ref - レンジ幅10 * 0.5 = 1015 - 5
        self.assertEqual(intents[0].stop_price, Decimal("1010"))

    def test_short_breakout_yields_nothing(self) -> None:
        # 退行: 下抜け売りシグナルを流すと空売り前提がプラグインに混入する
        bars = _range_bars() + [
            _bar(9, 15, "1005", "1005", "980", "990", 300)]
        view = IntradayBarView({"72030": bars},
                               datetime(2026, 12, 7, 9, 16, tzinfo=JST))
        intents = run_plugin(OrbPlugin(), _daily(), view, _portfolio())
        self.assertEqual(intents, ())

    def test_breakout_after_cutoff_not_seen(self) -> None:
        # 退行: cutoff 後のブレイクが見えるとプラグインが未来参照する
        bars = _range_bars() + [
            _bar(9, 15, "1005", "1020", "1005", "1015", 300)]
        view = IntradayBarView({"72030": bars},
                               datetime(2026, 12, 7, 9, 15, tzinfo=JST))
        intents = run_plugin(OrbPlugin(), _daily(), view, _portfolio())
        self.assertEqual(intents, ())

    def test_exited_today_symbol_skipped(self) -> None:
        # 退行: C-1 で当日売却済み銘柄へ再び候補を出すと再エントリーを誘発する
        bars = _range_bars() + [
            _bar(9, 15, "1005", "1020", "1005", "1015", 300)]
        view = IntradayBarView({"72030": bars},
                               datetime(2026, 12, 7, 9, 16, tzinfo=JST))
        portfolio = PortfolioView(
            cash=Decimal("1000000"), exited_today=frozenset({"72030"}))
        intents = run_plugin(OrbPlugin(), _daily(), view, portfolio)
        self.assertEqual(intents, ())


class TestRunPluginGuards(unittest.TestCase):
    def _view(self) -> IntradayBarView:
        return IntradayBarView(
            {"72030": _range_bars()},
            datetime(2026, 12, 7, 9, 30, tzinfo=JST))

    def _intent(self, symbol: str = "72030",
                ts: datetime | None = None) -> PluginOrderIntent:
        return PluginOrderIntent(
            symbol=symbol, ref_price=Decimal("100"),
            stop_price=Decimal("90"),
            ts=ts or datetime(2026, 12, 7, 9, 20, tzinfo=JST))

    def test_unknown_symbol_rejected(self) -> None:
        # 退行: ユニバース外銘柄の意図を通すと PiT 選定を迂回できる
        plugin = _StubPlugin(_manifest(), (self._intent("99999"),))
        with self.assertRaises(ValueError):
            run_plugin(plugin, _daily(), self._view(), _portfolio())

    def test_duplicate_symbol_rejected(self) -> None:
        # 退行: 同一銘柄へ複数意図を許すと二重エントリーの経路が開く
        plugin = _StubPlugin(
            _manifest(), (self._intent(), self._intent()))
        with self.assertRaises(ValueError):
            run_plugin(plugin, _daily(), self._view(), _portfolio())

    def test_future_intent_rejected(self) -> None:
        # 退行: cutoff 後の ts を持つ意図を通すと未来参照が境界をすり抜ける
        plugin = _StubPlugin(_manifest(), (self._intent(
            ts=datetime(2026, 12, 7, 10, 0, tzinfo=JST)),))
        with self.assertRaises(ValueError):
            run_plugin(plugin, _daily(), self._view(), _portfolio())


class TestPluginRegistry(unittest.TestCase):
    def test_duplicate_registration_rejected(self) -> None:
        # 退行: 同一 strategy_id の上書きを許すと事前登録の凍結が崩れる
        registry = PluginRegistry()
        registry.register(OrbPlugin())
        with self.assertRaises(ValueError):
            registry.register(OrbPlugin())

    def test_manifests_listed_in_id_order(self) -> None:
        # 退行: マニフェスト列挙の順序が不定だと G1 レポートが非決定的になる
        registry = PluginRegistry()
        registry.register(OrbPlugin(exit_variant="E4"))
        registry.register(OrbPlugin(exit_variant="E0"))
        self.assertEqual(registry.strategy_ids(), ("ORB-E0", "ORB-E4"))
        self.assertEqual(
            [m["strategy_id"] for m in registry.manifests()],
            ["ORB-E0", "ORB-E4"])


class TestContextValidation(unittest.TestCase):
    def test_daily_symbols_must_be_sorted_unique(self) -> None:
        # 退行: 順序不定の銘柄列を許すと決定論的な候補順序が崩れる
        with self.assertRaises(ValueError):
            DailyContext(trade_date=DAY, symbols=("72030", "72030"))

    def test_portfolio_negative_cash_rejected(self) -> None:
        # 退行: 負の現金を許すと余力前提のスナップショットが壊れる
        with self.assertRaises(ValueError):
            PortfolioView(cash=Decimal("-1"))


if __name__ == "__main__":
    unittest.main()
