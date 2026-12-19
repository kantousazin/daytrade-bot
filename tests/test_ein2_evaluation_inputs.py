"""EIN-2 単一評価入力ビルダーとCA-1因果監査の単体テスト (合成データのみ)。"""
from __future__ import annotations

from collections.abc import Iterator, Mapping
from dataclasses import replace
from contextlib import contextmanager
from datetime import date, datetime, time, timedelta
from decimal import Decimal
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

_REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if str(_REPO_SRC) not in sys.path:
    sys.path.insert(0, str(_REPO_SRC))

from daytrade_bot.ein1_aux_freeze import build_freeze_manifest
from daytrade_bot.ein2_evaluation_inputs import (
    CausalStage,
    CausalTimestamp,
    Ein2EvaluationDayInputs,
    Ein2EvaluationInputBuilder,
    PitRoll,
    audit_causal_availability,
    audit_day_inputs_availability,
    audit_preopen_inputs_availability,
    build_evaluation_day_inputs,
    require_official_evaluation_inputs,
    select_pit_roll_for_day,
    validate_jquants_code5,
    validate_strict_past_days,
    verify_new_codes_adj_partition,
)
from daytrade_bot.evaluation_window import EvaluationWindow
from daytrade_bot.pit_universe import rolls_digest
from daytrade_bot.strategy_orb import MinuteBar

_SYNTH_CALENDAR: tuple[tuple[str, str], ...] = (
    ("2024-12-02", "1"),
    ("2024-12-03", "1"),
    ("2024-12-04", "1"),
    ("2024-12-05", "1"),
    ("2024-12-06", "1"),
    ("2024-12-07", "0"),
    ("2024-12-08", "0"),
    ("2024-12-09", "1"),
    ("2024-12-10", "1"),
    ("2024-12-11", "1"),
    ("2024-12-12", "1"),
    ("2024-12-13", "1"),
    ("2024-12-14", "0"),
    ("2024-12-15", "0"),
    ("2024-12-16", "1"),
    ("2024-12-17", "1"),
    ("2024-12-18", "1"),
)
_TRADING_DAYS_ISO: tuple[str, ...] = tuple(
    d for d, h in _SYNTH_CALENDAR if h == "1"
)
_TRADING_DAYS: tuple[date, ...] = tuple(
    date.fromisoformat(d) for d in _TRADING_DAYS_ISO
)
_DUMMY_DIGEST = "a" * 64


class _OhlcvTrapRow(Mapping[str, object]):
    """Date >= d の日足行で O/H/L/C/Vo が読まれた瞬間に例外を投げるトラップ辞書。"""

    _FORBIDDEN = frozenset({"O", "H", "L", "C", "Vo"})

    def __init__(self, raw: Mapping[str, object], day_iso: str) -> None:
        self._raw = dict(raw)
        self._day_iso = day_iso

    def __getitem__(self, key: str) -> object:
        if key in self._FORBIDDEN:
            raise AssertionError(
                f"forbidden OHLCV column {key!r} accessed on {self._day_iso}"
            )
        return self._raw[key]

    def get(self, key: str, default: object = None) -> object:
        if key in self._FORBIDDEN:
            raise AssertionError(
                f"forbidden OHLCV column {key!r} accessed via get() on {self._day_iso}"
            )
        return self._raw.get(key, default)

    def __iter__(self) -> Iterator[str]:
        raise AssertionError(
            f"full-row iteration is forbidden on {self._day_iso} projection"
        )

    def __len__(self) -> int:
        return len(self._raw)


def _write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8"
    )


@contextmanager
def _inject_parsed_json(mutator):
    """凍結sha照合後のパース結果へ欠陥を注入し、対象ガード単体を検知する。

    初期化後のファイル書き換えは MAJOR-3 の sha256 不一致で先に落ちるため、
    それでは日足・マスタ側ガードの退行を検知できない。
    """
    from daytrade_bot import ein2_evaluation_inputs as ein2_mod
    orig = ein2_mod._load_json_strict
    def loader(path, raw=None):
        data = orig(path, raw=raw)
        out = mutator(path, data)
        return data if out is None else out
    with patch.object(ein2_mod, "_load_json_strict", side_effect=loader):
        yield

def _make_bars(
    day: date | str,
    *,
    start_time: time = time(9, 0),
    count: int = 16,
    volume_per_bar: int = 100,
    price: Decimal = Decimal("1000"),
) -> tuple[MinuteBar, ...]:
    d = day if isinstance(day, date) else date.fromisoformat(day)
    base = datetime.combine(d, start_time)
    return tuple(
        MinuteBar(
            ts=base + timedelta(minutes=i),
            open=price,
            high=price + Decimal("5"),
            low=price - Decimal("5"),
            close=price + Decimal("2"),
            volume=volume_per_bar,
        )
        for i in range(count)
    )


def _make_window(
    codes: tuple[str, ...],
    days: tuple[date, ...] = _TRADING_DAYS,
) -> EvaluationWindow:
    return EvaluationWindow(
        start=days[0],
        end=days[-1],
        days=days,
        codes=codes,
        dataset_digest=_DUMMY_DIGEST,
        ruling_reference="SYNTH-RULING-EIN2-TEST",
        pair_count=len(codes) * len(days),
        zero_bar_days=0,
    )


def _make_builder(
    root: Path,
    manifest: Mapping[str, object],
    minute_window: EvaluationWindow | None = None,
) -> Ein2EvaluationInputBuilder:
    """合成在庫の union_codes 全体窓を既定で固定バインドするテスト専用ファクトリ。"""
    if minute_window is None:
        pit = json.loads(
            (root / "data/pit_universe.json").read_text(encoding="utf-8")
        )
        minute_window = _make_window(tuple(pit["union_codes"]))
    return Ein2EvaluationInputBuilder(root, manifest, minute_window=minute_window)


def _build_synthetic_inventory(
    root: Path,
    *,
    codes_roll1: tuple[str, ...] = ("10010", "10020", "10030"),
    codes_roll2: tuple[str, ...] | None = None,
    roll1_date: str = "2024-12-03",
    roll1_asof: str = "2024-12-02",
    roll2_date: str = "2024-12-16",
    roll2_asof: str = "2024-12-13",
    daily_absent: Mapping[str, set[str]] | None = None,
    master_absent: Mapping[str, set[str]] | None = None,
    daily_overrides: Mapping[tuple[str, str], Mapping[str, object]] | None = None,
) -> dict:
    """EIN-1ゲートを正規通過する合成在庫と凍結マニフェストを生成する。"""
    r2_codes = codes_roll1 if codes_roll2 is None else codes_roll2
    seen_union: list[str] = []
    for c in codes_roll1 + r2_codes:
        if c not in seen_union:
            seen_union.append(c)
    union_codes = tuple(seen_union)

    (root / "config").mkdir(parents=True, exist_ok=True)
    (root / "config" / "blacklist.yaml").write_text("codes: []\n", encoding="utf-8")

    _write_json(
        root / "data" / "raw" / "markets_calendar.json",
        {
            "fetched_on": "2024-12-19",
            "rows": [{"Date": d, "HolDiv": h} for d, h in _SYNTH_CALENDAR],
        },
    )

    rolls = [
        {
            "roll_date": roll1_date,
            "asof": roll1_asof,
            "selected": [{"code": c} for c in codes_roll1],
        },
        {
            "roll_date": roll2_date,
            "asof": roll2_asof,
            "selected": [{"code": c} for c in r2_codes],
        },
    ]
    _write_json(
        root / "data" / "pit_universe.json",
        {
            "rolls": rolls,
            "union_codes": list(union_codes),
            "dataset_digest": rolls_digest(rolls),
        },
    )

    daily_absent_map = daily_absent or {}
    master_absent_map = master_absent or {}
    overrides = daily_overrides or {}

    scale_cycle = ("TOPIX Core30", "TOPIX Mid400", "TOPIX Small 1", "-")
    s33_cycle = ("3050", "3600", "5250", "6050")

    for asof in sorted({roll1_asof, roll2_asof}):
        m_rows = []
        skip_codes = master_absent_map.get(asof, set())
        for idx, code in enumerate(union_codes):
            if code in skip_codes:
                continue
            m_rows.append(
                {
                    "Date": asof,
                    "Code": code,
                    "S33": s33_cycle[idx % len(s33_cycle)],
                    "ScaleCat": scale_cycle[idx % len(scale_cycle)],
                }
            )
        _write_json(root / "data" / "raw" / f"master_{asof}.json", m_rows)

    for day_iso in _TRADING_DAYS_ISO:
        d_rows = []
        skip_codes = daily_absent_map.get(day_iso, set())
        for idx, code in enumerate(union_codes):
            if code in skip_codes:
                continue
            row: dict[str, object] = {
                "Date": day_iso,
                "Code": code,
                "O": 1000 + idx * 10,
                "H": 1020 + idx * 10,
                "L": 990 + idx * 10,
                "C": 1005 + idx * 10,
                "Vo": 50000,
                "AdjFactor": 1.0,
                # CCA-1 S2: 実在庫どおり ExRT 列 (CA該当なし=null) を常備する
                "ExRT": None,
            }
            if (day_iso, code) in overrides:
                row.update(overrides[(day_iso, code)])
            d_rows.append(row)
        _write_json(root / "data" / "raw" / "daily_all" / f"{day_iso}.json", d_rows)

    return build_freeze_manifest(root, frozen_at="2024-12-19T00:00:00Z")


