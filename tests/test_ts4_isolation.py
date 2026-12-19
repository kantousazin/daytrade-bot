"""TS-4 合否ゲート完全非干渉と IS-Train／IS-Validation 診断隔離の回帰テスト。

各テストには「どの退行で赤になるか」を1行コメント (退行検知) で付ける (プロジェクト規約)。
"""
from __future__ import annotations

import ast
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import ts4_diagnostics_isolation as ts4  # noqa: E402
from daytrade_bot.g1_runner import evaluate_g1, run_stage2  # noqa: E402
from daytrade_bot.mfe_mae import (  # noqa: E402
    TradePathInput, compute_mfe_mae_report, compute_trade_excursion,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams, run_historical_replay,
)
from daytrade_bot.stage_diagnostics import run_stage1_sweep  # noqa: E402
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger, g1_trial_summary  # noqa: E402
from daytrade_bot.ts1_diagnostics_registry import REGISTRY  # noqa: E402
from daytrade_bot.ts3_structural import compute_ts3_report  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CODE = "11111"
DIGEST = "a" * 64
EHASH = "eval-hash"
RHASH = "rule-hash"
SPIKE_HIGH = Decimal("104000")  # 保有途中バーの High を 1040 -> 100倍に改変


# ---------------------------------------------------------------- replay fixtures

def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
                     close=Decimal(str(c)), volume=v)


def range_bars(day: date) -> list[MinuteBar]:
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"), close=Decimal("1000"),
                      volume=100) for i in range(15)]


def breakout_day(day: date, holding_high=Decimal("1040")) -> DayInput:
    # OR 09:00-09:14 (H1010/L990) -> stop=1000。09:15 終値ブレイク -> 09:16 open 1030 で約定、
    # 10:00 は保有途中バー (low 1030 > stop で非決済)、15:20 open で強制決済。
    bars = range_bars(day) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),
        bar(day, 9, 16, 1030, 1035, 1028, 1032),
        bar(day, 10, 0, 1035, holding_high, 1030, 1036),
        bar(day, 15, 20, 1040, 1042, 1038, 1040),
    ]
    return DayInput(trading_date=day, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")})


def month_days(n_months: int, holding_high=Decimal("1040")) -> list[DayInput]:
    """2024-12 起点で n 暦月ぶん、毎月15日に1営業日 (全日ブレイク)。"""
    out, y, m = [], 2024, 12
    for _ in range(n_months):
        out.append(breakout_day(date(y, m, 15), holding_high))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def math_cfg() -> G1MathConfig:
    return G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6)


def locked() -> LockedSizingParams:
    return LockedSizingParams(r_trade=Decimal("2500"), alpha_stop_p75=Decimal("0.02"),
                              p_max=Decimal("1250"))


ENGINE = EngineConfig(volume_participation_rate=None)  # take_profit_rr=None (既定・利確なし)


# ---------------------------------------------------------------- TradePathInput fixtures

def path_trade(day: date, code: str = "7203", exit_ref: str = "1010") -> TradePathInput:
    def b(hh, mm, o, h, l, c):
        return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                         open=Decimal(str(o)), high=Decimal(str(h)),
                         low=Decimal(str(l)), close=Decimal(str(c)), volume=1000)
    bars = [b(9, 16, 1000, 1004, 998, 1002), b(9, 30, 1002, 1012, 1001, 1008),
            b(11, 20, 1008, 1010, 1005, 1006), b(12, 30, 1007, 1011, 1004, 1009),
            b(14, 0, 1009, 1013, 1007, 1010), b(15, 20, 1010, 1011, 1008, 1010)]
    return TradePathInput(code=code, trading_date=day,
                          entry_time=datetime.combine(day, time(9, 16), tzinfo=JST),
                          exit_time=datetime.combine(day, time(15, 20), tzinfo=JST),
                          entry_ref=Decimal("1000"), exit_ref=Decimal(exit_ref),
                          stop_price=Decimal("990"), bars=bars)


