"""EIN-4 OosVault/open_and_run_oos 配線テスト。各テストに退行条件を明記。"""
from __future__ import annotations
import json, os, sys, tempfile, unittest
from unittest import mock
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from daytrade_bot.g1_runner import OosOpenLimitExceeded, OosVault, open_and_run_oos, open_and_run_oos_full
from daytrade_bot.replay import DayInput, G1MathConfig, LockedSizingParams
from daytrade_bot.strategy_orb import MinuteBar
from daytrade_bot.trial_ledger import TrialLedger
JST=ZoneInfo("Asia/Tokyo"); D="a"*64; AUX="b"*64; ROLLS="c"*64

def day():
    d=date(2026,7,15); base=datetime.combine(d,time(9,0),tzinfo=JST)
    bars=[MinuteBar(ts=base+timedelta(minutes=i),open=Decimal(1000),high=Decimal(1010),low=Decimal(990),close=Decimal(1000),volume=100) for i in range(15)]
    return DayInput(trading_date=d,bars_by_code={"11111":bars},prev_closes={"11111":Decimal(1000)})
# EIN-5①: OosVault._open は試行キー3欄を既定値なしで必須にした。
IDK=dict(evaluator_hash="e",rule_spec_hash="r",candidate_id=None)
KW=dict(math_cfg=G1MathConfig(capital_c2=Decimal(1000000),loss_streak_k=6),locked=LockedSizingParams(r_trade=Decimal(2500),alpha_stop_p75=Decimal("0.02"),p_max=Decimal(1250)))

def _seed_sp12_candidate(ledger, **kw):
    # SP-12/SP-13 L1: OOS受入可能なISは 1 -> 1.5(detail付き) -> 2(validation_ok単独＋gate_codes=[stage2_gate_ok])
    ledger.record("candidate_eval", stage=1, outcome="completed", **kw)
    ledger.record("candidate_eval", stage=1.5, outcome="completed",
                  futility_detail={"passed": True}, **kw)
    rec = ledger.record(
        "candidate_eval", stage=2, outcome="completed",
        stage2_detail={"validation_codes": ["validation_ok"],
                       "sharpe_basis": "is_train_daily_return_mean_over_sample_sd_v1",
                       "sharpe_observations": 20,
                       "gate_codes": ["stage2_gate_ok"]}, **kw)
    # SP-15 L1: OOS受入(e) のため正規の集合ゲート行も書く (迂回口なし)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from sp15_gate_helper import gate_after_seed
    gate_after_seed(ledger, kw)
    return rec


