"""SP-19 N4: CAND1 (RVOL×VWAP押し目) 純粋日次意図ドライバ (nonorb_cand1_driver) の単体テスト。

合成データのみ。封印入力は N3 と同じ合成在庫 (23営業日、2024-11-18〜2024-12-18) に
対して、正式ビルダー Ein2EvaluationInputBuilder.build_cand1_turnover_inputs を
実際に通して作る (封印の手組みはしない)。分足は minute_pipeline.write_day で
turnover 付きレコードとして書く。

当日バーは test_vwap_pullback の手計算フィクスチャ (m_stop=1.0, theta_rvol=2.0):
  事前15本 09:00-09:14 で VWAP=1000, sigma=10, tau*=09:08 (C=1022)、
  シグナルバー 09:15 O999 H1006 L995 C1005 V5000 Va=5,000,000 -> ref 1005 / stop 990。
過去日 (各日): 09:00 に Va=7,000,000 の平坦バー + 15:30 に巨大 Va (時計時刻後で RVOL 不参照)。
  09:15 時点 RVOL = 21,000,000 / 7,000,000 = 3。
各テストには「どの退行で赤になるか」を1行コメントで付ける (プロジェクト規約)。
"""
from __future__ import annotations

import ast
import copy
import dataclasses
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))
_TESTS_DIR = Path(__file__).resolve().parent
if str(_TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(_TESTS_DIR))

from daytrade_bot import nonorb_cand1_driver as drv
from daytrade_bot import vwap_pullback as vp
from daytrade_bot.ein2_evaluation_inputs import (
    Cand1TurnoverDayInput,
    Ein2EvaluationInputBuilder,
    is_official_cand1_turnover_input,
)
from daytrade_bot.minute_pipeline import write_day
from daytrade_bot.nonorb_binding import binding_for_selection
from daytrade_bot.nonorb_cand1_driver import (
    cand1_intents_for_binding,
    cand1_intents_for_day,
)
from daytrade_bot.session_momentum import SessionMomentumParams
from dataclasses import replace as _dc_replace

from daytrade_bot.strategy_plugin import PluginOrderIntent
from daytrade_bot.vwap_pullback import (
    INELIGIBLE_AFTER_CUTOFF,
    INELIGIBLE_QMAX_BELOW_LOT,
    L_RVOL,
    RVOL_INSUFFICIENT_HISTORY,
    VwapPullbackParams,
    compute_features,
    evaluate_day,
    to_order_intent,
)
from test_ein2_evaluation_inputs import (
    _build_synthetic_inventory,
    _make_builder,
    _make_window,
)
from test_sp18_s3_natr_table import _extend_inventory_back
from test_sp19_n3_turnover_inputs import _ALL_DAYS, _EVAL_DAY, _UNION_CODES

D = Decimal
_JST = timezone(timedelta(hours=9))
CODE = "10010"

P_E4 = VwapPullbackParams("CAND1-E4", D("2.0"), D("1.0"))
P_E0 = VwapPullbackParams("CAND1-E0", D("2.0"), D("1.0"))
_SEL = {"theta_rvol": "2.0", "m_stop": "1.0"}

LOW = (982, 984, 976, 980, 1000)
MID = (1000, 1002, 998, 1000, 1000)
PEAK = (1015, 1025, 1013, 1022, 2000)
PRIOR = (LOW, LOW) + (MID,) * 6 + (PEAK,) + (MID,) * 6   # index 8 = 09:08 = PEAK
SIG = (999, 1006, 995, 1005, 5000, 5_000_000)
NXT = (1000, 1007, 996, 1006, 5000, 5_000_000)            # 09:16 の2本目シグナル
WILD = (500, 3000, 400, 2900, 999_999, 10 ** 12)


def at(day: date, hh: int, mm: int) -> datetime:
    return datetime.combine(day, time(hh, mm), tzinfo=_JST)


def _rec(ts: datetime, row) -> dict:
    """row = (O, H, L, C, V[, Va])。Va 省略時は TP*V (整数で割り切れることを確認)。"""
    o, h, l, c, v = row[:5]
    if len(row) > 5:
        va = row[5]
    else:
        assert (h + l + c) % 3 == 0, "fixture TP must be exact"
        va = (h + l + c) // 3 * v
    return {
        "code": CODE,
        "ts": ts.isoformat(),
        "open": str(o),
        "high": str(h),
        "low": str(l),
        "close": str(c),
        "volume": v,
        "turnover": str(va),
    }


