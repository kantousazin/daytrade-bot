"""J-Quants 取得パイプライン (フェーズ0 データ基盤).

流れ:
  1. 銘柄マスタ (最新) を取得し data/raw/ に保存。東証プライム (Mkt=0111) かつ
     商品区分 011 (内国株) をユニバース母集団とする。
  2. 直近 LIQUIDITY_DAYS 営業日の全銘柄日足 (日付指定) から売買代金 Va の平均を求め、
     流動性ランキングを作る (PLAN タスク U-1 の「売買代金ランキング」に対応)。
  3. ブラックリストを universe.filter_universe で除外してから上位 TOP_N 銘柄を採用する。
  4. 採用銘柄の日足 HISTORY_YEARS 年分を data/cache/daily/<5桁コード>.json に保存する。

再取得可能性:
  - raw / cache はファイルが存在すれば再利用する (force=True で再取得)。
  - 取得ログは data/fetch_log.jsonl に1行1イベントで追記する。

認証は custom.jquants ヘルパー (bin/jquants.py) の fetch() をそのまま使う。
キー自体には触れない。レート制限 (Light: 60回/分) に対しては呼び出し間に
PACE_SECONDS の間隔を置き、429 の場合は RETRY_WAIT_SECONDS 待って再試行する。

例外: 環境変数 JQUANTS_API_KEY が設定されている環境 (GitHub Actions 等、
Muse の資格情報基盤が無い場所) では、ヘルパーを使わず x-api-key ヘッダーで
直接 API を叩く (_fetch_with_api_key)。環境変数が無ければ従来経路のみで、
この分岐が既存動作を変えることはない。
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path

from .join_guard import index_unique
from .universe import filter_universe

JQ_HELPER = Path.home() / "workspace/custom-connectors/custom.jquants/bin/jquants.py"
JQ_BASE = "https://api.jquants.com"
PRIME_MARKET_CODE = "0111"          # 東証プライム
DOMESTIC_STOCK_PRODCAT = "011"      # 内国株
LIQUIDITY_DAYS = 20                 # 流動性判定に使う直近営業日数
TOP_N = 100                         # 採用銘柄数
HISTORY_YEARS = 5                   # 日足の取得年数 (Lightプランの範囲)
REFERENCE_CODE = "72030"            # 営業日カレンダーの参照銘柄 (トヨタ)
PACE_SECONDS = 1.1                  # 60回/分を超えないための呼び出し間隔
RETRY_WAIT_SECONDS = 65             # 429 時の待機 (CONNECTOR.md の指示: 1分以上)
MAX_RETRIES = 3


def _load_jquants():
    spec = importlib.util.spec_from_file_location("jquants_helper", JQ_HELPER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        raise RuntimeError("redirect refused, verify the endpoint")


def _fetch_with_api_key(path: str, params: dict, api_key: str, opener=None) -> list:
    """JQUANTS_API_KEY (GitHub Secrets 等) で直接叩く経路。ヘルパー fetch() と
    同じ意味論: 日付パラメータは YYYYMMDD 化、pagination_key を辿って行を連結。
    opener はテスト差し替え用 (既定はリダイレクト拒否の実 opener)。"""
    params = {k: (v.replace("-", "") if k in ("date", "from", "to") and isinstance(v, str) else v)
              for k, v in params.items()}
    if opener is None:
        opener = urllib.request.build_opener(_NoRedirect())
    out, key = [], None
    while True:
        q = dict(params)
        if key:
            q["pagination_key"] = key
        url = JQ_BASE + path + ("?" + urllib.parse.urlencode(q) if q else "")
        req = urllib.request.Request(url, headers={"x-api-key": api_key})
        with opener.open(req, timeout=60) as r:
            data = json.loads(r.read().decode("utf-8"))
        if isinstance(data, dict):
            rows = next((v for v in data.values() if isinstance(v, list)), None)
            if rows is None:
                return data
            out.extend(rows)
            key = data.get("pagination_key")
            if not key:
                return out
        else:
            return data


def project_root() -> Path:
    here = Path(__file__).resolve()
    for parent in here.parents:
        if (parent / "pyproject.toml").exists() and (parent / "config" / "blacklist.yaml").exists():
            return parent
    return Path.cwd()


def to_local_code(code5: str) -> str:
    """J-Quants の5桁コード (末尾0) を通常の4桁コードへ。"""
    code5 = str(code5).strip()
    return code5[:4] if len(code5) == 5 and code5.endswith("0") else code5


@dataclass
class Fetcher:
    """レート制限を守る取得ラッパー。last_call で間隔を管理する。"""
    _jq: object = field(default=None, repr=False)
    _last: float = field(default=0.0, repr=False)
    log: list[dict] = field(default_factory=list)

    def _mod(self):
        if self._jq is None:
            self._jq = _load_jquants()
        return self._jq

    def fetch(self, path: str, params: dict) -> list:
        api_key = os.environ.get("JQUANTS_API_KEY")
        attempt = 0
        while True:
            wait = PACE_SECONDS - (time.monotonic() - self._last)
            if wait > 0:
                time.sleep(wait)
            try:
                if api_key:
                    result = _fetch_with_api_key(path, dict(params), api_key)
                else:
                    result = self._mod().fetch(path, dict(params))
                self._last = time.monotonic()
                if not isinstance(result, list):
                    raise RuntimeError(f"unexpected response for {path}: {type(result)}")
                return result
            except urllib.error.HTTPError as e:
                self._last = time.monotonic()
                if e.code == 429 and attempt < MAX_RETRIES:
                    attempt += 1
                    self.log.append({"event": "rate_limited", "path": path, "params": params,
                                     "wait_seconds": RETRY_WAIT_SECONDS, "attempt": attempt})
                    time.sleep(RETRY_WAIT_SECONDS)
                    continue
                raise


def _save_json(path: Path, obj) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")


def _load_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def select_universe(master_rows: list[dict], avg_value_by_code5: dict[str, float],
                    top_n: int = TOP_N) -> dict:
    """マスタ＋流動性から採用銘柄を決める純粋関数 (テスト対象)。

    - 母集団: プライム (Mkt=0111) かつ 内国株 (ProdCat=011)
    - 流動性: avg_value_by_code5 (直近営業日の平均売買代金) の降順
    - ブラックリスト: 4桁コードで universe.filter_universe に通し、除外を先に確定させる
    """
    population = [r for r in master_rows
                  if r.get("Mkt") == PRIME_MARKET_CODE and r.get("ProdCat") == DOMESTIC_STOCK_PRODCAT]
    local_codes = [to_local_code(r["Code"]) for r in population]
    kept_local, dropped_local = filter_universe(local_codes)
    dropped_set = set(dropped_local)
    # m:1 結合ガード (D-1 ③): 重複ローカルコードの無言上書きを禁止する
    by_local = index_unique(population, lambda r: to_local_code(r["Code"]),
                              name="master population")
    ranked = sorted(
        (c for c in kept_local if by_local[c]["Code"] in avg_value_by_code5),
        key=lambda c: avg_value_by_code5[by_local[c]["Code"]],
        reverse=True,
    )
    selected = ranked[:top_n]
    return {
        "population_count": len(population),
        "blacklisted_dropped": sorted(dropped_set),
        "selected": [
            {
                "code": by_local[c]["Code"],
                "code_local": c,
                "name": by_local[c].get("CoName", ""),
                "avg_trading_value_yen": avg_value_by_code5[by_local[c]["Code"]],
            }
            for c in selected
        ],
    }


def run_pipeline(root: Path | None = None, force: bool = False,
                 top_n: int = TOP_N, liquidity_days: int = LIQUIDITY_DAYS) -> dict:
    root = root or project_root()
    data_dir = root / "data"
    raw_dir = data_dir / "raw"
    cache_dir = data_dir / "cache" / "daily"
    cache_dir.mkdir(parents=True, exist_ok=True)
    fetcher = Fetcher()
    run_log: list[dict] = []

    def log(event: dict) -> None:
        event = {"ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **event}
        run_log.append(event)
        with open(data_dir / "fetch_log.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")

    today = date.today()

    # 1) マスタ
    master_rows = fetcher.fetch("/v2/equities/master", {})
    master_date = master_rows[0]["Date"] if master_rows else None
    _save_json(raw_dir / f"master_{master_date}.json", master_rows)
    log({"event": "master_fetched", "date": master_date, "rows": len(master_rows)})

    # 2) 営業日カレンダー (参照銘柄の直近バーから)
    ref_from = (today - timedelta(days=70)).isoformat()
    ref_rows = fetcher.fetch("/v2/equities/bars/daily",
                             {"code": REFERENCE_CODE, "from": ref_from, "to": today.isoformat()})
    trading_days = sorted({r["Date"] for r in ref_rows})[-liquidity_days:]
    log({"event": "trading_days", "days": trading_days})

    # 3) 流動性: 日付指定で全銘柄日足を取得し Va を集計 (raw は再利用可)
    totals: dict[str, float] = {}
    counts: dict[str, int] = {}
    for d in trading_days:
        raw_path = raw_dir / "daily_all" / f"{d}.json"
        if raw_path.exists() and not force:
            rows = _load_json(raw_path)
            source = "cache"
        else:
            rows = fetcher.fetch("/v2/equities/bars/daily", {"date": d})
            _save_json(raw_path, rows)
            source = "api"
        log({"event": "daily_all", "date": d, "rows": len(rows), "source": source})
        for r in rows:
            va = r.get("Va")
            if va is None:
                continue
            totals[r["Code"]] = totals.get(r["Code"], 0.0) + float(va)
            counts[r["Code"]] = counts.get(r["Code"], 0) + 1
    avg_value = {c: totals[c] / counts[c] for c in totals}

    # 4) ユニバース選定
    selection = select_universe(master_rows, avg_value, top_n=top_n)
    _save_json(data_dir / "universe.json",
               {"asof": master_date, "liquidity_days": trading_days,
                "liquidity_metric": "mean daily trading value (Va) over liquidity_days",
                **selection})
    log({"event": "universe_selected", "population": selection["population_count"],
         "dropped_blacklist": selection["blacklisted_dropped"],
         "selected": len(selection["selected"])})

    # 5) 採用銘柄の日足 HISTORY_YEARS 年分
    start = today.replace(year=today.year - HISTORY_YEARS).isoformat()
    per_symbol: dict[str, dict] = {}
    ref_5y_path = cache_dir / f"{REFERENCE_CODE}.json"
    for item in selection["selected"]:
        code5 = item["code"]
        path = cache_dir / f"{code5}.json"
        if path.exists() and not force:
            rows = _load_json(path)
            source = "cache"
        else:
            rows = fetcher.fetch("/v2/equities/bars/daily",
                                 {"code": code5, "from": start, "to": today.isoformat()})
            rows = sorted(rows, key=lambda r: r["Date"])
            _save_json(path, rows)
            source = "api"
        per_symbol[code5] = {
            "rows": len(rows),
            "first_date": rows[0]["Date"] if rows else None,
            "last_date": rows[-1]["Date"] if rows else None,
            "source": source,
        }
        log({"event": "daily_fetched", "code": code5, **per_symbol[code5]})

    # 営業日総数 (欠損率の分母) は参照銘柄の5年分バーから取る
    if ref_5y_path.exists():
        ref_5y = _load_json(ref_5y_path)
    else:
        ref_5y = fetcher.fetch("/v2/equities/bars/daily",
                               {"code": REFERENCE_CODE, "from": start, "to": today.isoformat()})
        ref_5y = sorted(ref_5y, key=lambda r: r["Date"])
        _save_json(ref_5y_path, ref_5y)
    total_days = len({r["Date"] for r in ref_5y})

    manifest = {
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "plan_assumption": "J-Quants Light (5 years daily bars)",
        "history_from": start,
        "history_to": today.isoformat(),
        "total_trading_days_in_window": total_days,
        "symbols": per_symbol,
        "symbol_count": len(per_symbol),
        "note": "欠損率 = 1 - rows/total_trading_days_in_window。新規上場・上場廃止等で窓の途中から始まる銘柄はその分が欠損として計上される。",
    }
    for code5, info in per_symbol.items():
        info["missing_ratio"] = round(1 - info["rows"] / total_days, 4) if total_days else None
    _save_json(data_dir / "manifest.json", manifest)
    log({"event": "done", "symbols": len(per_symbol), "total_trading_days": total_days})
    return {"selection": selection, "manifest": manifest, "log": run_log}


def main(argv: list[str] | None = None) -> int:
    force = "--force" in (argv or sys.argv[1:])
    result = run_pipeline(force=force)
    m = result["manifest"]
    print(f"symbols={m['symbol_count']} window={m['history_from']}..{m['history_to']} "
          f"trading_days={m['total_trading_days_in_window']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
