import copy
import json
import tempfile
import unittest
from pathlib import Path

from daytrade_bot.ein1_aux_freeze import (_aux_digest, _span_classification,
                                           audit_absent_consistency,
                                           check_ein1_gate,
                                           audit_aux_schema,
                                           build_freeze_manifest,
                                           collect_aux_files, verify_freeze_manifest)
from daytrade_bot.pit_universe import rolls_digest


def make_root(base: Path) -> Path:
    (base / "data/raw/daily_all").mkdir(parents=True)
    (base / "config").mkdir()
    rolls = [{"roll_date": "2024-12-02", "asof": "2024-11-29",
              "selected": [{"code": "11110"}, {"code": "22220"}]}]
    (base / "data/pit_universe.json").write_text(json.dumps(
        {"rolls": rolls, "union_codes": ["11110", "22220"],
         "dataset_digest": rolls_digest(rolls)}))
    (base / "data/raw/markets_calendar.json").write_text(json.dumps(
        {"fetched_on": "2026-12-07", "rows": [
            {"Date": "2024-12-09", "HolDiv": "1"},
            {"Date": "2024-12-10", "HolDiv": "1"},
            {"Date": "2024-12-10", "HolDiv": "0"}]}))
    (base / "config/blacklist.yaml").write_text("codes: []\n")
    # 窓前: 22220 不在。窓内: 重複・Vo0・C None・AdjFactor非正・Date不一致
    (base / "data/raw/daily_all/2024-12-09.json").write_text(json.dumps(
        [{"Date": "2024-12-09", "Code": "11110", "C": 987654, "Vo": 10, "AdjFactor": 1.0}]))
    (base / "data/raw/daily_all/2024-12-10.json").write_text(json.dumps([
        {"Date": "2024-12-10", "Code": "11110", "C": None, "Vo": 0, "AdjFactor": 0},
        {"Date": "2024-12-10", "Code": "11110", "C": 1, "Vo": 1, "AdjFactor": 1},
        {"Date": "2024-12-11", "Code": "22220", "C": 5, "Vo": "3", "AdjFactor": 1}]))
    (base / "data/raw/master_2024-11-29.json").write_text(json.dumps([
        {"Date": "2024-11-29", "Code": "11110", "S33": "5250", "ScaleCat": "TOPIX Core30"},
        {"Date": "2024-11-29", "Code": "22220", "S33": "", "ScaleCat": None}]))
    return base


