"""U-4追補: 母集団の PiT 規約の監査テスト.

各テストは「どの退行で赤になるか」を docstring 先頭行に明記する。

完了条件の対応:
  - 過去時点で実在した後の上場廃止銘柄が基準を満たす月のロールに選出
    されること (既存 test_pit_universe.test_delisted_after_asof_is_selected
    の観点を変え、top_n=1 の競合下で固定する)
  - ウォームアップ未満の IPO 銘柄が月初ロールから除外されること
    (境界の両側: ちょうど warmup_days は入り、warmup_days-1 は除外)
  - 固定時点の指数構成リスト・最新銘柄スナップショットへの参照が
    コード上に存在しないこと (ソース走査ガード)

today の用途は目視確認済み: pit_universe.py 内の today は取引カレンダー
の鮮度検証 (_load_calendar / _validate_calendar / _check_specs_not_future)
専用であり、銘柄マスタの取得日決定には使われていない (マスタ取得は
run_pit_rolls の {"date": spec.asof} のみ)。そのため走査ガードでは
today 自体は禁止せず、マスタ取得が全て date 指定付きであることを固定する。
"""
import ast
import re
import unittest
from pathlib import Path

from daytrade_bot.pit_universe import build_roll

ASOF = "2025-06-30"
DATES = ["2025-06-26", "2025-06-27", ASOF]  # liquidity_days=2 で使う

PIT_SOURCE = (Path(__file__).resolve().parents[1] / "src" / "daytrade_bot"
              / "pit_universe.py")


def master(code, name="X", mkt="0111", prod="011", dt=ASOF):
    return {"Date": dt, "Code": code, "CoName": name, "Mkt": mkt,
            "ProdCat": prod, "ScaleCat": "TOPIX Mid400"}


def bar(code, va, close=1000.0, dt=ASOF):
    return {"Date": dt, "Code": code, "Va": va, "C": close, "Vo": 1000,
            "AdjC": close / 2}  # AdjC は使わせない


def window(codes_va, dates=DATES):
    return {d: [bar(c, va, dt=d) for c, va in codes_va] for d in dates}


KW = dict(top_n=100, liquidity_days=2, warmup_days=3,
          warmup_lookback_days=3, asof=ASOF)


class TestNoCurrentSnapshotReference(unittest.TestCase):
    """ソース走査ガード: PiT 選定経路が「現在」へ依存していないこと."""

    @classmethod
    def setUpClass(cls):
        cls.src = PIT_SOURCE.read_text(encoding="utf-8")
        # docstring は「指数構成への依存は禁止」等の規約文を含むため走査対象
        # から外し、識別子と docstring 以外の文字列リテラルだけを集める
        tree = ast.parse(cls.src)
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef,
                                 ast.AsyncFunctionDef)):
                body = node.body
                if (body and isinstance(body[0], ast.Expr)
                        and isinstance(body[0].value, ast.Constant)
                        and isinstance(body[0].value.value, str)):
                    node.body = body[1:]
        tokens = []
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                tokens.append(node.id)
            elif isinstance(node, ast.Attribute):
                tokens.append(node.attr)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                tokens.append(node.value)
        cls.code_tokens = "\n".join(tokens)

    def test_no_index_constituent_reference(self):
        """退行: TOPIX等の指数構成リストを母集団・選定に使うコードが混入する"""
        for token in ("constituent", "index_member", "指数構成",
                      "TOPIX500構成", "topix500_codes"):
            self.assertNotIn(token, self.code_tokens,
                             f"index constituent reference leaked: {token}")

    def test_master_fetch_always_asof_dated(self):
        """退行: 日付なしの最新マスタ取得 (現時点スナップショット) が混入し、
        asof 後に上場廃止した銘柄が過去ロールから消える"""
        occurrences = [m.start() for m in
                       re.finditer(r"/v2/equities/master", self.src)]
        self.assertGreaterEqual(len(occurrences), 1,
                                "master fetch itself must exist")
        for pos in occurrences:
            snippet = self.src[pos:pos + 80]
            self.assertIn('{"date": spec.asof}', snippet,
                          f"master fetch without asof date: {snippet!r}")

    def test_no_latest_listing_endpoint(self):
        """退行: 現時点の上場一覧エンドポイント (listed/info 等) への参照が混入する"""
        for token in ("listed/info", "listed_info"):
            self.assertNotIn(token, self.code_tokens,
                             f"current listing reference leaked: {token}")


class TestPopulationIsAsofOnly(unittest.TestCase):
    def test_code_absent_from_asof_master_never_selected(self):
        """退行: asof 時点マスタに無い銘柄 (現在は上場していても asof 時点に
        存在しない銘柄) のバーが窓にあるだけで母集団・selected へ混入する"""
        rows = [master("22220", "存続")]
        w = window([("22220", 1e9), ("99990", 9e11)])  # 99990 は master に無い
        roll = build_roll(rows, w, **KW)
        self.assertEqual(roll["population_count"], 1)
        self.assertEqual([e["code"] for e in roll["selected"]], ["22220"])

    def test_delisted_after_asof_wins_top_n_slot(self):
        """退行: 現時点マスタ基準に置き換わると、asof 後に上場廃止した銘柄が
        流動性1位でも top_n=1 の枠を取れずサバイバーシップバイアスが戻る"""
        rows = [master("11110", "廃止予定"), master("22220", "存続")]
        w = window([("11110", 9e9), ("22220", 1e9)])
        roll = build_roll(rows, w, **{**KW, "top_n": 1})
        self.assertEqual([e["code"] for e in roll["selected"]], ["11110"])

    def test_warmup_boundary_both_sides(self):
        """退行: ウォームアップ境界がずれる (ちょうど warmup_days の銘柄が
        落ちる、または warmup_days-1 の新規上場銘柄がすり抜ける)"""
        rows = [master("11110", "境界ちょうど"), master("22220", "境界未満"),
                master("33330", "存続")]
        w = window([("33330", 1e9)])
        # 11110: 全3日にバー実在 = warmup_days(3) ちょうど
        for d in DATES:
            w[d].append(bar("11110", 5e9, dt=d))
        # 22220: 2日だけ実在 = warmup_days-1
        for d in DATES[1:]:
            w[d].append(bar("22220", 9e11, dt=d))
        roll = build_roll(rows, w, **KW)
        selected = [e["code"] for e in roll["selected"]]
        self.assertIn("11110", selected)
        self.assertNotIn("22220", selected)
        self.assertEqual(roll["warmup_excluded"], ["2222"])


if __name__ == "__main__":
    unittest.main()
