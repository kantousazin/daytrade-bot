import sys, unittest
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from daytrade_bot.g2_checklist import G2DayRecord, evaluate_g2

def rec(d,**kw):
    v=dict(trade_date=d,operated=True,prerequisites_match=True,round_trips=5,
      process_crashes=0,reconciler_mismatches=0,orphan_orders=0,entry_stop_1518_ok=True,
      forced_exit_1520_ok=True,residual_shares_1523=0,api_rate_limit_errors=0,
      cash_only_violation_attempts=0,settlement_violation_attempts=0,
      signal_match_rate=Fraction(99,100),duplicate_orders=0,missing_orders=0)
    v.update(kw); return G2DayRecord(**v)
def days(n): return tuple(date(2026,12,1)+timedelta(days=i) for i in range(n))

class TestG2(unittest.TestCase):
    def test_exact_boundaries_pass(self): # 20日/100往復/99.0%ちょうどを落とす退行を検知
        d=days(20); v=evaluate_g2(d,[rec(x) for x in d])
        self.assertTrue(v.passed); self.assertEqual(v.round_trips,100)
    def test_later_error_resets_old_pass(self): # 障害前の合格区間を使い回す退行を検知
        d=days(21); rs=[rec(x) for x in d]; rs[-1]=rec(d[-1],orphan_orders=1)
        v=evaluate_g2(d,rs); self.assertFalse(v.passed); self.assertEqual(v.clean_run_dates,())
        self.assertEqual(v.last_break_reasons,("orphan_order",))
    def test_missing_and_planned_stop_break(self): # 欠落/非稼働を連続稼働に数える退行を検知
        d=days(22); rs=[rec(x) for x in d if x!=d[1]]
        self.assertEqual(len(evaluate_g2(d,rs).clean_run_dates),20)
        rs=[rec(x) for x in d]; rs[1]=rec(d[1],operated=False)
        self.assertIn("not_operated",evaluate_g2(d,rs).last_break_reasons)
    def test_trade_shortfall(self): # 日数だけで合格させる退行を検知
        d=days(20); v=evaluate_g2(d,[rec(x,round_trips=4) for x in d])
        self.assertFalse(v.passed); self.assertEqual(v.reasons,("round_trips_below_100",))
    def test_all_health_reasons(self): # 健全性項目の見落としを検知
        r=rec(days(1)[0],prerequisites_match=False,process_crashes=1,reconciler_mismatches=1,
          entry_stop_1518_ok=False,forced_exit_1520_ok=False,residual_shares_1523=100,
          api_rate_limit_errors=1,cash_only_violation_attempts=1,settlement_violation_attempts=1,
          signal_match_rate=None,duplicate_orders=1,missing_orders=1)
        self.assertEqual(len(r.failure_reasons()),12)
    def test_signal_below_exact(self): # 浮動小数丸めで99%未満を通す退行を検知
        self.assertIn("signal_match_below_99_percent",
          rec(days(1)[0],signal_match_rate=Fraction(989,1000)).failure_reasons())
    def test_invalid_inputs(self): # 重複/暦外/不正件数を黙って受ける退行を検知
        d=days(2)
        with self.assertRaises(ValueError): evaluate_g2(d,[rec(d[0]),rec(d[0])])
        with self.assertRaises(ValueError): evaluate_g2(d,[rec(date(2027,1,1))])
        with self.assertRaises(ValueError): rec(d[0],round_trips=True)
        with self.assertRaises(ValueError): evaluate_g2(tuple(reversed(d)),[])
if __name__=="__main__": unittest.main()
