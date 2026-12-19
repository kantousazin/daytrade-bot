"""X-1 バックテスト設定 Fail-Closed 検証と解決済みスナップショットの回帰テスト。

各テストには「どの退行で赤になるか」を1行コメント (退行検知) で付ける (プロジェクト規約)。
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import x1_config_guard as x1  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402

DIGEST = "a" * 64
AUX_DIGEST = "b" * 64
ROLLS_DIGEST = "c" * 64
EHASH = "eval-hash-x1"
RHASH = "rule-hash-x1"
SECRET_WORDS = ("password", "passwd", "secret", "token", "api_key", "apikey", "credential")


def valid_raw() -> dict:
    return {
        "period_start": "2026-01-05",
        "period_end": "2026-01-30",
        "exit_variant": "E0",
        "cost_multiplier": "1.0",
        "execution": {"participation_rate": "0.1", "stop_first": True,
                      "volume_cap_enabled": True},
        "strategy_params": {"range_minutes": 15, "break_bps": "5",
                            "stop_mult": Decimal("1.0"), "variant_id": "ORB-E0"},
        "actual_trading_days": ["2026-01-06", "2026-01-07", "2026-01-08", "2026-01-29"],
    }


class RequiredKeysTest(unittest.TestCase):
    def test_missing_each_required_key_raises(self):
        # 退行検知: 必須キー欠落時に暗黙デフォルトで補完すると赤になる
        for key in x1.REQUIRED_TOP_LEVEL_KEYS:
            raw = valid_raw()
            del raw[key]
            with self.subTest(key=key):
                with self.assertRaisesRegex(ValueError, key):
                    x1.load_and_validate_config(raw)

    def test_unknown_top_level_key_raises(self):
        # 退行検知: 未知キー (タイプミス含む) を黙って無視すると赤になる
        raw = valid_raw()
        raw["slippage"] = "0"
        with self.assertRaisesRegex(ValueError, "slippage"):
            x1.load_and_validate_config(raw)

    def test_execution_missing_or_unknown_key_raises(self):
        # 退行検知: execution 内の欠落・未知キーを許すと赤になる
        raw = valid_raw()
        del raw["execution"]["volume_cap_enabled"]
        with self.assertRaisesRegex(ValueError, "volume_cap_enabled"):
            x1.load_and_validate_config(raw)
        raw = valid_raw()
        raw["execution"]["fill_model"] = "optimistic"
        with self.assertRaisesRegex(ValueError, "fill_model"):
            x1.load_and_validate_config(raw)

    def test_execution_value_constraints(self):
        # 退行検知: stop_first=False・参加率範囲外・非bool の volume_cap を通すと赤になる
        bad = [("stop_first", False), ("stop_first", 1), ("participation_rate", "0"),
               ("participation_rate", "1.5"), ("participation_rate", True),
               ("volume_cap_enabled", "yes")]
        for k, v in bad:
            raw = valid_raw()
            raw["execution"][k] = v
            with self.subTest(k=k, v=v):
                with self.assertRaises(ValueError):
                    x1.load_and_validate_config(raw)


class PeriodTest(unittest.TestCase):
    def test_relative_period_spec_raises(self):
        # 退行検知: 相対期間指定 (last_20d 等) や YYYY-MM 形式を受理すると赤になる
        for v in ["last_20d", "-30d", "2026-01", "2026/01/05", "20260105", "2026-1-5",
                  " 2026-01-05", "2026-01-05T00:00:00", "２０２６-01-05", "2026-02-30"]:
            raw = valid_raw()
            raw["period_start"] = v
            with self.subTest(v=v):
                with self.assertRaises(ValueError):
                    x1.load_and_validate_config(raw)

    def test_datetime_or_non_string_period_raises(self):
        # 退行検知: datetime/date オブジェクトや数値を暗黙変換して受理すると赤になる
        for v in [datetime(2026, 1, 5), date(2026, 1, 5), 20260105, None]:
            raw = valid_raw()
            raw["period_end"] = v
            with self.subTest(v=v):
                with self.assertRaises(ValueError):
                    x1.load_and_validate_config(raw)

    def test_period_start_after_end_raises(self):
        # 退行検知: 期間の前後逆転を検出しないと赤になる
        raw = valid_raw()
        raw["period_start"], raw["period_end"] = "2026-01-31", "2026-01-05"
        raw["actual_trading_days"] = ["2026-01-06"]
        with self.assertRaisesRegex(ValueError, "period_start"):
            x1.load_and_validate_config(raw)


class ScalarFieldTest(unittest.TestCase):
    def test_bad_exit_variant_raises(self):
        # 退行検知: E0/E4 以外 (小文字・E1・非文字列) を受理すると赤になる
        for v in ["e0", "E1", "E4 ", "", None, 0]:
            raw = valid_raw()
            raw["exit_variant"] = v
            with self.subTest(v=v):
                with self.assertRaises(ValueError):
                    x1.load_and_validate_config(raw)

    def test_bad_cost_multiplier_raises(self):
        # 退行検知: コスト係数 0・負・NaN・inf・bool を受理すると赤になる
        for v in [0, "0", -1, "-0.5", float("nan"), "NaN", float("inf"), "Infinity",
                  True, False, None, "abc", [1]]:
            raw = valid_raw()
            raw["cost_multiplier"] = v
            with self.subTest(v=v):
                with self.assertRaises(ValueError):
                    x1.load_and_validate_config(raw)

    def test_cost_multiplier_accepts_number_types(self):
        # 退行検知: int/float/str/Decimal の正当なコスト係数を拒否・誤変換すると赤になる
        for v, want in [(2, Decimal("2")), (2.0, Decimal("2.0")), ("1.5", Decimal("1.5")),
                        (Decimal("0.75"), Decimal("0.75"))]:
            raw = valid_raw()
            raw["cost_multiplier"] = v
            with self.subTest(v=v):
                self.assertEqual(x1.load_and_validate_config(raw).cost_multiplier, want)


class StrategyParamsTest(unittest.TestCase):
    def test_five_params_raises(self):
        # 退行検知: パラメータ上限4個を超える設定を受理すると赤になる
        raw = valid_raw()
        raw["strategy_params"]["extra"] = 1
        with self.assertRaisesRegex(ValueError, "1..4"):
            x1.load_and_validate_config(raw)

    def test_empty_params_raises(self):
        # 退行検知: 戦略パラメータ0個 (暗黙デフォルト頼み) を受理すると赤になる
        raw = valid_raw()
        raw["strategy_params"] = {}
        with self.assertRaises(ValueError):
            x1.load_and_validate_config(raw)

    def test_bad_param_values_raise(self):
        # 退行検知: list/dict/None/bool/NaN 値や空キーを受理すると赤になる
        for k, v in [("p", [1]), ("p", {"a": 1}), ("p", None), ("p", True),
                     ("p", float("nan")), ("", 1), (" p", 1)]:
            raw = valid_raw()
            raw["strategy_params"] = {k: v}
            with self.subTest(k=k, v=v):
                with self.assertRaises(ValueError):
                    x1.load_and_validate_config(raw)


class SecretGuardTest(unittest.TestCase):
    def test_secret_key_nested_raises(self):
        # 退行検知: ネストした階層の秘密情報キーを見逃すと赤になる
        for word in SECRET_WORDS:
            raw = valid_raw()
            raw["execution"]["Broker_" + word.upper()] = "x"
            with self.subTest(word=word):
                with self.assertRaisesRegex(ValueError, "secret"):
                    x1.load_and_validate_config(raw)

    def test_secret_key_top_level_reported_before_unknown(self):
        # 退行検知: 秘密キーを未知キー扱いに回して秘密検査を省くと赤になる
        raw = valid_raw()
        raw["kabu_api_key"] = "x"
        with self.assertRaisesRegex(ValueError, "secret"):
            x1.load_and_validate_config(raw)


class TradingDaysTest(unittest.TestCase):
    def test_out_of_period_raises(self):
        # 退行検知: 期間外の営業日を受理すると赤になる
        for days in [["2026-01-02", "2026-01-06"], ["2026-01-06", "2026-02-02"]]:
            raw = valid_raw()
            raw["actual_trading_days"] = days
            with self.subTest(days=days):
                with self.assertRaisesRegex(ValueError, "within"):
                    x1.load_and_validate_config(raw)

    def test_duplicate_raises(self):
        # 退行検知: 営業日の重複を受理すると赤になる
        raw = valid_raw()
        raw["actual_trading_days"] = ["2026-01-06", "2026-01-06", "2026-01-07"]
        with self.assertRaisesRegex(ValueError, "duplicate"):
            x1.load_and_validate_config(raw)

    def test_unsorted_raises(self):
        # 退行検知: 非昇順の営業日列を受理 (または黙ってソート) すると赤になる
        raw = valid_raw()
        raw["actual_trading_days"] = ["2026-01-07", "2026-01-06"]
        with self.assertRaisesRegex(ValueError, "increasing"):
            x1.load_and_validate_config(raw)

    def test_empty_or_bad_type_raises(self):
        # 退行検知: 空リスト・文字列・不正日付を受理すると赤になる
        for days in [[], "2026-01-06", ["2026-01-6"], [date(2026, 1, 6)]]:
            raw = valid_raw()
            raw["actual_trading_days"] = days
            with self.subTest(days=days):
                with self.assertRaises(ValueError):
                    x1.load_and_validate_config(raw)


class ResolveTest(unittest.TestCase):
    def test_valid_config_resolves_actual_bounds(self):
        # 退行検知: actual_start/actual_end が期間境界でなく実営業日の先頭/末尾でないと赤になる
        rc = x1.load_and_validate_config(valid_raw())
        self.assertEqual(rc.period_start, date(2026, 1, 5))
        self.assertEqual(rc.period_end, date(2026, 1, 30))
        self.assertEqual(rc.actual_start, date(2026, 1, 6))
        self.assertEqual(rc.actual_end, date(2026, 1, 29))
        self.assertEqual(rc.trading_day_count, 4)
        self.assertEqual(rc.exit_variant, "E0")
        self.assertEqual(rc.execution["participation_rate"], Decimal("0.1"))
        r = rc.resolved_config
        self.assertEqual(r["actual_start"], "2026-01-06")
        self.assertEqual(r["actual_end"], "2026-01-29")
        self.assertEqual(r["trading_day_count"], 4)
        self.assertEqual(r["cost_multiplier"], "1.0")
        self.assertEqual(r["strategy_params"]["range_minutes"], "15")
        json.dumps(r, allow_nan=False)  # JSON 直列化可能であること

    def test_resolved_is_immutable(self):
        # 退行検知: 解決後の execution/strategy_params を書き換えられる・入力の変更が波及すると赤になる
        raw = valid_raw()
        rc = x1.load_and_validate_config(raw)
        with self.assertRaises(TypeError):
            rc.execution["stop_first"] = False  # type: ignore[index]
        with self.assertRaises(TypeError):
            rc.strategy_params["range_minutes"] = 99  # type: ignore[index]
        with self.assertRaises(Exception):
            rc.config_hash = "x"  # type: ignore[misc]
        raw["strategy_params"]["range_minutes"] = 99
        self.assertEqual(rc.strategy_params["range_minutes"], Decimal("15"))

    def test_hash_stable_across_key_ordering(self):
        # 退行検知: config_hash が入力のキー順に依存すると赤になる
        raw = valid_raw()
        rev = {k: raw[k] for k in reversed(list(raw))}
        rev["execution"] = {k: raw["execution"][k] for k in reversed(list(raw["execution"]))}
        rev["strategy_params"] = {k: raw["strategy_params"][k]
                                  for k in reversed(list(raw["strategy_params"]))}
        h1 = x1.load_and_validate_config(raw).config_hash
        h2 = x1.load_and_validate_config(rev).config_hash
        self.assertEqual(h1, h2)
        self.assertRegex(h1, r"^[0-9a-f]{64}$")
        self.assertEqual(h1, x1.load_and_validate_config(copy.deepcopy(raw)).config_hash)

    def test_hash_changes_with_values(self):
        # 退行検知: コスト係数やパラメータ値の変更が config_hash に反映されないと赤になる
        base = x1.load_and_validate_config(valid_raw()).config_hash
        raw = valid_raw()
        raw["cost_multiplier"] = "2.0"
        self.assertNotEqual(base, x1.load_and_validate_config(raw).config_hash)
        raw = valid_raw()
        raw["strategy_params"]["range_minutes"] = 16
        self.assertNotEqual(base, x1.load_and_validate_config(raw).config_hash)
        raw = valid_raw()
        raw["actual_trading_days"] = raw["actual_trading_days"][:-1]
        self.assertNotEqual(base, x1.load_and_validate_config(raw).config_hash)

    def test_hash_matches_canonical_json(self):
        # 退行検知: config_hash の正規化規則 (sort_keys・区切り・utf-8) が変わると赤になる
        import hashlib
        rc = x1.load_and_validate_config(valid_raw())
        canon = json.dumps(rc.resolved_config, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False)
        self.assertEqual(rc.config_hash, hashlib.sha256(canon.encode("utf-8")).hexdigest())


class SnapshotTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "trial_ledger.jsonl"
        self.ledger = TrialLedger(self.path)

    def tearDown(self):
        self.tmp.cleanup()

    def test_snapshot_contains_four_points_and_no_secrets(self):
        # 退行検知: スナップショットに resolved_config/config_hash/dataset_digest/evaluator_hash の
        # いずれかが欠ける、または秘密情報らしき文字列が混入すると赤になる
        rc = x1.load_and_validate_config(valid_raw())
        rec = x1.record_config_snapshot(self.ledger, resolved=rc, dataset_digest=DIGEST,
                                        evaluator_hash=EHASH, aux_dataset_digest=AUX_DIGEST,
                                        rolls_digest=ROLLS_DIGEST, rule_spec_hash=RHASH)
        self.assertEqual(rec["resolved_config"], rc.resolved_config)
        self.assertEqual(rec["config_hash"], rc.config_hash)
        self.assertEqual(rec["dataset_digest"], DIGEST)
        self.assertEqual(rec["aux_dataset_digest"], AUX_DIGEST)
        self.assertEqual(rec["rolls_digest"], ROLLS_DIGEST)
        self.assertEqual(rec["evaluator_hash"], EHASH)
        self.assertEqual(rec["rule_spec_hash"], RHASH)
        self.assertIn("recorded", rec)
        self.assertIs(rec["counted"], False)
        dumped = json.dumps(rec, ensure_ascii=False).lower()
        for word in SECRET_WORDS:
            self.assertNotIn(word, dumped)

    def test_snapshot_does_not_increase_trial_count(self):
        # 退行検知: 設定スナップショットが DSR 試行回数 (n_is/n_f/k_oos/sr_count) を増やすと赤になる
        self.ledger.record("candidate_eval", dataset_digest=DIGEST, aux_dataset_digest=AUX_DIGEST, rolls_digest=ROLLS_DIGEST, evaluator_hash=EHASH,
                           rule_spec_hash="r1", strategy_family="orb", stage=1,
                           is_sharpe="0.5")
        self.ledger.record("candidate_eval", dataset_digest=DIGEST, aux_dataset_digest=AUX_DIGEST, rolls_digest=ROLLS_DIGEST, evaluator_hash=EHASH,
                           rule_spec_hash="r2", strategy_family="orb", stage=1,
                           is_sharpe="0.9")
        before_summary = self.ledger.summary(DIGEST)
        before_dsr = self.ledger.dsr_summary(DIGEST)
        before_bytes = self.path.read_bytes()
        rc = x1.load_and_validate_config(valid_raw())
        x1.record_config_snapshot(self.ledger, resolved=rc, dataset_digest=DIGEST,
                                  evaluator_hash=EHASH, aux_dataset_digest=AUX_DIGEST,
                                  rolls_digest=ROLLS_DIGEST)
        self.assertEqual(self.ledger.summary(DIGEST), before_summary)
        self.assertEqual(self.ledger.dsr_summary(DIGEST), before_dsr)
        self.assertEqual(before_summary["n_is"], 2)
        # 台帳へは非計上レコードがちょうど1行だけ追記される (既存行は不変)。
        after = self.path.read_bytes()
        self.assertTrue(after.startswith(before_bytes))
        self.assertEqual(after[len(before_bytes):].count(b"\n"), 1)
        self.assertIn(b'"config_snapshot"', after[len(before_bytes):])

    def test_snapshot_recorded_flag_matches_ledger(self):
        # 退行検知: recorded フラグと台帳の実際の書き込み有無が食い違うと赤になる
        rc = x1.load_and_validate_config(valid_raw())
        rec = x1.record_config_snapshot(self.ledger, resolved=rc, dataset_digest=DIGEST,
                                        evaluator_hash=EHASH, aux_dataset_digest=AUX_DIGEST,
                                        rolls_digest=ROLLS_DIGEST)
        written = self.path.exists() and self.path.read_text("utf-8").strip() != ""
        self.assertEqual(bool(rec["recorded"]), written)

    def test_snapshot_docstring_matches_appending_implementation(self):
        # 退行検知: docstring が「台帳へ書き込まない」と実装と逆の説明へ戻る、
        # または設定内容まで拘束するかのように未検証範囲を伏せると赤になる
        doc = x1.record_config_snapshot.__doc__
        self.assertIn("台帳へ追記", doc)
        self.assertIn('"recorded": True', doc)
        self.assertNotIn("台帳へは書き込まず", doc)
        self.assertIn("拘束するのは三つ組だけ", doc)
        self.assertIn("ここでは検証しない", doc)

    def test_snapshot_rejects_tampered_or_bad_keys(self):
        # 退行検知: 解決後に改変された resolved_config や不正な digest を記録すると赤になる
        rc = x1.load_and_validate_config(valid_raw())
        rc.resolved_config["cost_multiplier"] = "0.0"
        with self.assertRaisesRegex(ValueError, "config_hash"):
            x1.record_config_snapshot(self.ledger, resolved=rc, dataset_digest=DIGEST,
                                      evaluator_hash=EHASH, aux_dataset_digest=AUX_DIGEST,
                                      rolls_digest=ROLLS_DIGEST)
        rc = x1.load_and_validate_config(valid_raw())
        for dd, eh in [("", EHASH), (" d", EHASH), (DIGEST, None)]:
            with self.subTest(dd=dd, eh=eh):
                with self.assertRaises(ValueError):
                    x1.record_config_snapshot(self.ledger, resolved=rc, dataset_digest=dd,
                                              evaluator_hash=eh, aux_dataset_digest=AUX_DIGEST,
                                              rolls_digest=ROLLS_DIGEST)

    def test_snapshot_requires_digest_triple(self):
        # 退行検知: 設定スナップショットが補助digest省略で台帳へ書けると赤になる
        rc = x1.load_and_validate_config(valid_raw())
        with self.assertRaises(TypeError):
            x1.record_config_snapshot(self.ledger, resolved=rc, dataset_digest=DIGEST,
                                      evaluator_hash=EHASH)
        self.assertFalse(self.path.exists())

    def test_snapshot_rejects_bad_aux_digest_before_append(self):
        # 退行検知: 不正な補助digestが検証されず台帳へ追記されると赤になる
        rc = x1.load_and_validate_config(valid_raw())
        for aux, rolls in [("short", ROLLS_DIGEST), (AUX_DIGEST, "C" * 64),
                           (None, ROLLS_DIGEST)]:
            with self.subTest(aux=aux, rolls=rolls):
                with self.assertRaises(ValueError):
                    x1.record_config_snapshot(
                        self.ledger, resolved=rc, dataset_digest=DIGEST,
                        evaluator_hash=EHASH, aux_dataset_digest=aux,
                        rolls_digest=rolls)
        self.assertFalse(self.path.exists())


if __name__ == "__main__":
    unittest.main()
