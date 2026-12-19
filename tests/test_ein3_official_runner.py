"""EIN-3 ステップC: ci/ein3_official_runner.py の単体テスト (合成データのみ)。

data/・実データは読まない。合成在庫・EIN-2 ビルド手順と分足バーの形は
test_ein3_replay_subuniverse_verify の _build_days / バー生成を踏襲する
(JST tz-aware)。DayInput 化はランナー内部で行うため、テスト側は
inputs_seq・window・全日共通の EvaluationDigests だけを用意する。
ci/ はパッケージでないので importlib で読み込む。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(ROOT / "tests"))

from test_ein2_evaluation_inputs import (  # noqa: E402
    _build_synthetic_inventory,
    _make_builder,
    _make_window,
)
from daytrade_bot.ein4_digest_gate import EvaluationDigests  # noqa: E402
from daytrade_bot.replay import (  # noqa: E402
    EngineConfig,
    G1MathConfig,
    LockedSizingParams,
    ReplayResult,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    "ein3_official_runner", ROOT / "ci" / "ein3_official_runner.py")
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

JST = ZoneInfo("Asia/Tokyo")
D1 = date(2024, 12, 10)
D2 = date(2024, 12, 11)
A, B, C = "10010", "10020", "10030"
PMAX = Decimal("5000")
FLAGS = ("apply_ev1_guards", "apply_topix500_ticks", "apply_imp1_filter",
         "require_complete_day_inputs")


def formal_engine_cfg(**overrides) -> EngineConfig:
    kw = dict(volume_participation_rate=None, apply_ev1_guards=True,
              apply_topix500_ticks=True, apply_imp1_filter=True,
              require_complete_day_inputs=True)
    kw.update(overrides)
    return EngineConfig(**kw)


MATH_CFG = G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6)
LOCKED = LockedSizingParams(r_trade=Decimal("2500"),
                            alpha_stop_p75=Decimal("0.02"), p_max=PMAX)


# ------------------------------------------------------------ バー生成 (JST tz-aware)

def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def flat_bars(day: date) -> list[MinuteBar]:
    """平坦バー (O=1000,H=1005,L=995,C=1002,volume=100, 09:00から16本)。"""
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1005"), low=Decimal("995"),
                      close=Decimal("1002"), volume=100)
            for i in range(16)]


def range_bars(day: date) -> list[MinuteBar]:
    """09:00-09:14 に H=1010/L=990/C=1000 → or_high=1010, stop=1000。"""
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100)
            for i in range(15)]


def breakout(day: date, hh: int = 9, mm: int = 15, close=1020,
             v: int = 200) -> MinuteBar:
    return bar(day, hh, mm, 1015, 1025, 1012, close, v)


def _bars_flat_only(_code, day):
    # 全銘柄・全日 (過去日=RVOLルックバック含む) 平坦バー → トレードなし
    return flat_bars(day)


def _bars_intraday_exit(code, day):
    # D1 の A だけブレイク→09:16約定→15:20強制決済 (当日中に決済、持ち越しなし)
    if code == A and day == D1:
        return (range_bars(day)
                + [breakout(day), bar(day, 9, 16, 1021, 1024, 1015, 1020),
                   bar(day, 15, 20, 1040, 1042, 1038, 1040)])
    return flat_bars(day)


def range_bars_imp1(day: date) -> list[MinuteBar]:
    """IMP-1 を通すレンジ: range_bars と同じ H/L だが陽線 (最終 C=1005 > 初値 O=1000)、
    出来高 1000/本 → RVOL = 15000 / 過去平坦 1500 = 10 (>= 1.5)。"""
    bars = []
    for b in range_bars(day):
        bars.append(replace(b, volume=1000))
    bars[-1] = replace(bars[-1], close=Decimal("1005"))
    return bars


def _bars_carryover(code, day):
    # test_ein3_replay_subuniverse_verify の _bars_carryover 相当 (レンジだけ IMP-1 通過形)。
    # D1 の A: ブレイク→09:16約定、以降バーなし → EV-1 で翌営業日へ持ち越し。
    # D2 の A: 09:00 のバー1本で繰越決済
    if code == A and day == D1:
        return (range_bars_imp1(day)
                + [breakout(day), bar(day, 9, 16, 1021, 1024, 1015, 1020)])
    if code == A and day == D2:
        return [bar(day, 9, 0, 1005, 1008, 1002, 1005)]
    return flat_bars(day)


# ------------------------------------------------------------ EIN-2 公式入力

def _patch_load_day(bars_fn):
    return patch("daytrade_bot.evaluation_window.load_day",
                 side_effect=lambda _c, code, d: bars_fn(code, d))


def _build_days(root, days, bars_fn, *, pmax=PMAX, carryover_by_day=None):
    """合成在庫1つから複数営業日の EIN-2 公式入力を作る (ステップB テストと同手順)。"""
    manifest = _build_synthetic_inventory(root)
    union = tuple(json.loads(
        (root / "data/pit_universe.json").read_text(encoding="utf-8")
    )["union_codes"])
    window = _make_window(union)
    builder = _make_builder(root, manifest, minute_window=window)
    inputs_seq = []
    with _patch_load_day(bars_fn):
        for day in days:
            carryover = () if carryover_by_day is None else tuple(
                carryover_by_day.get(day, ()))
            inputs_seq.append(builder.build_day(
                day.isoformat(), minute_cache_dir=root, pmax=pmax,
                range_minutes=15, rvol_lookback_days=2,
                carryover_codes=carryover))
    return inputs_seq, window


def _digests(inputs) -> EvaluationDigests:
    return EvaluationDigests(
        dataset_digest=inputs.minute_dataset_digest,
        aux_dataset_digest=inputs.aux_dataset_digest,
        rolls_digest=inputs.rolls_digest,
    )


class _RunnerBase(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)

    def prepare(self, bars_fn):
        inputs_seq, window = _build_days(self.root, (D1, D2), bars_fn)
        expected = _digests(inputs_seq[0])
        # 全日共通の三つ組である前提を固定する
        for inputs in inputs_seq:
            self.assertEqual(_digests(inputs), expected)
        return inputs_seq, window, expected

    def run_official(self, inputs_seq, window, expected, bars_fn, *,
                     engine_cfg=None):
        with _patch_load_day(bars_fn):
            return runner.run_official_replay(
                inputs_seq, window=window, cache_dir=self.root, pmax=PMAX,
                expected_digests=expected,
                engine_cfg=formal_engine_cfg() if engine_cfg is None else engine_cfg,
                math_cfg=MATH_CFG, locked=LOCKED)


# ------------------------------------------------------------ 正常系

class TestRunnerPasses(_RunnerBase):
    def test_flat_bars_no_trades_passes(self):
        # 退行: 正式フラグ全有効・持ち越しなしの2営業日を誤拒否する、または diagnostics が日数分出ないと赤
        inputs_seq, window, expected = self.prepare(_bars_flat_only)
        res = self.run_official(inputs_seq, window, expected, _bars_flat_only)
        self.assertIsInstance(res, ReplayResult)
        self.assertEqual(len(res.subuniverse_diagnostics), 2)
        self.assertEqual(len(res.trades), 0)

    def test_intraday_exit_bars_pass(self):
        # 退行: 当日決済のブレイク構成 (IMP-1 有効) でランナーのどこかの段が誤警報を出すと赤
        inputs_seq, window, expected = self.prepare(_bars_intraday_exit)
        res = self.run_official(inputs_seq, window, expected, _bars_intraday_exit)
        self.assertIsInstance(res, ReplayResult)
        self.assertEqual(len(res.subuniverse_diagnostics), 2)

    def test_s4_gate_called_per_day(self):
        # 退行: CA-1 S4 ゲート (audit_dayinput_against_ein2) の呼び出しが外れる・日数分呼ばれないと赤
        inputs_seq, window, expected = self.prepare(_bars_flat_only)
        with patch.object(runner, "audit_dayinput_against_ein2",
                          wraps=runner.audit_dayinput_against_ein2) as audit:
            self.run_official(inputs_seq, window, expected, _bars_flat_only)
        self.assertEqual(audit.call_count, 2)
        days = [call.args[0].trading_date for call in audit.call_args_list]
        self.assertEqual(days, [D1, D2])
        for call, inputs in zip(audit.call_args_list, inputs_seq):
            self.assertIs(call.args[1], inputs)


# ------------------------------------------------------------ fail-closed

class TestRunnerFailClosed(_RunnerBase):
    @classmethod
    def setUpClass(cls):
        cls._cls_tmp = tempfile.TemporaryDirectory()
        cls.cls_root = Path(cls._cls_tmp.name)
        seq, cls.window = _build_days(cls.cls_root, (D1, D2), _bars_flat_only)
        cls.inputs_seq = tuple(seq)
        cls.expected = _digests(seq[0])

    @classmethod
    def tearDownClass(cls):
        cls._cls_tmp.cleanup()

    def _call(self, inputs_seq=None, *, engine_cfg=None, expected=None,
              bars_fn=_bars_flat_only):
        with _patch_load_day(bars_fn):
            return runner.run_official_replay(
                self.inputs_seq if inputs_seq is None else inputs_seq,
                window=self.window, cache_dir=self.cls_root, pmax=PMAX,
                expected_digests=self.expected if expected is None else expected,
                engine_cfg=formal_engine_cfg() if engine_cfg is None else engine_cfg,
                math_cfg=MATH_CFG, locked=LOCKED)

    def test_each_formal_flag_disabled_rejected_before_replay(self):
        # 退行: 必須3フラグのどれか1つの検査漏れ、または拒否前に分足読込・replay へ進むと赤
        for flag in FLAGS:
            with self.subTest(flag=flag):
                cfg = formal_engine_cfg(**{flag: False})
                with patch.object(runner, "run_historical_replay") as rh, \
                        patch.object(runner, "build_official_day_input") as bo, \
                        patch("daytrade_bot.evaluation_window.load_day") as ld:
                    with self.assertRaises(ValueError) as cm:
                        runner.run_official_replay(
                            self.inputs_seq, window=self.window,
                            cache_dir=self.cls_root, pmax=PMAX,
                            expected_digests=self.expected, engine_cfg=cfg,
                            math_cfg=MATH_CFG, locked=LOCKED)
                msg = str(cm.exception)
                self.assertIn(flag, msg)
                for other in (f for f in FLAGS if f != flag):
                    self.assertNotIn(other, msg)  # 無効なフラグだけを名指しする
                rh.assert_not_called()
                bo.assert_not_called()
                ld.assert_not_called()

    def test_non_engine_config_rejected(self):
        # 退行: EngineConfig 型検査を落とし、フラグ属性を持つ任意オブジェクトや None を通すと赤
        class Fake:
            apply_ev1_guards = True
            apply_topix500_ticks = True
            apply_imp1_filter = True

        for bad in (Fake(), {f: True for f in FLAGS}, None):
            with self.subTest(bad=type(bad).__name__):
                with patch.object(runner, "run_historical_replay") as rh:
                    with self.assertRaisesRegex(ValueError, "EngineConfig"):
                        runner.run_official_replay(
                            self.inputs_seq, window=self.window,
                            cache_dir=self.cls_root, pmax=PMAX,
                            expected_digests=self.expected, engine_cfg=bad,
                            math_cfg=MATH_CFG, locked=LOCKED)
                rh.assert_not_called()

    def test_bad_inputs_seq_rejected(self):
        # 退行: 空列を「対象なし=合格」にする、逆順・重複日を通す、生 dict 等の非公式入力を通すと赤
        in1, in2 = self.inputs_seq
        raw = {"evaluation_day": D2, "subuniverse": in2.subuniverse}
        cases = (
            ("empty_tuple", (), "empty"),
            ("empty_list", [], "empty"),
            ("reversed", (in2, in1), "strictly increasing"),
            ("duplicate", (in1, in1), "strictly increasing"),
            ("raw_dict", (in1, raw), "official"),
            ("str", "2024-12-10", "sequence"),
            ("mapping", {D1: in1}, "sequence"),
        )
        for name, seq, pattern in cases:
            with self.subTest(case=name):
                with patch.object(runner, "run_historical_replay") as rh, \
                        patch.object(runner, "build_official_day_input") as bo:
                    with self.assertRaisesRegex(ValueError, pattern):
                        self._call(seq)
                rh.assert_not_called()
                bo.assert_not_called()

    def test_dataset_digest_mismatch_rejected_at_adapter(self):
        # 退行: expected_digests をアダプタへ渡し忘れる (digest 三つ組の照合が素通りする) と赤
        # 合成在庫の実 digest は "a"*64 のため、異なる側を動的に選ぶ
        bad_digest = "b" * 64 if self.expected.dataset_digest != "b" * 64 else "c" * 64
        self.assertNotEqual(bad_digest, self.expected.dataset_digest)
        bad = replace(self.expected, dataset_digest=bad_digest)
        with patch.object(runner, "run_historical_replay") as rh:
            with self.assertRaisesRegex(ValueError, "dataset_digest"):
                self._call(expected=bad)
        rh.assert_not_called()


class TestRunnerPostReplayVerify(_RunnerBase):
    def test_carryover_caught_by_step_b_verify(self):
        # 退行: ランナーがステップB 事後照合を呼ばず、EV-1 持ち越し翌日の close_only 食い違いを見逃すと赤
        inputs_seq, window, expected = self.prepare(_bars_carryover)
        self.assertEqual(inputs_seq[1].subuniverse.close_only, ())
        with patch.object(runner, "verify_replay_subuniverse_against_ein2",
                          wraps=runner.verify_replay_subuniverse_against_ein2) as vf:
            with self.assertRaises(ValueError) as cm:
                self.run_official(inputs_seq, window, expected, _bars_carryover)
        vf.assert_called_once()
        # 食い違いの出所が replay 側の持ち越し (close_only 非空) であることを固定
        replay_result = vf.call_args.args[0]
        self.assertGreaterEqual(replay_result.limit_down_carryover_count, 1)
        self.assertEqual(
            replay_result.subuniverse_diagnostics[1].selection.close_only, (A,))
        msg = str(cm.exception)
        self.assertIn("close_only", msg)
        self.assertIn(D2.isoformat(), msg)

    def test_declared_carryover_matching_replay_passes(self):
        # 退行: ステップEで、宣言済み持ち越しが replay の実績と一致する正式実行まで拒否すると赤
        inputs_seq, window = _build_days(
            self.root, (D1, D2), _bars_carryover,
            carryover_by_day={D2: (A,)})
        expected = _digests(inputs_seq[0])
        self.assertEqual(inputs_seq[1].subuniverse.close_only, (A,))
        res = self.run_official(inputs_seq, window, expected, _bars_carryover)
        self.assertIsInstance(res, ReplayResult)
        self.assertGreaterEqual(res.limit_down_carryover_count, 1)
        self.assertEqual(
            res.subuniverse_diagnostics[1].selection.close_only, (A,))
        self.assertEqual(len(res.trades), 1)
        self.assertEqual(res.trades[0].code, A)
        self.assertEqual(res.trades[0].exit_time.date(), D2)


if __name__ == "__main__":
    unittest.main()
