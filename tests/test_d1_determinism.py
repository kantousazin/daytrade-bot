"""D-1: 順序決定性・NaN/±inf 隔離・m:1 結合ガードのテスト。

各テストには「どの退行で赤になるか」を1行で明記する (2026-11-11 ルール)。
"""
from __future__ import annotations

import gzip
import json
import random
import sys
import tempfile
import unittest
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot.data_pipeline import select_universe  # noqa: E402
from daytrade_bot.join_guard import index_unique, join_m1  # noqa: E402
from daytrade_bot.minute_pipeline import (  # noqa: E402
    SchemaError, convert_row, load_day, record_to_bar, write_day,
)
from daytrade_bot.replay import (  # noqa: E402
    DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
    run_historical_replay,
)
from daytrade_bot.strategy_orb import MinuteBar  # noqa: E402

JST = ZoneInfo("Asia/Tokyo")
DAY = date(2026, 12, 1)


def api_row(hhmm: str, o="1000", h="1010", l="990", c="1000", vo=100):
    return {"Code": "72030", "Date": "2026-12-01", "Time": hhmm,
            "O": o, "H": h, "L": l, "C": c, "Vo": vo, "Va": 100000}


def bar(day: date, hh: int, mm: int, o, h, l, c, v: int = 100) -> MinuteBar:
    return MinuteBar(ts=datetime.combine(day, time(hh, mm), tzinfo=JST),
                     open=Decimal(str(o)), high=Decimal(str(h)),
                     low=Decimal(str(l)), close=Decimal(str(c)), volume=v)


def range_bars(day: date) -> list[MinuteBar]:
    base = datetime.combine(day, time(9, 0), tzinfo=JST)
    return [MinuteBar(ts=base + timedelta(minutes=i), open=Decimal("1000"),
                      high=Decimal("1010"), low=Decimal("990"),
                      close=Decimal("1000"), volume=100) for i in range(15)]


def code_bars(day: date) -> list[MinuteBar]:
    return range_bars(day) + [
        bar(day, 9, 15, 1015, 1025, 1012, 1020, 200),
        bar(day, 9, 16, 1030, 1035, 1028, 1032),
        bar(day, 15, 20, 1040, 1042, 1038, 1040),
    ]


def run_replay(bars_by_code):
    day = DayInput(trading_date=DAY, bars_by_code=bars_by_code,
                   prev_closes={c: Decimal("1000") for c in bars_by_code})
    return run_historical_replay(
        [day],
        math_cfg=G1MathConfig(capital_c2=Decimal("1000000"), loss_streak_k=6),
        locked=LockedSizingParams(r_trade=Decimal("2500"),
                                  alpha_stop_p75=Decimal("0.02"),
                                  p_max=Decimal("1250")),
        engine_cfg=EngineConfig(volume_participation_rate=None))


def result_key(res):
    return (res.trades, res.events, dict(res.rejected_counts),
            res.subuniverse_shortage_days, res.eod_leak_days,
            res.ambiguous_ratio, res.net_profit, res.profit_factor,
            res.max_drawdown)


class TestNanInfIsolation(unittest.TestCase):
    def test_convert_row_rejects_nan_and_inf(self):
        # 退行: API 行の NaN/Infinity が Decimal('NaN') バーとして素通りすると赤
        with self.assertRaises(SchemaError):
            convert_row(api_row("09:00", o="NaN"))
        with self.assertRaises(SchemaError):
            convert_row(api_row("09:00", h="Infinity"))

    def test_record_to_bar_rejects_nan_and_inf(self):
        # 退行: キャッシュ読込経路 (record_to_bar) が無検証になり NaN バーが下流へ流れると赤
        rec = convert_row(api_row("09:00"))
        for field_name, bad in (("open", "NaN"), ("close", "-Infinity"),
                                ("volume", "NaN")):
            broken = dict(rec, **{field_name: bad})
            with self.assertRaises(SchemaError, msg=field_name):
                record_to_bar(broken)

    def test_record_to_bar_rejects_zero_volume(self):
        # 退行: 出来高ゼロ分はレコード自体が無い設計なのに、読み戻し側だけ出来高0バーを実在バーとして通すと赤
        rec = convert_row(api_row("09:00"))
        for bad in (0, -100, "0"):
            with self.assertRaises(SchemaError, msg=repr(bad)):
                record_to_bar(dict(rec, volume=bad))

    def test_load_day_rejects_nan_record(self):
        # 退行: 破損キャッシュ (NaN 行) を load_day が黙って読み戻すと赤
        rec = convert_row(api_row("09:00"))
        rec["open"] = "NaN"
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            path = cache / "72030" / "2026-12-01.jsonl.gz"
            path.parent.mkdir(parents=True)
            payload = (json.dumps(rec) + "\n").encode("utf-8")
            path.write_bytes(gzip.compress(payload, mtime=0))
            with self.assertRaises(SchemaError):
                load_day(cache, "72030", DAY)