class TestEin4OosWiring(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory(); b=Path(self.tmp.name)
        self.vault=OosVault(b/"oos.jsonl"); self.ledger=TrialLedger(b/"trial.jsonl")
        _seed_sp12_candidate(self.ledger,dataset_digest=D,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,strategy_family="orb")
    def tearDown(self): self.tmp.cleanup()
    def call(self,fn=open_and_run_oos,**kw):
        return fn(self.vault,D,"orb",[day()],trial_ledger=self.ledger,evaluator_hash="e",rule_spec_hash="r",**KW,**kw)
    def test_matching_triple_recorded_in_both_ledgers(self):
        # 退行: 金庫か試行台帳のどちらかで補助digestが落ちると赤
        rec,_=self.call(aux_dataset_digest=AUX,rolls_digest=ROLLS)
        self.assertEqual((rec["aux_dataset_digest"],rec["rolls_digest"]),(AUX,ROLLS))
        rows=[json.loads(x) for x in self.ledger.ledger_path.read_text().splitlines()]
        self.assertEqual((rows[-1]["aux_dataset_digest"],rows[-1]["rolls_digest"]),(AUX,ROLLS))
    def test_mismatch_and_omission_reject_before_vault_consumption(self):
        # 退行: 金庫を先に開けると不一致・省略でも不可逆枠を消費して赤
        for kw in (dict(aux_dataset_digest="d"*64,rolls_digest=ROLLS),dict(aux_dataset_digest=AUX,rolls_digest="d"*64)):
            with self.assertRaisesRegex(ValueError,"evaluation digest mismatch"): self.call(**kw)
            self.assertEqual(self.vault.open_count(D),0)
        with self.assertRaises(TypeError): self.call()
        self.assertEqual(self.vault.open_count(D),0)
    def test_full_variant_mismatch_rejects_before_consumption(self):
        # 退行: full経路だけ事前照合が漏れると赤
        with self.assertRaisesRegex(ValueError,"evaluation digest mismatch"): self.call(open_and_run_oos_full,aux_dataset_digest="d"*64,rolls_digest=ROLLS)
        self.assertEqual(self.vault.open_count(D),0)
    def test_aux_change_does_not_reset_vault_counter(self):
        # 退行: 複合digestを上限キーにすると補助入力変更で5回目が通って赤
        for i,fam in enumerate(("a","a","b","b")):
            self.vault._open(D,fam,aux_dataset_digest=str(i)*64,rolls_digest=ROLLS,**IDK)
        with self.assertRaises(OosOpenLimitExceeded):
            self.vault._open(D,"c",aux_dataset_digest="9"*64,rolls_digest=ROLLS,**IDK)
        self.assertEqual(self.vault.open_count(D),4)
    def test_aux_change_does_not_reset_vault_family_counter(self):
        # 退行: 系統カウントだけを (dataset_digest, aux) の複合キーにすると、
        # 補助入力を変えるたびに系統上限2回がリセットされて3回目が通り赤
        for aux in ("1"*64,"2"*64):
            self.vault._open(D,"a",aux_dataset_digest=aux,rolls_digest=ROLLS,**IDK)
        with self.assertRaisesRegex(OosOpenLimitExceeded,"OOS open limit reached for family a"):
            self.vault._open(D,"a",aux_dataset_digest="3"*64,rolls_digest=ROLLS,**IDK)
        self.assertEqual(self.vault.open_count(D,"a"),2)
        self.assertEqual(self.vault.open_count(D),2)
    def test_aux_change_does_not_reset_counter_through_runner(self):
        # 退行: runner経路の上限判定全体が (dataset_digest, aux) などの
        # 複合digestキーになると、試行ごとに補助入力を変えるだけで開封回数が
        # リセットされ5回目が通って赤（片側だけの複合キー化は他方が止めるため
        # 本テスト単独では検知しない）。拒否された5回目が金庫・台帳の
        # どちらかに1バイトでも書いても赤
        with tempfile.TemporaryDirectory() as td:
            b=Path(td); vault=OosVault(b/"oos.jsonl"); ledger=TrialLedger(b/"trial.jsonl")
            def stage2(rule,aux,fam):
                _seed_sp12_candidate(ledger,dataset_digest=D,evaluator_hash="e",rule_spec_hash=rule,aux_dataset_digest=aux,rolls_digest=ROLLS,strategy_family=fam)
            def run(rule,aux,fam):
                return open_and_run_oos(vault,D,fam,[day()],trial_ledger=ledger,evaluator_hash="e",rule_spec_hash=rule,aux_dataset_digest=aux,rolls_digest=ROLLS,**KW)
            for i,fam in enumerate(("a","a","b","b")):
                rule,aux=f"r{i}",f"{i+1}"*64
                stage2(rule,aux,fam); run(rule,aux,fam)
            stage2("r4","9"*64,"c")
            vault_before=vault.ledger_path.read_bytes(); ledger_before=ledger.ledger_path.read_bytes()
            with self.assertRaises(OosOpenLimitExceeded):
                run("r4","9"*64,"c")
            vault_rows=[json.loads(x) for x in vault.ledger_path.read_text().splitlines()]
            ledger_rows=[json.loads(x) for x in ledger.ledger_path.read_text().splitlines()]
            vault_unseal=[r for r in vault_rows if r.get("kind")=="oos_unseal"]
            self.assertEqual(len(vault_unseal),4)
            self.assertEqual(len([r for r in ledger_rows if r.get("kind")=="oos_unseal"]),4)
            self.assertEqual(len({r["aux_dataset_digest"] for r in vault_unseal}),4)
            self.assertEqual(vault.open_count(D),4)
            self.assertEqual(ledger.oos_open_counts(D),4)
            self.assertEqual(vault.ledger_path.read_bytes(),vault_before)
            self.assertEqual(ledger.ledger_path.read_bytes(),ledger_before)
    def test_partial_or_invalid_digests_reject_before_consumption(self):
        # 退行: 片方だけ・不正sha256で金庫枠を消費すると赤
        with self.assertRaises(TypeError): self.vault._open(D,"orb",aux_dataset_digest=AUX,**IDK)
        for kw in (dict(aux_dataset_digest="bad",rolls_digest=ROLLS),dict(aux_dataset_digest=None,rolls_digest=None),dict(aux_dataset_digest=AUX,rolls_digest="C"*64)):
            with self.assertRaises(ValueError): self.vault._open(D,"orb",**kw,**IDK)
        self.assertEqual(self.vault.open_count(D),0)
    def test_omission_is_type_error_on_all_oos_entrypoints(self):
        # 退行: 金庫内部・通常・fullのいずれかに補助digest省略の旧形式が戻ると赤
        with self.assertRaises(TypeError): self.vault._open(D,"orb",**IDK)
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.assertRaises(TypeError): self.call(fn)
            with self.assertRaises(TypeError): self.call(fn,aux_dataset_digest=AUX)
        self.assertEqual(self.vault.open_count(D),0)
    def test_trial_ledger_and_hashes_required_on_runner_entrypoints(self):
        # 退行: 通常・fullのどちらかに台帳／試行キー省略・Noneの開封経路が戻ると赤
        base=dict(trial_ledger=self.ledger,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,**KW)
        for fn in (open_and_run_oos,open_and_run_oos_full):
            for key in ("trial_ledger","evaluator_hash","rule_spec_hash"):
                kw={k:v for k,v in base.items() if k!=key}
                with self.assertRaises(TypeError): fn(self.vault,D,"orb",[day()],**kw)
                with self.assertRaises(ValueError): fn(self.vault,D,"orb",[day()],**{**base,key:None})
        self.assertEqual(self.vault.open_count(D),0)
    def test_missing_final_newline_rejects_before_vault_consumption(self):
        # 退行: 改行検査がrecord側だけに戻ると、有効JSONで改行だけ無い台帳が
        # 事前照合を通り、金庫枠を消費した後で追記だけ拒否されて赤
        bad=self.ledger.ledger_path.read_text(encoding="utf-8").removesuffix("\n")
        self.ledger.ledger_path.write_text(bad,encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"does not end with a newline"):
            self.ledger.check_oos_unseal_digests(dataset_digest=D,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,strategy_family="orb")
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.assertRaisesRegex(ValueError,"does not end with a newline"):
                self.call(fn,aux_dataset_digest=AUX,rolls_digest=ROLLS)
            self.assertEqual(self.vault.open_count(D),0)
        self.assertEqual(self.ledger.ledger_path.read_text(encoding="utf-8"),bad)
    def test_vault_only_record_blocks_next_open_on_both_paths(self):
        # 退行: 金庫記録後の障害で台帳だけ欠けた状態を照合しないと、
        # k_oos過少のまま通常・full経路が新規枠を消費して赤
        self.vault._open(D,"orb",aux_dataset_digest=AUX,rolls_digest=ROLLS,**IDK)
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.assertRaisesRegex(ValueError,"vault/trial ledger count mismatch"):
                self.call(fn,aux_dataset_digest=AUX,rolls_digest=ROLLS)
        self.assertEqual(self.vault.open_count(D),1)
        self.assertEqual(self.ledger.oos_open_counts(D),0)
    def test_ledger_only_record_blocks_next_open_on_both_paths(self):
        # 退行: 台帳だけに開封が残る片側記録を照合しないと、金庫の
        # 空き枠を根拠に通常・full経路が新規開封して赤
        self.ledger.record("oos_unseal",dataset_digest=D,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,strategy_family="orb",stage=3)
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.assertRaisesRegex(ValueError,"vault/trial ledger count mismatch"):
                self.call(fn,aux_dataset_digest=AUX,rolls_digest=ROLLS)
        self.assertEqual(self.vault.open_count(D),0)
        self.assertEqual(self.ledger.oos_open_counts(D),1)
    def test_same_total_but_different_family_counts_block_open(self):
        # 退行: 全体件数だけ照合すると、系統配分が食い違う片側記録を
        # 一致と誤認して新規枠を消費し赤
        self.ledger.record("oos_unseal",dataset_digest=D,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,strategy_family="orb",stage=3)
        self.vault._open(D,"momentum",aux_dataset_digest=AUX,rolls_digest=ROLLS,**IDK)
        with self.assertRaisesRegex(ValueError,"vault total=1 family=0, trial ledger total=1 family=1"):
            self.call(aux_dataset_digest=AUX,rolls_digest=ROLLS)
        self.assertEqual(self.vault.open_count(D),1)
    def test_vault_non_object_line_rejects_without_appending(self):
        # 退行: 金庫側のdict検査が落ちると null/[]/数値行で AttributeError になるか追記して赤
        for bad in ("null\n","[]\n","123\n"):
            self.vault.ledger_path.write_text(bad,encoding="utf-8")
            with self.assertRaisesRegex(ValueError,"vault line must be a JSON object"):
                self.vault.open_count(D)
            with self.assertRaisesRegex(ValueError,"vault line must be a JSON object"):
                self.vault._open(D,"orb",aux_dataset_digest=AUX,rolls_digest=ROLLS,**IDK)
            self.assertEqual(self.vault.ledger_path.read_text(encoding="utf-8"),bad)
    def test_vault_missing_final_newline_rejects_on_both_paths(self):
        # 退行: 金庫の改行検査が無いと、有効JSONで改行だけ無い最終行の直後に
        # 次の記録が連結して開封成功のまま以後読めなくなり赤
        self.vault._open(D,"orb",aux_dataset_digest=AUX,rolls_digest=ROLLS,**IDK)
        bad=self.vault.ledger_path.read_text(encoding="utf-8").removesuffix("\n")
        self.vault.ledger_path.write_text(bad,encoding="utf-8")
        with self.assertRaisesRegex(ValueError,"vault does not end with a newline"):
            self.vault.open_count(D)
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.assertRaisesRegex(ValueError,"vault does not end with a newline"):
                self.call(fn,aux_dataset_digest=AUX,rolls_digest=ROLLS)
        self.assertEqual(self.vault.ledger_path.read_text(encoding="utf-8"),bad)
        self.assertEqual(self.ledger.oos_open_counts(D),0)
    def test_vault_count_uses_shared_oos_counting_rule(self):
        # 退行: 金庫だけ別集計に戻ると、counted/補助digest欠落の扱いや
        # 空白付きキー拒否が台帳側とずれて赤
        rows=[dict(kind="oos_unseal",dataset_digest=D,strategy_family="orb",counted=False),
              dict(kind="oos_unseal",dataset_digest=D,strategy_family="momentum"),
              dict(kind="candidate_eval",dataset_digest=D,strategy_family="orb"),
              dict(kind="oos_unseal",dataset_digest="e"*64,strategy_family="orb")]
        self.vault.ledger_path.write_text("".join(json.dumps(r)+"\n" for r in rows),encoding="utf-8")
        self.assertEqual(self.vault.open_count(D),2)
        self.assertEqual(self.vault.open_count(D,"orb"),1)
        with self.assertRaisesRegex(ValueError,"non-empty trimmed"):
            OosVault._count(rows," "+D)
        with self.assertRaisesRegex(ValueError,"each record must be a Mapping"):
            OosVault._count([None],D)
    def test_runner_forwards_candidate_attributes_on_both_paths(self):
        # 退行: 通常・fullのどちらかが candidate_id／exit_variant を事前照合か
        # 台帳追記へ渡さなくなると、省略・不一致の拒否か保存値のどれかがずれて赤
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.subTest(fn=fn.__name__), tempfile.TemporaryDirectory() as td:
                b=Path(td); vault=OosVault(b/"oos.jsonl"); ledger=TrialLedger(b/"trial.jsonl")
                _seed_sp12_candidate(ledger,dataset_digest=D,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,strategy_family="orb",candidate_id="cand-1",exit_variant="E0")
                def run(**kw):
                    return fn(vault,D,"orb",[day()],trial_ledger=ledger,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,**KW,**kw)
                with self.assertRaisesRegex(ValueError,"candidate_id is required for OOS unseal"):
                    run()
                with self.assertRaisesRegex(ValueError,"conflicting candidate_id"):
                    run(candidate_id="cand-2",exit_variant="E0")
                with self.assertRaisesRegex(ValueError,"exit_variant is required for OOS unseal"):
                    run(candidate_id="cand-1")
                with self.assertRaisesRegex(ValueError,"conflicting exit_variant"):
                    run(candidate_id="cand-1",exit_variant="E4")
                self.assertEqual(vault.open_count(D),0)
                run(candidate_id="cand-1",exit_variant="E0")
                rows=[json.loads(x) for x in ledger.ledger_path.read_text().splitlines()]
                self.assertEqual(rows[-1]["kind"],"oos_unseal")
                self.assertEqual((rows[-1]["candidate_id"],rows[-1]["exit_variant"]),("cand-1","E0"))
                self.assertEqual(vault.open_count(D),1)
    def test_ledger_append_failure_after_vault_blocks_retry_on_both_paths(self):
        # 退行: 金庫記録後の台帳追記障害を握り潰す、または次回に件数不一致を
        # 見ず新規枠を消費すると、片側記録のままOOSが再実行できて赤
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.subTest(fn=fn.__name__), tempfile.TemporaryDirectory() as td:
                b=Path(td); vault=OosVault(b/"oos.jsonl"); ledger=TrialLedger(b/"trial.jsonl")
                _seed_sp12_candidate(ledger,dataset_digest=D,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,strategy_family="orb")
                real_record=ledger.record
                def failing_record(kind,*args,**kw):
                    if kind=="oos_unseal":
                        raise OSError("synthetic ledger append failure")
                    return real_record(kind,*args,**kw)
                ledger.record=failing_record
                def run():
                    return fn(vault,D,"orb",[day()],trial_ledger=ledger,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,**KW)
                with self.assertRaisesRegex(OSError,"synthetic ledger append failure"):
                    run()
                self.assertEqual(vault.open_count(D),1)
                self.assertEqual(ledger.oos_open_counts(D),0)
                del ledger.record
                with self.assertRaisesRegex(ValueError,"vault/trial ledger count mismatch"):
                    run()
                self.assertEqual(vault.open_count(D),1)
                self.assertEqual(ledger.oos_open_counts(D),0)
    @staticmethod
    def _fsync_failing_for(path):
        # 実write+flush後の os.fsync だけを、対象ファイルの inode で選んで落とす。
        # 電源断でページキャッシュごと消える障害の再現ではない。
        real_fsync=os.fsync
        def failing(fd):
            target=path.stat(); actual=os.fstat(fd)
            if (actual.st_dev,actual.st_ino)==(target.st_dev,target.st_ino):
                raise OSError("synthetic fsync failure")
            return real_fsync(fd)
        return mock.patch("os.fsync",side_effect=failing)
    def test_vault_fsync_failure_propagates_and_blocks_retry(self):
        # 退行: 金庫fsync失敗を握り潰す、または完全行が残った片側記録のまま
        # 次回に新規枠を消費すると赤
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.subTest(fn=fn.__name__), tempfile.TemporaryDirectory() as td:
                b=Path(td); vault=OosVault(b/"oos.jsonl"); ledger=TrialLedger(b/"trial.jsonl")
                _seed_sp12_candidate(ledger,dataset_digest=D,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,strategy_family="orb")
                def run():
                    return fn(vault,D,"orb",[day()],trial_ledger=ledger,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,**KW)
                with self._fsync_failing_for(vault.ledger_path):
                    with self.assertRaisesRegex(OSError,"synthetic fsync failure"):
                        run()
                self.assertEqual((vault.open_count(D),ledger.oos_open_counts(D)),(1,0))
                with self.assertRaisesRegex(ValueError,"vault/trial ledger count mismatch"):
                    run()
                self.assertEqual((vault.open_count(D),ledger.oos_open_counts(D)),(1,0))
    def test_ledger_fsync_failure_propagates_without_claiming_success(self):
        # 退行: 台帳fsync失敗を握り潰してOOS実行成功として返ると赤。
        # write+flush済みの完全行は両側に残るため、2ファイル原子性や
        # 障害後の再試行冪等性まではこのテストで主張しない
        with self._fsync_failing_for(self.ledger.ledger_path):
            with self.assertRaisesRegex(OSError,"synthetic fsync failure"):
                self.call(aux_dataset_digest=AUX,rolls_digest=ROLLS)
        self.assertEqual((self.vault.open_count(D),self.ledger.oos_open_counts(D)),(1,1))
    def test_truncated_partial_line_rejects_without_appending(self):
        # 退行: 改行なしの途中JSONを読み飛ばす・直後へ連結追記すると、
        # 障害前の開封有無が不明なまま新規枠を消費して赤
        ledger_bad=self.ledger.ledger_path.read_bytes()+b'{"kind":"oos_unseal",'
        self.ledger.ledger_path.write_bytes(ledger_bad)
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.assertRaisesRegex(ValueError,"does not end with a newline"):
                self.call(fn,aux_dataset_digest=AUX,rolls_digest=ROLLS)
        self.assertEqual(self.ledger.ledger_path.read_bytes(),ledger_bad)
        self.assertFalse(self.vault.ledger_path.exists())
        # 台帳を障害前へ戻し、今度は金庫側の部分行だけを単独で検知する
        self.ledger.ledger_path.write_bytes(ledger_bad[:ledger_bad.rfind(b"\n")+1])
        vault_bad=b'{"kind":"oos_unseal",'
        self.vault.ledger_path.write_bytes(vault_bad)
        for fn in (open_and_run_oos,open_and_run_oos_full):
            with self.assertRaisesRegex(ValueError,"vault does not end with a newline"):
                self.call(fn,aux_dataset_digest=AUX,rolls_digest=ROLLS)
        self.assertEqual(self.vault.ledger_path.read_bytes(),vault_bad)
        self.assertEqual(self.ledger.oos_open_counts(D),0)
    @staticmethod
    def _partial_write_failing_for(path):
        # 対象ファイルの追記用ハンドルだけを包み、実ファイルへ行の前半を
        # 書いてflushした後でwrite自体を例外にする（改行は書かない）。
        real_open=Path.open
        class PartialWrite:
            def __init__(self,real): self._real=real
            def __getattr__(self,name): return getattr(self._real,name)
            def __enter__(self): return self
            def __exit__(self,*exc): return self._real.__exit__(*exc)
            def write(self,text):
                self._real.write(text[:len(text)//2].removesuffix("\n"))
                self._real.flush()
                raise OSError("synthetic partial write failure")
        def opening(self,mode="r",*args,**kw):
            real=real_open(self,mode,*args,**kw)
            return PartialWrite(real) if self==path and mode=="a+" else real
        return mock.patch.object(Path,"open",opening)
    def test_partial_write_failure_propagates_and_blocks_retry(self):
        # 退行: writeが途中まで書いて例外になった障害を握り潰す、または
        # 部分行を読み飛ばして次回に新規枠を消費すると、金庫側・台帳側の
        # どちらでも通常・full両経路で赤。電源断や2ファイル原子性は主張しない
        for fn in (open_and_run_oos,open_and_run_oos_full):
            for side in ("vault","ledger"):
                with self.subTest(fn=fn.__name__,side=side), tempfile.TemporaryDirectory() as td:
                    b=Path(td); vault=OosVault(b/"oos.jsonl"); ledger=TrialLedger(b/"trial.jsonl")
                    _seed_sp12_candidate(ledger,dataset_digest=D,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,strategy_family="orb")
                    before=ledger.ledger_path.read_bytes()
                    def run():
                        return fn(vault,D,"orb",[day()],trial_ledger=ledger,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,**KW)
                    target=vault.ledger_path if side=="vault" else ledger.ledger_path
                    with self._partial_write_failing_for(target):
                        with self.assertRaisesRegex(OSError,"synthetic partial write failure"):
                            run()
                    damaged=target.read_bytes()
                    self.assertFalse(damaged.endswith(b"\n"))
                    if side=="vault":
                        self.assertEqual(ledger.ledger_path.read_bytes(),before)
                        message="vault does not end with a newline"
                    else:
                        self.assertTrue(damaged.startswith(before))
                        self.assertEqual(vault.open_count(D),1)
                        message="does not end with a newline"
                    vault_bytes=vault.ledger_path.read_bytes()
                    with self.assertRaisesRegex(ValueError,message):
                        run()
                    self.assertEqual(target.read_bytes(),damaged)
                    self.assertEqual(vault.ledger_path.read_bytes(),vault_bytes)
    def test_hardlink_or_symlink_vault_to_trial_ledger_rejected_before_lock(self):
        # 退行: 同一ファイル判定が resolve() の一致だけに戻ると、試行台帳への
        # ハードリンク (同一inode・別パス) を金庫に渡した時にすり抜け、同一
        # ファイルの flock 二重取得で自己デッドロックするか金庫枠を消費して赤
        b=Path(self.tmp.name); src=self.ledger.ledger_path
        links=[]
        hard=b/"oos_hardlink.jsonl"; os.link(src,hard); links.append(hard)
        try:
            sym=b/"oos_symlink.jsonl"; os.symlink(src,sym); links.append(sym)
        except (OSError,NotImplementedError): pass
        before=src.read_bytes()
        for link in links:
            for fn in (open_and_run_oos,open_and_run_oos_full):
                with self.subTest(link=link.name,fn=fn.__name__):
                    vault=OosVault(link)
                    with mock.patch.object(self.ledger,"transaction",side_effect=AssertionError("lock taken")):
                        with self.assertRaisesRegex(ValueError,"trial ledger and OOS vault must be different files"):
                            fn(vault,D,"orb",[day()],trial_ledger=self.ledger,evaluator_hash="e",rule_spec_hash="r",aux_dataset_digest=AUX,rolls_digest=ROLLS,**KW)
                    self.assertEqual(src.read_bytes(),before)
                    self.assertEqual(link.read_bytes(),before)
    def test_same_file_guard_tolerates_missing_vault_file(self):
        # 退行: inode照合が未作成の金庫で FileNotFoundError を投げると、
        # 初回開封が常に失敗して赤
        self.assertFalse(self.vault.ledger_path.exists())
        rec,_=self.call(aux_dataset_digest=AUX,rolls_digest=ROLLS)
        self.assertEqual(self.vault.open_count(D),1)
    def test_vault_has_no_public_unseal_entrypoint(self):
        # 退行: 受入照合なしで枠を消費できる公開 open が戻ると赤
        self.assertFalse(hasattr(OosVault,"open"))
        self.assertEqual(self.vault.open_count(D),0)
if __name__=="__main__": unittest.main()
