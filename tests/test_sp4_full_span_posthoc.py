"""SP-4残件裁定2: G1 合格候補の全期間事後診断 (run_full_span_posthoc_diagnostic) のテスト。

一時ファイルと合成データだけを使う (実データ・実OOS開封・試行台帳・外部
接続なし)。金庫行はテスト準備として一時ファイルへ vault._open で直接作る
(src 側に書込み経路は作らない。本関数が書き込まないことを確認する)。
各テストには「どの退行で赤になるか」を明記する (2026-11-11 ルール)。

期待値の手計算 (実行前に記載):
  合成日付は 2024-12 起点で毎月15日に1営業日 (test_k2_information_barrier の
  month_days と同じ作り。replay は曜日を見ないため週末の15日でも1日として
  回る)。split_layers は暦月の出現順に 最初の12暦月=IS-Train、次の6暦月=
  IS-Validation、残り全部=Locked OOS とする。
    - 25暦月 (月index 0..24 = 2024-12..2026-12):
        Train 0..11 (2024-12..2025-11) = 12、Validation 12..17
        (2025-12..2026-05) = 6、OOS 18..24 (2026-06..2026-12) = 7、合計25。
        営業日数25、first=2024-12-15、last=2026-12-15。
    - 24暦月 (0..23 = 2024-12..2026-11): 12 / 6 / 6、合計24。last=2026-11-15。
    - 19暦月 (最小): 12 / 6 / 1、合計19。
  ブレイク日 (breakout_day) は月index {0, 13, 20} = 2024-12-15 (Train)・
  2026-01-15 (Validation)・2026-08-15 (OOS) に置く。test_k2_information_barrier
  で breakout_day 1日 = 実リプレイ1往復 (engine_cfg=EngineConfig(
  volume_participation_rate=None)) が実証済みで、3日とも 15:20 で強制決済
  される勝ちトレードのため日を跨ぐ持ち越し・連敗停止は起きない。よって
  全層通しのリプレイ1回で往復3件、SP-3 は days=全営業日数・
  no_trade_days=営業日数-3・trade_count=3・status="evaluated"。
  全日フラット (flat_day) ならトレード0件で status="not_evaluated"。
"""
from __future__ import annotations

import ast
import dataclasses
import inspect
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot import g1_runner  # noqa: E402
from daytrade_bot import sp3_stationary_bootstrap as sp3  # noqa: E402
from daytrade_bot.config import CostConfig  # noqa: E402
from daytrade_bot.g1_runner import (  # noqa: E402
    FULL_SPAN_POSTHOC_NOTES, LAYER_OOS, FullSpanPosthocReport, G1Report,
    LayerMetrics, OosVault, evaluate_g1, run_full_span_posthoc_diagnostic,
    split_layers,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams, ReplayResult,
    ReplayTrade,
)
from daytrade_bot.sp3_stationary_bootstrap import (  # noqa: E402
    DEFAULT_ITERATIONS, DEFAULT_SEED, MEAN_BLOCK_LENGTH,
    StationaryBootstrapReport,
)
from daytrade_bot.strategy_orb import MinuteBar, OrbParams  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
CODE = "11111"
CAP = Decimal(1000000)
D, AUX, ROLLS = "a" * 64, "b" * 64, "c" * 64
IDK = dict(evaluator_hash="e", rule_spec_hash="r", candidate_id=None)
BREAKOUT_MONTHS = frozenset({0, 13, 20})


def math_cfg() -> G1MathConfig:
    return G1MathConfig(capital_c2=CAP, loss_streak_k=6)


def run_kw(**over) -> dict:
    kw = dict(orb_params=OrbParams(), cost_cfg=CostConfig(),
              math_cfg=math_cfg(),
              locked=LockedSizingParams(r_trade=Decimal(2500),
                                        alpha_stop_p75=Decimal("0.02"),
                                        p_max=Decimal(1250)),
              engine_cfg=EngineConfig(volume_participation_rate=None))
    kw.update(over)
    return kw


# ---------------------------------------------------------------- 合成データ

def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(
        ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
        open=Decimal(str(o)), high=Decimal(str(h)), low=Decimal(str(l)),
        close=Decimal(str(c)), volume=v)


def range_bars(day: date) -> list[MinuteBar]:
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(15)]


def flat_day(day: date) -> DayInput:
    # test_k2_information_barrier.flat_day と同じ作り (実リプレイでトレード0件)
    return DayInput(trading_date=day, bars_by_code={CODE: range_bars(day)},
                    prev_closes={CODE: Decimal("1000")})


