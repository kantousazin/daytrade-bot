"""EIN-5②: 実データ用OOS CLIの土台 (正規パス固定・読み取り専用の状態表示)。

目的 (EIN-5②):
  試行台帳 (data/trial_ledger.jsonl) と OOS金庫 (data/oos_vault.jsonl) を
  別パスの組で開くと、空の台帳・金庫から数え直すことになり、OOS開封上限
  (全体4回・同一系統2回) や DSR 母数のカウンタが実質リセットされる。
  これを防ぐため、本CLIは台帳・金庫を g1_runner.canonical_oos_ledgers
  (絶対パスの project_root を resolve() し、その data/ 配下の正規の組を返す)
  経由でのみ開く。

パス上書き引数は意図的に持たない:
  --ledger／--vault／--ledger-path／--vault-path 等、台帳・金庫の位置を
  変える引数は定義しない。パスを受け取る引数は --project-root (絶対パス
  必須) だけで、相対・空・None は canonical_oos_ledgers の ValueError を
  そのまま伝播させる (本モジュールで独自に緩めない)。
  引数一覧は tests/test_ein5_oos_cli.py で固定している。

範囲 (含まないもの):
  - 現時点のサブコマンドは読み取り専用の ``status`` だけ。
  - OOS を開封・実行するサブコマンドは未実装。実データ初回実行の許可と
    正式ランナー仕様の確定が前提のため、それまでは作らない (作ると未許可の
    開封経路が増える)。開封・実行サブコマンドを、本CLIへ
    canonical_oos_ledgers 経由の組だけで追加した時点が EIN-5② の完了条件。
  - 実データ実行・実口座接続・実発注は含まない。
  - status は台帳・金庫のファイルもディレクトリも作らない (存在しなければ
    件数0として扱う)。

置き場所: ci/ein3_official_runner.py と同様に src 外の ci/ に置き、
sys.path へ <repo>/src を入れて daytrade_bot を読む (ci はパッケージでない)。
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from daytrade_bot.ein4_digest_gate import count_oos_unseals  # noqa: E402
from daytrade_bot.g1_runner import OosVault, canonical_oos_ledgers  # noqa: E402
from daytrade_bot.trial_ledger import TrialLedger  # noqa: E402


def resolve_canonical_ledgers(project_root: str) -> tuple[TrialLedger, OosVault]:
    """正規の (試行台帳, OOS金庫) の組を返す。

    canonical_oos_ledgers へそのまま委譲する。相対パス・空・None は
    そちらの ValueError を伝播させる。構築だけではファイルを作らない。
    """
    return canonical_oos_ledgers(project_root)


def _count_all_oos_unseals(records: list[dict]) -> int:
    """全 dataset_digest 合計の oos_unseal 件数。

    digest 無しの公開集計APIは無いため、記録に現れる dataset_digest ごとに
    単一の集計規則 count_oos_unseals を適用して合計する (独自の数え方は
    作らない)。不正な digest は count_oos_unseals の ValueError で止まる。
    """
    digests = []
    for r in records:
        if r.get("kind") == "oos_unseal":
            d = r.get("dataset_digest")
            if d not in digests:
                digests.append(d)
    return sum(count_oos_unseals(records, d) for d in digests)


def ledger_status(project_root: str) -> dict:
    """正規の台帳・金庫の状態を読み取り専用で返す。

    読み取りは既存の TrialLedger._records／OosVault._records (共有ロック・
    末尾改行必須・壊れた行は ValueError の fail-closed 読み取り) を使う。
    どちらもファイルが無ければ空を返し、ファイル・ディレクトリを作らない。
    """
    ledger, vault = resolve_canonical_ledgers(project_root)
    vault_records = vault._records()
    return {
        "project_root": str(Path(project_root).resolve()),
        "trial_ledger_path": str(ledger.ledger_path),
        "oos_vault_path": str(vault.ledger_path),
        "trial_records": len(ledger._records()),
        "oos_opens_total": _count_all_oos_unseals(vault_records),
    }


def build_parser() -> argparse.ArgumentParser:
    """CLI パーサ。パス上書き引数 (--ledger／--vault 等) は定義しない。"""
    parser = argparse.ArgumentParser(
        prog="oos_cli",
        description="EIN-5② OOS CLI (正規パス固定・読み取り専用)")
    sub = parser.add_subparsers(dest="command", required=True)
    status = sub.add_parser(
        "status", help="正規の試行台帳・OOS金庫の件数を JSON で表示する")
    status.add_argument(
        "--project-root", required=True,
        help="プロジェクトの絶対パス (台帳・金庫は <root>/data/ 固定)")
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    if args.command == "status":
        try:
            result = ledger_status(args.project_root)
        except ValueError as e:
            print(f"oos_cli: error: {e}", file=sys.stderr)
            return 2
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    # required=True の subparsers なので到達しない (fail-closed)。
    print(f"oos_cli: error: unknown command {args.command!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