TRAIN_DAY = date(2025, 1, 15)
VAL_DAY = date(2025, 8, 20)


def ledger_with_one_candidate(tmp: str) -> TrialLedger:
    ledger = TrialLedger(Path(tmp) / "trial.jsonl")
    ledger.record("candidate_eval", dataset_digest=DIGEST, aux_dataset_digest="b" * 64, rolls_digest="c" * 64, evaluator_hash=EHASH,
                  rule_spec_hash=RHASH, strategy_family="orb", stage=1,
                  is_sharpe=Decimal("0.8"))
    return ledger


class TestMfeInvariance(unittest.TestCase):
    """保有途中 High (MFE) だけを極端に変えても Stage1/Stage2/G1/DSR は完全不変。

    改変バー選択の根拠 (現行エンジンで実測確認): replay は take_profit_rr=None
    (既定) の場合、保有中バーの High を OHLC 整合性検証以外に使わない
    (ストップ判定は low、決済は open、シグナルは自銘柄が C-1 で当日再エントリー
    禁止のため保有後バーを見ない)。よってエントリー後・決済前の 10:00 保有バーの
    High のみを 100 倍にし、open/low/close/volume・OR 窓・エントリー前バーは不変。
    この High は TS-2 の MFE 経路診断だけが見る (下で差異を確認する)。
    """

    def setUp(self):
        self.base_days = month_days(19)
        self.spike_days = month_days(19, holding_high=SPIKE_HIGH)

    def test_replay_trades_identical_but_mfe_differs(self):
        # 退行検知: エンジンが保有途中 High を約定/決済に使い始めると (前提崩壊) 赤になる
        kw = dict(math_cfg=math_cfg(), locked=locked(), engine_cfg=ENGINE)
        a = run_historical_replay(self.base_days, **kw)
        b = run_historical_replay(self.spike_days, **kw)
        self.assertEqual(len(a.trades), 19)
        self.assertEqual(a.trades, b.trades)
        t = a.trades[0]
        self.assertLess(t.entry_time.time(), time(10, 0))
        self.assertGreater(t.exit_time.time(), time(10, 0))
        # 診断側には改変が見えていること (同一入力に見えて不変性テストが空振りしていない保証)
        def tpi(days):
            d = days[0]
            return TradePathInput(code=CODE, trading_date=d.trading_date,
                                  entry_time=t.entry_time, exit_time=t.exit_time,
                                  entry_ref=t.entry_ref, exit_ref=t.exit_ref,
                                  stop_price=Decimal("1000"), bars=d.bars_by_code[CODE])
        self.assertNotEqual(compute_trade_excursion(tpi(self.base_days)).mfe_strict_r,
                            compute_trade_excursion(tpi(self.spike_days)).mfe_strict_r)

    def test_stage1_stage2_g1_and_dsr_counter_invariant(self):
        # 退行検知: 保有途中 High (MFE) がゲート判定・DSR 台帳へ流入すると赤になる
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ledger_with_one_candidate(tmp)
            before = ledger.summary(DIGEST)
            before_bytes = ledger.ledger_path.read_bytes()

            def pipeline(days):
                s1 = run_stage1_sweep(days, {"base": OrbParams()}, math_cfg=math_cfg(),
                                      locked=locked(), engine_cfg=ENGINE)
                s2 = run_stage2(days, math_cfg=math_cfg(), locked=locked(),
                                engine_cfg=ENGINE)
                # evaluate_g1 は LayerMetrics を受ける純評価器。Stage2 の各層指標を
                # OOS 枠へ流し込み (開封番号 1/1)、全チェック項目の合否を比較する。
                trial = g1_trial_summary(ledger, DIGEST)
                g1 = [evaluate_g1(capital_c2=math_cfg().capital_c2, oos=m,
                                  oos_cost2x=m, sensitivity=None,
                                  oos_open_record={
                                      "kind": "oos_unseal",
                                      "strategy_family": "orb",
                                      "open_index_total": 1,
                                      "open_index_family": 1,
                                      "opened_at": "2026-12-16T00:00:00+09:00",
                                      "dataset_digest": "a" * 64,
                                      "aux_dataset_digest": "b" * 64,
                                      "rolls_digest": "c" * 64,
                                      # EIN-5①: 試行キー3欄は記録の必須欄
                                      "evaluator_hash": "e",
                                      "rule_spec_hash": "r",
                                      "candidate_id": None},
                                  evaluator_hash="e", rule_spec_hash="r",
                                  trial_summary=trial, dataset_digest="a" * 64,
                                  aux_dataset_digest="b" * 64,
                                  rolls_digest="c" * 64).to_dict()
                      for m in (s2.train_metrics, s2.validation_metrics)]
                return ([(e.key, e.fingerprint, e.diagnostics.to_dict()) for e in s1],
                        s2.to_dict(), g1)

            base_s1, base_s2, base_g1 = pipeline(self.base_days)
            spike_s1, spike_s2, spike_g1 = pipeline(self.spike_days)
            self.assertEqual(base_s1, spike_s1)
            self.assertEqual(base_s2, spike_s2)
            self.assertEqual(base_g1, spike_g1)
            self.assertTrue(base_s2["is_train"]["trades"])  # 空比較で素通りしない
            self.assertEqual(ledger.summary(DIGEST), before)  # DSR カウンタ増分 == 0
            self.assertEqual(ledger.ledger_path.read_bytes(), before_bytes)