def breakout_day(day: date) -> DayInput:
    # test_k2_information_barrier.breakout_day と同じ作り (実リプレイで1往復)
    bars = range_bars(day) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),
        bar(day, 9, 16, 1030, 1035, 1028, 1032),
        bar(day, 15, 20, 1040, 1042, 1038, 1040),
    ]
    return DayInput(trading_date=day, bars_by_code={CODE: bars},
                    prev_closes={CODE: Decimal("1000")})


def month_days(n_months: int,
               breakout_months=frozenset()) -> list[DayInput]:
    """2024-12 起点で n 暦月ぶん、毎月15日に1営業日。breakout_months は月index。"""
    out, y, m = [], 2024, 12
    for i in range(n_months):
        d = date(y, m, 15)
        out.append(breakout_day(d) if i in breakout_months else flat_day(d))
        m += 1
        if m == 13:
            y, m = y + 1, 1
    return out


def oos_of(days) -> tuple[date, ...]:
    return split_layers([d.trading_date for d in days])[LAYER_OOS]


def metrics(net: int, pf: str) -> LayerMetrics:
    """全 gate 合格側の合成 OOS 指標 (150往復以上・PF・DD<8%・上位3日除外>0)。"""
    return LayerMetrics(
        round_trips=200, net_profit=Decimal(net), profit_factor=Decimal(pf),
        max_drawdown=Decimal(10000), win_rate=Decimal("0.6"),
        ambiguous_ratio=Decimal(0), trimmed_net_profit=Decimal(net // 2),
        top_symbol_contribution=Decimal("0.1"),
        net_excluding_top3_days=Decimal(net // 2))


def open_record(vault: OosVault, aux: str = AUX, **idk_over) -> dict:
    """一時金庫へ開封行を1行作る (テスト準備専用。src の書込み経路ではない)。"""
    idk = dict(IDK, **idk_over)
    return vault._open(D, "orb", aux_dataset_digest=aux, rolls_digest=ROLLS,
                       **idk)


def g1_report(record: dict, *, cost2x=metrics(30000, "1.5"),
              aux: str = AUX) -> G1Report:
    return evaluate_g1(capital_c2=CAP, oos=metrics(50000, "2"),
                       oos_cost2x=cost2x, sensitivity=None,
                       oos_open_record=record, dataset_digest=D,
                       aux_dataset_digest=aux, rolls_digest=ROLLS, **IDK)


def vault_bytes(vault: OosVault):
    p = vault.ledger_path
    return p.read_bytes() if p.exists() else None


def broken_math_cfg(**over) -> G1MathConfig:
    """G1MathConfig の検証を迂回して壊した設定を作る (リプレイ前拒否の確認用)。"""
    cfg = math_cfg()
    for k, v in over.items():
        object.__setattr__(cfg, k, v)
    return cfg


def walk(obj):
    """戻り値を再帰的に辿る (tuple/list/dict/dataclass)。"""
    yield obj
    if isinstance(obj, (tuple, list)):
        for x in obj:
            yield from walk(x)
    elif isinstance(obj, dict):
        for k, v in obj.items():
            yield from walk(k)
            yield from walk(v)
    elif dataclasses.is_dataclass(obj) and not isinstance(obj, type):
        for f in dataclasses.fields(obj):
            yield from walk(getattr(obj, f.name))


def _no_call(*_a, **_k):
    raise AssertionError("must not be called on rejected input")


class _PassedButUnevaluated(G1Report):
    """passed=True かつ has_unevaluated=True を人工的に作る (has_unevaluated 検査を単独で叩く用)。

    正規の G1Report では passed=True なら has_unevaluated=False になるため、
    将来 gate 定義が変わって両立した場合の防御線を固定する目的でだけ使う。
    """

    @property
    def passed(self) -> bool:
        return True

    @property
    def has_unevaluated(self) -> bool:
        return True


# ---------------------------------------------------------------- テスト

class _Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        self.vault = OosVault(self.base / "oos.jsonl")
        self.record = open_record(self.vault)
        self.report = g1_report(self.record)
        assert self.report.passed is True
        assert self.report.has_unevaluated is False

    def tearDown(self):
        self.tmp.cleanup()


class TestRejectedBeforeReplay(_Base):
    """不正はリプレイ・SP-3 計算0回で ValueError、金庫は1バイトも変わらない。"""

    def setUp(self):
        super().setUp()
        self.days = month_days(25)
        self.expected = oos_of(self.days)

    def assert_rejected(self, pattern, *, report=None, record=None,
                        vault=None, days=None, expected="default", **over):
        vault = self.vault if vault is None else vault
        watched = [self.vault, vault]
        before = [vault_bytes(v) for v in watched]
        kw = run_kw()
        kw.update(IDK)
        kw.update(over)
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=_no_call) as rp, \
                mock.patch.object(g1_runner, "compute_stationary_bootstrap",
                                  side_effect=_no_call) as sb:
            with self.assertRaisesRegex(ValueError, pattern):
                run_full_span_posthoc_diagnostic(
                    self.report if report is None else report,
                    self.record if record is None else record,
                    vault,
                    self.days if days is None else days,
                    expected_oos_days=(self.expected if expected == "default"
                                       else expected),
                    **kw)
        self.assertEqual(rp.call_count, 0)
        self.assertEqual(sb.call_count, 0)
        self.assertEqual([vault_bytes(v) for v in watched], before)

    def test_not_passed_rejected(self):
        # 退行: 不合格 (cost2x 不合格・cost2x 未評価) や G1Report 以外の報告で
        # 全期間診断が走る (合格候補限定が外れる) と赤
        failed = g1_report(self.record, cost2x=metrics(-1000, "0.9"))
        self.assertFalse(failed.passed)
        self.assertFalse(failed.has_unevaluated)
        unevaluated = g1_report(self.record, cost2x=None)
        self.assertFalse(unevaluated.passed)
        self.assertTrue(unevaluated.has_unevaluated)
        for name, rep, pattern in (
                ("cost2x_failed", failed, r"report\.passed is not True"),
                ("cost2x_missing", unevaluated, r"report\.passed is not True"),
                ("not_report", self.report.to_dict(), "report must be G1Report")):
            with self.subTest(case=name):
                self.assert_rejected(pattern, report=rep)

    def test_unevaluated_remaining_rejected(self):
        # 退行: has_unevaluated の検査が外れ、passed だけで通す (gate 定義が
        # 変わって両立した場合に未評価 gate を残したまま走る) と赤
        odd = _PassedButUnevaluated(
            checks=self.report.checks,
            oos_open_index_total=self.report.oos_open_index_total,
            oos_open_index_family=self.report.oos_open_index_family,
            evaluation_digests=self.report.evaluation_digests)
        self.assertTrue(odd.passed)
        self.assertTrue(odd.has_unevaluated)
        self.assert_rejected(r"report\.has_unevaluated is not False",
                             report=odd)

    def test_trial_identity_mismatch_rejected(self):
        # 退行: 試行キー3欄のいずれかが記録と違う (他候補の取り違え)、
        # candidate_id の None 対文字列、kind 不正、必須欄欠落を通すと赤
        for name, over, rec, pattern in (
                ("evaluator", dict(evaluator_hash="e2"), None,
                 "trial identity mismatch: evaluator_hash"),
                ("rule", dict(rule_spec_hash="r2"), None,
                 "trial identity mismatch: rule_spec_hash"),
                ("candidate", dict(candidate_id="c1"), None,
                 "trial identity mismatch: candidate_id"),
                ("kind", {}, dict(self.record, kind="candidate_eval"),
                 "kind must be 'oos_unseal'"),
                ("missing", {}, {k: v for k, v in self.record.items()
                                 if k != "rule_spec_hash"},
                 "missing required fields"),
                ("explicit_none", dict(evaluator_hash=None), None,
                 "evaluator_hash is required")):
            with self.subTest(case=name):
                self.assert_rejected(pattern, record=rec, **over)

    def test_digest_or_open_index_mismatch_rejected(self):
        # 退行: 記録の digest 三つ組が report.evaluation_digests と違う、
        # または開封番号が report と違う (型違い True==1 を含む) のに通すと赤
        for name, rec, pattern in (
                ("aux", dict(self.record, aux_dataset_digest="d" * 64),
                 "evaluation_digests do not match"),
                ("rolls", dict(self.record, rolls_digest="d" * 64),
                 "evaluation_digests do not match"),
                ("index_total", dict(self.record, open_index_total=2),
                 "oos_open_index_total does not match"),
                ("index_bool", dict(self.record, open_index_family=True),
                 "oos_open_index_family does not match")):
            with self.subTest(case=name):
                self.assert_rejected(pattern, record=rec)

    def test_no_vault_record_rejected(self):
        # 退行: 金庫を読み直さず Mapping だけで通す、別金庫・空金庫・
        # 一部欄だけ違う行で通す、または確認時に金庫ファイルを作る/書くと赤
        other = OosVault(self.base / "other.jsonl")
        self.assert_rejected("does not exactly match any row", vault=other)
        self.assertFalse(other.ledger_path.exists())
        forged = dict(self.record, opened_at="2000-01-01T00:00:00+09:00")
        self.assert_rejected("does not exactly match any row", record=forged)
        empty = OosVault(self.base / "empty.jsonl")
        empty.ledger_path.write_text("", encoding="utf-8")
        self.assert_rejected("does not exactly match any row", vault=empty)

    def test_oos_window_mismatch_rejected(self):
        # 退行: split_layers を内部で計算し直さず、OOS 層と expected_oos_days の
        # 欠落・余分・ずれ、all_days の非昇順・重複・非 DayInput・19暦月未満を
        # リプレイ前に止めないと赤
        days, exp = self.days, list(self.expected)
        oos_first = days.index(next(d for d in days
                                    if d.trading_date == exp[0]))
        swapped = days[:]
        swapped[0], swapped[1] = swapped[1], swapped[0]
        cases = (
            ("expected_short", None, exp[:-1], "does not match expected_oos_days"),
            ("expected_extra", None, exp + [exp[-1] + timedelta(days=31)],
             "does not match expected_oos_days"),
            ("days_missing_oos", days[:oos_first] + days[oos_first + 1:], exp,
             "does not match expected_oos_days"),
            ("expected_none", None, None, "expected_oos_days is required"),
            ("unsorted", swapped, exp, "strictly ascending"),
            ("duplicate", days + [days[-1]], exp, "strictly ascending"),
            ("non_dayinput", days[:-1] + [days[-1].trading_date], exp,
             "must contain DayInput"),
            ("too_few_months", month_days(18), exp, "need at least 19"),
            ("empty", [], exp, "all_days must not be empty"),
        )
        for name, ds, e, pattern in cases:
            with self.subTest(case=name):
                self.assert_rejected(pattern, days=ds, expected=e)

    def test_capital_and_cost_rejected(self):
        # 退行: 資本が有限正 Decimal でない、またはコスト2倍設定でリプレイが
        # 走る (通常コスト限定が外れる) と赤
        for bad in (Decimal(0), Decimal(-1), Decimal("Infinity"), 1000000):
            with self.subTest(capital=bad):
                self.assert_rejected(
                    "capital_c2 must be a finite positive Decimal",
                    math_cfg=broken_math_cfg(capital_c2=bad))
        self.assert_rejected("cost_multiplier must be 1",
                             cost_cfg=CostConfig(cost_multiplier=Decimal(2)))


class TestRealPath(_Base):
    """モックで空振りさせず、実リプレイ・実 SP-3 を通す (呼び出しは記録だけ)。"""

    def run_spied(self, days):
        real_replay = g1_runner.run_historical_replay
        captured = []

        def recording_replay(*a, **k):
            res = real_replay(*a, **k)
            captured.append((a, k, res))
            return res

        before = vault_bytes(self.vault)
        report_before = self.report.to_dict()
        with mock.patch.object(g1_runner, "run_historical_replay",
                               side_effect=recording_replay), \
                mock.patch.object(g1_runner, "compute_stationary_bootstrap",
                                  wraps=sp3.compute_stationary_bootstrap) as sb:
            out = run_full_span_posthoc_diagnostic(
                self.report, self.record, self.vault, days,
                expected_oos_days=oos_of(days), **run_kw(), **IDK)
        # 書込みなし・合否レポート不変 (G1Report へ接続しない)
        self.assertEqual(vault_bytes(self.vault), before)
        self.assertEqual(self.report.to_dict(), report_before)
        return out, captured, sb

    def assert_single_replay_and_sp3(self, days, out, captured, sb):
        dates = tuple(d.trading_date for d in days)
        self.assertEqual(len(captured), 1)
        a, k, res = captured[0]
        self.assertEqual(tuple(x.trading_date for x in a[0]), dates)
        self.assertEqual(k["cost_cfg"].cost_multiplier, Decimal(1))
        self.assertEqual(k["orb_params"], OrbParams())
        sb.assert_called_once()
        args, kwargs = sb.call_args
        self.assertEqual(kwargs, {})
        self.assertEqual(len(args), 3)
        self.assertEqual(tuple(args[0]), dates)
        self.assertIs(args[1], res.trades)
        self.assertEqual(args[2], CAP)
        bs = out.bootstrap
        self.assertEqual((bs.iterations, bs.seed, bs.mean_block_length),
                         (DEFAULT_ITERATIONS, DEFAULT_SEED, MEAN_BLOCK_LENGTH))
        self.assertEqual(bs.trade_count, len(res.trades))
        return res

    def test_25_months_reported_as_12_6_7_total_25_evaluated(self):
        # 退行: ちょうど24暦月を要求して落とす/月を切り詰める、層別暦月数の
        # 数え違い、リプレイが2回以上・層別、SP-3 が全層日付以外・別結果の
        # trades・規律定数の上書きで呼ばれる、トレードありで evaluated に
        # ならないと赤 (期待値はモジュール docstring の手計算)
        days = month_days(25, BREAKOUT_MONTHS)
        out, captured, sb = self.run_spied(days)
        self.assert_single_replay_and_sp3(days, out, captured, sb)
        self.assertIsInstance(out, FullSpanPosthocReport)
        self.assertEqual((out.role, out.scope), ("diagnostic_only",
                                                 "all_layers_posthoc"))
        self.assertEqual((out.calendar_months_train,
                          out.calendar_months_validation,
                          out.calendar_months_oos,
                          out.calendar_months_total), (12, 6, 7, 25))
        self.assertEqual(out.trading_days, 25)
        self.assertEqual((out.first_date, out.last_date),
                         (date(2024, 12, 15), date(2026, 12, 15)))
        self.assertEqual(out.status, "evaluated")
        self.assertEqual((out.bootstrap.days, out.bootstrap.no_trade_days,
                          out.bootstrap.trade_count), (25, 22, 3))
        self.assertEqual((out.evaluator_hash, out.rule_spec_hash,
                          out.candidate_id), ("e", "r", None))

    def test_24_months_reported_as_24(self):
        # 退行: 24暦月入力で合計・OOS 暦月数を名目値や固定値で埋める
        # (実暦月数を数えない) と赤
        days = month_days(24, BREAKOUT_MONTHS)
        out, captured, sb = self.run_spied(days)
        self.assert_single_replay_and_sp3(days, out, captured, sb)
        self.assertEqual((out.calendar_months_train,
                          out.calendar_months_validation,
                          out.calendar_months_oos,
                          out.calendar_months_total), (12, 6, 6, 24))
        self.assertEqual(out.last_date, date(2026, 11, 15))
        self.assertEqual((out.bootstrap.days, out.bootstrap.trade_count),
                         (24, 3))
        self.assertEqual(out.status, "evaluated")

    def test_no_trades_gives_not_evaluated(self):
        # 退行: トレード0件で数値を捏造する/例外にする、status を
        # bootstrap.status と食い違わせると赤 (19暦月=最小 12/6/1)
        days = month_days(19)
        out, captured, sb = self.run_spied(days)
        self.assert_single_replay_and_sp3(days, out, captured, sb)
        self.assertEqual(out.status, "not_evaluated")
        self.assertEqual(out.bootstrap.status, "not_evaluated")
        self.assertEqual((out.calendar_months_oos, out.calendar_months_total),
                         (1, 19))
        self.assertEqual((out.bootstrap.days, out.bootstrap.no_trade_days,
                          out.bootstrap.trade_count), (19, 19, 0))
        self.assertIsNone(out.bootstrap.expectancy_bps)

    def test_return_has_no_details_or_verdict(self):
        # 退行: 戻り値にトレード明細・日別明細・OOS だけの内訳・ReplayResult、
        # または合否・判定系フィールド (pass / verdict 等) が載る、notes から
        # 裁定の4注記が落ちる、frozen でなくなると赤
        days = month_days(25, BREAKOUT_MONTHS)
        out, _c, _sb = self.run_spied(days)
        names = [f.name for f in dataclasses.fields(out)]
        self.assertEqual(names, [
            "role", "scope", "status", "first_date", "last_date",
            "calendar_months_total", "calendar_months_train",
            "calendar_months_validation", "calendar_months_oos",
            "trading_days", "evaluator_hash", "rule_spec_hash",
            "candidate_id", "bootstrap", "notes"])
        for n in names:
            for bad in ("pass", "verdict", "trade", "daily", "result",
                        "oos_metrics", "gate"):
                self.assertNotIn(bad, n)
        for x in walk(out):
            self.assertNotIsInstance(x, (ReplayTrade, ReplayResult, DayInput,
                                         LayerMetrics, G1Report))
        self.assertIsInstance(out.bootstrap, StationaryBootstrapReport)
        self.assertEqual(out.notes, FULL_SPAN_POSTHOC_NOTES)
        joined = "\n".join(out.notes)
        for needle in ("24ヶ月", "名目", "部分月でも1暦月", "oos.round_trips",
                       "照合しない", "再選抜"):
            self.assertIn(needle, joined)
        with self.assertRaises(dataclasses.FrozenInstanceError):
            out.status = "evaluated"  # type: ignore[misc]


class TestStructure(unittest.TestCase):
    TREE = ast.parse((ROOT / "src" / "daytrade_bot" / "g1_runner.py")
                     .read_text(encoding="utf-8"))
    NEW_NAMES = {"run_full_span_posthoc_diagnostic", "FullSpanPosthocReport"}

    def _top(self, name):
        return next(n for n in self.TREE.body
                    if isinstance(n, (ast.FunctionDef, ast.ClassDef))
                    and n.name == name)

    @staticmethod
    def _referenced_names(node) -> set[str]:
        out = set()
        for sub in ast.walk(node):
            if isinstance(sub, ast.Name):
                out.add(sub.id)
            elif isinstance(sub, ast.Attribute):
                out.add(sub.attr)
        return out

    def test_evaluate_g1_and_g1report_do_not_reference_posthoc(self):
        # 退行: evaluate_g1 / G1Report が全期間事後診断を呼ぶ・型として持つ
        # (合否へ接続する)、G1Report にフィールドが増えると赤
        for name in ("evaluate_g1", "G1Report"):
            with self.subTest(name=name):
                refs = self._referenced_names(self._top(name))
                self.assertEqual(refs & self.NEW_NAMES, set())
        self.assertEqual(
            [f.name for f in dataclasses.fields(G1Report)],
            ["checks", "oos_open_index_total", "oos_open_index_family",
             "trial_summary", "evaluation_digests", "stationary_bootstrap",
             "sp4_control_excess"])

    def test_posthoc_has_no_reselection_or_write_paths(self):
        # 退行: 本関数がコスト2倍・感度・V-1・SP-4・別パラメータでの再実行・
        # 開封 (金庫/試行台帳への書込み) を呼び始める、リプレイ呼び出しが
        # 2箇所以上になると赤
        fn = self._top("run_full_span_posthoc_diagnostic")
        calls = []
        for sub in ast.walk(fn):
            if isinstance(sub, ast.Call):
                f = sub.func
                calls.append(f.id if isinstance(f, ast.Name)
                             else f.attr if isinstance(f, ast.Attribute)
                             else None)
        for banned in ("run_sensitivity", "sensitivity_variants",
                       "cost2x_config", "run_cost2x_layer", "run_layer",
                       "run_control_test", "run_control_test_within_mother",
                       "_v1_selections_from_diagnostics",
                       "compute_sp4_diagnostic",
                       "_open_oos_record", "_open", "_record_trial_unseal",
                       "record", "run_historical_replay", "replace"):
            self.assertNotIn(banned, calls)
        self.assertEqual(calls.count("_run_layer_result"), 1)
        self.assertEqual(calls.count("compute_stationary_bootstrap"), 1)
        self.assertEqual(calls.count("_records"), 1)

    def test_signature_exposes_no_discipline_or_variant_knobs(self):
        # 退行: SP-3 規律定数 (iterations／seed／mean_block_length)・感度や
        # コスト倍率の切替を引数として公開する、expected_oos_days・試行キー・
        # orb_params 等に既定値が付く/位置引数化されると赤
        sig = inspect.signature(run_full_span_posthoc_diagnostic)
        params = sig.parameters
        self.assertEqual(list(params)[:4],
                         ["report", "oos_open_record", "vault", "all_days"])
        for name in ("iterations", "seed", "mean_block_length",
                     "sensitivity", "sensitivity_base", "cost_multiplier",
                     "trial_ledger"):
            self.assertNotIn(name, params)
        for name in ("expected_oos_days", "orb_params", "cost_cfg",
                     "math_cfg", "locked", "evaluator_hash",
                     "rule_spec_hash"):
            self.assertIs(params[name].kind, inspect.Parameter.KEYWORD_ONLY)
            self.assertIs(params[name].default, inspect.Parameter.empty)
        self.assertIsNone(params["candidate_id"].default)
        self.assertIsNone(params["engine_cfg"].default)


if __name__ == "__main__":
    unittest.main()
