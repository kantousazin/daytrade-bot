"""evaluation_window のテスト。各コメントは退行検知内容。合成データのみ。"""
import hashlib, sys, tempfile, unittest
from dataclasses import FrozenInstanceError
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.evaluation_window import (IncompleteEvaluationWindow,
    freeze_evaluation_window, load_evaluation_day)
from daytrade_bot.minute_pipeline import (EXPECTED_BARS_PER_DAY,
    dataset_digest, day_file_path, write_day)

CODES=["61460","70110"]; DAYS=["2024-12-09","2024-12-10","2024-12-11"]
def _e(c,d,rc=EXPECTED_BARS_PER_DAY):
    return {"code":c,"date":d,"record_count":rc,"expected_bars":EXPECTED_BARS_PER_DAY,
      "opening_15m_present":min(15,rc),"is_zero_bar_day":rc==0,
      "sha256":hashlib.sha256(f"{c}/{d}".encode()).hexdigest()}
def _m(entries=None,q=None):
    entries=[_e(c,d) for c in CODES for d in DAYS] if entries is None else entries
    files={f"{e['code']}/{e['date']}":e for e in entries}
    return {"schema_version":1,"price_adjustment":"UNADJUSTED","files":files,
            "quarantined":q or [],"dataset_digest":dataset_digest(files)}
def _f(m,start=DAYS[0],end=DAYS[2],ref="DECISIONS test",codes=CODES,days=DAYS):
    return freeze_evaluation_window(m,codes,days,start=start,end=end,ruling_reference=ref)