class TestEin1(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_root(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_digest_deterministic_and_frozen_at_independent(self):
        # 退行: 凍結時刻や走査順が digest に混入すると同一在庫で digest が変わる
        a = build_freeze_manifest(self.root, frozen_at="2026-12-13T17:00+09:00")
        b = build_freeze_manifest(self.root, frozen_at="2026-12-14T00:00+09:00")
        self.assertEqual(a["aux_dataset_digest"], b["aux_dataset_digest"])
        self.assertEqual(a["file_counts"], {"blacklist": 1, "calendar": 1, "daily": 2,
                                            "master": 1, "pit_universe": 1})
        fetched = {f["category"]: f["fetched_at"] for f in a["files"]}
        self.assertEqual(fetched["calendar"], "2026-12-07")
        self.assertEqual(fetched["daily"], "unrecorded")
        self.assertTrue(verify_freeze_manifest(self.root, a)["ok"])

    def test_rolls_digest_mismatch_refused(self):
        # 退行: PiTロールの改変を照合せず凍結すると rolls と digest が食い違う
        p = self.root / "data/pit_universe.json"
        d = json.loads(p.read_text()); d["dataset_digest"] = "0" * 64
        p.write_text(json.dumps(d))
        with self.assertRaises(ValueError):
            build_freeze_manifest(self.root, frozen_at="x")

    def test_union_codes_mismatch_refused(self):
        # 退行: union と selected 和集合の不一致を素通りすると監査から銘柄が漏れる
        p = self.root / "data/pit_universe.json"
        d = json.loads(p.read_text()); d["union_codes"].append("33330")
        p.write_text(json.dumps(d))
        with self.assertRaises(ValueError):
            audit_aux_schema(self.root)

    def test_verify_changed_only(self):
        # 退行: ok 式から changed が脱落すると改ざん単独で評価が走る
        m = build_freeze_manifest(self.root, frozen_at="x")
        (self.root / "config/blacklist.yaml").write_text("codes: [1]\n")
        v = verify_freeze_manifest(self.root, m)
        self.assertFalse(v["ok"])
        self.assertEqual(v["changed"], ["config/blacklist.yaml"])
        self.assertEqual((v["missing"], v["extra"]), ([], []))

    def test_verify_missing_only(self):
        # 退行: ok 式から missing が脱落すると欠落単独で評価が走る
        m = build_freeze_manifest(self.root, frozen_at="x")
        (self.root / "data/raw/daily_all/2024-12-09.json").unlink()
        v = verify_freeze_manifest(self.root, m)
        self.assertFalse(v["ok"])
        self.assertEqual(v["missing"], ["data/raw/daily_all/2024-12-09.json"])
        self.assertEqual((v["changed"], v["extra"]), ([], []))

    def test_verify_extra_only(self):
        # 退行: ok 式から extra が脱落すると凍結後追加単独で評価が走る
        m = build_freeze_manifest(self.root, frozen_at="x")
        (self.root / "data/raw/daily_all/2024-12-11.json").write_text("[]")
        v = verify_freeze_manifest(self.root, m)
        self.assertFalse(v["ok"])
        self.assertEqual(v["extra"], ["data/raw/daily_all/2024-12-11.json"])
        self.assertEqual((v["missing"], v["changed"]), ([], []))

    def test_verify_unexpected_file_is_extra_not_exception(self):
        # 退行: 形式外ファイル混入で例外終了すると ok=False の結果が返らない
        m = build_freeze_manifest(self.root, frozen_at="x")
        (self.root / "data/raw/daily_all/latest.json").write_text("[]")
        v = verify_freeze_manifest(self.root, m)
        self.assertFalse(v["ok"])
        self.assertEqual(v["extra"], ["data/raw/daily_all/latest.json"])

    def test_verify_aux_digest_tamper_only(self):
        # 退行: aux_dataset_digest を照合しないとマニフェスト改ざんが通る
        m = build_freeze_manifest(self.root, frozen_at="x")
        m["aux_dataset_digest"] = "0" * 64
        v = verify_freeze_manifest(self.root, m)
        self.assertFalse(v["ok"])
        self.assertFalse(v["aux_dataset_digest_ok"])
        self.assertTrue(v["rolls_digest_ok"])
        self.assertEqual((v["missing"], v["changed"], v["extra"]), ([], [], []))

    def test_verify_rolls_tamper_only(self):
        # 退行: rolls_digest を照合しないとファイル一覧を揃えたロール改変が通る
        m = build_freeze_manifest(self.root, frozen_at="x")
        p = self.root / "data/pit_universe.json"
        d = json.loads(p.read_text())
        d["rolls"][0]["selected"] = [{"code": "22220"}, {"code": "11110"}]
        d["dataset_digest"] = rolls_digest(d["rolls"])
        p.write_text(json.dumps(d))
        # ファイル一覧と aux digest は改変後に揃え、rolls_digest 不一致だけを残す
        m["files"] = build_freeze_manifest(self.root, frozen_at="x")["files"]
        m["aux_dataset_digest"] = _aux_digest(m["files"], m["rolls_digest"])
        v = verify_freeze_manifest(self.root, m)
        self.assertFalse(v["ok"])
        self.assertFalse(v["rolls_digest_ok"])
        self.assertTrue(v["aux_dataset_digest_ok"])
        self.assertEqual((v["missing"], v["changed"], v["extra"]), ([], [], []))

    def test_verify_calendar_fetched_at_mismatch_only(self):
        # 退行: 実ファイル fetched_on と照合しないと取得日の書き換えが通る
        m = build_freeze_manifest(self.root, frozen_at="x")
        next(f for f in m["files"] if f["category"] == "calendar")["fetched_at"] = "2026-12-06"
        m["aux_dataset_digest"] = _aux_digest(m["files"], m["rolls_digest"])
        v = verify_freeze_manifest(self.root, m)
        self.assertFalse(v["ok"])
        self.assertFalse(v["calendar_fetched_at_ok"])
        self.assertEqual((v["missing"], v["changed"], v["extra"]), ([], [], []))

    def test_verify_malformed_manifest_refused(self):
        # 退行: 型・カテゴリ・正規パス・順序・件数・取得時刻規約の検証脱落で
        # 縮退/偽装マニフェスト (schema_version=True や末尾改行 sha 含む) が通る
        base = build_freeze_manifest(self.root, frozen_at="x")

        def entry(m, cat):
            return next(f for f in m["files"] if f["category"] == cat)

        cases = {
            "schema_bool": lambda m: m.update(schema_version=True),
            "schema_float": lambda m: m.update(schema_version=1.0),
            "frozen_at_empty": lambda m: m.update(frozen_at=" "),
            "frozen_at_missing": lambda m: m.pop("frozen_at"),
            "category_missing": lambda m: m.update(
                files=[f for f in m["files"] if f["category"] != "blacklist"]),
            "category_forged": lambda m: entry(m, "daily").update(category="master"),
            "path_traversal": lambda m: entry(m, "blacklist").update(path="data/.."),
            "unsorted": lambda m: m.update(files=m["files"][::-1]),
            "counts_mismatch": lambda m: m["file_counts"].update(daily=99),
            "fetched_recorded": lambda m: entry(m, "daily").update(
                fetched_at="2026-01-01"),
            "calendar_fetched_unrecorded": lambda m: entry(m, "calendar").update(
                fetched_at="unrecorded"),
            "sha_newline": lambda m: entry(m, "daily").update(
                sha256=entry(m, "daily")["sha256"] + "\n"),
            "extra_top_key": lambda m: m.update(extra_meta=1),
            "aux_digest_format": lambda m: m.update(
                aux_dataset_digest=m["aux_dataset_digest"] + "\n"),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name):
                m = copy.deepcopy(base)
                mutate(m)
                with self.assertRaises(ValueError):
                    verify_freeze_manifest(self.root, m)

    def test_unexpected_filename_refused(self):
        # 退行: 形式外ファイルを黙って無視すると在庫の取り違えが凍結から漏れる
        (self.root / "data/raw/daily_all/latest.json").write_text("[]")
        with self.assertRaises(ValueError):
            collect_aux_files(self.root)

    def test_master_non_regular_entry_refused_and_extra(self):
        # 退行: master のディレクトリ/壊れたリンクを無視するとマスタが静かに欠ける
        m = build_freeze_manifest(self.root, frozen_at="x")
        (self.root / "data/raw/master_2025-01-01.json").mkdir()
        with self.assertRaises(ValueError):
            collect_aux_files(self.root)
        v = verify_freeze_manifest(self.root, m)
        self.assertFalse(v["ok"])
        self.assertEqual(v["extra"], ["data/raw/master_2025-01-01.json"])

    def test_audit_counts_only(self):
        # 退行: absent/異常の数え落としや価格値の出力混入で事前監査が無効になる
        a = audit_aux_schema(self.root)
        d = a["daily"]
        self.assertEqual(d["pre_window"], {"present": 1, "absent": 1})
        self.assertEqual(d["in_window"], {"present": 2, "absent": 0})
        self.assertEqual((d["duplicate_union_rows"], d["date_mismatch"],
                          d["volume_zero"], d["volume_invalid"],
                          d["close_invalid"], d["adj_factor_invalid"]),
                         (1, 1, 1, 1, 1, 1))
        self.assertEqual(d["absent_by_code"], {"11110": 0, "22220": 1})
        self.assertEqual((a["master"]["s33_missing"], a["master"]["scale_cat_missing"]), (1, 1))
        self.assertEqual(a["master"]["s33_counts"], {"5250": 1})
        self.assertEqual(a["calendar"]["duplicate_dates"], 1)
        self.assertFalse(a["schema_ok"])
        self.assertNotIn("987654", json.dumps(a))


def write_daily(root: Path, day: str, codes) -> None:
    (root / f"data/raw/daily_all/{day}.json").write_text(json.dumps(
        [{"Date": day, "Code": c, "C": 100, "Vo": 10, "AdjFactor": 1.0}
         for c in codes]))


def write_master(root: Path, day: str, codes) -> None:
    (root / f"data/raw/master_{day}.json").write_text(json.dumps(
        [{"Date": day, "Code": c, "S33": "5250", "ScaleCat": "TOPIX Core30"}
         for c in codes]))


def make_span_root(base: Path) -> Path:
    """正常系: prefix/suffix absent は非選定ロール期間のみ、全必須列は有効値。

    R1 [12-10, 12-12) selected=11110/33330/44440、R2 [12-12, 12-16]
    selected=11110/22220。22220 は 12-11 まで prefix、44440 は 12-12 から
    suffix、33330 は全日実在 (非選定の R2 期間も実在)。
    """
    (base / "data/raw/daily_all").mkdir(parents=True)
    (base / "config").mkdir()
    rolls = [{"roll_date": "2024-12-10", "asof": "2024-12-09",
              "selected": [{"code": c} for c in ("11110", "33330", "44440")]},
             {"roll_date": "2024-12-12", "asof": "2024-12-11",
              "selected": [{"code": c} for c in ("11110", "22220")]}]
    (base / "data/pit_universe.json").write_text(json.dumps(
        {"rolls": rolls, "union_codes": ["11110", "22220", "33330", "44440"],
         "dataset_digest": rolls_digest(rolls)}))
    days = ("2024-12-05", "2024-12-06", "2024-12-09", "2024-12-10",
            "2024-12-11", "2024-12-12", "2024-12-13", "2024-12-16")
    (base / "data/raw/markets_calendar.json").write_text(json.dumps(
        {"fetched_on": "2026-12-07",
         "rows": [{"Date": d, "HolDiv": "1"} for d in days]}))
    (base / "config/blacklist.yaml").write_text("codes: []\n")
    for d in days[:4]:
        write_daily(base, d, ("11110", "33330", "44440"))
    write_daily(base, "2024-12-11", ("11110", "22220", "33330", "44440"))
    for d in days[5:]:
        write_daily(base, d, ("11110", "22220", "33330"))
    write_master(base, "2024-12-09", ("11110", "33330", "44440"))
    write_master(base, "2024-12-11", ("11110", "22220", "33330"))
    write_master(base, "2024-12-13", ("11110", "22220", "33330"))
    return base


class TestEin1AbsentConsistency(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = make_span_root(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def test_prefix_suffix_only_is_consistent(self):
        # 退行: 非選定期間の先頭/末尾absentを異常欠損と混同すると正当な区間で止まる
        a = audit_absent_consistency(self.root)
        self.assertTrue(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["daily_absent_spans"]["22220"]["prefix_absent"], 4)
        self.assertEqual(a["daily_absent_spans"]["44440"]["suffix_absent"], 3)
        self.assertNotIn("11110", a["daily_absent_spans"])
        self.assertEqual(a["adj_factor_missing_boundaries"], 0)
        self.assertEqual(a["selected_absent_in_window_roll_periods"], 0)
        self.assertEqual(a["pre_window_selected_absent"],
                         {"roll_date": "2024-12-10", "business_days": 3,
                          "selected_absent": 0})
        self.assertTrue(audit_aux_schema(self.root)["schema_ok"])

    def test_adj_factor_missing_boundary_only(self):
        # 退行: 単調末尾不在境界を異常扱い/隠蔽すると裁定規則と件数が壊れる
        write_daily(self.root, "2024-12-10", ("11110", "33330"))
        write_daily(self.root, "2024-12-11", ("11110", "22220", "33330"))
        a = audit_absent_consistency(self.root)
        self.assertTrue(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["adj_factor_missing_boundaries"], 1)
        self.assertEqual(a["suffix_untradable_boundaries"], 1)
        self.assertEqual(a["anomalous_adj_factor_missing_boundaries"], 0)
        self.assertEqual(a["rolls"][0]["selected_absent_in_window_roll_period"], 2)
        self.assertEqual(a["daily_absent_spans"]["44440"]["interior_absent"], 0)

    def test_interior_absent_only(self):
        # 退行: 中間欠落を先頭/末尾に丸めると異常欠損が整合扱いになる
        write_daily(self.root, "2024-12-13", ("11110", "22220"))  # 非選定 33330
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["daily_absent_spans"]["33330"]["interior_absent"], 1)
        self.assertEqual(a["adj_factor_missing_boundaries"], 0)

    def test_master_interior_absent_only(self):
        # 退行: マスタ中間欠落を見逃すと月次スナップショットの欠損が整合扱いになる
        write_master(self.root, "2024-12-11", ("11110", "22220"))  # 非選定 33330
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["master_absent_spans"]["33330"]["interior_absent"], 1)
        self.assertEqual(a["adj_factor_missing_boundaries"], 0)

    def test_selected_not_in_asof_master_only(self):
        # 退行: asofマスタ不在の選定を見逃すと業種/TOPIX500 入力が組めない
        write_master(self.root, "2024-12-09", ("33330", "44440"))
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["rolls"][0]["selected_not_in_master"], ["11110"])
        self.assertEqual(a["daily_dates"]["missing_business_in_range"], [])

    def test_selected_absent_daily_asof_only(self):
        # 退行: asof日足不在の選定を見逃すと選定根拠の入力が実在しないまま通る
        for d in ("2024-12-05", "2024-12-06", "2024-12-09"):
            write_daily(self.root, d, ("11110", "33330"))
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["rolls"][0]["selected_absent_daily_asof"], ["44440"])
        self.assertEqual(a["adj_factor_missing_boundaries"], 0)
        self.assertEqual(a["pre_window_selected_absent"]["selected_absent"], 3)

    def test_calendar_gap_only(self):
        # 退行: 営業日ファイル欠落を見逃すと前営業日の参照が静かにずれる
        (self.root / "data/raw/daily_all/2024-12-06.json").unlink()  # 窓前
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["daily_dates"]["missing_business_in_range"], ["2024-12-06"])
        self.assertEqual(a["adj_factor_missing_boundaries"], 0)

    def test_non_business_daily_only(self):
        # 退行: 非営業日日足の混入を見逃すと営業日列と在庫が食い違う
        write_daily(self.root, "2024-12-14", ("11110", "22220", "33330"))
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["daily_dates"]["non_business"], ["2024-12-14"])
        self.assertEqual(a["adj_factor_missing_boundaries"], 0)

    def test_calendar_duplicate_only(self):
        # 退行: 同一日付の営業日/非営業日矛盾重複を営業日扱いして素通りする
        p = self.root / "data/raw/markets_calendar.json"
        d = json.loads(p.read_text())
        d["rows"].append({"Date": "2024-12-10", "HolDiv": "0"})
        p.write_text(json.dumps(d))
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["calendar"], {"duplicate_dates": 1, "invalid_holdiv": 0})

    def test_calendar_invalid_holdiv_only(self):
        # 退行: 想定外 HolDiv を非営業日に丸めるとカレンダー破損が整合扱いになる
        p = self.root / "data/raw/markets_calendar.json"
        d = json.loads(p.read_text())
        d["rows"].append({"Date": "2024-12-14", "HolDiv": "9"})
        p.write_text(json.dumps(d))
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["calendar"], {"duplicate_dates": 0, "invalid_holdiv": 1})
        self.assertFalse(audit_aux_schema(self.root)["schema_ok"])

    def test_final_roll_period_daily_missing_only(self):
        # 退行: 最終ロール以降の日足丸ごと欠落を範囲内照合だけで見逃す
        for d in ("2024-12-12", "2024-12-13", "2024-12-16"):
            (self.root / f"data/raw/daily_all/{d}.json").unlink()
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertFalse(a["structure"]["daily_last_at_or_after_final_roll_date"])
        self.assertEqual(a["daily_dates"]["missing_business_in_range"], [])
        self.assertEqual(a["adj_factor_missing_boundaries"], 0)

    def test_roll_date_order_violation_only(self):
        # 退行: roll_date 逆順を素通りすると有効ロールの決定が不定になる
        p = self.root / "data/pit_universe.json"
        d = json.loads(p.read_text())
        d["rolls"] = d["rolls"][::-1]
        d["dataset_digest"] = rolls_digest(d["rolls"])
        p.write_text(json.dumps(d))
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["structure"]["roll_date_order_violations"], 1)
        self.assertEqual(a["adj_factor_missing_boundaries"], 0)

    def test_asof_not_before_roll_date_only(self):
        # 退行: asof >= roll_date を素通りすると当月情報の先読みが整合扱いになる
        p = self.root / "data/pit_universe.json"
        d = json.loads(p.read_text())
        d["rolls"][0]["asof"] = "2024-12-10"
        d["dataset_digest"] = rolls_digest(d["rolls"])
        p.write_text(json.dumps(d))
        write_master(self.root, "2024-12-10", ("11110", "33330", "44440"))
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        self.assertEqual(a["structure"]["asof_not_before_roll_date"], ["2024-12-10"])
        self.assertEqual(a["adj_factor_missing_boundaries"], 0)

    def test_pre_window_selected_absent_is_count_only(self):
        # 退行: 窓前 absent を数えないと RVOL ウォームアップ不足が確認できない
        write_daily(self.root, "2024-12-05", ("11110", "33330"))
        a = audit_absent_consistency(self.root)
        self.assertTrue(a["consistent_with_exclusion_rules"])  # 件数出力のみ
        self.assertEqual(a["pre_window_selected_absent"]["selected_absent"], 1)

    def test_malformed_selected_refused(self):
        # 退行: 4文字コード混入を素通りすると5文字正準の照合が静かに外れる
        p = self.root / "data/pit_universe.json"
        d = json.loads(p.read_text())
        d["rolls"][0]["selected"] = [{"code": "1111"}]
        d["dataset_digest"] = rolls_digest(d["rolls"])
        p.write_text(json.dumps(d))
        with self.assertRaises(ValueError):
            audit_absent_consistency(self.root)

    def test_anomalous_boundary_reappearance_and_master_residual(self):
        # 退行: 再出現/後続マスタ残存を末尾不在に丸めると異常欠損が通る
        write_daily(self.root, "2024-12-10", ("11110", "33330"))
        a = audit_absent_consistency(self.root)  # 44440 は 12-11 に再出現
        self.assertEqual(a["anomalous_adj_factor_missing_boundaries"], 1)
        self.assertFalse(a["consistent_with_exclusion_rules"])
        write_daily(self.root, "2024-12-11", ("11110", "22220", "33330"))
        for d in ("2024-12-11", "2024-12-13"):
            write_master(self.root, d, ("11110", "22220", "33330", "44440"))
        a = audit_absent_consistency(self.root)
        self.assertEqual(a["anomalous_adj_factor_missing_boundaries"], 1)
        self.assertEqual(a["suffix_untradable_boundaries"], 0)
        self.assertFalse(a["consistent_with_exclusion_rules"])

    def test_volume_zero_prev_is_not_boundary_and_schema_ok(self):
        # 退行: Vo=0 前日を有効終値とみなす/異常化すると境界過大・正当表現で停止
        p = self.root / "data/raw/daily_all/2024-12-09.json"
        rows = json.loads(p.read_text())
        next(r for r in rows if r["Code"] == "44440")["Vo"] = 0
        p.write_text(json.dumps(rows))
        write_daily(self.root, "2024-12-10", ("11110", "33330"))
        write_daily(self.root, "2024-12-11", ("11110", "22220", "33330"))
        self.assertEqual(audit_absent_consistency(self.root)
                         ["adj_factor_missing_boundaries"], 0)
        a = audit_aux_schema(self.root)
        self.assertEqual(a["daily"]["volume_zero"], 1)
        self.assertTrue(a["schema_ok"])

    def test_schema_ok_single_injections(self):
        # 退行: schema_ok から条件が脱落しても同時注入では見逃すため単独検証
        def daily(root, fn):
            p = root / "data/raw/daily_all/2024-12-10.json"
            rows = json.loads(p.read_text()); fn(rows); p.write_text(json.dumps(rows))
        def master(root, fn):
            p = root / "data/raw/master_2024-12-09.json"
            rows = json.loads(p.read_text()); fn(rows); p.write_text(json.dumps(rows))
        def cal(root, row):
            p = root / "data/raw/markets_calendar.json"
            d = json.loads(p.read_text()); d["rows"].append(row)
            p.write_text(json.dumps(d))
        cases = {
            "daily_duplicate_union_rows": lambda r: daily(r, lambda x: x.append(dict(x[0]))),
            "daily_date_mismatch": lambda r: daily(r, lambda x: x[0].update(Date="2024-12-11")),
            "daily_volume_invalid": lambda r: daily(r, lambda x: x[0].update(Vo=-1)),
            "daily_close_invalid": lambda r: daily(r, lambda x: x[0].update(C=None)),
            "daily_adj_factor_invalid": lambda r: daily(r, lambda x: x[0].update(AdjFactor=0)),
            "master_duplicate_union_rows": lambda r: master(r, lambda x: x.append(dict(x[0]))),
            "master_date_mismatch": lambda r: master(r, lambda x: x[0].update(Date="2024-12-10")),
            "master_s33_missing": lambda r: master(r, lambda x: x[0].update(S33="")),
            "master_scale_cat_missing": lambda r: master(r, lambda x: x[0].update(ScaleCat=None)),
            "master_s33_invalid": lambda r: master(r, lambda x: x[0].update(S33="-")),
            "master_scale_cat_invalid": lambda r: master(r, lambda x: x[0].update(ScaleCat="Core30")),
            "calendar_duplicate_dates": lambda r: cal(r, {"Date": "2024-12-10", "HolDiv": "0"}),
            "calendar_invalid_holdiv": lambda r: cal(r, {"Date": "2024-12-14", "HolDiv": "9"}),
        }
        for name, mutate in cases.items():
            with self.subTest(name=name), tempfile.TemporaryDirectory() as t:
                root = make_span_root(Path(t)); mutate(root)
                a = audit_aux_schema(root)
                section, key = name.split("_", 1)
                self.assertEqual(a[section][key], 1)
                self.assertFalse(a["schema_ok"])

    def test_window_coverage_flags_and_empty_selected(self):
        # 退行: 窓先頭ロール/日足範囲端/空selected未検証で評価不能在庫が通る
        p = self.root / "data/pit_universe.json"
        d = json.loads(p.read_text())
        d["rolls"] = d["rolls"][1:]; d["union_codes"] = ["11110", "22220"]
        d["dataset_digest"] = rolls_digest(d["rolls"]); p.write_text(json.dumps(d))
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["structure"]["first_roll_at_or_before_window_start"])
        self.assertFalse(a["consistent_with_exclusion_rules"])
        d["rolls"][0]["selected"] = []
        d["dataset_digest"] = rolls_digest(d["rolls"]); p.write_text(json.dumps(d))
        with self.assertRaises(ValueError):
            audit_absent_consistency(self.root)

    def test_daily_range_flags_span_all_absent_and_gate(self):
        # 退行: 範囲端フラグ/all_absent/前提ゲート脱落で片落ち在庫が通る
        self.assertEqual(_span_classification(["2024-12-10"], set())["all_absent"], 1)
        m = build_freeze_manifest(self.root, frozen_at="x")
        self.assertTrue(check_ein1_gate(self.root, m)["ok"])
        for d in ("2024-12-05", "2024-12-06", "2024-12-09"):
            (self.root / f"data/raw/daily_all/{d}.json").unlink()
        a = audit_absent_consistency(self.root)
        self.assertFalse(a["structure"]["daily_first_before_window_start"])
        self.assertFalse(a["consistent_with_exclusion_rules"])
        with tempfile.TemporaryDirectory() as t:
            root = make_span_root(Path(t))
            for d in ("2024-12-10", "2024-12-11", "2024-12-12",
                      "2024-12-13", "2024-12-16"):
                (root / f"data/raw/daily_all/{d}.json").unlink()
            rolls = [{"roll_date": "2024-12-06", "asof": "2024-12-05",
                      "selected": [{"code": c}
                                   for c in ("11110", "33330", "44440")]}]
            (root / "data/pit_universe.json").write_text(json.dumps(
                {"rolls": rolls, "union_codes": ["11110", "33330", "44440"],
                 "dataset_digest": rolls_digest(rolls)}))
            write_master(root, "2024-12-05", ("11110", "33330", "44440"))
            a = audit_absent_consistency(root)
            self.assertFalse(a["structure"]["daily_last_at_or_after_window_start"])
            self.assertTrue(a["structure"]["daily_last_at_or_after_final_roll_date"])
            self.assertFalse(a["consistent_with_exclusion_rules"])

    def test_empty_calendar_refused(self):
        # 退行: 空カレンダーを監査単体で正常扱いすると営業日列なしで通る
        (self.root / "data/raw/markets_calendar.json").write_text(
            json.dumps({"fetched_on": "2026-12-07", "rows": []}))
        with self.assertRaises(ValueError):
            audit_aux_schema(self.root)


if __name__ == "__main__":
    unittest.main()
