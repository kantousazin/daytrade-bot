"""GitHub Actions の minute-delta artifact をローカルキャッシュへマージする。

使い方: python3 ci/merge_delta.py <artifact_dir> [root]

- <artifact_dir>/minute-delta.tar.gz を root/data/cache/minute へ展開する。
- <artifact_dir>/manifest.json のエントリは「ローカルに実ファイルが存在する
  ものだけ」をローカル manifest へ統合する。Actions 側キャッシュにだけある
  ファイルのエントリまで取り込むと、実体の無いエントリでローカル manifest が
  壊れるため (単純上書きも既存エントリを失うため、いずれも禁止)。
- dataset_digest は save_manifest が再計算する。
"""
import json
import sys
import tarfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
from daytrade_bot.minute_pipeline import load_manifest, save_manifest

artifact = Path(sys.argv[1])
root = Path(sys.argv[2]) if len(sys.argv) > 2 else Path.cwd()
cache_dir = root / "data" / "cache" / "minute"
cache_dir.mkdir(parents=True, exist_ok=True)

# ローカル manifest は tar 展開より前に読み込むこと。delta tar には
# Actions 側 manifest.json が含まれており、先に展開するとローカルの
# manifest が delta 側で上書きされ、既存エントリが全て失われる
# (2026-12-09 run 48090459410 のマージで実際に発生し復旧した)。
local = load_manifest(cache_dir)

tar_path = artifact / "minute-delta.tar.gz"
if tar_path.exists():
    with tarfile.open(tar_path) as tf:
        members = [m for m in tf.getmembers()
                   if Path(m.name).name != "manifest.json"]
        tf.extractall(cache_dir, members=members, filter="data")

remote = json.loads((artifact / "manifest.json").read_text(encoding="utf-8"))
before = len(local["files"])
added = 0
for key, info in remote.get("files", {}).items():
    code, day = key.split("/", 1)
    if (cache_dir / code / f"{day}.jsonl.gz").exists():
        if key not in local["files"]:
            added += 1
        local["files"][key] = info
seen = {(q["code"], q["date"]) for q in local["quarantined"]}
for q in remote.get("quarantined", []):
    if (q["code"], q["date"]) not in seen:
        local["quarantined"].append(q)
save_manifest(cache_dir, local)
print(f"merged: files {before} -> {len(local['files'])} (+{added}), "
      f"quarantined {len(local['quarantined'])}, digest {local['dataset_digest'][:12]}")