class TestLoadDayIdentity(unittest.TestCase):
    def _cache(self, td, records):
        cache = Path(td)
        path = cache / "72030" / "2026-12-01.jsonl.gz"
        path.parent.mkdir(parents=True)
        payload = "".join(json.dumps(r) + "\n" for r in records).encode("utf-8")
        path.write_bytes(gzip.compress(payload, mtime=0))
        return cache

    def test_load_day_rejects_other_symbol_or_date(self):
        # 退行: 銘柄間で取り違えた同日キャッシュや別日レコードを要求した銘柄・日のバーとして読み戻すと赤
        rec = convert_row(api_row("09:00"))
        for bad in (dict(rec, code="67580"),
                    dict(rec, ts="2026-11-30T09:00:00+09:00"),
                    {k: v for k, v in rec.items() if k != "code"}):
            with tempfile.TemporaryDirectory() as td:
                with self.assertRaises(SchemaError):
                    load_day(self._cache(td, [bad]), "72030", DAY)

    def test_load_day_rejects_duplicate_and_off_session(self):
        # 退行: 重複 ts・昼休み／秒付き・naive 時刻のキャッシュが write_day の不変条件を迂回して下流へ流れると赤
        rec = convert_row(api_row("09:00"))
        cases = ([rec, dict(rec)],
                 [dict(rec, ts="2026-12-01T12:00:00+09:00")],
                 [dict(rec, ts="2026-12-01T09:00:30+09:00")],
                 [dict(rec, ts="2026-12-01T09:00:00")])
        for records in cases:
            with tempfile.TemporaryDirectory() as td:
                with self.assertRaises(SchemaError):
                    load_day(self._cache(td, records), "72030", DAY)

    def test_load_day_rejects_zero_volume_record(self):
        # 退行: 破損キャッシュの出来高0レコードを load_day が実在バーとして読み戻すと赤
        rec = dict(convert_row(api_row("09:00")), volume=0)
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(SchemaError):
                load_day(self._cache(td, [rec]), "72030", DAY)

    def test_load_day_accepts_written_and_zero_bar_days(self):
        # 退行: 検証追加で write_day が書いた正常日・0バー日まで読めなくなると赤
        with tempfile.TemporaryDirectory() as td:
            cache = Path(td)
            write_day(cache, "72030", DAY,
                      [convert_row(api_row(t)) for t in ("09:00", "15:30")])
            self.assertEqual(
                [b.ts.strftime("%H:%M") for b in load_day(cache, "72030", DAY)],
                ["09:00", "15:30"])
            write_day(cache, "72030", date(2026, 12, 2), [])
            self.assertEqual(load_day(cache, "72030", date(2026, 12, 2)), [])


class TestWriteDayDeterminism(unittest.TestCase):
    def test_shuffled_records_give_identical_file(self):
        # 退行: write_day の入力順で sha256 が変わり dataset_digest が非決定的になると赤
        records = [convert_row(api_row(t)) for t in ("09:00", "09:01", "09:02", "12:30")]
        shuffled = records[:]
        random.Random(42).shuffle(shuffled)
        with tempfile.TemporaryDirectory() as td:
            info_a = write_day(Path(td) / "a", "72030", DAY, records)
            info_b = write_day(Path(td) / "b", "72030", DAY, shuffled)
            self.assertEqual(info_a["sha256"], info_b["sha256"])
            bars = load_day(Path(td) / "b", "72030", DAY)
            self.assertEqual([b.ts.strftime("%H:%M") for b in bars],
                             ["09:00", "09:01", "09:02", "12:30"])


class TestReplayDeterminism(unittest.TestCase):
    def test_shuffled_input_gives_identical_result(self):
        # 退行: 銘柄走査順・バー列順が約定履歴に漏れ、入力順で結果が変わると赤
        codes = ("11111", "22222")
        baseline = {c: code_bars(DAY) for c in codes}
        res_a = run_replay(baseline)
        self.assertEqual(len(res_a.trades), 2)  # 同時ブレイク2銘柄とも約定する前提
        shuffled = {}
        for c in reversed(codes):
            bars = baseline[c][:]
            random.Random(7).shuffle(bars)
            shuffled[c] = bars
        res_b = run_replay(shuffled)
        self.assertEqual(result_key(res_a), result_key(res_b))


class TestJoinGuard(unittest.TestCase):
    def test_index_unique_rejects_duplicate_and_missing(self):
        # 退行: 右側キー重複を dict 内包の後勝ちで無言上書きすると赤
        rows = [{"Code": "11110"}, {"Code": "11110"}]
        with self.assertRaises(ValueError):
            index_unique(rows, "Code", name="master")
        with self.assertRaises(ValueError):
            index_unique([{"Name": "x"}], "Code", name="master")

    def test_join_m1_preserves_left_rows(self):
        # 退行: 結合で左行が落ちたり右重複が素通りすると赤
        left = [{"Code": "1", "v": 1}, {"Code": "2", "v": 2}, {"Code": "1", "v": 3}]
        right = [{"Code": "1", "name": "one"}]
        joined = join_m1(left, right, "Code")
        self.assertEqual(len(joined), 3)
        self.assertEqual(joined[0]["_right"]["name"], "one")
        self.assertIsNone(joined[1]["_right"])
        with self.assertRaises(ValueError):
            join_m1(left, [{"Code": "1"}, {"Code": "1"}], "Code")

    def test_select_universe_rejects_duplicate_master_code(self):
        # 退行: select_universe の by_local 構築が重複マスタ行を無言上書きすると赤
        master = [
            {"Code": "11110", "Mkt": "0111", "ProdCat": "011", "CoName": "A"},
            {"Code": "11110", "Mkt": "0111", "ProdCat": "011", "CoName": "A2"},
        ]
        with self.assertRaises(ValueError):
            select_universe(master, {"11110": 1_000_000.0})


if __name__ == "__main__":
    unittest.main()
