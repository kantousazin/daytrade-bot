"""EIN-3 ステップE2: run_official_replay_sequential の単体テスト (合成データのみ)。

data/・実データは読まない。合成在庫・バー生成・正式エンジン設定は
test_ein3_official_runner のヘルパーを再利用する。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ein3_official_runner import (  # noqa: E402
    A, D1, D2, LOCKED, MATH_CFG, PMAX,
    _bars_carryover, _bars_flat_only, _build_days, _digests, _patch_load_day,
    formal_engine_cfg,
)
from daytrade_bot.replay import ReplayResult  # noqa: E402

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ein3_official_runner", ROOT / "ci" / "ein3_official_runner.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)


class _SequentialBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def make_builder(self, bars_fn, *, obey=True):
        """(day, carryover) -> 公式入力 のビルダーと呼び出し記録を作る。

        EIN-2 入力は carryover 宣言ごとに作り直す必要があるため、宣言が
        変わるたびに _build_days で当該日だけを再構築して返す。
        """
        calls: list = []
        cache: dict = {}

        def build(day, carryover):
            calls.append((day, tuple(carryover)))
            declared = tuple(carryover) if obey else ()
            key = (day, declared)
            if key not in cache:
                seq, window = _build_days(
                    self.root, (day,), bars_fn,
                    carryover_by_day={day: declared})
                cache[key] = seq[0]
                cache["window"] = window
            return cache[key]

        return build, calls, cache

    def run_sequential(self, build, days, cache, bars_fn, *, engine_cfg=None):
        with _patch_load_day(bars_fn):
            return runner.run_official_replay_sequential(
                build, days, window=cache["window"], cache_dir=self.root,
                pmax=PMAX, expected_digests=_digests_for(cache),
                engine_cfg=formal_engine_cfg() if engine_cfg is None else engine_cfg,
                math_cfg=MATH_CFG, locked=LOCKED)


def _digests_for(cache):
    first = next(v for k, v in cache.items() if k != "window")
    return _digests(first)


class TestSequentialCarryover(_SequentialBase):
    def test_carryover_discovered_and_resolved(self):
        # 退行: 実績 close_only を翌日宣言へ反映せずステップB で止まる、または繰越決済トレードを取りこぼすと赤
        build, calls, cache = self.make_builder(_bars_carryover)
        # window と digest の基準を作るため D1 を先に構築する
        build(D1, ())
        res = self.run_sequential(build, (D1, D2), cache, _bars_carryover)
        self.assertIsInstance(res, ReplayResult)
        self.assertGreaterEqual(res.limit_down_carryover_count, 1)
        self.assertEqual(
            res.subuniverse_diagnostics[1].selection.close_only, (A,))
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].exit_time.date(), D2)
        # D2 は () で1回試され、実績 (A,) で再宣言されたことが記録に残る
        self.assertIn((D2, ()), calls)
        self.assertIn((D2, (A,)), calls)

    def test_no_carryover_single_pass(self):
        # 退行: 持ち越しなしでも無駄な再構築を繰り返す、または通常の正式実行まで壊すと赤
        build, calls, cache = self.make_builder(_bars_flat_only)
        build(D1, ())
        calls.clear()
        res = self.run_sequential(build, (D1, D2), cache, _bars_flat_only)
        self.assertIsInstance(res, ReplayResult)
        self.assertEqual(len(res.trades), 0)
        self.assertEqual(calls, [(D1, ()), (D2, ())])


class TestSequentialFailClosed(_SequentialBase):
    def test_builder_ignoring_carryover_rejected(self):
        # 退行: ビルダーが要求と違う close_only を宣言しても通し、偽の宣言でステップB を回避すると赤
        build, calls, cache = self.make_builder(_bars_carryover, obey=False)
        build(D1, ())
        with self.assertRaisesRegex(ValueError, "close_only"):
            self.run_sequential(build, (D1, D2), cache, _bars_carryover)

    def test_builder_wrong_day_rejected(self):
        # 退行: ビルダーが要求日と違う日の入力を返しても、日付を取り違えたまま実行すると赤
        build, calls, cache = self.make_builder(_bars_flat_only)
        build(D1, ())

        def wrong_day(day, carryover):
            return build(D1, ())

        with self.assertRaisesRegex(ValueError, "different day"):
            self.run_sequential(wrong_day, (D1, D2), cache, _bars_flat_only)

    def test_bad_days_rejected_before_builder(self):
        # 退行: 空・重複・逆順の days をビルダー呼び出し後に弾く、またはそのまま実行すると赤
        build, calls, cache = self.make_builder(_bars_flat_only)
        build(D1, ())
        calls.clear()
        for bad in ((), (D1, D1), (D2, D1)):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    self.run_sequential(build, bad, cache, _bars_flat_only)
        self.assertEqual(calls, [])

    def test_non_callable_builder_rejected(self):
        # 退行: 呼び出し不能な build_inputs を受け付け、途中で TypeError のまま漏らすと赤
        build, calls, cache = self.make_builder(_bars_flat_only)
        build(D1, ())
        with self.assertRaisesRegex(ValueError, "callable"):
            self.run_sequential(None, (D1,), cache, _bars_flat_only)


if __name__ == "__main__":
    unittest.main()