class TestDsrCounterZeroIncrement(unittest.TestCase):
    def test_diagnostics_never_touch_ledger(self):
        # 退行検知: 診断算出・分離出力が試行台帳へ追記し DSR 母数 n_is を増やすと赤になる
        with tempfile.TemporaryDirectory() as tmp:
            ledger = ledger_with_one_candidate(tmp)
            before = ledger.summary(DIGEST)
            before_bytes = ledger.ledger_path.read_bytes()
            train, val = [path_trade(TRAIN_DAY)], [path_trade(VAL_DAY)]
            ts4.build_split_diagnostics(is_train=train, is_validation=val)
            ts4.write_split_diagnostics(Path(tmp) / "diag", is_train=train,
                                        is_validation=val)
            compute_mfe_mae_report(train + val)
            compute_ts3_report(train + val)
            self.assertEqual(ledger.summary(DIGEST), before)
            self.assertEqual(before["n_is"], 1)
            self.assertEqual(ledger.ledger_path.read_bytes(), before_bytes)
            self.assertEqual(sorted(p.name for p in Path(tmp).iterdir()),
                             ["diag", "trial.jsonl"])


class TestSplitOutputSeparation(unittest.TestCase):
    def test_train_and_validation_written_to_separate_files_without_leak(self):
        # 退行検知: 2層を1ファイルへ統合する／他層の日付・トレードが混入すると赤になる
        train = [path_trade(TRAIN_DAY, "7203"), path_trade(TRAIN_DAY, "6758", "995")]
        val = [path_trade(VAL_DAY, "9984")]
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            tp, vp = ts4.write_split_diagnostics(out, is_train=train, is_validation=val)
            self.assertEqual(sorted(p.name for p in out.iterdir()),
                             ["diagnostics_is_train.json", "diagnostics_is_validation.json"])
            self.assertEqual((tp.name, vp.name),
                             ("diagnostics_is_train.json", "diagnostics_is_validation.json"))
            t_text = tp.read_text(encoding="utf-8")
            v_text = vp.read_text(encoding="utf-8")
            t_json, v_json = json.loads(t_text), json.loads(v_text)
        self.assertEqual(t_json["layer"], "is_train")
        self.assertEqual(v_json["layer"], "is_validation")
        self.assertEqual(t_json["trade_count"], 2)
        self.assertEqual(v_json["trade_count"], 1)
        self.assertEqual(t_json["trading_dates"], ["2025-01-15"])
        self.assertEqual(v_json["trading_dates"], ["2025-08-20"])
        self.assertNotIn("2025-08-20", t_text)
        self.assertNotIn("2025-01-15", v_text)
        self.assertEqual(t_json["d1_d3"]["n_trades"], 2)
        self.assertEqual(v_json["d1_d3"]["n_trades"], 1)
        # 決定論: 同一入力の再構築でペイロードが完全一致する
        again = ts4.build_split_diagnostics(is_train=train, is_validation=val)
        self.assertEqual(json.loads(json.dumps(again.train_payload)), t_json)


