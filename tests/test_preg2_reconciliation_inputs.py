import gzip
import json
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from daytrade_bot import minute_pipeline
from daytrade_bot.preg2_daily_reconciliation import reconcile_day
from daytrade_bot.preg2_minute_builder import MinuteBar as RtBar
from daytrade_bot.preg2_reconciliation_inputs import (
    official_bar_snapshots, realtime_bar_snapshots,
)

JST = timezone(timedelta(hours=9))
D = date(2026, 12, 10)
MAP = {"285A": "285A0", "7203": "72030"}


def at(h, m, day=D, tz=JST):
    return datetime(day.year, day.month, day.day, h, m, tzinfo=tz)


def rt(code, h, m, o="1000", hi="1010", lo="990", c="1005", v=500, day=D, tz=JST):
    return RtBar(code, at(h, m, day, tz), Decimal(o), Decimal(hi), Decimal(lo), Decimal(c), v, 3)


def row(code, hhmm, o="1000", hi="1010", lo="990", c="1005", v=500):
    return minute_pipeline.convert_row({"Code": code, "Date": D.isoformat(), "Time": hhmm,
                                        "O": o, "H": hi, "L": lo, "C": c, "Vo": v})


class TestInputs(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.cache = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write_standard(self):
        minute_pipeline.write_day(self.cache, "285A0", D, [row("285A0", "09:00"), row("285A0", "15:30")])
        minute_pipeline.write_day(self.cache, "72030", D, [row("72030", "09:00"), row("72030", "12:30")])
        return [rt("285A", 9, 0), rt("285A", 15, 30), rt("7203", 9, 0), rt("7203", 12, 30)]

    def test_happy_path_end_to_end(self):
        # 退行: 両側のコード体系が揃わず reconcile_day が全バーを欠落/余分と誤報すると赤
        rb = realtime_bar_snapshots(self.write_standard(), D, MAP)
        ob = official_bar_snapshots(self.cache, D, MAP)
        self.assertEqual(len(rb), 4); self.assertEqual(rb, ob)
        r = reconcile_day(D, realtime_signals=[], official_signals=[], realtime_bars=rb,
                          official_bars=ob, preflight_ok=True, batch_ok=True)
        self.assertEqual((r.missing_bars, r.extra_bars, r.differing_bars), ((), (), ()))
        self.assertEqual({b.code for b in ob}, {"285A", "7203"})

    def test_mapping_not_derived(self):
        # 退行: 4桁+"0" や先頭4文字一致で対応を導出すると、明示対応が無視され赤
        cmap = {"7203": "99991"}
        minute_pipeline.write_day(self.cache, "99991", D, [row("99991", "09:01")])
        minute_pipeline.write_day(self.cache, "72030", D, [row("72030", "09:02")])
        ob = official_bar_snapshots(self.cache, D, cmap)
        self.assertEqual([(b.code, b.start) for b in ob], [("7203", at(9, 1))])
        rb = realtime_bar_snapshots([rt("7203", 9, 1)], D, cmap)
        self.assertEqual(rb, ob)

    def test_missing_file_fails_empty_file_is_empty(self):
        # 退行: キャッシュ欠損を「0本の日」として通すと取得漏れが照合合格に化けて赤
        minute_pipeline.write_day(self.cache, "285A0", D, [row("285A0", "09:00")])
        with self.assertRaises(FileNotFoundError) as cm:
            official_bar_snapshots(self.cache, D, MAP)
        self.assertIn("7203", str(cm.exception)); self.assertIn(D.isoformat(), str(cm.exception))
        minute_pipeline.write_day(self.cache, "72030", D, [])
        ob = official_bar_snapshots(self.cache, D, MAP)
        self.assertEqual([b.code for b in ob], ["285A"])

    def test_realtime_rejections(self):
        # 退行: 未対応銘柄・重複・別日・場外・naive時刻を黙って捨てる/通すと赤
        cases = [
            [rt("6758", 9, 0)],
            [rt("7203", 9, 0), rt("7203", 9, 0)],
            [rt("7203", 9, 0, day=date(2026, 12, 9))],
            [rt("7203", 12, 0)],
            [rt("7203", 15, 27)],
            [RtBar("7203", datetime(2026, 12, 10, 9, 0), Decimal(1), Decimal(1), Decimal(1),
                   Decimal(1), 1, 1)],
            [RtBar("7203", at(9, 0) + timedelta(seconds=30), Decimal(1), Decimal(1), Decimal(1),
                   Decimal(1), 1, 1)],
            [object()],
        ]
        for bars in cases:
            with self.subTest(bars=bars), self.assertRaises(ValueError):
                realtime_bar_snapshots(bars, D, MAP)

    def test_non_jst_aware_is_normalized_not_rejected(self):
        # 退行: UTC表現の同一時刻を別日・場外扱いすると赤
        utc = RtBar("7203", at(9, 0).astimezone(timezone.utc), Decimal(1), Decimal(1),
                    Decimal(1), Decimal(1), 1, 1)
        (s,) = realtime_bar_snapshots([utc], D, MAP)
        self.assertEqual(s.start, at(9, 0))

    def test_official_rejections(self):
        # 退行: 手書き等で壊れた公式キャッシュ (重複・naive・場外) を素通しすると赤
        def raw(records):
            p = minute_pipeline.day_file_path(self.cache, "72030", D)
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(gzip.compress("".join(json.dumps(r) + "\n" for r in records).encode()))
        minute_pipeline.write_day(self.cache, "285A0", D, [])
        base = row("72030", "09:00")
        for records in ([base, base], [dict(base, ts="2026-12-10T09:00:00")],
                        [dict(base, ts="2026-12-10T12:00:00+09:00")],
                        [dict(base, ts="2026-12-09T09:00:00+09:00")]):
            raw(records)
            with self.subTest(records=records), self.assertRaises(ValueError):
                official_bar_snapshots(self.cache, D, MAP)

    def test_bad_code_map_before_file_access(self):
        # 退行: 不正な対応表で先にファイルを開くと FileNotFoundError に化ける/正規化で通ると赤
        nowhere = self.cache / "does-not-exist"
        bad = [{}, {"285a": "285A0"}, {"72030": "72030"}, {"7203": "7203"},
               {"7203": "72030", "6758": "72030"}, {" 720": "72030"}, {"7203": "72030 "}, None]
        for cmap in bad:
            with self.subTest(cmap=cmap):
                with self.assertRaises(ValueError):
                    official_bar_snapshots(nowhere, D, cmap)
                with self.assertRaises(ValueError):
                    realtime_bar_snapshots([], D, cmap)

    def test_bad_trade_date(self):
        # 退行: datetime を date として受けると日付境界がずれて赤
        for td in (datetime(2026, 12, 10, 0, 0), "2026-12-10"):
            with self.subTest(td=td), self.assertRaises(ValueError):
                realtime_bar_snapshots([], td, MAP)

    def test_differing_ohlcv_passes_through(self):
        # 退行: アダプタが差異を修正・丸めると reconcile_day の不一致診断が消えて赤
        minute_pipeline.write_day(self.cache, "285A0", D, [row("285A0", "09:00")])
        minute_pipeline.write_day(self.cache, "72030", D, [row("72030", "09:00", v=500)])
        rb = realtime_bar_snapshots([rt("285A", 9, 0), rt("7203", 9, 0, c="1007", v=499)], D, MAP)
        ob = official_bar_snapshots(self.cache, D, MAP)
        self.assertEqual((rb[1].close, rb[1].volume), (Decimal("1007"), 499))
        self.assertEqual((ob[1].close, ob[1].volume), (Decimal("1005"), 500))
        r = reconcile_day(D, realtime_signals=[], official_signals=[], realtime_bars=rb,
                          official_bars=ob, preflight_ok=True, batch_ok=True)
        self.assertEqual(r.differing_bars, (("7203", at(9, 0)),))

    def test_deterministic_order(self):
        # 退行: 入力順・対応表順に出力が依存すると照合結果の再現性が崩れて赤
        bars = self.write_standard()
        rev_map = dict(reversed(list(MAP.items())))
        a = realtime_bar_snapshots(bars, D, MAP)
        b = realtime_bar_snapshots(list(reversed(bars)), D, rev_map)
        self.assertEqual(a, b)
        self.assertEqual([(s.code, s.start) for s in a], sorted((s.code, s.start) for s in a))
        self.assertEqual(official_bar_snapshots(self.cache, D, MAP),
                         official_bar_snapshots(self.cache, D, rev_map))
        self.assertEqual(a, official_bar_snapshots(self.cache, D, rev_map))


if __name__ == "__main__":
    unittest.main()
