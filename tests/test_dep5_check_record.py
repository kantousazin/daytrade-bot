import json, sys, tempfile, unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.dep3_expectation_check import CheckResult, ExpectedGateway
from daytrade_bot.dep4_skew_response import CheckTiming as T
from daytrade_bot.dep5_check_record import (
    GatewayCheckRecord, append_record, assess_clean_run, build_record,
    load_records)
from daytrade_bot.p4_mode_guard import ExecutionMode as M

JST = timezone(timedelta(hours=9)); DAY = date(2026, 12, 16)
HASH = "a" * 64
EXP = ExpectedGateway(HASH, M.SHADOW_PAPER, 1, 18081, 65536, 5.0, 3.0, 10.0, (3, 12, 1))
def actual(boot="boot-1", h=HASH):
    return {"boot_id": boot, "deployment_set_hash": h, "max_body_bytes": 65536,
            "mode": "SHADOW_PAPER", "python_version": [3, 12, 2],
            "request_timeout_seconds": 5.0, "upstream_port": 18081,
            "upstream_timeout_seconds": 3.0}
def rec(timing=T.PRE_OPEN, *, check=None, act="default", dirty=False,
        real=True, day=DAY, version="未確認"):
    check = check or CheckResult(True, (), "boot-1", 1)
    hour = {T.PRE_OPEN: 8, T.POST_CLOSE: 16}.get(timing, 12)
    return build_record(
        check, business_date=day,
        recorded_at=datetime(day.year, day.month, day.day, hour, tzinfo=JST),
        timing=timing, vm_commit="b" * 40, working_tree_dirty=dirty,
        expected=EXP, actual=actual() if act == "default" else act,
        real_gateway_checked=real, kabu_station_version=version)

class Dep5(unittest.TestCase):
    def test_record_round_trip_unconfirmed_and_no_secret_keys(self):
        # 退行検知: 未確認表記を落とす/秘密等の余剰項目を記録へ通す
        r = rec(); d = r.to_dict()
        self.assertEqual(d["kabu_station_version"], "未確認")
        self.assertEqual(GatewayCheckRecord.from_dict(d), r)
        for mutate in (lambda x: x.update(token="secret"),
                       lambda x: x["actual"].update(password="secret"),
                       lambda x: x["expected"].update(path="/home/x"),
                       lambda x: x.pop("vm_commit")):
            bad = json.loads(json.dumps(d)); mutate(bad)
            with self.assertRaises(ValueError): GatewayCheckRecord.from_dict(bad)
    def test_append_only_and_refuses_unterminated_file(self):
        # 退行検知: 既存記録を書き換える/破損末尾へ連結して自動補正する
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "checks.jsonl"
            append_record(p, rec()); first = p.read_bytes()
            append_record(p, rec(T.POST_CLOSE))
            self.assertTrue(p.read_bytes().startswith(first))
            self.assertEqual(len(load_records(p)), 2)
            p.write_bytes(first.rstrip(b"\n"))
            with self.assertRaises(ValueError): append_record(p, rec(T.POST_CLOSE))
            self.assertEqual(p.read_bytes(), first.rstrip(b"\n"))
    def test_clean_day_requires_matching_real_anchors(self):
        # 退行検知: 寄前・引け後の実照合がそろった日まで除外する
        a = assess_clean_run([rec(), rec(T.INTRADAY_LOW_FREQUENCY),
                              rec(T.POST_CLOSE),
                              rec(day=date(2026, 12, 15), dirty=True)], DAY)
        self.assertTrue(a.clean); self.assertEqual(a.reasons, ())
    def test_each_exclusion_condition(self):
        # 退行検知: 失敗・汚れ・未実照合・欠落・起動/版変更の日を数える
        fail = rec(T.INTRADAY_LOW_FREQUENCY,
                   check=CheckResult(False, ("transport_failure",), None), act=None)
        cases = [
            ([rec(), fail, rec(T.POST_CLOSE)], "check_failure"),
            ([rec(dirty=True), rec(T.POST_CLOSE)], "dirty_working_tree"),
            ([rec(T.POST_CLOSE)], "missing_pre_open_check"),
            ([rec()], "missing_post_close_check"),
            ([rec(), rec(T.POST_CLOSE, check=CheckResult(True, (), "boot-2", 1),
                         act=actual("boot-2"))], "boot_id_changed"),
            ([rec(), rec(T.POST_CLOSE, act=actual(h="c" * 64))],
             "deployment_hash_changed"),
        ]
        for records, reason in cases:
            a = assess_clean_run(records, DAY)
            self.assertFalse(a.clean, reason); self.assertIn(reason, a.reasons)
        self.assertEqual(assess_clean_run([], DAY).reasons, ("no_records",))
        # 実照合でない記録は ok にできず、失敗記録としてだけ残る
        synthetic = rec(check=CheckResult(False, ("not_checked",), None),
                        act=None, real=False)
        a = assess_clean_run([synthetic, rec(T.POST_CLOSE)], DAY)
        self.assertIn("no_real_gateway_check", a.reasons)
    def test_inconsistent_records_rejected(self):
        # 退行検知: 無応答なのに成功/起動識別子不一致/日付ずれを通す
        with self.assertRaises(ValueError): rec(act=None)
        with self.assertRaises(ValueError): rec(real=False)
        with self.assertRaises(ValueError): rec(act=actual("boot-9"))
        with self.assertRaises(ValueError):
            rec(check=CheckResult(False, (), "boot-1"))
        with self.assertRaises(ValueError): rec(version="版 1; token=x")

if __name__ == "__main__":
    unittest.main()