class TestGateNonInterferenceModuleLevel(unittest.TestCase):
    FORBIDDEN = {"g1_runner", "trial_ledger", "stage_diagnostics", "replay",
                 "risk_gate", "paper"}

    def test_no_gate_imports_and_registry_unconnected(self):
        # 退行検知: TS-4 がゲート/台帳モジュールを import したり D1〜D6 がゲート接続されると赤になる
        src = Path(ts4.__file__).read_text(encoding="utf-8")
        imported: set[str] = set()
        for node in ast.walk(ast.parse(src)):
            if isinstance(node, ast.Import):
                imported.update(a.name.split(".")[-1] for a in node.names)
                imported.update(p for a in node.names for p in a.name.split("."))
            elif isinstance(node, ast.ImportFrom):
                imported.update((node.module or "").split("."))
                imported.update(a.name for a in node.names)
        self.assertFalse(imported & self.FORBIDDEN, imported & self.FORBIDDEN)
        public = {n for n in dir(ts4) if not n.startswith("_")}
        self.assertFalse({n for n in public
                          if any(w in n.lower() for w in ("threshold", "verdict", "gate", "passed"))})
        self.assertTrue(REGISTRY)
        self.assertTrue(all(spec.gate_connected is False for spec in REGISTRY))
        self.assertIn("gate_connected=False", ts4.__doc__)
        self.assertIn("DSR 追加 0", ts4.__doc__)


class TestEmptyInputs(unittest.TestCase):
    def test_empty_layers_preserve_none_and_write_both_files(self):
        # 退行検知: 0件層で数値を捏造 (0 や 0.0 埋め) するか片方のファイルを書き漏らすと赤になる
        split = ts4.build_split_diagnostics(is_train=[], is_validation=[])
        for payload, layer in ((split.train_payload, "is_train"),
                               (split.validation_payload, "is_validation")):
            self.assertEqual(payload["layer"], layer)
            self.assertEqual(payload["trade_count"], 0)
            self.assertEqual(payload["trading_dates"], [])
            d13, d46 = payload["d1_d3"], payload["d4_d6"]
            self.assertIsNone(d13["ambiguous_flag_rate"])
            self.assertIsNone(d13["d3_giveback_r_mean"])
            self.assertIsNone(d13["d3_eta_mean"])
            self.assertTrue(all(v is None for v in d13["d2_mfe_arrival_quantiles"].values()))
            self.assertTrue(all(v is None for v in d13["d1"]["30"]["all_entries"]["r_r"].values()))
            self.assertIsNone(d46["d4"]["penetration_ratio"])
            self.assertIsNone(d46["d4"]["excess_loss_r_max"])
            self.assertIsNone(d46["d5"]["aggregate_ratio"])
            self.assertIsNone(d46["d5"]["missed_ratio"])
        with tempfile.TemporaryDirectory() as tmp:
            tp, vp = ts4.write_split_diagnostics(Path(tmp), is_train=[], is_validation=[])
            self.assertTrue(tp.exists() and vp.exists())
            self.assertIsNone(json.loads(tp.read_text(encoding="utf-8"))["d1_d3"]["d3_eta_mean"])
            self.assertEqual(len(list(Path(tmp).iterdir())), 2)


if __name__ == "__main__":
    unittest.main()