class T(unittest.TestCase):
    def test_complete(self):  # 完全窓が凍結できない/件数ずれで赤
        w=_f(_m()); self.assertEqual((w.pair_count,len(w.days)),(6,3))
    def test_absent_blocks_no_autotrim(self):  # 欠落最古日を自動除外したら赤。明示で遅らせた時だけ通る
        m=_m([e for e in [_e(c,d) for c in CODES for d in DAYS] if not(e["code"]==CODES[0] and e["date"]==DAYS[0])])
        with self.assertRaises(IncompleteEvaluationWindow) as cm: _f(m)
        self.assertEqual(cm.exception.details["absent_by_date"],{DAYS[0]:1})
        self.assertEqual(_f(m,start=DAYS[1]).pair_count,4)
    def test_ruling_required(self):  # 裁定参照なしで窓が決まったら赤
        for r in ("","  ",None):
            with self.assertRaises(ValueError): _f(_m(),ref=r)
    def test_bounds(self):  # 暦外・逆転境界を通したら赤
        for s,e in (("2024-12-08",DAYS[2]),(DAYS[0],"2024-12-12"),(DAYS[2],DAYS[0])):
            with self.assertRaises(ValueError): _f(_m(),start=s,end=e)
    def test_zero_bar(self):  # 0バー日を不在扱いしたら赤
        es=[_e(c,d,0 if (c,d)==(CODES[0],DAYS[1]) else EXPECTED_BARS_PER_DAY) for c in CODES for d in DAYS]
        self.assertEqual(_f(_m(es)).zero_bar_days,1)
    def test_quarantine(self):  # 隔離ペア入り窓を通したら赤
        with self.assertRaises(IncompleteEvaluationWindow):
            _f(_m(q=[{"code":CODES[0],"date":DAYS[0],"error":"x"}]))
    def test_dict_and_frozen(self):  # digest/裁定参照の脱落・事後変更可で赤
        m=_m(); w=_f(m); d=w.as_dict()
        self.assertEqual((d["dataset_digest"],d["ruling_reference"]),(m["dataset_digest"],"DECISIONS test"))
        with self.assertRaises(FrozenInstanceError): w.start=w.end
    def test_duplicates(self):  # 重複コード/暦を通したら赤
        with self.assertRaises(ValueError): _f(_m(),codes=[CODES[0]]*2)
        with self.assertRaises(ValueError): _f(_m(),days=DAYS+[DAYS[2]])
    def test_digest_scoped_to_window(self):  # 窓外日・窓外銘柄がwindow digestに混入したら赤
        extra = [_e(c, d) for c in CODES + ["99990"] for d in DAYS]
        m = _m(extra)
        w = _f(m, start=DAYS[1], end=DAYS[2], codes=CODES)
        in_window = {f"{c}/{d}": m["files"][f"{c}/{d}"] for c in CODES for d in DAYS[1:]}
        self.assertEqual(w.dataset_digest, dataset_digest(in_window))
        self.assertNotEqual(w.dataset_digest, m["dataset_digest"])
        self.assertEqual(w.as_dict()["dataset_digest"], dataset_digest(in_window))
    def test_digest_sensitivity_by_scope(self):  # 窓外sha変更でwindow digestが変わる、または窓内sha変更で不変なら赤
        base_entries = [_e(c, d) for c in CODES for d in DAYS]
        m0 = _m(base_entries)
        w0 = _f(m0, start=DAYS[1], end=DAYS[2])
        out_entries = [{**e, "sha256": hashlib.sha256(b"out-changed").hexdigest()}
                       if (e["code"], e["date"]) == (CODES[0], DAYS[0]) else e
                       for e in base_entries]
        m_out = _m(out_entries)
        w_out = _f(m_out, start=DAYS[1], end=DAYS[2])
        self.assertNotEqual(m_out["dataset_digest"], m0["dataset_digest"])
        self.assertEqual(w_out.dataset_digest, w0.dataset_digest)
        in_entries = [{**e, "sha256": hashlib.sha256(b"in-changed").hexdigest()}
                      if (e["code"], e["date"]) == (CODES[0], DAYS[1]) else e
                      for e in base_entries]
        m_in = _m(in_entries)
        w_in = _f(m_in, start=DAYS[1], end=DAYS[2])
        self.assertNotEqual(w_in.dataset_digest, w0.dataset_digest)

    def _bar(self, code, day):
        return {"code": code, "ts": f"{day}T09:00:00+09:00", "open": "1000",
                "high": "1010", "low": "995", "close": "1005",
                "volume": 100, "turnover": None}
    def _window(self):
        cal = ["2024-12-12", "2024-12-13", "2024-12-16"]  # 12-14/15 は窓内非営業日
        m = _m([_e(c, d) for c in CODES for d in cal])
        return cal, _f(m, start=cal[1], end=cal[2], days=cal)
    def test_load_in_window(self):  # 窓内の合成分足が読めなくなったら赤
        cal, w = self._window()
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp); d = date.fromisoformat(cal[1])
            write_day(cache, CODES[0], d, [self._bar(CODES[0], cal[1])])
            bars = load_evaluation_day(w, cache, CODES[0], d)
            self.assertEqual([b.close for b in bars], [Decimal("1005")])
            self.assertEqual(load_evaluation_day(w, cache, CODES[0], cal[1]), bars)
    def test_load_blocks_pre_window_before_file_access(self):  # 窓開始日前をウォームアップに読んだら赤
        cal, w = self._window(); pre = date.fromisoformat(cal[0])
        with tempfile.TemporaryDirectory() as tmp:
            cache = Path(tmp)
            write_day(cache, CODES[0], pre, [self._bar(CODES[0], cal[0])])
            with self.assertRaisesRegex(ValueError, "day outside evaluation window"):
                load_evaluation_day(w, cache, CODES[0], pre)
            day_file_path(cache, CODES[0], pre).write_bytes(b"NOT_A_GZIP_FILE")
            with self.assertRaisesRegex(ValueError, "day outside evaluation window"):
                load_evaluation_day(w, cache, CODES[0], pre)
            with self.assertRaisesRegex(ValueError, "day outside evaluation window"):
                load_evaluation_day(w, cache / "missing", CODES[0], cal[0])
    def test_load_rejects_out_of_scope(self):  # 窓外銘柄・窓内非営業日・終了後・datetime・非窓を通したら赤
        cal, w = self._window(); missing = Path("/nonexistent_eval_cache_dir")
        with self.assertRaisesRegex(ValueError, "code outside evaluation window"):
            load_evaluation_day(w, missing, "99990", cal[1])
        for d in ("2024-12-14", "2024-12-17"):
            with self.assertRaisesRegex(ValueError, "day outside evaluation window"):
                load_evaluation_day(w, missing, CODES[0], d)
        with self.assertRaises(ValueError):
            load_evaluation_day(w, missing, CODES[0], datetime(2024, 12, 13, 9, 0))
        for bad in (None, w.as_dict()):
            with self.assertRaisesRegex(ValueError, "EvaluationWindow"):
                load_evaluation_day(bad, missing, CODES[0], cal[1])
if __name__=="__main__": unittest.main()
