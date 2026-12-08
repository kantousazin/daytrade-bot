"""GitHub Actions 用 分足取得ドライバ (U-4後半の委譲経路)。

ローカル版 (hidden_files/run_minute_union_fetch.py) との違い:
- 銘柄リストと営業日リストは ci/inputs/ の固定ファイルから読む
  (data/pit_universe.json と data/raw/daily_all は git 管理外のため)。
- 認証は環境変数 JQUANTS_API_KEY (GitHub Secrets) を data_pipeline が使う。
- 取得先は data/cache/minute/ (ワークフローが Actions キャッシュで永続化し、
  新規分は artifact として VM 側へ戻す)。

使い方: python3 ci/run_minute_fetch.py [開始インデックス] [終了インデックス(排他)]
"""
import json
import os
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
from daytrade_bot.minute_pipeline import run_minute_pipeline

if not os.environ.get("JQUANTS_API_KEY"):
    raise SystemExit("JQUANTS_API_KEY is not set (register it in GitHub Secrets)")

pit = json.loads((ROOT / "ci/inputs/pit_universe.json").read_text(encoding="utf-8"))
codes = pit["union_codes"]
days = [date.fromisoformat(line.strip())
        for line in (ROOT / "ci/inputs/trading_days.txt").read_text(encoding="utf-8").splitlines()
        if line.strip()]
start = int(sys.argv[1]) if len(sys.argv) > 1 else 0
end = int(sys.argv[2]) if len(sys.argv) > 2 else len(codes)
print(f"codes={len(codes)} days={len(days)} range={days[0]}..{days[-1]} "
      f"slice=[{start},{end})", flush=True)

CHUNK_DAYS = 30
for i, code in enumerate(codes):
    if i < start or i >= end:
        continue
    tot_f = tot_s = tot_e = 0
    digest = ""
    for j in range(0, len(days), CHUNK_DAYS):
        chunk = days[j:j + CHUNK_DAYS]
        result = run_minute_pipeline(root=ROOT, codes=[code], days=chunk)
        tot_f += result["fetched"]; tot_s += result["skipped"]
        tot_e += len(result["errors"]); digest = result["dataset_digest"]
        print(f"[{i + 1}/{len(codes)}] {code} chunk {chunk[0]}..{chunk[-1]} "
              f"fetched={result['fetched']} skipped={result['skipped']} "
              f"errors={len(result['errors'])}", flush=True)
        for e in result["errors"][:5]:
            print(f"  ERROR {e['code']} {e['date']}: {e['error']}", flush=True)
    print(f"[{i + 1}/{len(codes)}] {code} TOTAL fetched={tot_f} "
          f"skipped={tot_s} errors={tot_e} digest={digest[:12]}", flush=True)
print("DONE", flush=True)