class TestEin2EvaluationInputs(unittest.TestCase):
    def test_rejects_four_char_codes_across_boundaries(self) -> None:
        # 退行検知: 4文字コードの許容または末尾'0'自動補完(5→4→5往復)が入ると赤になる
        for bad_code in ("7203", "720300", "7203a", " 72030", ""):
            with self.assertRaises(ValueError):
                validate_jquants_code5(bad_code)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root)
            builder = _make_builder(root, manifest)
            good_window = _make_window(("10010", "10020", "10030"))
            kwargs = dict(minute_cache_dir=root, pmax=Decimal("5000"),
                          range_minutes=15, rvol_lookback_days=2)
            # 下流分足を正常モックし、ガード固有メッセージで単独退行検知にする
            with patch("daytrade_bot.evaluation_window.load_day",
                       side_effect=lambda _c, _code, day: _make_bars(day)):
                with self.assertRaisesRegex(ValueError, "5-character"):
                    builder.build_day("2024-12-10",
                                      carryover_codes=("1001",), **kwargs)
                # 4文字コード入り評価窓は固定バインド時点 (__init__) で拒否
                with self.assertRaisesRegex(ValueError, "5-character"):
                    Ein2EvaluationInputBuilder(
                        root, manifest,
                        minute_window=_make_window(("1001", "10020", "10030")))
                # 日足JSON行 (union外でも無言スキップしない)
                def add_bad_daily(path, data):
                    if path.parent.name == "daily_all" and path.stem == "2024-12-09":
                        data.append({"Date": "2024-12-09", "Code": "9984",
                                     "C": 1000, "Vo": 100, "AdjFactor": 1.0})
                with _inject_parsed_json(add_bad_daily):
                    with self.assertRaisesRegex(ValueError, "5-character"):
                        builder.build_day("2024-12-10", **kwargs)
                # 月次マスタJSON行
                def add_bad_master(path, data):
                    if path.stem == "master_2024-12-02":
                        data.append({"Date": "2024-12-02", "Code": "9984",
                                     "S33": "3050", "ScaleCat": "-"})
                with _inject_parsed_json(add_bad_master):
                    with self.assertRaisesRegex(ValueError, "5-character"):
                        builder.load_asof_master_maps(
                            "2024-12-02", evaluation_day="2024-12-10",
                            selected_codes=("10010",))
                # 当日Adj射影JSON行
                def add_bad_adj(path, data):
                    if path.parent.name == "daily_all" and path.stem == "2024-12-10":
                        data.append({"Date": "2024-12-10", "Code": "9984",
                                     "AdjFactor": 1.0})
                with _inject_parsed_json(add_bad_adj):
                    with self.assertRaisesRegex(ValueError, "5-character"):
                        builder.resolve_new_code_adj_factors(
                            evaluation_day="2024-12-10",
                            prev_trading_day="2024-12-09",
                            new_codes=("10010",))

    def test_forbids_daily_ohlcv_access_on_or_after_evaluation_day(self) -> None:
        # 退行検知: Date>=dの日足OHLCV取得ガード削除や当日列射影がO/H/L/C/Voを読む退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 10030 を 2024-12-12 から単調末尾不在にし、存在射影走査も同時に通す
            absent_after = {
                d: {"10030"} for d in _TRADING_DAYS_ISO if d >= "2024-12-12"
            }
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020", "10030"),
                codes_roll2=("10010", "10020"),
                daily_absent=absent_after,
                master_absent={"2024-12-13": {"10030"}},
            )
            builder = _make_builder(root, manifest)

            # OHLCVローダへの Date == d および Date > d 要求は即時 ValueError
            # 退行検知 (MINOR-2): 対象ガードを外し後段が偶然別理由で
            # ValueErrorを出しても、固有メッセージ不一致で赤になる
            with self.assertRaisesRegex(
                ValueError,
                r"daily OHLCV access forbidden for Date >= evaluation_day: "
                r"2024-12-12 >= 2024-12-12",
            ):
                builder.load_daily_bars_up_to(
                    "2024-12-12", evaluation_day="2024-12-12"
                )
            with self.assertRaisesRegex(
                ValueError,
                r"daily OHLCV access forbidden for Date >= evaluation_day: "
                r"2024-12-13 >= 2024-12-12",
            ):
                builder.load_daily_bars_up_to(
                    "2024-12-13", evaluation_day="2024-12-12"
                )
            # Date <= d-1 は再利用可能ローダとして正常取得できる
            hist = builder.load_daily_history_before(
                evaluation_day="2024-12-12", lookback_days=3, require_ohlc=True
            )
            self.assertEqual(
                [d.isoformat() for d, _ in hist],
                ["2024-12-09", "2024-12-10", "2024-12-11"],
            )

            # Date >= d の全日足行を _OhlcvTrapRow で包み、build_day が O/H/L/C/Vo を一切触らないことを証明
            from daytrade_bot import ein2_evaluation_inputs as ein2_mod

            orig_loader = ein2_mod._load_json_strict

            def trapping_loader(path: Path, raw: bytes | None = None):
                data = orig_loader(path, raw=raw)
                if (
                    path.parent.name == "daily_all"
                    and path.stem >= "2024-12-12"
                    and isinstance(data, list)
                ):
                    return [_OhlcvTrapRow(r, path.stem) for r in data]
                return data

            window = _make_window(("10010", "10020", "10030"))
            with (
                patch.object(ein2_mod, "_load_json_strict", side_effect=trapping_loader),
                patch(
                    "daytrade_bot.evaluation_window.load_day",
                    side_effect=lambda _cache, _code, day: _make_bars(day),
                ),
            ):
                out = builder.build_day(
                    "2024-12-12",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                )
            self.assertEqual(out.untradable_adj_absent_codes, ("10030",))
            self.assertEqual(set(out.adj_factors.keys()), {"10010", "10020"})

    def test_rejects_roll_or_master_with_asof_on_or_after_evaluation_day(self) -> None:
        # 退行検知: asof<d厳密不等号がasof<=dへ緩む退行や次ロール境界の誤選択で赤になる
        # asof >= roll_date のロールは選択以前に生成時点で拒否される
        with self.assertRaises(ValueError):
            PitRoll(date(2024, 12, 10), date(2024, 12, 10), ("10010",))
        with self.assertRaises(ValueError):
            PitRoll(date(2024, 12, 10), date(2024, 12, 11), ("10010",))

        # 有効ロール開始より前の営業日は拒否
        valid_rolls = (
            PitRoll(date(2024, 12, 3), date(2024, 12, 2), ("10010",)),
            PitRoll(date(2024, 12, 16), date(2024, 12, 13), ("10020",)),
        )
        with self.assertRaises(ValueError):
            select_pit_roll_for_day(valid_rolls, "2024-12-02")

        # 次ロール開始日 (2024-12-16) 以降は旧ロールでなく必ず次ロールが選ばれる
        chosen = select_pit_roll_for_day(valid_rolls, "2024-12-16")
        self.assertEqual(chosen.roll_date, date(2024, 12, 16))
        self.assertEqual(chosen.selected_codes, ("10020",))

        # マスタ読込単体およびEIN-1ゲート統合でも asof >= d を拒否
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root)
            builder = _make_builder(root, manifest)
            # 退行検知 (MINOR-2): asof<dガード脱落を後段の偶然の
            # ValueErrorで隠さないよう固有メッセージで判定する
            with self.assertRaisesRegex(
                ValueError,
                r"master asof must be strictly before evaluation_day: "
                r"2024-12-13 >= 2024-12-13",
            ):
                builder.load_asof_master_maps(
                    "2024-12-13",
                    evaluation_day="2024-12-13",
                    selected_codes=("10010",),
                )
            with self.assertRaisesRegex(
                ValueError,
                r"master asof must be strictly before evaluation_day: "
                r"2024-12-13 >= 2024-12-12",
            ):
                builder.load_asof_master_maps(
                    "2024-12-13",
                    evaluation_day="2024-12-12",
                    selected_codes=("10010",),
                )
            # MINOR-T2: EIN-1ゲート先落ちに隠れないよう、ゲート通過後の
            # _load_pit_universe 単体へパース後注入して後段ガードを単独検知する
            def bad_asof(path, data):
                if path.name == "pit_universe.json":
                    data["rolls"][0]["asof"] = data["rolls"][0]["roll_date"]
            with _inject_parsed_json(bad_asof):
                with self.assertRaisesRegex(ValueError, "roll asof must be < roll_date"):
                    builder._load_pit_universe()
            def bad_code(path, data):
                if path.name == "pit_universe.json":
                    data["rolls"][0]["selected"][0]["code"] = "1001"
            with _inject_parsed_json(bad_code):
                with self.assertRaisesRegex(ValueError, "5-character"):
                    builder._load_pit_universe()
            # build_day 統合: 初回ロール(12/03)前の営業日12/02は拒否
            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                with self.assertRaisesRegex(ValueError, "no active PiT roll"):
                    builder.build_day(
                        "2024-12-02", minute_cache_dir=root,
                        pmax=Decimal("5000"), range_minutes=15,
                        rvol_lookback_days=2)
        # EIN-1ゲート統合: asof >= roll_date の凍結在庫はビルダー初期化で拒否
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root, roll1_date="2024-12-03", roll1_asof="2024-12-03")
            with self.assertRaisesRegex(ValueError, "EIN-1 prerequisite gate failed"):
                _make_builder(root, manifest)

    def test_rejects_rvol_past_day_on_or_after_evaluation_day(self) -> None:
        # 退行検知: RVOL過去日や累積Adj算出でpast_day>=d(当日・未来日混入)を許す退行で赤になる
        # 退行検知 (MINOR-2): past_day<dガード脱落を別検査の
        # ValueErrorで隠さないよう固有メッセージで判定する
        with self.assertRaisesRegex(
            ValueError,
            r"RVOL past_day must be strictly before evaluation_day "
            r"\(2024-12-10 >= 2024-12-10\)",
        ):
            validate_strict_past_days("2024-12-10", ["2024-12-09", "2024-12-10"])
        with self.assertRaisesRegex(
            ValueError,
            r"RVOL past_day must be strictly before evaluation_day "
            r"\(2024-12-11 >= 2024-12-10\)",
        ):
            validate_strict_past_days("2024-12-10", ["2024-12-09", "2024-12-11"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root)
            builder = _make_builder(root, manifest)
            window = _make_window(("10010", "10020", "10030"))

            with self.assertRaisesRegex(
                ValueError,
                r"past_day must be strictly before evaluation_day: "
                r"2024-12-10 >= 2024-12-10",
            ):
                builder.compute_cumulative_adj_scale(
                    "10010", past_day="2024-12-10", evaluation_day="2024-12-10"
                )
            with self.assertRaisesRegex(
                ValueError,
                r"past_day must be strictly before evaluation_day: "
                r"2024-12-11 >= 2024-12-10",
            ):
                builder.compute_cumulative_adj_scale(
                    "10010", past_day="2024-12-11", evaluation_day="2024-12-10"
                )
            # 下流分足を正常モックし、p>=d固有メッセージで単独検知する
            # (contiguousガードの別メッセージでは赤になる)
            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                with self.assertRaisesRegex(
                    ValueError,
                    r"RVOL past_day must be strictly before evaluation_day "
                    r"\(2024-12-10 >= 2024-12-10\)",
                ):
                    builder.compute_rvol_for_new_codes(
                        evaluation_day="2024-12-10",
                        new_codes=("10010",),
                        tradable_adj_factors={"10010": Decimal("1")},
                        untradable_adj_absent_codes=(),
                        minute_cache_dir=root,
                        range_minutes=15,
                        lookback_days=2,
                        explicit_past_days=("2024-12-09", "2024-12-10"),
                    )

    def test_ucap_45_slots_invariant_to_today_daily_row_and_no_46th_promotion(self) -> None:
        # 退行検知: 当日日足行欠落を見て46位を繰り上げる先読みや45枠確定前の当日分足読込で赤になる
        codes_46 = tuple(f"{1001 + i:04d}0" for i in range(46))
        dropped_10th = codes_46[9]
        rank_46th = codes_46[45]

        with (
            tempfile.TemporaryDirectory() as tmp_full,
            tempfile.TemporaryDirectory() as tmp_absent,
        ):
            root_full = Path(tmp_full)
            manifest_full = _build_synthetic_inventory(
                root_full, codes_roll1=codes_46, codes_roll2=codes_46
            )

            root_absent = Path(tmp_absent)
            codes_45_after = tuple(c for c in codes_46 if c != dropped_10th)
            manifest_absent = _build_synthetic_inventory(
                root_absent,
                codes_roll1=codes_46,
                codes_roll2=codes_45_after,
                daily_absent={
                    d: {dropped_10th} for d in _TRADING_DAYS_ISO if d >= "2024-12-12"
                },
                master_absent={"2024-12-13": {dropped_10th}},
            )

            builder_full = _make_builder(root_full, manifest_full)
            builder_absent = _make_builder(root_absent, manifest_absent)
            window = _make_window(codes_46)

            events: list[str] = []
            orig_resolve = builder_absent.resolve_new_code_adj_factors

            def spy_resolve(**kwargs):
                events.append("adj_resolved")
                return orig_resolve(**kwargs)

            def spy_load_day(_cache: Path, code: str, day: date):
                events.append(f"minute:{code}:{day.isoformat()}")
                return _make_bars(day)

            with patch(
                "daytrade_bot.evaluation_window.load_day", side_effect=spy_load_day
            ):
                out_full = builder_full.build_day(
                    "2024-12-12",
                    minute_cache_dir=root_full,
                    pmax=Decimal("50000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                )
                events.clear()
                with patch.object(
                    builder_absent,
                    "resolve_new_code_adj_factors",
                    side_effect=spy_resolve,
                ):
                    out_absent = builder_absent.build_day(
                        "2024-12-12",
                        minute_cache_dir=root_absent,
                        pmax=Decimal("50000"),
                        range_minutes=15,
                        rvol_lookback_days=2,
                    )

            # 45枠と46位capped_outは当日行の有無で完全不変 (46位の繰り上げなし)
            self.assertEqual(len(out_full.subuniverse.new_codes), 45)
            self.assertEqual(out_full.subuniverse, out_absent.subuniverse)
            self.assertEqual(out_absent.subuniverse.capped_out, (rank_46th,))
            self.assertIn(dropped_10th, out_absent.subuniverse.new_codes)
            self.assertNotIn(rank_46th, out_absent.subuniverse.new_codes)
            self.assertEqual(out_absent.untradable_adj_absent_codes, (dropped_10th,))
            self.assertEqual(len(out_absent.adj_factors), 44)
            # 全ての分足読込が45枠確定＋当日Adj解決より後にのみ起きていること
            self.assertEqual(events[0], "adj_resolved")
            self.assertTrue(all(e.startswith("minute:") for e in events[1:]))

    def test_partition_boundary_first_day_uses_prior_partition_tail_for_rvol_warmup(
        self,
    ) -> None:
        # 退行検知: 区画初日で過去日履歴を切り捨てたり累積Adjスケール換算を誤ると赤になる
        # 2024-12-11〜12-13 を IS 区画末尾 (L=3)、2024-12-16 を次区画(OOS等)初日かつ1:2分割日(Adj=0.5)とする
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010",),
                codes_roll2=("10010",),
                # CCA-1 S2 D3: 分割日は ExRT="1" を伴う (adj!=1+ex_rt null は停止)
                daily_overrides={("2024-12-16", "10010"): {"AdjFactor": 0.5, "ExRT": "1"}},
            )
            builder = _make_builder(root, manifest)
            window = _make_window(("10010",))

            # range_minutes=15 -> 15本バー。[09:00, 09:15) 累積出来高:
            # 過去3日 (12/11, 12/12, 12/13): 各日 15本 * 100 = 1500 株 (分割前)
            # 当日 12/16 に AdjFactor=0.5 -> scale=0.5 で割ると当日株数換算で各日 3000 株 (平均 3000)
            # 当日 12/16: 15本 * 400 = 6000 株 -> RVOL = 6000 / 3000 = Decimal("2")
            loaded_days: list[date] = []
            def fake_load_day(_cache: Path, _code: str, day: date):
                loaded_days.append(day)
                vol = 400 if day == date(2024, 12, 16) else 100
                return _make_bars(day, count=16, volume_per_bar=vol)

            with patch(
                "daytrade_bot.evaluation_window.load_day", side_effect=fake_load_day
            ):
                out = builder.build_day(
                    "2024-12-16",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                )

            self.assertEqual(
                out.rvol_past_days,
                (date(2024, 12, 11), date(2024, 12, 12), date(2024, 12, 13)),
            )
            self.assertEqual(out.rvol["10010"], Decimal("2"))
            # 未来日 (day > evaluation_day) の分足アクセスは0回
            self.assertTrue(loaded_days)
            self.assertTrue(all(d <= date(2024, 12, 16) for d in loaded_days))

    def test_rvol_returns_none_with_keys_present_when_prior_days_fewer_than_lookback(
        self,
    ) -> None:
        # 退行検知: L日未満である分計算する退行やmin_days!=lookback_days許容、キー脱落で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root, codes_roll1=("10010", "10020")
            )
            # 窓開始を 2024-12-10 とし、d = 2024-12-12 (事前営業日は 12/10, 12/11 の2日 < L=3)
            # 先頭ロール内部の開始だが全ロール網羅するため正規の全体窓として通る
            sub_days = tuple(d for d in _TRADING_DAYS if d >= date(2024, 12, 10))
            builder = _make_builder(
                root, manifest,
                minute_window=_make_window(("10010", "10020"), days=sub_days))

            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                # min_days != lookback_days の指定は即拒否
                with self.assertRaises(ValueError):
                    builder.build_day(
                        "2024-12-12",
                        minute_cache_dir=root,
                        pmax=Decimal("5000"),
                        range_minutes=15,
                        rvol_lookback_days=3,
                        rvol_min_days=2,
                    )

                out = builder.build_day(
                    "2024-12-12",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                )

            self.assertEqual(out.rvol_past_days, ())
            self.assertEqual(set(out.rvol.keys()), {"10010", "10020"})
            self.assertIsNone(out.rvol["10010"])
            self.assertIsNone(out.rvol["10020"])

    def test_zero_bar_past_day_counted_as_zero_volume_without_backfilling_older_day(
        self,
    ) -> None:
        # 退行検知: 0バー過去日を除外してL-1日平均にしたりL+1日前へ遡って補充する退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root, codes_roll1=("10010",))
            builder = _make_builder(root, manifest)
            window = _make_window(("10010",))

            # d = 2024-12-12, L = 3 -> 直近3営業日は 12/09, 12/10(0バー), 12/11
            # L+1日前の 12/06 に巨大な出来高(99999)を置き、遡ったら値が大きく狂うようにする。
            # 正解: 過去3日窓出来高 = [1500, 0, 1500] -> 平均 1000。当日 = 3000 -> RVOL = Decimal("3")
            def fake_load_day(_cache: Path, _code: str, day: date):
                if day == date(2024, 12, 6):
                    return _make_bars(day, count=16, volume_per_bar=99999)
                if day == date(2024, 12, 10):
                    return ()
                if day == date(2024, 12, 12):
                    return _make_bars(day, count=16, volume_per_bar=200)
                return _make_bars(day, count=16, volume_per_bar=100)

            with patch(
                "daytrade_bot.evaluation_window.load_day", side_effect=fake_load_day
            ):
                out = builder.build_day(
                    "2024-12-12",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                )

            self.assertEqual(
                out.rvol_past_days,
                (date(2024, 12, 9), date(2024, 12, 10), date(2024, 12, 11)),
            )
            self.assertEqual(out.rvol["10010"], Decimal("3"))

    def test_raises_on_missing_intermediate_adj_factor_in_rvol_cumulative_bridge(
        self,
    ) -> None:
        # 退行検知: 累積AdjFactor計算で欠落日をDecimal(1)補完して素通りさせる退行で赤になる
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 10020 は窓前 12/02..12/04 が先頭不在、12/05以降実在、roll1は asof=12/06, roll_date=12/10。
            # この在庫は EIN-1 ゲートを正規通過するが、past_day=12/03 からの累積Adj計算では 12/04 が欠落する。
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020"),
                codes_roll2=("10010", "10020"),
                roll1_date="2024-12-10",
                roll1_asof="2024-12-06",
                daily_absent={
                    "2024-12-02": {"10020"},
                    "2024-12-03": {"10020"},
                    "2024-12-04": {"10020"},
                },
            )
            builder = _make_builder(root, manifest)
            window = _make_window(("10010", "10020"))

            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                with self.assertRaises(ValueError):
                    builder.build_day(
                        "2024-12-10",
                        minute_cache_dir=root,
                        pmax=Decimal("5000"),
                        range_minutes=15,
                        rvol_lookback_days=5,
                    )

    def test_suffix_untradable_forms_exact_disjoint_union_and_sets_rvol_none(
        self,
    ) -> None:
        # 退行検知: 当日Adj欠落への1.0補完・無言脱落・直和崩れ・untradable当日分足読込で赤になる
        # 直和検査関数の単体境界 (重複・欠落・余剰キー全て拒否)
        with self.assertRaises(ValueError):
            verify_new_codes_adj_partition(
                ("10010", "10020"),
                {"10010": Decimal("1"), "10020": Decimal("1")},
                ("10020",),
            )
        with self.assertRaises(ValueError):
            verify_new_codes_adj_partition(
                ("10010", "10020"),
                {"10010": Decimal("1")},
                (),
            )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020", "10030"),
                codes_roll2=("10010", "10030"),
                daily_absent={
                    d: {"10020"} for d in _TRADING_DAYS_ISO if d >= "2024-12-12"
                },
                master_absent={"2024-12-13": {"10020"}},
            )
            builder = _make_builder(root, manifest)
            window = _make_window(("10010", "10020", "10030"))
            loaded_pairs: list[tuple[str, str]] = []

            def spy_load_day(_cache: Path, code: str, day: date):
                loaded_pairs.append((code, day.isoformat()))
                return _make_bars(day)

            with patch(
                "daytrade_bot.evaluation_window.load_day", side_effect=spy_load_day
            ):
                out = builder.build_day(
                    "2024-12-12",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                )

            self.assertEqual(out.subuniverse.new_codes, ("10010", "10020", "10030"))
            self.assertEqual(set(out.adj_factors.keys()), {"10010", "10030"})
            self.assertEqual(out.untradable_adj_absent_codes, ("10020",))
            self.assertEqual(out.tradable_new_codes, ("10010", "10030"))
            self.assertNotIn("10020", out.adj_factors)
            self.assertIn("10020", out.rvol)
            self.assertIsNone(out.rvol["10020"])
            self.assertIsNotNone(out.rvol["10010"])
            # untradable 銘柄の分足は当日・過去日とも本モジュールでは読まない
            self.assertFalse(any(c == "10020" for c, _ in loaded_pairs))

    def test_raises_on_anomalous_adj_factor_absence_and_missing_today_daily_file(
        self,
    ) -> None:
        # 退行検知: 中間欠落・後続マスタ残存・当日ファイル欠落をuntradable扱い等で通す退行で赤になる
        # 欠陥は凍結sha照合後のパース結果へ注入し (ファイル書き換えでは
        # MAJOR-3のsha不一致が先に落ち対象ガードを検知できない)、
        # 下流分足は正常モック＋ガード固有メッセージで単独退行検知にする。
        def run_case(mutator=None, unlink_today=False,
                     pattern="anomalous AdjFactor absence",
                     evaluation_day="2024-12-12"):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = _build_synthetic_inventory(root, codes_roll1=("10010", "10020"))
                builder = _make_builder(root, manifest)
                if unlink_today:
                    (root / "data" / "raw" / "daily_all" / f"{evaluation_day}.json").unlink()
                ctx = _inject_parsed_json(mutator) if mutator else _inject_parsed_json(lambda p, d: None)
                with ctx, patch("daytrade_bot.evaluation_window.load_day",
                                side_effect=lambda _c, _code, day: _make_bars(day)):
                    with self.assertRaisesRegex(ValueError, pattern):
                        builder.build_day(
                            evaluation_day,
                            minute_cache_dir=root, pmax=Decimal("5000"),
                            range_minutes=15, rvol_lookback_days=2)
        # Case 1: 最終マスタ(12/13)・最終ロール(12/16)後の12/17のみ欠落し
        # 12/18に再出現する中間欠落。後続マスタが無いため、後日日足再出現
        # ガード単独で赤になる (MAJOR-T1)
        run_case(lambda path, data: [r for r in data if r["Code"] != "10020"]
                 if path.parent.name == "daily_all" and path.stem == "2024-12-17" else None,
                 evaluation_day="2024-12-17")
        # Case 2: 日足は以降全不在だが後続月次マスタ (12/13) に残存
        run_case(lambda path, data: [r for r in data if r["Code"] != "10020"]
                 if path.parent.name == "daily_all" and path.stem >= "2024-12-12" else None)
        # Case 3: 当日日足ファイル自体の欠落
        run_case(unlink_today=True, pattern="required JSON file is missing")

    def test_prev_day_zero_volume_is_excluded_without_error_while_invalid_values_fail(
        self,
    ) -> None:
        # 退行検知: d-1のVo=0を終値採用または例外化する退行、および不正C/Vo素通りで赤になる
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020", "10030"),
                daily_overrides={("2024-12-09", "10020"): {"Vo": 0, "C": 1015}},
            )
            builder = _make_builder(root, manifest)
            window = _make_window(("10010", "10020", "10030"))

            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                out = builder.build_day(
                    "2024-12-10",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                )

            self.assertNotIn("10020", out.prev_closes)
            self.assertEqual(set(out.prev_closes.keys()), {"10010", "10030"})
            self.assertEqual(out.subuniverse.new_codes, ("10010", "10030"))
            self.assertEqual(out.subuniverse.pmax_missing_close, ("10020",))

            # d-1 の C<=0 と Vo<0 はそれぞれ fail-closed (パース後注入で単独検知)
            for field, value, pattern in (
                    ("C", 0, r"\.C must be > 0"), ("Vo", -1, r"\.Vo must be >= 0")):
                def corrupt(path, data, field=field, value=value):
                    if path.parent.name == "daily_all" and path.stem == "2024-12-09":
                        data[0][field] = value
                with _inject_parsed_json(corrupt):
                    with self.assertRaisesRegex(ValueError, pattern):
                        builder.load_prev_closes_for_day("2024-12-10")

    def test_available_at_metadata_and_causal_audit_rejects_lookahead(self) -> None:
        # 退行検知: rvolに寄付き前時刻を付与したりavailable_at>decision_atを見逃す退行で赤になる
        # PREOPEN / POST_CLOSE への壁時計時刻捏造は拒否
        with self.assertRaises(ValueError):
            CausalTimestamp(date(2024, 12, 10), CausalStage.PREOPEN, time(8, 50))
        with self.assertRaises(ValueError):
            CausalTimestamp(date(2024, 12, 9), CausalStage.POST_CLOSE, time(15, 30))
        with self.assertRaises(ValueError):
            CausalTimestamp.intraday("2024-12-10", time(8, 59))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root, codes_roll1=("10010", "10020")
            )
            builder = _make_builder(root, manifest)
            window = _make_window(("10010", "10020"))

            # 10010 は 09:00 寄り -> t_end = 09:15
            # 10020 は寄付き遅延で 09:05 寄り -> t_end = 09:20
            def fake_load_day(_cache: Path, code: str, day: date):
                if day == date(2024, 12, 10) and code == "10020":
                    return _make_bars(day, start_time=time(9, 5), count=16)
                return _make_bars(day, start_time=time(9, 0), count=16)

            with patch(
                "daytrade_bot.evaluation_window.load_day", side_effect=fake_load_day
            ):
                out = builder.build_day(
                    "2024-12-10",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                )

            self.assertEqual(
                out.available_at["ranked"], CausalTimestamp.post_close("2024-12-02")
            )
            self.assertEqual(
                out.available_at["master"], CausalTimestamp.post_close("2024-12-02")
            )
            self.assertEqual(
                out.available_at["prev_closes"],
                CausalTimestamp.post_close("2024-12-09"),
            )
            self.assertEqual(
                out.available_at["adj_factors"], CausalTimestamp.preopen("2024-12-10")
            )
            self.assertEqual(
                out.rvol_available_at["10010"],
                CausalTimestamp.intraday("2024-12-10", time(9, 15)),
            )
            self.assertEqual(
                out.rvol_available_at["10020"],
                CausalTimestamp.intraday("2024-12-10", time(9, 20)),
            )
            # 群レベル rvol は最も遅い 09:20 に保守設定される
            self.assertEqual(
                out.available_at["rvol"],
                CausalTimestamp.intraday("2024-12-10", time(9, 20)),
            )

            self.assertEqual(
                out.available_at_for("subuniverse"),
                CausalTimestamp.post_close("2024-12-09"),
            )
            self.assertEqual(
                out.available_at_for("untradable_adj_absent_codes"),
                CausalTimestamp.preopen("2024-12-10"),
            )
            # 大引け後の壁時計をINTRADAYへ逆転変換しない
            with self.assertRaisesRegex(ValueError, "POST_CLOSE after 15:30"):
                CausalTimestamp.from_datetime(datetime(2024, 12, 10, 16, 0))
            # 退行検知 (MAJOR-T5): 15:30ちょうどを拒否、または直後を
            # INTRADAYへ通すオフバイワンで赤になる
            self.assertEqual(
                CausalTimestamp.from_datetime(datetime(2024, 12, 10, 15, 30)),
                CausalTimestamp.intraday("2024-12-10", time(15, 30)),
            )
            with self.assertRaisesRegex(ValueError, "POST_CLOSE after 15:30"):
                CausalTimestamp.from_datetime(
                    datetime(2024, 12, 10, 15, 30, 1)
                )

            # 寄付き前時点: 寄付き前専用監査は通過するが、既定監査は
            # RVOLを含む全入力を対象とするため拒否する
            t_pre = CausalTimestamp.preopen("2024-12-10")
            audit_preopen_inputs_availability(out, t_pre)
            # 退行検知 (MAJOR-T5): 寄付き前専用監査が空実装化し、
            # 前日大引け後時点で当日寄付き前解禁のAdjFactorを
            # 先読みできるようになると赤になる
            with self.assertRaisesRegex(
                ValueError, "causal lookahead violation for adj_factors"
            ):
                audit_preopen_inputs_availability(
                    out, CausalTimestamp.post_close("2024-12-09")
                )
            # 退行検知 (MINOR-3): 寄付き前監査の対象から1キーだけ
            # 落とす退行で赤になるよう、各キーを単独の違反にする
            for target in (
                "prev_closes",
                "master",
                "ranked",
                "subuniverse",
                "adj_factors",
                "untradable_adj_absent_codes",
            ):
                available = {
                    key: CausalTimestamp.post_close("2024-12-09")
                    for key in out.available_at
                }
                available[target] = CausalTimestamp.preopen("2024-12-10")
                with self.subTest(target=target):
                    with self.assertRaisesRegex(
                        ValueError,
                        f"causal lookahead violation for {target}",
                    ):
                        audit_preopen_inputs_availability(
                            replace(out, available_at=available),
                            CausalTimestamp.post_close("2024-12-09"),
                        )
            with self.assertRaisesRegex(ValueError, "rvol"):
                audit_day_inputs_availability(out, t_pre)
            with self.assertRaises(ValueError):
                audit_causal_availability(out.available_at, t_pre)
            with self.assertRaises(ValueError):
                audit_day_inputs_availability(
                    out, t_pre, include_rvol_for_code="10010"
                )

            # 09:16 時点: 10010 (09:15確定) は通過、寄付き遅延した 10020 (09:20確定) は先読み拒否
            t_0916 = datetime(2024, 12, 10, 9, 16)
            audit_day_inputs_availability(
                out, t_0916, include_rvol_for_code="10010"
            )
            with self.assertRaises(ValueError):
                audit_day_inputs_availability(
                    out, t_0916, include_rvol_for_code="10020"
                )

            # 09:20 時点: 10020 も通過
            audit_day_inputs_availability(
                out,
                datetime(2024, 12, 10, 9, 20),
                include_rvol_for_code="10020",
            )

    def test_ein1_gate_runs_once_on_init_and_official_output_seal_blocks_raw_dict(
        self,
    ) -> None:
        # 退行検知: EIN-1ゲート未実行/毎回再実行や非ビルダー製入力の素通りを許す退行で赤になる
        with self.assertRaises(ValueError):
            require_official_evaluation_inputs({"ranked_codes": ("10010",)})

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root, codes_roll1=("10010",))
            from daytrade_bot import ein2_evaluation_inputs as ein2_mod

            gate_calls = 0
            real_gate = ein2_mod.check_ein1_gate

            def counting_gate(r: Path, m: dict) -> dict:
                nonlocal gate_calls
                gate_calls += 1
                return real_gate(r, m)

            window = _make_window(("10010",))
            with (
                patch.object(ein2_mod, "check_ein1_gate", side_effect=counting_gate),
                patch(
                    "daytrade_bot.evaluation_window.load_day",
                    side_effect=lambda _c, _code, day: _make_bars(day),
                ),
            ):
                builder = _make_builder(root, manifest)
                out1 = builder.build_day(
                    "2024-12-10",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                )
                out2 = builder.build_day(
                    "2024-12-11",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                )

            self.assertEqual(gate_calls, 1)
            self.assertIs(require_official_evaluation_inputs(out1), out1)
            self.assertIs(require_official_evaluation_inputs(out2), out2)

            # ビルダー封印トークン無しの直接構築は拒否
            with self.assertRaises(ValueError):
                Ein2EvaluationDayInputs(
                    evaluation_day=out1.evaluation_day,
                    prev_trading_day=out1.prev_trading_day,
                    roll_date=out1.roll_date,
                    asof_date=out1.asof_date,
                    ranked_codes=out1.ranked_codes,
                    prev_closes=out1.prev_closes,
                    sector_map=out1.sector_map,
                    topix500=out1.topix500,
                    subuniverse=out1.subuniverse,
                    adj_factors=out1.adj_factors,
                    ex_rt=out1.ex_rt,
                    untradable_adj_absent_codes=out1.untradable_adj_absent_codes,
                    rvol=out1.rvol,
                    rvol_lookback_days=out1.rvol_lookback_days,
                    rvol_past_days=out1.rvol_past_days,
                    range_minutes=out1.range_minutes,
                    available_at=out1.available_at,
                    rvol_available_at=out1.rvol_available_at,
                    minute_dataset_digest=out1.minute_dataset_digest,
                    aux_dataset_digest=out1.aux_dataset_digest,
                    rolls_digest=out1.rolls_digest,
                )

            # 改ざんされた在庫では初期化ゲートが即拒否する
            (root / "config" / "blacklist.yaml").write_text(
                "codes: ['10010']\n", encoding="utf-8"
            )
            with self.assertRaises(ValueError):
                _make_builder(root, manifest)


    def test_carryover_codes_stay_in_slot_partition_and_master_maps(self) -> None:
        # 退行検知: 持ち越しがAdj直和から脱落する、またはロール跨ぎで
        # sector_map/topix500 からキー欠落すると赤になる (EIN-2 BLOCKER-1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020", "10030"),
                codes_roll2=("10010", "10020"),
            )
            builder = _make_builder(root, manifest)
            window = _make_window(("10010", "10020", "10030"))

            def fake_load_day(_cache: Path, _code: str, day: date):
                return _make_bars(day)

            with patch(
                "daytrade_bot.evaluation_window.load_day", side_effect=fake_load_day
            ):
                same_roll = builder.build_day(
                    "2024-12-10",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                    carryover_codes=("10010",),
                )
                cross_roll = builder.build_day(
                    "2024-12-16",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                    carryover_codes=("10030",),
                )

            self.assertEqual(same_roll.subuniverse.close_only, ("10010",))
            self.assertIn("10010", same_roll.adj_factors)
            self.assertEqual(
                set(same_roll.adj_factors)
                | set(same_roll.untradable_adj_absent_codes),
                set(same_roll.subuniverse.registered),
            )
            # RVOLは新規枠のみ
            self.assertEqual(set(same_roll.rvol), set(same_roll.subuniverse.new_codes))

            self.assertEqual(cross_roll.subuniverse.close_only, ("10030",))
            self.assertNotIn("10030", cross_roll.ranked_codes)
            self.assertIn("10030", cross_roll.adj_factors)
            self.assertIn("10030", cross_roll.sector_map)
            self.assertIn("10030", cross_roll.topix500)
            self.assertEqual(set(cross_roll.rvol), set(cross_roll.subuniverse.new_codes))

    def test_carryover_untradable_keeps_45_slots_and_stays_out_of_rvol(self) -> None:
        # 退行検知: 持ち越し自身が当日単調末尾不在になった際に、45枠上限時の
        # 46位誤繰り上げ、untradable の RVOL 新規分への絞り込み漏れ
        # (直和違反例外または持ち越しの rvol 混入) が入ると赤になる (MAJOR-T4)
        codes_46 = tuple(f"{1001 + i:04d}0" for i in range(46))
        carry = codes_46[0]
        with (
            tempfile.TemporaryDirectory() as tmp_full,
            tempfile.TemporaryDirectory() as tmp_absent,
        ):
            root_full = Path(tmp_full)
            manifest_full = _build_synthetic_inventory(
                root_full, codes_roll1=codes_46, codes_roll2=codes_46)
            root_absent = Path(tmp_absent)
            manifest_absent = _build_synthetic_inventory(
                root_absent,
                codes_roll1=codes_46,
                codes_roll2=tuple(c for c in codes_46 if c != carry),
                daily_absent={
                    d: {carry} for d in _TRADING_DAYS_ISO if d >= "2024-12-12"
                },
                master_absent={"2024-12-13": {carry}},
            )
            outs = []
            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                for root, manifest in ((root_full, manifest_full),
                                       (root_absent, manifest_absent)):
                    outs.append(_make_builder(root, manifest).build_day(
                        "2024-12-12",
                        minute_cache_dir=root,
                        pmax=Decimal("50000"),
                        range_minutes=15,
                        rvol_lookback_days=2,
                        carryover_codes=(carry,),
                    ))
            out_full, out_absent = outs
            # close_only 1枠 + new 44枠 = 45枠、46位 capped_out は当日行有無で不変
            self.assertEqual(out_full.subuniverse, out_absent.subuniverse)
            self.assertEqual(out_absent.subuniverse.close_only, (carry,))
            self.assertEqual(len(out_absent.subuniverse.new_codes), 44)
            self.assertEqual(len(out_absent.subuniverse.registered), 45)
            self.assertEqual(out_absent.subuniverse.capped_out, (codes_46[45],))
            self.assertEqual(out_absent.untradable_adj_absent_codes, (carry,))
            self.assertNotIn(carry, out_absent.adj_factors)
            self.assertNotIn(carry, out_absent.rvol)
            self.assertEqual(set(out_absent.rvol),
                             set(out_absent.subuniverse.new_codes))

    def test_pit_roll_and_available_at_for_reject_invalid_boundaries(self) -> None:
        # 退行検知: PitRoll の4文字・空・重複・datetime・asof>=roll_date 素通り、
        # available_at_for の rvol 以外での code 無言無視で赤になる (BLOCKER-2)
        good = PitRoll(date(2024, 12, 3), date(2024, 12, 2), ("10010",))
        self.assertEqual(select_pit_roll_for_day((good,), "2024-12-10"), good)
        for kwargs in (
            dict(roll_date=date(2024, 12, 3), asof=date(2024, 12, 2),
                 selected_codes=("7203",)),
            dict(roll_date=date(2024, 12, 3), asof=date(2024, 12, 2),
                 selected_codes=()),
            dict(roll_date=date(2024, 12, 3), asof=date(2024, 12, 2),
                 selected_codes=("10010", "10010")),
            dict(roll_date=datetime(2024, 12, 3), asof=date(2024, 12, 2),
                 selected_codes=("10010",)),
            dict(roll_date=date(2024, 12, 3), asof=date(2024, 12, 5),
                 selected_codes=("10010",)),
            dict(roll_date=date(2024, 12, 3), asof=date(2024, 12, 3),
                 selected_codes=("10010",)),
        ):
            with self.assertRaises(ValueError):
                PitRoll(**kwargs)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root, codes_roll1=("10010",),
                                                  codes_roll2=("10010",))
            builder = _make_builder(root, manifest)
            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                out = builder.build_day(
                    "2024-12-10",
                    minute_cache_dir=root,
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=2,
                )
            with self.assertRaisesRegex(ValueError, "5-character"):
                out.available_at_for("adj_factors", code="7203")
            # MINOR-T2: rvol 指定時も code の5文字検証を省略しない
            with self.assertRaisesRegex(ValueError, "5-character"):
                out.available_at_for("rvol", code="7203")
            with self.assertRaisesRegex(ValueError, "only valid for rvol"):
                out.available_at_for("adj_factors", code="10010")
            self.assertEqual(
                out.available_at_for("rvol", code="10010"),
                out.rvol_available_at["10010"],
            )

    def test_pmax_must_be_finite_positive_and_window_must_cover_untradable(self) -> None:
        # 退行検知: pmax の NaN/Infinity/0/負 素通りと、untradable 銘柄の
        # minute_window.codes 網羅漏れ見逃しで赤になる (MINOR-1)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root)
            builder = _make_builder(root, manifest)
            window = _make_window(("10010", "10020", "10030"))
            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                for bad in (Decimal("NaN"), Decimal("Infinity"),
                            Decimal("0"), Decimal("-100")):
                    with self.assertRaisesRegex(ValueError, "pmax"):
                        builder.build_day(
                            "2024-12-10",
                            minute_cache_dir=root,
                            pmax=bad,
                            range_minutes=15,
                            rvol_lookback_days=2,
                        )
            # untradable を含む銘柄を欠く部分窓は __init__ の union_codes
            # 全銘柄一致で拒否され、窓外銘柄の単体呼び出しも拒否される
            with self.assertRaisesRegex(ValueError, "union_codes"):
                Ein2EvaluationInputBuilder(
                    root, manifest, minute_window=_make_window(("10010",)))
            with self.assertRaisesRegex(ValueError, "minute_window.codes missing"):
                builder.compute_rvol_for_new_codes(
                    evaluation_day="2024-12-10",
                    new_codes=("10010", "99990"),
                    tradable_adj_factors={"10010": Decimal("1")},
                    untradable_adj_absent_codes=("99990",),
                    minute_cache_dir=root,
                    range_minutes=15,
                    lookback_days=2,
                )


    def test_no_trade_null_ohl_is_excluded_and_ohlc_inconsistency_fails(self) -> None:
        # 退行検知: Vo=0かつO/H/L nullの例外化、またはL<=O,C<=H違反・半端欠損の素通りで赤になる
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020"),
                daily_overrides={
                    ("2024-12-09", "10020"): {
                        "Vo": 0, "O": None, "H": None, "L": None, "C": 1015
                    }
                },
            )
            builder = _make_builder(root, manifest)
            _prev, closes = builder.load_prev_closes_for_day("2024-12-10")
            self.assertEqual(set(closes), {"10010"})
            # 退行検知 (MAJOR-T2): require_ohlc=True 経路だけが
            # 約定なし全null行を例外化する退行で赤になる
            bars = builder.load_daily_bars_up_to(
                "2024-12-09",
                evaluation_day="2024-12-10",
                require_ohlc=True,
            )
            self.assertEqual(set(bars), {"10010"})
            # Cもnullの約定なし行は、凍結ファイル書き換え(MAJOR-3で拒否)でなく
            # パース後注入でローダ単体境界として確認する
            from daytrade_bot import ein2_evaluation_inputs as ein2_mod
            orig_loader = ein2_mod._load_json_strict
            def null_close_loader(path, raw=None):
                data = orig_loader(path, raw=raw)
                if path.stem == "2024-12-09" and isinstance(data, list):
                    for row in data:
                        if row.get("Code") == "10020":
                            row["C"] = None
                return data
            with patch.object(ein2_mod, "_load_json_strict", side_effect=null_close_loader):
                _prev, closes = builder.load_prev_closes_for_day("2024-12-10")
                bars = builder.load_daily_bars_up_to(
                    "2024-12-09",
                    evaluation_day="2024-12-10",
                    require_ohlc=True,
                )
            self.assertEqual(set(closes), {"10010"})
            self.assertEqual(set(bars), {"10010"})

            # 退行検知 (MAJOR-T2): Vo未確認の全null免除や
            # ``if vo == 0: continue`` への退行で、出来高正の全null行・
            # 約定なし日の非正終値を素通りさせると赤になる
            for fields, pattern in (
                (
                    {"Vo": 50000, "O": None, "H": None, "L": None, "C": None},
                    r"\.C must be a finite number",
                ),
                (
                    {"Vo": 0, "O": None, "H": None, "L": None, "C": 0},
                    r"\.C must be > 0",
                ),
            ):
                def mutate(path, data, fields=fields):
                    if path.stem == "2024-12-09" and isinstance(data, list):
                        for row in data:
                            if row.get("Code") == "10020":
                                row.update(fields)

                with self.subTest(fields=fields):
                    with _inject_parsed_json(mutate):
                        with self.assertRaisesRegex(ValueError, pattern):
                            builder.load_daily_bars_up_to(
                                "2024-12-09",
                                evaluation_day="2024-12-10",
                                require_ohlc=True,
                            )

        # 退行検知 (MAJOR-T2): 4不等号を1件ずつ単独違反させる。
        # 複合違反1行だと、どの不等号を削除しても緑のままになる
        for override, pattern in (
            ({"O": 980, "H": 1020, "L": 990, "C": 1005}, "OHLC inconsistency"),
            ({"O": 1030, "H": 1020, "L": 990, "C": 1005}, "OHLC inconsistency"),
            ({"O": 1000, "H": 1020, "L": 990, "C": 980}, "OHLC inconsistency"),
            ({"O": 1000, "H": 1020, "L": 990, "C": 1030}, "OHLC inconsistency"),
            ({"H": None, "L": None}, "partial OHLC"),
        ):
            with tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                manifest = _build_synthetic_inventory(
                    root,
                    codes_roll1=("10010", "10020"),
                    daily_overrides={("2024-12-09", "10020"): override},
                )
                builder = _make_builder(root, manifest)
                with self.assertRaisesRegex(ValueError, pattern):
                    builder.load_daily_bars_up_to(
                        "2024-12-09",
                        evaluation_day="2024-12-10",
                        require_ohlc=True,
                    )

    def test_suffix_transition_requires_exact_prev_day_and_valid_prev_close(self) -> None:
        # 退行検知: d-1でない過去日やVo=0前日を単調末尾不在の遷移日と誤判定する退行で赤になる
        absent = {d: {"10020"} for d in _TRADING_DAYS_ISO if d >= "2024-12-12"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020"),
                codes_roll2=("10010",),
                daily_absent=absent,
                master_absent={"2024-12-13": {"10020"}},
            )
            builder = _make_builder(root, manifest)
            with self.assertRaisesRegex(ValueError, "exact previous trading day"):
                builder.resolve_new_code_adj_factors(
                    evaluation_day="2024-12-13",
                    prev_trading_day="2024-12-11",
                    new_codes=("10010", "10020"),
                )

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020"),
                codes_roll2=("10010",),
                daily_absent=absent,
                master_absent={"2024-12-13": {"10020"}},
                daily_overrides={("2024-12-11", "10020"): {"Vo": 0}},
            )
            builder = _make_builder(root, manifest)
            with self.assertRaisesRegex(ValueError, "anomalous AdjFactor absence"):
                builder.resolve_new_code_adj_factors(
                    evaluation_day="2024-12-12",
                    prev_trading_day="2024-12-11",
                    new_codes=("10010", "10020"),
                )

    def test_frozen_manifest_is_single_source_for_aux_loads(self) -> None:
        # 退行検知: 初期化後のファイル書き換えや未凍結ファイル追加が
        # 凍結digest付き入力へ混入する退行で赤になる (MAJOR-3)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root, codes_roll1=("10010",))
            builder = _make_builder(root, manifest)
            # 未凍結マスタをディスクへ追加しても情報源にならない
            _write_json(root / "data" / "raw" / "master_2024-12-09.json",
                        [{"Date": "2024-12-09", "Code": "10010",
                          "S33": "3050", "ScaleCat": "-"}])
            with self.assertRaisesRegex(ValueError, "not in frozen aux manifest"):
                builder.load_asof_master_maps(
                    "2024-12-09", evaluation_day="2024-12-10",
                    selected_codes=("10010",))
            # 初期化後の日足書き換えは sha256 不一致で即時拒否
            p09 = root / "data" / "raw" / "daily_all" / "2024-12-09.json"
            rows = json.loads(p09.read_text(encoding="utf-8"))
            rows[0]["C"] = 9999
            _write_json(p09, rows)
            with self.assertRaisesRegex(ValueError, "sha256 mismatch"):
                builder.load_prev_closes_for_day("2024-12-10")

    def test_explicit_past_days_must_be_contiguous_lookback(self) -> None:
        # 退行検知: explicit_past_days で直前営業日を飛ばし L+1 日前を
        # 補充できる退行で赤になる (MAJOR-2後半。下流分足は正常モック済み)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root, codes_roll1=("10010",))
            builder = _make_builder(root, manifest)
            with patch("daytrade_bot.evaluation_window.load_day",
                       side_effect=lambda _c, _code, day: _make_bars(day)):
                for bad_past_days in (
                    ("2024-12-09", "2024-12-11"),  # 要素間に欠落 (12/10飛ばし)
                    ("2024-12-09", "2024-12-10"),  # 連続だが直前営業日d-1を外す
                ):
                    with self.assertRaisesRegex(ValueError, "contiguous"):
                        builder.compute_rvol_for_new_codes(
                            evaluation_day="2024-12-12",
                            new_codes=("10010",),
                            tradable_adj_factors={"10010": Decimal("1")},
                            untradable_adj_absent_codes=(),
                            minute_cache_dir=root,
                            range_minutes=15,
                            lookback_days=2,
                            explicit_past_days=bad_past_days,
                        )
                # 直近連続2営業日の明示指定は通る
                rvol, _at, past = builder.compute_rvol_for_new_codes(
                    evaluation_day="2024-12-12",
                    new_codes=("10010",),
                    tradable_adj_factors={"10010": Decimal("1")},
                    untradable_adj_absent_codes=(),
                    minute_cache_dir=root,
                    range_minutes=15,
                    lookback_days=2,
                    explicit_past_days=("2024-12-10", "2024-12-11"),
                )
            self.assertEqual([d.isoformat() for d in past],
                             ["2024-12-10", "2024-12-11"])
            self.assertIsNotNone(rvol["10010"])



