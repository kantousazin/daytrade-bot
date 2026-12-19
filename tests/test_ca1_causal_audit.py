"""CA-1 S1〜S3: 1分足ラベル確定時刻・バー使用監査、因果切断再計算と fitted 窓監査のテスト。

合成の日時のみを使う (data/・実データ・本番台帳は読まない)。
各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import ast
import sys
import unittest
from dataclasses import replace
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC_PKG = ROOT / "src" / "daytrade_bot"
sys.path.insert(0, str(ROOT / "src"))

from daytrade_bot.ca1_causal_audit import (  # noqa: E402
    CausalAuditViolation,
    assert_cut_consistency_causal,
    audit_alpha_stop_fitted_window,
    audit_bar_usage,
    audit_locked_sizing,
    bar_confirmed_at,
    truncate_day_causal,
)
from daytrade_bot.evaluation_window import EvaluationWindow  # noqa: E402
from daytrade_bot.g1_runner import split_layers  # noqa: E402
from daytrade_bot.sc1_alpha_stop import (  # noqa: E402
    StopRatioObservation,
    alpha_stop_stability_report,
)
from daytrade_bot.ein2_evaluation_inputs import (  # noqa: E402
    CausalStage,
    CausalTimestamp,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams, ReplayEvent,
    ReplayResult, lock_sizing_from_is, run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

_JST = timezone(timedelta(hours=9))
D = date(2026, 3, 10)  # 合成の平日


def _jst(h: int, m: int, s: int = 0, us: int = 0, day: date = D) -> datetime:
    return datetime(day.year, day.month, day.day, h, m, s, us, tzinfo=_JST)


def _intraday(h: int, m: int, day: date = D) -> CausalTimestamp:
    return CausalTimestamp.intraday(day, time(h, m))


class TestBarConfirmedAt(unittest.TestCase):
    def test_0914_label_confirms_at_0915(self):
        # 退行: 確定時刻を t (ラベル時刻) のまま返すか +1分以外にずらすと赤
        self.assertEqual(bar_confirmed_at(_jst(9, 14)), _intraday(9, 15))

    def test_session_boundaries_plus_one_minute(self):
        # 退行: 寄付き・前引け・後場寄り・15:24 の境界で +1分規則が崩れる (前引け11:31を拒否する等) と赤
        cases = [((9, 0), (9, 1)), ((11, 30), (11, 31)),
                 ((12, 30), (12, 31)), ((15, 24), (15, 25))]
        for (lh, lm), (ch, cm) in cases:
            with self.subTest(label=f"{lh:02d}:{lm:02d}"):
                self.assertEqual(bar_confirmed_at(_jst(lh, lm)), _intraday(ch, cm))

    def test_1530_label_is_post_close(self):
        # 退行: 15:30 大引けバーを INTRADAY 15:30 等の壁時計付きで確定扱いにすると赤
        ts = bar_confirmed_at(_jst(15, 30))
        self.assertEqual(ts, CausalTimestamp.post_close(D))
        self.assertIs(ts.stage, CausalStage.POST_CLOSE)
        self.assertIsNone(ts.intraday_time)

    def test_rejects_seconds_and_microseconds(self):
        # 退行: 分境界でないラベル (秒・マイクロ秒付き) を丸めて受理すると赤
        for bad in (_jst(9, 14, 1), _jst(9, 14, 0, 1), _jst(15, 30, 59)):
            with self.subTest(bad=bad):
                with self.assertRaises(CausalAuditViolation):
                    bar_confirmed_at(bad)

    def test_rejects_naive_datetime(self):
        # 退行: naive datetime をローカル時刻やJSTと仮定して受理すると赤
        with self.assertRaises(CausalAuditViolation):
            bar_confirmed_at(datetime(2026, 3, 10, 9, 14))

    def test_rejects_times_outside_standard_bars(self):
        # 退行: expected_bar_times 外 (寄付き前・昼休み・15:25〜15:29・引け後) を受理すると赤
        for h, m in ((8, 59), (11, 31), (12, 0), (12, 29),
                     (15, 25), (15, 29), (15, 31), (0, 0)):
            with self.subTest(t=f"{h:02d}:{m:02d}"):
                with self.assertRaises(CausalAuditViolation):
                    bar_confirmed_at(_jst(h, m))

    def test_rejects_non_datetime(self):
        # 退行: date・文字列・time・数値・None をラベルとして黙って変換・受理すると赤
        for bad in (D, "2026-03-10T09:14:00+09:00", time(9, 14), 914, None):
            with self.subTest(bad=bad):
                with self.assertRaises(CausalAuditViolation):
                    bar_confirmed_at(bad)  # type: ignore[arg-type]

    def test_violation_is_value_error(self):
        # 退行: CausalAuditViolation が ValueError 派生でなくなり既存の fail-closed 捕捉から漏れると赤
        self.assertTrue(issubclass(CausalAuditViolation, ValueError))

    def test_utc_label_is_converted_to_jst(self):
        # 退行: 非JST aware をJSTへ変換せず壁時計の数字のまま判定すると赤
        utc = timezone.utc
        self.assertEqual(bar_confirmed_at(datetime(2026, 3, 10, 0, 14, tzinfo=utc)),
                         _intraday(9, 15))
        self.assertEqual(bar_confirmed_at(datetime(2026, 3, 10, 6, 30, tzinfo=utc)),
                         CausalTimestamp.post_close(D))
        # UTC 前日 23:59 = JST 当日 08:59 (標準バー外)
        with self.assertRaises(CausalAuditViolation):
            bar_confirmed_at(datetime(2026, 3, 9, 23, 59, tzinfo=utc))
        # UTC 00:00 (JST 09:00) は日付も JST 側 (3/10) で確定すること
        self.assertEqual(
            bar_confirmed_at(datetime(2026, 3, 10, 0, 0, tzinfo=utc)).trading_day, D)


class TestAuditBarUsage(unittest.TestCase):
    def test_0914_used_at_intraday_0914_violates(self):
        # 退行: 確定前 (t 時点) のバー使用を見逃す、つまり1分先読みを通すと赤
        with self.assertRaises(CausalAuditViolation):
            audit_bar_usage([_jst(9, 14)], _intraday(9, 14))

    def test_0914_used_at_0915_exactly_passes(self):
        # 退行: 確定時刻ちょうどの使用まで違反にする (比較が < になる) と赤
        audit_bar_usage([_jst(9, 14)], _intraday(9, 15))

    def test_boundary_one_minute_injection(self):
        # 退行: 境界ラベル (09:00/11:30/12:30/15:24) で t 時点使用を通す、または t+1 分使用を拒否すると赤
        for (lh, lm), (ch, cm) in (((9, 0), (9, 1)), ((11, 30), (11, 31)),
                                   ((12, 30), (12, 31)), ((15, 24), (15, 25))):
            with self.subTest(label=f"{lh:02d}:{lm:02d}"):
                with self.assertRaises(CausalAuditViolation):
                    audit_bar_usage([_jst(lh, lm)], _intraday(lh, lm))
                audit_bar_usage([_jst(lh, lm)], _intraday(ch, cm))

    def test_1530_bar_needs_post_close(self):
        # 退行: 15:30 大引けバーを当日ザラ場中 (INTRADAY 15:30) の判断に使えてしまうと赤
        with self.assertRaises(CausalAuditViolation):
            audit_bar_usage([_jst(15, 30)], _intraday(15, 30))
        audit_bar_usage([_jst(15, 30)], CausalTimestamp.post_close(D))
        audit_bar_usage([_jst(15, 30)], CausalTimestamp.preopen(D + timedelta(days=1)))

    def test_next_day_bar_at_previous_post_close_violates(self):
        # 退行: 翌営業日のバーを前日大引け後の判断に使えてしまう (日付比較の欠落) と赤
        nxt = D + timedelta(days=1)
        with self.assertRaises(CausalAuditViolation):
            audit_bar_usage([_jst(9, 0, day=nxt)], CausalTimestamp.post_close(D))

    def test_single_future_bar_among_many_is_named(self):
        # 退行: 複数ラベル中1件だけの先読みを見逃す、またはどのラベルが違反か分からなくなると赤
        used = [_jst(9, 0), _jst(9, 10), _jst(9, 14)]
        with self.assertRaises(CausalAuditViolation) as cm:
            audit_bar_usage(used, _intraday(9, 14), label="orb_window")
        msg = str(cm.exception)
        self.assertIn("orb_window[2]", msg)
        self.assertIn("09:14", msg)
        self.assertNotIn("orb_window[0]", msg)
        audit_bar_usage(used, _intraday(9, 15), label="orb_window")

    def test_empty_usage_passes(self):
        # 退行: バー未使用 (空の反復可能) を違反扱いにすると赤
        for empty in ([], (), iter(())):
            with self.subTest(kind=type(empty).__name__):
                audit_bar_usage(empty, _intraday(9, 0))

    def test_rejects_invalid_used_labels(self):
        # 退行: 文字列・bytes・Mapping・非反復可能・不正要素をラベル列として受理すると赤
        bad_inputs = ("2026-03-10T09:14:00+09:00", b"0914", {_jst(9, 14): 1},
                      None, 914, [datetime(2026, 3, 10, 9, 14)], [_jst(9, 14, 30)])
        for bad in bad_inputs:
            with self.subTest(bad=bad):
                with self.assertRaises(CausalAuditViolation):
                    audit_bar_usage(bad, _intraday(15, 0))  # type: ignore[arg-type]

    def test_invalid_element_reports_index(self):
        # 退行: 不正要素の拒否時にどの位置のラベルかが失われると赤
        with self.assertRaises(CausalAuditViolation) as cm:
            audit_bar_usage([_jst(9, 0), _jst(12, 0)], _intraday(15, 0))
        self.assertIn("bars[1]", str(cm.exception))

    def test_rejects_naive_and_invalid_decision(self):
        # 退行: naive・date・文字列の decision_at を受理する、空入力なら decision 検査を飛ばすと赤
        for bad in (datetime(2026, 3, 10, 9, 15), D, "2026-03-10T09:15:00+09:00", None):
            with self.subTest(bad=bad):
                with self.assertRaises(CausalAuditViolation):
                    audit_bar_usage([_jst(9, 14)], bad)  # type: ignore[arg-type]
                with self.assertRaises(CausalAuditViolation):
                    audit_bar_usage([], bad)  # type: ignore[arg-type]

    def test_decision_rejected_by_from_datetime_is_wrapped(self):
        # 退行: from_datetime が拒否する時刻 (09:00前・15:30超) が素の ValueError で漏れると赤
        for bad in (_jst(8, 59), _jst(15, 30, 1)):
            with self.subTest(bad=bad):
                with self.assertRaises(CausalAuditViolation):
                    audit_bar_usage([_jst(9, 0)], bad)

    def test_aware_datetime_decision(self):
        # 退行: aware datetime の decision_at を CausalTimestamp と同等に扱えない (JST変換漏れ含む) と赤
        audit_bar_usage([_jst(9, 14)], _jst(9, 15))
        audit_bar_usage([_jst(9, 14)], datetime(2026, 3, 10, 0, 15, tzinfo=timezone.utc))
        with self.assertRaises(CausalAuditViolation):
            audit_bar_usage([_jst(9, 14)], _jst(9, 14))
        with self.assertRaises(CausalAuditViolation):
            audit_bar_usage([_jst(9, 14)],
                            datetime(2026, 3, 10, 0, 14, tzinfo=timezone.utc))

    def test_rejects_invalid_label(self):
        # 退行: 空文字・非 str の label を受理して違反メッセージの出所が曖昧になると赤
        for bad in ("", None, 1, b"bars"):
            with self.subTest(bad=bad):
                with self.assertRaises(CausalAuditViolation):
                    audit_bar_usage([_jst(9, 14)], _intraday(9, 15),
                                    label=bad)  # type: ignore[arg-type]


def _relative_import_closure(entry: str) -> set[str]:
    """entry からのパッケージ内 import (相対・絶対 daytrade_bot.*) の静的推移閉包。"""
    package = SRC_PKG.name
    seen: set[str] = set()
    stack = [entry]
    while stack:
        mod = stack.pop()
        if mod in seen:
            continue
        path = SRC_PKG / f"{mod}.py"
        if not path.is_file():
            continue  # サブパッケージ等は本パッケージに無い (到達先の名前判定には影響しない)
        seen.add(mod)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    parts = (node.module or "").split(".")
                    if parts[0] != package:
                        continue
                    if len(parts) > 1:
                        stack.append(parts[1])
                    else:
                        stack.extend(a.name for a in node.names)
                elif node.module is None:
                    stack.extend(a.name for a in node.names)
                else:
                    stack.append(node.module.split(".")[0])
            elif isinstance(node, ast.Import):
                for a in node.names:
                    parts = a.name.split(".")
                    if parts[0] == package and len(parts) > 1:
                        stack.append(parts[1])
    return seen


class TestIsolation(unittest.TestCase):
    def test_production_closures_do_not_reach_ca1(self):
        # 退行: 机上テスト／replay の import 閉包が (推移的にでも) ca1_causal_audit に届き凍結経路へ混入すると赤
        for entry in ("desk_forward_test", "replay"):
            with self.subTest(entry=entry):
                closure = _relative_import_closure(entry)
                self.assertIn(entry, closure)
                self.assertNotIn("ca1_causal_audit", closure)

    def test_no_src_module_imports_ca1(self):
        # 退行: どれかの本番モジュールが ca1_causal_audit を import し純粋監査モジュールでなくなると赤
        # 閉包に入るには誰かが直接 import する必要があるため、各ファイル1回の直接参照検査で足りる
        importers = []
        for p in SRC_PKG.glob("*.py"):
            if p.stem == "ca1_causal_audit":
                continue
            for node in ast.walk(ast.parse(p.read_text(encoding="utf-8"))):
                names: list[str] = []
                if isinstance(node, ast.ImportFrom):
                    names = [node.module or ""] + [a.name for a in node.names]
                elif isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                if any("ca1_causal_audit" in n for n in names):
                    importers.append(p.name)
                    break
        self.assertEqual(importers, [])

    def test_ca1_imports_stay_minimal(self):
        # 退行: ca1 が裁定で認めた読み取り専用モジュール以外のパッケージ内モジュールを直接 import し始めると赤
        tree = ast.parse((SRC_PKG / "ca1_causal_audit.py").read_text(encoding="utf-8"))
        direct = {n.module for n in ast.walk(tree)
                  if isinstance(n, ast.ImportFrom) and n.level == 1}
        self.assertEqual(direct, {"ein2_evaluation_inputs", "minute_pipeline",
                                  "intraday_cut", "replay", "evaluation_window",
                                  "g1_runner", "sc1_alpha_stop",
                                  "range_window"})


_A, _B = "11111", "22222"

def _bar(h,m,o=1000,hg=1010,lo=990,c=1005,v=100000):
    return MinuteBar(ts=_jst(h,m),open=Decimal(str(o)),high=Decimal(str(hg)),low=Decimal(str(lo)),close=Decimal(str(c)),volume=v)

def _s2_day():
    base=[_bar(9,i) for i in range(15)]
    a=base+[_bar(9,15,1015,1025,1012,1020),_bar(9,16,1030,1035,1028,1032),_bar(9,30,1025,1026,1020,1022),_bar(10,0,1025,1026,990,1005),_bar(15,20,1040,1042,1038,1040)]
    b=list(base)+[_bar(13,0,1015,1025,1012,1020),_bar(13,1,1030,1035,1028,1032),_bar(15,20,1040,1042,1038,1040)]
    return DayInput(trading_date=D,bars_by_code={_A:a,_B:b},prev_closes={_A:Decimal("1000"),_B:Decimal("1000")},topix500_codes=frozenset({_A}),sector_map={_A:"10",_B:"20"},rvol_by_code={_A:Decimal("2"),_B:Decimal("2")},adj_factors={_A:Decimal("1"),_B:Decimal("1")},ranked_codes=(_A,_B))

def _avail():
    return {_A:_intraday(9,15),_B:_intraday(9,15)}

def _empty(events=()):
    return ReplayResult(trades=(),rejected_counts={},events=tuple(events),subuniverse_shortage_days=(),eod_leak_days=(),ambiguous_ratio=Decimal("0"),net_profit=Decimal("0"),profit_factor=None,max_drawdown=Decimal("0"))

def _real_run(days):
    return run_historical_replay(days,math_cfg=G1MathConfig(capital_c2=Decimal("1000000"),loss_streak_k=6),locked=LockedSizingParams(r_trade=Decimal("2500"),alpha_stop_p75=Decimal("0.02"),p_max=Decimal("1250")),engine_cfg=EngineConfig(volume_participation_rate=None,apply_imp1_filter=True,apply_ev1_guards=True,apply_topix500_ticks=True))

class TestCausalCutS2(unittest.TestCase):
    def test_retains_preopen_fields_and_cuts_bars(self):
        # 退行: 切断で ranked/sector/adj/topix/prev が落ちる、または cutoff 以後のバーが残ると赤
        day=_s2_day(); cut=truncate_day_causal(day,_jst(9,30),rvol_available_at=_avail())
        self.assertEqual(cut.ranked_codes,(_A,_B)); self.assertEqual(cut.sector_map,day.sector_map)
        self.assertEqual(cut.adj_factors,day.adj_factors); self.assertEqual(cut.topix500_codes,day.topix500_codes)
        self.assertEqual(cut.prev_closes,day.prev_closes)
        self.assertTrue(all(b.ts<_jst(9,30) for v in cut.bars_by_code.values() for b in v))
        self.assertEqual(len(day.bars_by_code[_A]),20)
    def test_rvol_one_minute_boundary(self):
        # 退行: 確定1分前の RVOL が残る、または確定ちょうどで落ちると赤
        self.assertEqual(truncate_day_causal(_s2_day(),_jst(9,14),rvol_available_at=_avail()).rvol_by_code,{})
        self.assertEqual(set(truncate_day_causal(_s2_day(),_jst(9,15),rvol_available_at=_avail()).rvol_by_code),{_A,_B})
    def test_rejects_mismatch_naive_and_seconds(self):
        # 退行: キー不一致・naive・分境界でない cutoff を受理すると赤
        for cutoff,av in ((_jst(9,30),{_A:_intraday(9,15)}),(datetime(2026,3,10,9,30),_avail()),(_jst(9,30,1),_avail())):
            with self.assertRaises(CausalAuditViolation): truncate_day_causal(_s2_day(),cutoff,rvol_available_at=av)
    def test_one_minute_bar_leak_detected(self):
        # 退行: ts==cutoff バーを覗く漏れを検知できないと赤
        def leaky(days):
            return _empty([ReplayEvent("LEAK",D,_A,_jst(9,20))] if any(b.ts==_jst(9,30) for b in days[0].bars_by_code[_A]) else [])
        with self.assertRaises(CausalAuditViolation): assert_cut_consistency_causal([_s2_day()],_jst(9,30),leaky,rvol_available_at_by_day={D:_avail()})
    def test_rvol_early_read_detected(self):
        # 退行: t_end 前に RVOL を読む漏れを検知できないと赤
        def leaky(days):
            return _empty([ReplayEvent("LEAK",D,_A,_jst(9,10))] if days[0].rvol_by_code else [])
        with self.assertRaises(CausalAuditViolation): assert_cut_consistency_causal([_s2_day()],_jst(9,14),leaky,rvol_available_at_by_day={D:_avail()})
    def test_same_day_close_leak_detected(self):
        # 退行: 当日引けバーを朝の判断に使う漏れを検知できないと赤
        def leaky(days):
            return _empty([ReplayEvent("LEAK",D,_A,_jst(9,10))] if any(b.ts==_jst(15,20) for b in days[0].bars_by_code[_A]) else [])
        with self.assertRaises(CausalAuditViolation): assert_cut_consistency_causal([_s2_day()],_jst(9,30),leaky,rvol_available_at_by_day={D:_avail()})
    def test_assert_rejects_missing_day_keys(self):
        # 退行: 日付キー欠落を素通しすると赤
        with self.assertRaises(CausalAuditViolation): assert_cut_consistency_causal([_s2_day()],_jst(9,30),lambda d:_empty(),rvol_available_at_by_day={})
    def test_correct_guarded_replay_no_false_alarm(self):
        # 退行: IMP-1/EV-1/PH-3(sector_map)/ranked明示の正しい replay が全分境界で誤警報になると赤
        self.assertGreaterEqual(len(_real_run([_s2_day()]).trades),1)
        for i in range(392):  # 09:00〜15:31 の全分境界
            cutoff=_jst(9,0)+timedelta(minutes=i)
            with self.subTest(cutoff=cutoff.isoformat()):
                assert_cut_consistency_causal([_s2_day()],cutoff,_real_run,rvol_available_at_by_day={D:_avail()})


# ---------------------------------------------------------------- S3: fitted 窓
# 合成窓: 2024-01〜2025-08 の20暦月、各月15日のみ。
# split_layers では Train=2024-01〜12 / Validation=2025-01〜06 / OOS=2025-07〜08。
_S3_DAYS = tuple(date(2024 + (m - 1) // 12, (m - 1) % 12 + 1, 15) for m in range(1, 21))
_S3_CFG = G1MathConfig(capital_c2=Decimal("1000000"))


def _s3_window(days=_S3_DAYS, **over):
    kw = dict(start=days[0], end=days[-1], days=days, codes=("72030",),
              dataset_digest="synthetic-digest", ruling_reference="synthetic",
              pair_count=len(days), zero_bar_days=0)
    kw.update(over)
    return EvaluationWindow(**kw)


def _s3_layers(days=_S3_DAYS):
    return {d: layer for layer, ds in split_layers(days).items() for d in ds}


def _s3_obs(day, ratio="0.01"):
    entry = Decimal("1000")
    return StopRatioObservation(day, entry, entry * (1 - Decimal(ratio)))


def _s3_is_obs():
    # Train 低比率12件 + Validation 高比率1件: 層別 p75 の max (0.04) と
    # 結合系列 p75 (0.01) が食い違う形
    return [_s3_obs(_S3_DAYS[0], "0.01")] * 12 + [_s3_obs(_S3_DAYS[12], "0.04")]


class TestFittedWindow(unittest.TestCase):
    def test_correct_is_observations_pass(self):
        # 退行: 正しい名札の IS 観測まで誤警報で止めると赤
        audit_alpha_stop_fitted_window(_s3_is_obs(), _s3_layers(), _s3_window())

    def test_oos_first_day_relabeled_validation_detected(self):
        # 退行: OOS 初日 (1営業日先) への is_validation 付け替えを通すと赤 (現行 SC-1 は通す)
        layers = _s3_layers()
        oos_first = split_layers(_S3_DAYS)["locked_oos"][0]
        layers[oos_first] = "is_validation"
        obs = _s3_is_obs() + [_s3_obs(oos_first, "0.09")]
        self.assertEqual(
            alpha_stop_stability_report(obs, layers, _S3_CFG).status, "locked")
        with self.assertRaises(CausalAuditViolation):
            audit_alpha_stop_fitted_window(obs, layers, _s3_window())

    def test_train_last_day_shifted_to_validation_detected(self):
        # 退行: Train 最終日の境界ずらし (validation 名札) を通すと赤
        layers = _s3_layers()
        train_last = split_layers(_S3_DAYS)["is_train"][-1]
        layers[train_last] = "is_validation"
        with self.assertRaises(CausalAuditViolation):
            audit_alpha_stop_fitted_window(
                _s3_is_obs() + [_s3_obs(train_last)], layers, _s3_window())

    def test_oos_observation_with_correct_label_detected(self):
        # 退行: 正しい locked_oos 名札の観測を fitted 窓に含めても通すと赤
        oos_first = split_layers(_S3_DAYS)["locked_oos"][0]
        with self.assertRaises(CausalAuditViolation):
            audit_alpha_stop_fitted_window(
                _s3_is_obs() + [_s3_obs(oos_first)], _s3_layers(), _s3_window())

    def test_partial_window_detected(self):
        # 退行: 部分集合の窓 (古い start/pair_count のまま、または全窓の名札付き) で境界をずらせると赤
        stale = _s3_window(_S3_DAYS[1:], start=_S3_DAYS[0], pair_count=len(_S3_DAYS))
        with self.assertRaises(CausalAuditViolation):
            audit_alpha_stop_fitted_window(_s3_is_obs(), _s3_layers(), stale)
        # 内部整合の取れた19暦月の部分窓でも、全窓基準の名札 (窓外の日を含む) は合わない
        with self.assertRaises(CausalAuditViolation):
            audit_alpha_stop_fitted_window(
                _s3_is_obs(), _s3_layers(), _s3_window(_S3_DAYS[1:]))

    def test_rejects_plain_days_empty_and_missing_label(self):
        # 退行: 素の日付列・空観測・名札欠落・19暦月未満を受理すると赤
        with self.assertRaises(CausalAuditViolation):
            audit_alpha_stop_fitted_window(_s3_is_obs(), _s3_layers(), _S3_DAYS)
        with self.assertRaises(CausalAuditViolation):
            audit_alpha_stop_fitted_window([], _s3_layers(), _s3_window())
        layers = _s3_layers()
        del layers[_S3_DAYS[0]]
        with self.assertRaises(CausalAuditViolation):
            audit_alpha_stop_fitted_window(_s3_is_obs(), layers, _s3_window())
        with self.assertRaises(CausalAuditViolation):
            audit_alpha_stop_fitted_window(
                _s3_is_obs(), _s3_layers(), _s3_window(_S3_DAYS[:18]))

    def test_locked_sizing_from_report_passes(self):
        # 退行: SC-1 報告どおりの locked まで誤警報で止めると赤
        report = alpha_stop_stability_report(_s3_is_obs(), _s3_layers(), _S3_CFG)
        locked = LockedSizingParams(_S3_CFG.r_trade, report.alpha_lock, report.p_max)
        audit_locked_sizing(locked, report, _S3_CFG)

    def test_combined_p75_locked_detected(self):
        # 退行: lock_sizing_from_is の結合 p75 で作った locked を通すと赤
        obs = _s3_is_obs()
        report = alpha_stop_stability_report(obs, _s3_layers(), _S3_CFG)
        combined = lock_sizing_from_is([o.ratio for o in obs], _S3_CFG)
        self.assertNotEqual(combined.alpha_stop_p75, report.alpha_lock)
        with self.assertRaises(CausalAuditViolation):
            audit_locked_sizing(combined, report, _S3_CFG)

    def test_pmax_one_yen_tamper_and_rtrade_mismatch_detected(self):
        # 退行: p_max の1円改ざんや r_trade 不一致を通すと赤
        report = alpha_stop_stability_report(_s3_is_obs(), _s3_layers(), _S3_CFG)
        good = LockedSizingParams(_S3_CFG.r_trade, report.alpha_lock, report.p_max)
        for bad in (replace(good, p_max=good.p_max + 1),
                    replace(good, r_trade=good.r_trade + 1),
                    replace(good, alpha_stop_p75=Decimal("0.01"))):
            with self.subTest(bad=bad):
                with self.assertRaises(CausalAuditViolation):
                    audit_locked_sizing(bad, report, _S3_CFG)

    def test_handmade_report_and_not_evaluated_detected(self):
        # 退行: 層別 p75 の max でない手作り報告 (locked と同値でも) や未評価報告を通すと赤
        report = alpha_stop_stability_report(_s3_is_obs(), _s3_layers(), _S3_CFG)
        fake = replace(report, alpha_lock=Decimal("0.01"))
        locked = LockedSizingParams(_S3_CFG.r_trade, Decimal("0.01"), report.p_max)
        with self.assertRaises(CausalAuditViolation):
            audit_locked_sizing(locked, fake, _S3_CFG)
        only_train = alpha_stop_stability_report(
            [_s3_obs(_S3_DAYS[0])], _s3_layers(), _S3_CFG)
        self.assertEqual(only_train.status, "not_evaluated")
        with self.assertRaises(CausalAuditViolation):
            audit_locked_sizing(locked, only_train, _S3_CFG)

    def test_sc1_and_g1_layer_names_agree(self):
        # 退行: SC-1 と g1_runner の層名がずれ、監査と報告で別の名札を比べ始めると赤
        from daytrade_bot import g1_runner, sc1_alpha_stop
        self.assertEqual(sc1_alpha_stop.LAYER_TRAIN, g1_runner.LAYER_TRAIN)
        self.assertEqual(sc1_alpha_stop.LAYER_VALIDATION, g1_runner.LAYER_VALIDATION)

if __name__ == "__main__":
    unittest.main()