def _past_records(day: date) -> list[dict]:
    return [
        _rec(at(day, 9, 0), (1000, 1000, 1000, 1000, 1000, 7_000_000)),
        _rec(at(day, 15, 30), (1000, 1000, 1000, 1000, 1000, 10 ** 12)),
    ]


def _write_today(cache: Path, day: date, rows, start: time = time(9, 0)) -> list[datetime]:
    """rows を start から1分刻みで当日ファイルに書き、各バーの時刻を返す。"""
    t0 = datetime.combine(day, start, tzinfo=_JST)
    stamps = [t0 + timedelta(minutes=i) for i in range(len(rows))]
    write_day(cache, CODE, day, [_rec(ts, r) for ts, r in zip(stamps, rows)])
    return stamps


def _setup(root: Path) -> tuple[Ein2EvaluationInputBuilder, Path]:
    _build_synthetic_inventory(root)
    manifest = _extend_inventory_back(root)
    window = _make_window(_UNION_CODES, days=_ALL_DAYS)
    builder = _make_builder(root, manifest, window)
    cache = root / "minute_cache"
    for day in _ALL_DAYS:
        write_day(cache, CODE, day, _past_records(day))
    return builder, cache


def _sealed(builder, cache, day: date = _EVAL_DAY) -> Cand1TurnoverDayInput:
    out = builder.build_cand1_turnover_inputs(
        evaluation_day=day,
        new_codes=_UNION_CODES,
        tradable_codes=(CODE,),
        minute_cache_dir=cache,
    )
    inp = out[CODE]
    assert is_official_cand1_turnover_input(inp)
    return inp


def _raw(inp: Cand1TurnoverDayInput, params: VwapPullbackParams):
    return evaluate_day(params, inp.code, inp.evaluation_day, inp.today_bars,
                        inp.past_days)


def _key(intent: PluginOrderIntent) -> tuple:
    return (intent.symbol, intent.ref_price, intent.stop_price, intent.ts, intent.side)