class TestEin2Major2WindowBindingAndWarmup(unittest.TestCase):
    def test_window_head_legitimate_none_and_partition_day1_full_warmup(self) -> None:
        """退行防止 (MAJOR-2 / 確定仕様(e) / Point 6):
        1. 全体窓先頭 L 営業日未満 (2024-12-03: 窓内過去日 12/02 の1日のみ < L=3) では、
           既定 require_full_rvol_warmup=False で正当に rvol[code] is None かつ
           rvol_past_days == () となり、require_full_rvol_warmup=True では ValueError となること。
        2. 同一ビルダーのまま次区画・次ロール初日 (2024-12-16 = roll2 初日 / Locked OOS 初日相当)
           を require_full_rvol_warmup=True でビルドした際、直前区画末尾の連続 L=3 営業日
           (12/11, 12/12, 12/13) を因果参照してウォームアップ欠損 0 日で非 None の RVOL が
           算出され、両区画の minute_dataset_digest が単一値で完全一致すること。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codes = ("10010", "10020", "10030")
            manifest = _build_synthetic_inventory(root, codes_roll1=codes)
            full_window = _make_window(codes, days=_TRADING_DAYS)
            builder = Ein2EvaluationInputBuilder(
                root, manifest, minute_window=full_window
            )

            def fake_load_day(window, cache_dir, code, day):
                d = day if isinstance(day, date) else date.fromisoformat(day)
                vol = 300 if d == date(2024, 12, 16) else 100
                return _make_bars(d, count=16, volume_per_bar=vol)

            with patch(
                "daytrade_bot.ein2_evaluation_inputs.load_evaluation_day",
                side_effect=fake_load_day,
            ):
                # (1) 全体窓先頭 L 日未満: 既定 False は正当な None、True は即時例外
                head_out = builder.build_day(
                    "2024-12-03",
                    minute_cache_dir=root / "minute_cache",
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                )
                self.assertEqual(head_out.rvol_past_days, ())
                for c in codes:
                    self.assertIsNone(head_out.rvol[c])

                with self.assertRaisesRegex(ValueError, "RVOL warmup shortfall"):
                    builder.build_day(
                        "2024-12-03",
                        minute_cache_dir=root / "minute_cache",
                        pmax=Decimal("5000"),
                        range_minutes=15,
                        rvol_lookback_days=3,
                        require_full_rvol_warmup=True,
                    )

                # (2) 区画境界初日 (2024-12-16): 直前区画末尾 12/11..12/13 を参照し欠損0日
                oos_day1_out = builder.build_day(
                    "2024-12-16",
                    minute_cache_dir=root / "minute_cache",
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                    require_full_rvol_warmup=True,
                )
                self.assertEqual(
                    oos_day1_out.rvol_past_days,
                    (date(2024, 12, 11), date(2024, 12, 12), date(2024, 12, 13)),
                )
                for c in codes:
                    self.assertEqual(oos_day1_out.rvol[c], Decimal("3"))
                self.assertEqual(
                    head_out.minute_dataset_digest,
                    oos_day1_out.minute_dataset_digest,
                )

    def test_rejects_partition_sliced_evaluation_window_isolated(self) -> None:
        """退行防止 (MAJOR-2 前半 / Point 1 & 6 / MAJOR-6 単独注入):
        銘柄集合・pair_count・start/end・営業日連続性を全て正常に保ったまま、
        日付範囲のみを次区画 (Locked OOS: 12/16..12/18) または前区画 (IS: 12/02..12/13)
        に切り出したスライス窓を注入する。__init__ および単発ラッパーの双方が
        PiT ロール網羅違反の ValueError で即拒否し、無言 RVOL None を許さないこと。
        併せて build_day / compute_rvol_for_new_codes に minute_window 引数が存在しないことを固定する。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codes = ("10010", "10020", "10030")
            manifest = _build_synthetic_inventory(root, codes_roll1=codes)

            # 単独欠陥1: 後半区画のみの連続営業日スライス窓 (roll1=2024-12-03 を網羅しない)
            oos_slice_window = _make_window(
                codes,
                days=(date(2024, 12, 16), date(2024, 12, 17), date(2024, 12, 18)),
            )
            with self.assertRaisesRegex(
                ValueError, "does not cover PiT roll 2024-12-03"
            ):
                Ein2EvaluationInputBuilder(
                    root, manifest, minute_window=oos_slice_window
                )

            with self.assertRaisesRegex(
                ValueError, "does not cover PiT roll 2024-12-03"
            ):
                build_evaluation_day_inputs(
                    root,
                    manifest,
                    "2024-12-16",
                    minute_window=oos_slice_window,
                    minute_cache_dir=root / "minute_cache",
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                )

            # 単独欠陥2: 前半区画のみの連続営業日スライス窓 (roll2=2024-12-16 を網羅しない)
            is_days = tuple(d for d in _TRADING_DAYS if d <= date(2024, 12, 13))
            is_slice_window = _make_window(codes, days=is_days)
            with self.assertRaisesRegex(
                ValueError, "does not cover PiT roll 2024-12-16"
            ):
                Ein2EvaluationInputBuilder(
                    root, manifest, minute_window=is_slice_window
                )

            # メソッド引数から minute_window が除去されていること
            valid_builder = Ein2EvaluationInputBuilder(
                root, manifest, minute_window=_make_window(codes)
            )
            with self.assertRaises(TypeError):
                valid_builder.build_day(  # type: ignore[call-arg]
                    "2024-12-16",
                    minute_window=_make_window(codes),
                    minute_cache_dir=root / "minute_cache",
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                )
            # MINOR-T3: docstring 宣言どおり compute_rvol_for_new_codes にも
            # minute_window 引数が無いこと (区画窓の後付け注入経路の復活防止)
            with self.assertRaises(TypeError):
                valid_builder.compute_rvol_for_new_codes(  # type: ignore[call-arg]
                    evaluation_day="2024-12-16",
                    new_codes=("10010",),
                    tradable_adj_factors={"10010": Decimal("1")},
                    untradable_adj_absent_codes=(),
                    minute_window=_make_window(codes),
                    minute_cache_dir=root / "minute_cache",
                    range_minutes=15,
                    lookback_days=3,
                )

    def test_rvol_warmup_exact_lookback_boundary_and_new_roll_code(self) -> None:
        """退行防止 (MAJOR-T3):
        1. ウォームアップ完了境界の対 — 窓内過去日が L-1 日 (12/04: 12/02,12/03 < L=3)
           は require_full_rvol_warmup=True で拒否、ちょうど L 日
           (12/05: 12/02..12/04 == L=3) は算出成功すること。
           `<` が `<=` にオフバイワン退行すると後者が赤になる。
        2. ロール入替で新規採用された銘柄 (roll2 - roll1) も、全体窓の
           直前区画末尾を参照して区画初日にウォームアップ欠損0日で算出できること。
        """
        def fake_load_day(window, cache_dir, code, day):
            d = day if isinstance(day, date) else date.fromisoformat(day)
            vol = 300 if d == date(2024, 12, 16) else 100
            return _make_bars(d, count=16, volume_per_bar=vol)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codes = ("10010", "10020", "10030")
            manifest = _build_synthetic_inventory(root, codes_roll1=codes)
            builder = Ein2EvaluationInputBuilder(
                root, manifest, minute_window=_make_window(codes)
            )
            with patch(
                "daytrade_bot.ein2_evaluation_inputs.load_evaluation_day",
                side_effect=fake_load_day,
            ):
                with self.assertRaisesRegex(ValueError, "RVOL warmup shortfall"):
                    builder.build_day(
                        "2024-12-04",
                        minute_cache_dir=root / "minute_cache",
                        pmax=Decimal("5000"),
                        range_minutes=15,
                        rvol_lookback_days=3,
                        require_full_rvol_warmup=True,
                    )
                exact_out = builder.build_day(
                    "2024-12-05",
                    minute_cache_dir=root / "minute_cache",
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                    require_full_rvol_warmup=True,
                )
                self.assertEqual(
                    exact_out.rvol_past_days,
                    (date(2024, 12, 2), date(2024, 12, 3), date(2024, 12, 4)),
                )
                for c in codes:
                    self.assertEqual(exact_out.rvol[c], Decimal("1"))
                # 退行検知 (MINOR-1): 既定False経路だけ不足判定が
                # `<`から`<=`へ退行し、ちょうどL日で無言Noneになると赤になる
                exact_default_out = builder.build_day(
                    "2024-12-05",
                    minute_cache_dir=root / "minute_cache",
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                )
                self.assertEqual(
                    exact_default_out.rvol_past_days,
                    (date(2024, 12, 2), date(2024, 12, 3), date(2024, 12, 4)),
                )
                for c in codes:
                    self.assertEqual(exact_default_out.rvol[c], Decimal("1"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020"),
                codes_roll2=("10020", "10030"),
            )
            builder = Ein2EvaluationInputBuilder(
                root,
                manifest,
                minute_window=_make_window(("10010", "10020", "10030")),
            )
            with patch(
                "daytrade_bot.ein2_evaluation_inputs.load_evaluation_day",
                side_effect=fake_load_day,
            ):
                out = builder.build_day(
                    "2024-12-16",
                    minute_cache_dir=root / "minute_cache",
                    pmax=Decimal("5000"),
                    range_minutes=15,
                    rvol_lookback_days=3,
                    require_full_rvol_warmup=True,
                )
                self.assertEqual(
                    out.rvol_past_days,
                    (date(2024, 12, 11), date(2024, 12, 12), date(2024, 12, 13)),
                )
                self.assertEqual(out.rvol["10030"], Decimal("3"))

    def test_rejects_window_identity_and_field_tampering_individually(self) -> None:
        """退行防止 (Point 4 / MAJOR-6 単独注入):
        正規の全体 EvaluationWindow から1フィールドずつ単独で不整合を注入し、
        部分銘柄窓・余剰銘柄窓・start/end不一致・pair_count不一致・zero_bar_days範囲外・
        空ruling_reference・不正digest・ミュータブルlist混入がそれぞれ該当ガード単体で
        ValueError になることを検証する。
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            codes = ("10010", "10020", "10030")
            manifest = _build_synthetic_inventory(root, codes_roll1=codes)
            base = _make_window(codes, days=_TRADING_DAYS)
            n_days = len(_TRADING_DAYS)

            cases: tuple[tuple[str, EvaluationWindow, str], ...] = (
                (
                    "subset_codes",
                    replace(
                        base,
                        codes=("10010", "10020"),
                        pair_count=2 * n_days,
                    ),
                    "union_codes",
                ),
                (
                    "extra_codes",
                    replace(
                        base,
                        codes=("10010", "10020", "10030", "99990"),
                        pair_count=4 * n_days,
                    ),
                    "union_codes",
                ),
                (
                    "start_mismatch",
                    replace(base, start=_TRADING_DAYS[1]),
                    "start/end must match",
                ),
                (
                    "end_mismatch",
                    replace(base, end=_TRADING_DAYS[-2]),
                    "start/end must match",
                ),
                (
                    "pair_count_mismatch",
                    replace(base, pair_count=base.pair_count - 1),
                    "pair_count",
                ),
                (
                    "pair_count_bool",
                    replace(base, pair_count=True),  # type: ignore[arg-type]
                    "pair_count",
                ),
                (
                    "zero_bar_days_negative",
                    replace(base, zero_bar_days=-1),
                    "zero_bar_days",
                ),
                (
                    "zero_bar_days_exceeds_pair_count",
                    replace(base, zero_bar_days=base.pair_count + 1),
                    "zero_bar_days",
                ),
                (
                    "empty_ruling_reference",
                    replace(base, ruling_reference="   "),
                    "ruling_reference",
                ),
                (
                    "invalid_dataset_digest",
                    replace(base, dataset_digest="z" * 64),
                    "dataset_digest",
                ),
                (
                    "mutable_list_codes",
                    replace(base, codes=list(codes)),  # type: ignore[arg-type]
                    "minute_window.codes must be a tuple",
                ),
                (
                    "mutable_list_days",
                    replace(base, days=list(_TRADING_DAYS)),  # type: ignore[arg-type]
                    "minute_window.days must be a tuple",
                ),
                # MAJOR-T3: 中間営業日だけ歯抜け (start/end・ロール網羅・
                # pair_count は正常) — 連続性ガード退行で区画初日の RVOL が
                # 12/13 を飛ばしても緑になる退行を単独検知する
                (
                    "missing_middle_trading_day",
                    replace(
                        base,
                        days=tuple(
                            d for d in _TRADING_DAYS if d != date(2024, 12, 13)
                        ),
                        pair_count=3 * (n_days - 1),
                    ),
                    "does not match contiguous calendar trading days",
                ),
                # MAJOR-T3: 休場日混入 (昇順・pair_count 連動済み)
                (
                    "holiday_in_days",
                    replace(
                        base,
                        days=tuple(sorted(_TRADING_DAYS + (date(2024, 12, 14),))),
                        pair_count=3 * (n_days + 1),
                    ),
                    "non-trading day 2024-12-14",
                ),
                # MAJOR-T3: 重複銘柄 (pair_count 連動済み)
                (
                    "duplicate_codes",
                    replace(
                        base,
                        codes=("10010", "10010", "10020", "10030"),
                        pair_count=4 * n_days,
                    ),
                    "duplicate codes",
                ),
                # MINOR-T3: bool は int のサブクラス — zero_bar_days=True を弾く
                (
                    "zero_bar_days_bool",
                    replace(base, zero_bar_days=True),  # type: ignore[arg-type]
                    "zero_bar_days",
                ),
            )
            for label, bad_window, expected_pattern in cases:
                with self.subTest(case=label):
                    with self.assertRaisesRegex(ValueError, expected_pattern):
                        Ein2EvaluationInputBuilder(
                            root, manifest, minute_window=bad_window
                        )

class TestEin2CodeReviewMinors(unittest.TestCase):
    def test_adj_projection_cache_hits_for_union_subset_extras(self) -> None:
        # 退行検知: キャッシュ条件が `not extras` に戻ると通常経路
        # (extra_codes が union の部分集合) で日足JSONを毎回再読込し赤になる
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root)
            builder = _make_builder(root, manifest)
            day = date(2024, 12, 10)
            with patch.object(
                builder, "_load_frozen_json", wraps=builder._load_frozen_json
            ) as loader:
                first = builder._project_daily_adj_factor_map(
                    day, extra_codes=("10010",)
                )
                second = builder._project_daily_adj_factor_map(
                    day, extra_codes=("10010", "10020")
                )
                self.assertEqual(loader.call_count, 1)
                self.assertEqual(first, second)
                # 返却辞書の変更がキャッシュへ波及しない
                second["10010"] = Decimal("9")
                third = builder._project_daily_adj_factor_map(day)
                self.assertEqual(third, first)
                self.assertEqual(loader.call_count, 1)
                # union 外の追加銘柄がある射影は範囲が違うためキャッシュしない
                builder._project_daily_adj_factor_map(
                    day, extra_codes=("20010",)
                )
                builder._project_daily_adj_factor_map(
                    day, extra_codes=("20010",)
                )
                self.assertEqual(loader.call_count, 3)

    def test_subuniverse_available_at_never_precedes_ranked(self) -> None:
        # 退行検知: 非営業日asofを許すと prev_day < asof < d で subuniverse の
        # available_at が親入力 ranked より過去になりうる。2026-12-15裁定で
        # asofは営業日に限るため、非営業日asofの拒否と、有効在庫での
        # subuniverse >= ranked (asof=直前営業日で一致、ロール後半は直前
        # 営業日) の両方で因果単調性を固定する
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(root)
            builder = _make_builder(root, manifest)
            # 非営業日 2024-12-15 のasofは _load_pit_universe 単体で拒否
            # (EIN-1ゲート先落ちに隠れないようパース後注入で単独検知)
            def non_trading_asof(path, data):
                if path.name == "pit_universe.json":
                    data["rolls"][1]["asof"] = "2024-12-15"
            with _inject_parsed_json(non_trading_asof):
                with self.assertRaisesRegex(
                        ValueError, "roll asof must be a trading day"):
                    builder._load_pit_universe()
            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                # ロール初日: asof 12/13 = 直前営業日なので ranked と一致
                roll_day = builder.build_day(
                    "2024-12-16", minute_cache_dir=root,
                    pmax=Decimal("5000"), range_minutes=15,
                    rvol_lookback_days=2)
                # ロール後半: 直前営業日 12/17 が asof 12/13 より遅い
                later = builder.build_day(
                    "2024-12-18", minute_cache_dir=root,
                    pmax=Decimal("5000"), range_minutes=15,
                    rvol_lookback_days=2)
            self.assertEqual(
                roll_day.available_at["ranked"],
                CausalTimestamp.post_close("2024-12-13"))
            self.assertEqual(
                roll_day.available_at["subuniverse"],
                CausalTimestamp.post_close("2024-12-13"))
            self.assertEqual(
                later.available_at["ranked"],
                CausalTimestamp.post_close("2024-12-13"))
            self.assertEqual(
                later.available_at["subuniverse"],
                CausalTimestamp.post_close("2024-12-17"))
            for out in (roll_day, later):
                self.assertGreaterEqual(
                    out.available_at["subuniverse"], out.available_at["ranked"])

    def test_cross_roll_carryover_master_fallback_and_anomalies(self) -> None:
        # 退行検知 (MINOR-4、2026-12-15裁定): ロール跨ぎ持ち越しが新asof
        # マスタに無い単調末尾不在の遷移日で日ごと止まる／旧マスタ値や出所が
        # 残らない、当日行実在の異常・旧マスタ不在・非持ち越し不在・後日
        # 再出現まで旧値で黙って通す、のいずれかが入ると赤になる
        kwargs = dict(pmax=Decimal("5000"), range_minutes=15,
                      rvol_lookback_days=2)
        # 正当系: 10030 は roll2 ranked 外・12/13マスタ不在・12/16以降
        # 日足単調末尾不在。旧マスタ 12/02 の値 (注入で当月と区別) で
        # close_only のまま通り、untradable に入り出所が残る
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020", "10030"),
                codes_roll2=("10010", "10020"),
                daily_absent={
                    d: {"10030"} for d in _TRADING_DAYS_ISO if d >= "2024-12-16"
                },
                master_absent={"2024-12-13": {"10030"}},
            )
            builder = _make_builder(root, manifest)
            def distinct_old_master(path, data):
                if path.stem == "master_2024-12-02":
                    for row in data:
                        if row["Code"] == "10030":
                            row["S33"] = "7050"
                            row["ScaleCat"] = "TOPIX Core30"
            with _inject_parsed_json(distinct_old_master), patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                out = builder.build_day(
                    "2024-12-16", minute_cache_dir=root,
                    carryover_codes=("10030",), **kwargs)
            self.assertEqual(out.subuniverse.close_only, ("10030",))
            self.assertNotIn("10030", out.ranked_codes)
            self.assertEqual(out.untradable_adj_absent_codes, ("10030",))
            self.assertNotIn("10030", out.adj_factors)
            self.assertNotIn("10030", out.rvol)
            self.assertEqual(out.sector_map["10030"], "7050")
            self.assertTrue(out.topix500["10030"])
            self.assertEqual(
                dict(out.carryover_master_fallback_asof),
                {"10030": date(2024, 12, 2)})
        # 異常系1: 当日行が実在するのに当月マスタ不在は旧値で通さない
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020", "10030"),
                codes_roll2=("10010", "10020"),
                master_absent={"2024-12-13": {"10030"}},
            )
            builder = _make_builder(root, manifest)
            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                with self.assertRaisesRegex(
                        ValueError, "anomalous master absence for carryover"):
                    builder.build_day(
                        "2024-12-16", minute_cache_dir=root,
                        carryover_codes=("10030",), **kwargs)
                # 異常系2: 当日だけ欠落して後日再出現する非単調欠落は
                # EIN-1確定規則どおり直和解決で止める (パース後注入。
                # Adj射影キャッシュに隠れないよう新規ビルダーで見る)
                builder = _make_builder(root, manifest)
                def drop_one_day(path, data):
                    if path.parent.name == "daily_all" and path.stem == "2024-12-16":
                        return [r for r in data if r["Code"] != "10030"]
                with _inject_parsed_json(drop_one_day):
                    with self.assertRaisesRegex(
                            ValueError, "anomalous AdjFactor absence"):
                        builder.build_day(
                            "2024-12-16", minute_cache_dir=root,
                            carryover_codes=("10030",), **kwargs)
                # 異常系3: 非持ち越し (新規枠母集団) の当月マスタ不在は
                # 旧マスタにあっても全体停止する
                def drop_ranked(path, data):
                    if path.stem == "master_2024-12-13":
                        return [r for r in data if r["Code"] != "10020"]
                with _inject_parsed_json(drop_ranked):
                    with self.assertRaisesRegex(
                            ValueError, "selected codes missing"):
                        builder.build_day(
                            "2024-12-16", minute_cache_dir=root, **kwargs)
        # 異常系4: 旧マスタのどこにも無ければ、未来マスタ (12/13) に
        # あっても参照せず止める
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            manifest = _build_synthetic_inventory(
                root,
                codes_roll1=("10010", "10020"),
                codes_roll2=("10010", "10020", "10030"),
                master_absent={"2024-12-02": {"10030"}},
            )
            builder = _make_builder(root, manifest)
            with patch(
                "daytrade_bot.evaluation_window.load_day",
                side_effect=lambda _c, _code, day: _make_bars(day),
            ):
                with self.assertRaisesRegex(
                        ValueError, "every prior frozen master"):
                    builder.build_day(
                        "2024-12-10", minute_cache_dir=root,
                        carryover_codes=("10030",), **kwargs)

    def test_validate_strict_past_days_rejects_bad_lookback(self) -> None:
        # 退行検知: lookback_days の型・正値検証を外すと True==1 / 0 / 1.0 が
        # 長さ一致で素通りし赤になる
        cases = (
            (("2024-12-09",), True),
            ((), 0),
            ((), -1),
            (("2024-12-09",), 1.0),
            (("2024-12-09",), "1"),
        )
        for past, bad in cases:
            with self.subTest(lookback_days=bad):
                with self.assertRaisesRegex(ValueError, "positive int"):
                    validate_strict_past_days(
                        "2024-12-10", past, lookback_days=bad  # type: ignore[arg-type]
                    )
        self.assertEqual(
            validate_strict_past_days(
                "2024-12-10", ("2024-12-09",), lookback_days=1
            ),
            (date(2024, 12, 9),),
        )


if __name__ == "__main__":
    unittest.main()
