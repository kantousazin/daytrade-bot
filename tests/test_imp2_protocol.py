"""IMP-2: 基準日指定ユニバースと試行ログ正規記録先のテスト。"""
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.pit_universe import build_roll  # noqa: E402
from daytrade_bot.trial_ledger import (  # noqa: E402
    TRIAL_LEDGER_RELATIVE_PATH, TrialLedger, default_trial_ledger_path,
)


def master(code, dt):
    return {"Date": dt, "Code": code, "CoName": "X", "Mkt": "0111",
            "ProdCat": "011", "ScaleCat": "TOPIX Mid400"}


def roll_at(asof, dates, codes):
    window = {d: [{"Date": d, "Code": c, "Va": va, "C": 1000.0,
                   "Vo": 1000, "AdjC": 500.0} for c, va in codes]
              for d in dates}
    return build_roll([master(c, asof) for c, _ in codes], window,
                      top_n=100, liquidity_days=2, warmup_days=3,
                      warmup_lookback_days=3, asof=asof)


class TestImp2Protocol(unittest.TestCase):
    def test_canonical_ledger_path(self):
        # 退行: 実行場所ごとに台帳が分散し DSR 母数が割れると赤
        self.assertEqual(TRIAL_LEDGER_RELATIVE_PATH,
                         Path("data/trial_ledger.jsonl"))
        self.assertEqual(default_trial_ledger_path(Path("/proj")),
                         Path("/proj/data/trial_ledger.jsonl"))
        with self.assertRaises(ValueError):
            default_trial_ledger_path("")

    def test_for_project_writes_canonical_ledger(self):
        # 退行: for_project が正規記録先以外へ書くと赤
        with tempfile.TemporaryDirectory() as td:
            led = TrialLedger.for_project(Path(td))
            led.record("candidate_eval", dataset_digest="a" * 64, aux_dataset_digest="b" * 64, rolls_digest="c" * 64,
                       evaluator_hash="e", rule_spec_hash="r",
                       strategy_family="orb", stage=1)
            self.assertTrue((Path(td) / "data/trial_ledger.jsonl").is_file())
            self.assertEqual(led.summary("a" * 64)["n_is"], 1)

    def test_explicit_asof_uses_that_dates_universe(self):
        # 退行: 現在の上位銘柄を過去基準日へ遡及適用すると赤
        old = roll_at("2025-06-30",
                      ["2025-06-26", "2025-06-27", "2025-06-30"],
                      [("11110", 9e9), ("22220", 1e9)])
        new = roll_at("2025-12-30",
                      ["2025-12-26", "2025-12-29", "2025-12-30"],
                      [("22220", 1e9), ("33330", 9e9)])
        self.assertEqual(old["asof"], "2025-06-30")
        self.assertEqual([e["code"] for e in old["selected"]],
                         ["11110", "22220"])
        self.assertEqual([e["code"] for e in new["selected"]],
                         ["33330", "22220"])

    def test_future_data_for_asof_rejected(self):
        # 退行: asof より後のマスタ／窓を黙って使う未来参照が戻ると赤
        dates = ["2025-06-26", "2025-06-27", "2025-06-30"]
        window = {d: [{"Date": d, "Code": "11110", "Va": 1e9, "C": 1000.0,
                       "Vo": 1000, "AdjC": 500.0}] for d in dates}
        kw = dict(top_n=100, liquidity_days=2, warmup_days=3,
                  warmup_lookback_days=3, asof="2025-06-30")
        with self.assertRaises(ValueError):
            build_roll([master("11110", "2025-07-01")], window, **kw)
        window["2025-07-01"] = window["2025-06-30"]
        with self.assertRaises(ValueError):
            build_roll([master("11110", "2025-06-30")], window, **kw)


if __name__ == "__main__":
    unittest.main()