class TestSp19N4Cand1Driver(unittest.TestCase):
    def test_eligible_signal_parity_with_evaluate_day(self) -> None:
        # 退行検知: 適格シグナルの変換で ref/stop/ts/銘柄を取り違える、件数・順序が
        # evaluate_day の適格分と一致しなくなる、独自条件を足して落とす退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            _write_today(cache, _EVAL_DAY, PRIOR + (SIG,))
            inp = _sealed(builder, cache)
        self.assertEqual(len(inp.past_day_dates), L_RVOL)
        for params in (P_E4, P_E0):
            with self.subTest(candidate=params.candidate_id):
                raw = _raw(inp, params)
                expected = tuple(_dc_replace(to_order_intent(s), stop_trigger="close_confirm") for s in raw if s.entry_eligible)  # SP-19 N6: close_confirm 変換後のパリティ
                got = cand1_intents_for_day(inp, params)
                self.assertEqual(got, expected)
                self.assertEqual([_key(i) for i in got], [_key(i) for i in expected])
                self.assertEqual(len(got), 1)
                intent = got[0]
                self.assertIsInstance(intent, PluginOrderIntent)
                self.assertEqual(_key(intent),
                                 (CODE, D(1005), D(990), at(_EVAL_DAY, 9, 15), "buy"))

    def test_all_ineligible_raw_signals_return_empty_tuple(self) -> None:
        # 退行検知: 不適格な生シグナル (qmax_below_lot / signal_after_entry_cutoff) を
        # 意図に変換する、或いは to_order_intent の ValueError で日全体を落とす退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            # (a) V_t=999 -> Q_max=0 (Va も 999*1000 にして VWAP 系を崩さない)
            _write_today(cache, _EVAL_DAY,
                         PRIOR + ((999, 1006, 995, 1005, 999, 999_000),))
            low_vol = _sealed(builder, cache)
            # (b) E4 でシグナル時刻 11:20 (t >= 11:20 は cutoff)
            _write_today(cache, _EVAL_DAY, PRIOR + (SIG,), start=time(11, 5))
            late = _sealed(builder, cache)

        raw = _raw(low_vol, P_E4)
        self.assertEqual(len(raw), 1)
        self.assertEqual(raw[0].ineligible_reasons, (INELIGIBLE_QMAX_BELOW_LOT,))
        self.assertEqual(cand1_intents_for_day(low_vol, P_E4), ())

        raw_late = _raw(late, P_E4)
        self.assertEqual(len(raw_late), 1)
        self.assertEqual(raw_late[0].signal_ts, at(_EVAL_DAY, 11, 20))
        self.assertEqual(raw_late[0].ineligible_reasons, (INELIGIBLE_AFTER_CUTOFF,))
        self.assertEqual(cand1_intents_for_day(late, P_E4), ())
        # 同じ日でも E0 (cutoff 15:19) なら適格 = フィルタは params の cutoff に従う。
        e0 = cand1_intents_for_day(late, P_E0)
        self.assertEqual([i.ts for i in e0], [at(_EVAL_DAY, 11, 20)])

    def test_no_first_only_truncation(self) -> None:
        # 退行検知: ドライバ側で「1銘柄1日1意図」を先着1件への切り詰めとして実装し、
        # 2本目以降の適格シグナルや、先頭が不適格な日の後続適格シグナルを落とす退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            _write_today(cache, _EVAL_DAY, PRIOR + (SIG, NXT))
            two = _sealed(builder, cache)
            # 先頭シグナル (09:15) は V=999 で不適格、09:16 は適格。
            _write_today(cache, _EVAL_DAY,
                         PRIOR + ((999, 1006, 995, 1005, 999, 999_000), NXT))
            first_rejected = _sealed(builder, cache)

        raw = _raw(two, P_E4)
        self.assertEqual([s.signal_ts for s in raw],
                         [at(_EVAL_DAY, 9, 15), at(_EVAL_DAY, 9, 16)])
        self.assertTrue(all(s.entry_eligible for s in raw))
        got = cand1_intents_for_day(two, P_E4)
        self.assertEqual(len(got), 2)
        self.assertEqual([i.ts for i in got],
                         [at(_EVAL_DAY, 9, 15), at(_EVAL_DAY, 9, 16)])
        self.assertEqual(got, tuple(_dc_replace(to_order_intent(s), stop_trigger="close_confirm") for s in raw))  # SP-19 N6

        raw2 = _raw(first_rejected, P_E4)
        self.assertEqual([(s.signal_ts, s.entry_eligible) for s in raw2],
                         [(at(_EVAL_DAY, 9, 15), False), (at(_EVAL_DAY, 9, 16), True)])
        got2 = cand1_intents_for_day(first_rejected, P_E4)
        self.assertEqual([i.ts for i in got2], [at(_EVAL_DAY, 9, 16)])
        self.assertEqual(got2, (_dc_replace(to_order_intent(raw2[1]), stop_trigger="close_confirm"),))  # SP-19 N6

    def test_future_bars_do_not_change_earlier_intents(self) -> None:
        # 退行検知: ドライバが t より後のバー (日次集計・後続バー) を見て t 以前の意図を
        # 変える、或いは後続シグナルの有無で先行意図を差し替える (未来参照) 退行で赤になる
        t = at(_EVAL_DAY, 9, 15)
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            _write_today(cache, _EVAL_DAY, PRIOR + (SIG,))
            base = cand1_intents_for_day(_sealed(builder, cache), P_E4)

            _write_today(cache, _EVAL_DAY, PRIOR + (SIG,) + (WILD,) * 5)
            appended = cand1_intents_for_day(_sealed(builder, cache), P_E4)

            _write_today(cache, _EVAL_DAY,
                         PRIOR + (SIG, (1, 1, 1, 1, 1, 1)) + (WILD,) * 4)
            mutated = cand1_intents_for_day(_sealed(builder, cache), P_E4)

            _write_today(cache, _EVAL_DAY, PRIOR + (SIG, NXT))
            extended = cand1_intents_for_day(_sealed(builder, cache), P_E4)

        self.assertEqual([i.ts for i in base], [t])
        for name, variant in (("appended", appended), ("mutated", mutated),
                              ("extended", extended)):
            with self.subTest(variant=name):
                self.assertEqual(tuple(i for i in variant if i.ts <= t), base)
        self.assertEqual(extended[:1], base)

    def test_non_official_input_rejected(self) -> None:
        # 退行検知: 封印なし・外部封印・ダックタイプの入力を黙って受け入れる、或いは
        # require_official_cand1_turnover_input より先に評価 (evaluate_day) を走らせる退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            _write_today(cache, _EVAL_DAY, PRIOR + (SIG,))
            inp = _sealed(builder, cache)
        fields = dict(
            evaluation_day=inp.evaluation_day,
            code=inp.code,
            today_bars=inp.today_bars,
            past_days=dict(inp.past_days),
            past_day_dates=inp.past_day_dates,
            minute_dataset_digest=inp.minute_dataset_digest,
        )
        # 手組みは構築時点で拒否される (封印なし / 外部封印)。
        with self.assertRaisesRegex(ValueError, "constructed only via"):
            Cand1TurnoverDayInput(**fields)
        with self.assertRaisesRegex(ValueError, "constructed only via"):
            Cand1TurnoverDayInput(**fields, _seal=object())
        # 構築検証を迂回して封印だけ差し替えた複製 (型は一致) もドライバで拒否する。
        foreign = copy.copy(inp)
        object.__setattr__(foreign, "_seal", object())
        unsealed = copy.copy(inp)
        object.__setattr__(unsealed, "_seal", None)
        bad_inputs = (foreign, unsealed, object(), None, fields,
                      SimpleNamespace(**fields))
        with patch.object(vp, "evaluate_day",
                          side_effect=AssertionError("evaluated before seal check")):
            for bad in bad_inputs:
                with self.subTest(bad=type(bad).__name__):
                    with self.assertRaisesRegex(ValueError, "official CAND1"):
                        cand1_intents_for_day(bad, P_E4)
                    # params も不正な場合でも入力検証が先に効く。
                    with self.assertRaisesRegex(ValueError, "official CAND1"):
                        cand1_intents_for_day(bad, object())
                    b = binding_for_selection("CAND1-E4", _SEL)
                    with self.assertRaisesRegex(ValueError, "official CAND1"):
                        cand1_intents_for_binding(bad, b)
        # 正式入力は通る (比較対照)。
        self.assertEqual(len(cand1_intents_for_day(inp, P_E4)), 1)

    def test_params_and_binding_validation(self) -> None:
        # 退行検知: 型違い params・CAND3 params・CAND3-E0 バインディング・候補ID不一致・
        # 非バインディングを ValueError で拒否せず評価に進む退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            _write_today(cache, _EVAL_DAY, PRIOR + (SIG,))
            inp = _sealed(builder, cache)

        cand3_params = SessionMomentumParams.from_registry()
        tampered = copy.copy(P_E0)
        object.__setattr__(tampered, "candidate_id", "CAND3-E0")
        tampered_unknown = copy.copy(P_E0)
        object.__setattr__(tampered_unknown, "candidate_id", "CAND1-E9")
        for bad in (object(), None, cand3_params, tampered, tampered_unknown,
                    P_E0.as_dict()):
            with self.subTest(params=repr(bad)[:40]):
                with self.assertRaises(ValueError):
                    cand1_intents_for_day(inp, bad)

        b_e0 = binding_for_selection("CAND1-E0", _SEL)
        b_cand3 = binding_for_selection("CAND3-E0", None)
        bad_bindings = {
            "cand3_binding": b_cand3,
            "params_id_mismatch": dataclasses.replace(b_e0, params=P_E4),
            "binding_id_mismatch": dataclasses.replace(b_e0, candidate_id="CAND1-E4"),
            "binding_id_cand3": dataclasses.replace(b_e0, candidate_id="CAND3-E0"),
            "cand3_params_in_cand1": dataclasses.replace(b_e0, params=cand3_params),
            "tampered_params": dataclasses.replace(
                b_e0, candidate_id="CAND3-E0", params=tampered),
            "not_a_binding": object(),
            "params_as_binding": P_E0,
            "none": None,
        }
        for name, bad in bad_bindings.items():
            with self.subTest(binding=name):
                with self.assertRaises(ValueError):
                    cand1_intents_for_binding(inp, bad)

    def test_binding_happy_path_matches_direct_params(self) -> None:
        # 退行検知: バインディング経由の委譲で params を取り違える (別グリッド点・別 exit)、
        # 或いは直接経路と結果が食い違う退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            _write_today(cache, _EVAL_DAY, PRIOR + (SIG, NXT))
            inp = _sealed(builder, cache)
        for cid in drv.CAND1_CANDIDATE_IDS:
            with self.subTest(candidate=cid):
                b = binding_for_selection(cid, _SEL)
                direct = VwapPullbackParams(cid, D("2.0"), D("1.0"))
                self.assertEqual(b.params, direct)
                via_binding = cand1_intents_for_binding(inp, b)
                self.assertEqual(via_binding, cand1_intents_for_day(inp, b.params))
                self.assertEqual(via_binding, cand1_intents_for_day(inp, direct))
                self.assertEqual(len(via_binding), 2)
                self.assertTrue(all(cid in i.reason for i in via_binding))
        # theta_rvol=4.0 (RVOL=3 未満) のグリッド点は両経路とも空。
        b4 = binding_for_selection("CAND1-E0", {"theta_rvol": "4.0", "m_stop": "1.0"})
        self.assertEqual(cand1_intents_for_binding(inp, b4), ())
        self.assertEqual(cand1_intents_for_day(inp, b4.params), ())

    def test_insufficient_history_returns_empty_without_raising(self) -> None:
        # 退行検知: 過去日 L_rvol 未満 (窓先頭) で例外を投げる、或いは不足分の
        # 過去日で RVOL を算出して意図を出す退行で赤になる
        head_day = _ALL_DAYS[5]
        with tempfile.TemporaryDirectory() as tmp:
            builder, cache = _setup(Path(tmp))
            stamps = _write_today(cache, head_day, PRIOR + (SIG, NXT))
            inp = _sealed(builder, cache, day=head_day)
        self.assertEqual(inp.past_day_dates, _ALL_DAYS[:5])
        self.assertLess(len(inp.past_day_dates), L_RVOL)
        f = compute_features(P_E4, inp.code, inp.evaluation_day, stamps[15],
                             inp.today_bars, inp.past_days)
        self.assertEqual(f.rvol_status, RVOL_INSUFFICIENT_HISTORY)
        self.assertFalse(f.c2)
        self.assertEqual(_raw(inp, P_E4), ())
        for params in (P_E4, P_E0):
            with self.subTest(candidate=params.candidate_id):
                self.assertEqual(cand1_intents_for_day(inp, params), ())
                self.assertEqual(cand1_intents_for_binding(
                    inp, binding_for_selection(params.candidate_id, _SEL)), ())

    def test_driver_module_imports_no_replay_ca1_or_io(self) -> None:
        # 退行検知: ドライバが replay・ca1 系を import する、ファイル/ネットワーク系
        # モジュールや open() に触れる、CAND1 候補ID表が vwap_pullback と食い違う退行で赤になる
        src = Path(drv.__file__).read_text(encoding="utf-8")
        tree = ast.parse(src)
        names: list[str] = []
        calls: list[str] = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.extend(a.name for a in node.names)
            elif isinstance(node, ast.ImportFrom):
                names.append(node.module or "")
                names.extend(a.name for a in node.names)
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
                calls.append(node.func.id)
        self.assertTrue(names)
        self.assertFalse([n for n in names if "replay" in n], names)
        self.assertFalse([n for n in names if "ca1" in n], names)
        forbidden = {"os", "io", "pathlib", "json", "gzip", "socket", "urllib",
                     "subprocess", "shutil", "tempfile", "trial_ledger"}
        self.assertFalse([n for n in names if n.split(".")[0] in forbidden], names)
        self.assertNotIn("open", calls)
        self.assertEqual(drv.CAND1_CANDIDATE_IDS, vp.CANDIDATE_IDS)


if __name__ == "__main__":
    unittest.main()
