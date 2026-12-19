"""Point-in-Time (PiT) ユニバース生成器 (PLAN タスク U-4 + U-4追補).

現行の「最新時点の上位100銘柄を過去へ固定遡及」を置き換える。
各ロール (月初第一営業日) について、基準日 asof = 直前営業日 (t-1) 時点の
情報だけからユニバースを再現する:

  - 母集団: asof 時点の銘柄マスタ (J-Quants master は date 指定可) で
    東証プライム (Mkt=0111) かつ 内国株 (ProdCat=011)。
    その後上場廃止・TOB消滅した銘柄も asof 時点で実在すれば母集団に入る
    (現時点の上場一覧・現時点の指数構成への依存は禁止 = U-4追補)。
  - 流動性: asof までの直近 liquidity_days 営業日の平均売買代金 (Va) 降順。
    同値は銘柄コード昇順で決定論的にタイブレークする (D-1 順序決定性)。
  - ブラックリスト: ランキング前に除外 (universe.filter_universe)。
  - IPO ウォームアップ除外 (U-4追補): asof までの直近 warmup_lookback_days
    営業日のうち、バーが実在した営業日数が warmup_days 未満の銘柄は除外する
    (新規上場直後の銘柄を指標ウォームアップ不足として落とす)。
  - Pmax サブユニバース (UCAP-1): pmax 指定時のみ、共通
    select_preopen_subuniverse() に asof 当日の生値終値 (調整前 C) を渡し、
    全適格リストと45銘柄上限適用リスト、除外診断を導出する
    (P-1: 調整済み AdjC は使わない)。月中は固定流用せず日次で再選択する。

純粋関数 build_roll が中核で、入出力は全て引数で完結する (未来参照は
構造的に不可能)。run_pit_rolls は J-Quants 取得と raw キャッシュ
(data/raw/daily_all/<date>.json, data/raw/master_<date>.json) を担う薄い層。
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")

from .data_pipeline import Fetcher, _load_json, _save_json, project_root, to_local_code
from .join_guard import index_unique
from .subuniverse_selector import select_preopen_subuniverse
from .universe import filter_universe

PRIME_MARKET_CODE = "0111"
DOMESTIC_STOCK_PRODCAT = "011"
TOP_N = 100
LIQUIDITY_DAYS = 20
WARMUP_DAYS = 20            # バー実在営業日数の下限 (U-4追補の例示値)
WARMUP_LOOKBACK_DAYS = 60   # ウォームアップ判定に使う遡及営業日数


@dataclass(frozen=True)
class RollSpec:
    roll_date: str   # ロールが効力を持つ最初の営業日 (月初第一営業日)
    asof: str        # 基準日 = roll_date の直前営業日 (t-1)


def month_roll_specs(trading_days: list[str]) -> list[RollSpec]:
    """営業日リストから月次ロール (月初第一営業日, asof=t-1) を作る純粋関数。

    trading_days は昇順ソート済みの 'YYYY-MM-DD' リストを想定する。
    先頭日は asof を持たないためロール対象外。
    """
    days = sorted(set(trading_days))
    specs: list[RollSpec] = []
    for i in range(1, len(days)):
        if days[i][:7] != days[i - 1][:7]:  # 月が変わった最初の営業日がロール日
            specs.append(RollSpec(roll_date=days[i], asof=days[i - 1]))
    return specs


def _check_finite(value: float, field: str, code: str) -> float:
    v = float(value)
    if not math.isfinite(v):
        raise ValueError(f"{field} must be finite for {code}: {value!r}")
    return v


def _norm_sector_field(value) -> str | None:
    """S33/S33Nm を文字列へ正規化する。None・空白のみは欠損 (None)。"""
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def build_roll(master_rows: list[dict],
               window_rows_by_date: dict[str, list[dict]],
               *,
               asof: str,
               top_n: int = TOP_N,
               liquidity_days: int = LIQUIDITY_DAYS,
               warmup_days: int = WARMUP_DAYS,
               warmup_lookback_days: int = WARMUP_LOOKBACK_DAYS,
               pmax: float | None = None) -> dict:
    """1ロール分のユニバースを asof 時点情報のみから構築する純粋関数。

    asof は必須引数 (呼び出し側の意図と異なる未来日セットを黙って使わない)。
    検証は全て fail-closed: マスタは空禁止・全行 Date == asof、窓キーは
    YYYY-MM-DD 形式かつ全て asof 以前で asof 自身を含み、各バー行は
    Date == キー日付・Code 必須・同一 (date, code) 重複禁止。
    「バー実在」の定義 (M-5): レコードが存在し、終値 C が非 None かつ
    出来高 Vo > 0 の日 (値付かず・出来高0の日は実在に数えない)。
    流動性は直近 liquidity_days 営業日の Va 合計を窓日数で割る固定分母平均
    (欠損・売買停止日は 0 円として過大評価を防ぐ。窓内にレコード自体が
    1件もない銘柄は平均を定義せず候補から外す)。
    ウォームアップは直近 warmup_lookback_days 営業日のみで判定し、窓が
    それ未満 (または liquidity_days 未満) なら ValueError。
    """
    if not _DATE_RE.match(asof or ""):
        raise ValueError(f"asof must be YYYY-MM-DD: {asof!r}")
    if top_n <= 0 or liquidity_days <= 0 or warmup_days <= 0 or warmup_lookback_days <= 0:
        raise ValueError("top_n/liquidity_days/warmup_days/warmup_lookback_days must be > 0")
    if pmax is not None and (not math.isfinite(pmax) or pmax <= 0):
        raise ValueError(f"pmax must be positive finite: {pmax!r}")
    if not master_rows:
        raise ValueError("master_rows is empty")
    for r in master_rows:
        if r.get("Date") != asof:
            raise ValueError(f"master Date must equal asof {asof}: {r.get('Date')!r}")
        if r.get("Code") is None:
            raise ValueError("master row missing Code")
    if not window_rows_by_date:
        raise ValueError("window_rows_by_date is empty")
    for d in window_rows_by_date:
        if not _DATE_RE.match(d) or d > asof:
            raise ValueError(f"window date must be YYYY-MM-DD and <= asof {asof}: {d!r}")
    if asof not in window_rows_by_date:
        raise ValueError(f"window must include asof {asof}")

    population = [r for r in master_rows
                  if r.get("Mkt") == PRIME_MARKET_CODE
                  and r.get("ProdCat") == DOMESTIC_STOCK_PRODCAT]
    if not population:
        raise ValueError("population is empty (master filter matched nothing)")
    local_codes = [to_local_code(r["Code"]) for r in population]
    if len(set(local_codes)) != len(local_codes):
        raise ValueError("duplicate local code in population master rows")
    kept_local, dropped_local = filter_universe(local_codes)
    # m:1 結合ガード (D-1 ③): 上の重複チェックと同じく無言上書きを禁止する
    by_local = index_unique(population, lambda r: to_local_code(r["Code"]),
                              name="master population")

    dates_sorted = sorted(window_rows_by_date)
    if len(dates_sorted) < warmup_lookback_days or len(dates_sorted) < liquidity_days:
        raise ValueError(
            f"window too short: {len(dates_sorted)} days < warmup_lookback "
            f"{warmup_lookback_days} / liquidity {liquidity_days}")
    liquidity_dates = dates_sorted[-liquidity_days:]
    liquidity_set = set(liquidity_dates)
    warmup_set = set(dates_sorted[-warmup_lookback_days:])

    totals: dict[str, float] = {}
    present_in_liquidity: set[str] = set()
    present_days: dict[str, int] = {}
    close_asof: dict[str, float] = {}
    for d in dates_sorted:
        seen_codes: set[str] = set()
        for r in window_rows_by_date[d]:
            if r.get("Date") != d:
                raise ValueError(f"bar Date mismatch: row {r.get('Date')!r} under key {d}")
            code5 = r.get("Code")
            if code5 is None:
                raise ValueError(f"bar row missing Code on {d}")
            if code5 in seen_codes:
                raise ValueError(f"duplicate bar for (date={d}, code={code5})")
            seen_codes.add(code5)
            va = r.get("Va")
            if va is not None:
                va = _check_finite(va, "Va", code5)
                if va < 0:
                    raise ValueError(f"Va must be >= 0 for {code5}: {va}")
            close = r.get("C")
            if close is not None:
                close = _check_finite(close, "C", code5)
                if close <= 0:
                    raise ValueError(f"C must be > 0 for {code5}: {close}")
            traded = close is not None and (r.get("Vo") or 0) > 0
            if traded and d in warmup_set:
                present_days[code5] = present_days.get(code5, 0) + 1
            if d in liquidity_set:
                present_in_liquidity.add(code5)
                if va is not None:
                    totals[code5] = totals.get(code5, 0.0) + va
            if d == asof and close is not None:
                close_asof[code5] = close  # 生値終値 (P-1: AdjC は使わない)

    def avg_va(local: str) -> float | None:
        code5 = by_local[local]["Code"]
        if code5 not in present_in_liquidity:
            return None
        return totals.get(code5, 0.0) / len(liquidity_dates)  # 固定分母 (M-1)

    candidates = []
    warmup_excluded: list[str] = []
    for local in kept_local:
        code5 = by_local[local]["Code"]
        if present_days.get(code5, 0) < warmup_days:
            warmup_excluded.append(local)
            continue
        va = avg_va(local)
        if va is None:
            continue
        candidates.append((local, va))
    # 降順 Va、同値はコード昇順 (決定論)
    candidates.sort(key=lambda kv: (-kv[1], kv[0]))
    selected = candidates[:top_n]
    if not selected:
        raise ValueError("selected universe is empty")

    # PH-2: 東証33業種 (S33/S33Nm) を asof 時点マスタからパススルーする。
    # 欠損・空文字は None (選定からは落とさない。下流は sector33.sector_for で
    # 銘柄ごとの独立コード UNKNOWN:<code_local> として扱う)。
    selected_entries = [
        {"code": by_local[c]["Code"], "code_local": c,
         "name": by_local[c].get("CoName", ""),
         "avg_trading_value_yen": va,
         "close_asof_raw": close_asof.get(by_local[c]["Code"]),
         "sector33": _norm_sector_field(by_local[c].get("S33")),
         "sector33_name": _norm_sector_field(by_local[c].get("S33Nm"))}
        for c, va in selected
    ]
    subuniverse: list[str] | None = None
    eligible_before_cap: list[str] | None = None
    subuniverse_pmax_capped: list[str] | None = None
    capped_out: list[str] = []
    pmax_excluded: list[str] = []
    pmax_missing_close: list[str] = []
    if pmax is not None:
        # UCAP-1 / P-1: asof の生値終値のみを共通関数へ渡す。月初の
        # 静的スナップショットなので持ち越しは空。月中営業日は d-1 終値と
        # 持ち越しで日次再選択し、この45銘柄リストを固定流用しない。
        selection = select_preopen_subuniverse(
            [e["code_local"] for e in selected_entries],
            {e["code_local"]: (Decimal(str(e["close_asof_raw"]))
                               if e["close_asof_raw"] is not None else None)
             for e in selected_entries},
            Decimal(str(pmax)),
        )
        eligible_before_cap = list(selection.eligible_before_cap)
        subuniverse = list(selection.eligible_before_cap)
        subuniverse_pmax_capped = list(selection.registered)
        capped_out = list(selection.capped_out)
        pmax_excluded = list(selection.pmax_excluded)
        pmax_missing_close = list(selection.pmax_missing_close)
    return {
        "asof": asof,
        "population_count": len(population),
        "blacklisted_dropped": sorted(set(dropped_local)),
        "warmup_excluded": sorted(warmup_excluded),
        "selected": selected_entries,
        "pmax": pmax,
        "subuniverse_pmax": subuniverse,
        "eligible_before_cap": eligible_before_cap,
        "subuniverse_pmax_capped": subuniverse_pmax_capped,
        "capped_out": capped_out,
        "pmax_excluded": pmax_excluded,
        "pmax_missing_close": pmax_missing_close,
    }


def truncate_window_rows(window_rows_by_date: dict[str, list[dict]],
                         asof: str) -> dict[str, list[dict]]:
    """データ切断再計算検査 (P-1) 用: 窓を asof 以前へ物理切断する。

    切断後の入力で build_roll を再実行した結果が、asof 以前の情報だけから
    計算した結果と完全一致することをテストで保証する (未来参照の検出)。
    """
    if not _DATE_RE.match(asof or ""):
        raise ValueError(f"asof must be YYYY-MM-DD: {asof!r}")
    return {d: rows for d, rows in window_rows_by_date.items() if d <= asof}


def union_codes(rolls: list[dict]) -> list[str]:
    """全ロールで一度でも選出された銘柄 (5桁コード) の和集合 (昇順・決定論)。"""
    codes: set[str] = set()
    for roll in rolls:
        for e in roll["selected"]:
            codes.add(e["code"])
    return sorted(codes)


def rolls_digest(rolls: list[dict]) -> str:
    canonical = json.dumps(rolls, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _fetch_nonempty(fetcher: Fetcher, path: str, params: dict, cache_path: Path) -> list:
    """キャッシュ優先で取得し、空レスポンスは毒キャッシュ化せず例外にする (B-3)。"""
    if cache_path.exists():
        rows = _load_json(cache_path)
        if rows:
            return rows
        raise ValueError(f"cached file is empty: {cache_path}")
    rows = fetcher.fetch(path, params)
    if not rows:
        raise ValueError(f"empty response from {path} {params}; not cached")
    _save_json(cache_path, rows)
    return rows


CALENDAR_START = "2024-07-01"   # 最古ロール (2024-12) の asof でも warmup 60営業日を確保する開始日
MINUTE_ERA_MONTH = "2024-12"    # 分足収録開始月 (これより前のロールは分足検証の対象外)


_KNOWN_HOLDIV = {"0", "1", "2", "3"}  # 0=非営業日, 1=営業日, 2=半日立会日, 3=祝日取引(現物非営業日)


def _is_date_str(value) -> bool:
    """形式だけでなく実在するカレンダー日付であることまで検証する。

    '2026-02-30' や '0000-00-00' のような形式一致・日付不正の文字列が
    文字列比較で素通りする fail-open を遮断する (pit-calendar-fix-review MINOR-1)。
    """
    if not isinstance(value, str) or _DATE_RE.fullmatch(value) is None:
        return False
    try:
        return date.fromisoformat(value).isoformat() == value
    except ValueError:
        return False


def _check_today(today) -> date:
    """today は date のみ受け付ける (datetime は isoformat 形式が変わり誤動作する)。

    pit-calendar-fix-review MINOR-2: isinstance(datetime, date) が True のため
    明示的に弾く。
    """
    if isinstance(today, datetime) or not isinstance(today, date):
        raise TypeError(f"today must be a datetime.date, not {type(today).__name__}")
    return today


def _business_days(rows: list) -> list[str]:
    """取引カレンダー行から営業日 (HolDiv == '1') のみを抽出する。

    HolDiv: '1'=営業日, '0'/'3'=非営業日 (週末/祝日等)。'3' を営業日に
    含めると祝日を asof に誤認するため、'1' 以外は全て除外する ('2' 半日
    立会日も全日営業日としては扱わない保守側)。
    形式不正・未知の HolDiv・同一 Date の重複は黙って読み飛ばさず
    ValueError で fail-closed にする (pit-calendar-review High/Medium)。
    """
    days: list[str] = []
    seen: set[str] = set()
    for r in rows:
        if not isinstance(r, dict) or not _is_date_str(r.get("Date")) \
                or "HolDiv" not in r or str(r["HolDiv"]) not in _KNOWN_HOLDIV:
            raise ValueError(f"invalid calendar row: {r!r}")
        if r["Date"] in seen:
            raise ValueError(f"duplicate calendar date: {r['Date']}")
        seen.add(r["Date"])
        if str(r["HolDiv"]) == "1":
            days.append(r["Date"])
    return sorted(days)


def _validate_calendar(days: list[str], today: date,
                       all_dates: list[str] | None = None) -> None:
    """カレンダーの充足性 (開始側) と鮮度 (終了側) を fail-closed で検証する。

    開始側: 文字列の最小日付比較ではなく、最古ロール (MINUTE_ERA_MONTH)
    の asof 以前に WARMUP_LOOKBACK_DAYS 営業日以上あることを直接数える
    (CALENDAR_START が非営業日でも壊れない = pit-expand-review Medium-2)。
    終了側: 直近営業日が today から 14 日以内にあること (古いキャッシュの
    黙示再利用で最新月群が抜ける fail-open の遮断 = pit-expand-review High)。
    未来日: 営業日・全行とも today より後の日付は未来参照として拒否する
    (pit-calendar-review High-2)。全行 (非営業日含む) が渡された場合は
    その最終日が today に達していることも要求し、月跨ぎの最新ロール
    欠落を遮断する (同 Medium-5)。
    """
    _check_today(today)
    if not days:
        raise ValueError("calendar has no business days")
    # 全要素の日付妥当性を検証する (fix2-review MAJOR-2): 先頭だけ見ると
    # '2026-02-30' のような存在しない日付と中間の欠損が同時に素通りする。
    for d in days:
        if not _is_date_str(d):
            raise ValueError(f"calendar contains invalid business day: {d!r}")
    # days 自体の重複も拒否する (fix3-review MINOR-1): 単体呼び出し時に
    # 重複営業日で before_era が水増しされるのを防ぐ (_load_calendar 経由では
    # _business_days が先に拒否するが、単体防御の一貫性としてここでも遮断)。
    if len(set(days)) != len(days):
        raise ValueError("calendar contains duplicate business days")
    # ソート済み前提に頼らず max で判定する (同 MINOR-3)
    if max(days) > today.isoformat():
        raise ValueError(
            f"calendar contains future business day {max(days)} vs today {today}")
    if all_dates is not None:
        if not all_dates:
            raise ValueError("calendar rows are empty")
        for d in all_dates:
            if not _is_date_str(d):
                raise ValueError(f"calendar contains invalid date: {d!r}")
        if max(all_dates) > today.isoformat():
            raise ValueError(
                f"calendar contains future date {max(all_dates)} vs today {today}")
        if max(all_dates) < today.isoformat():
            raise ValueError(
                f"calendar rows do not reach today: last row {max(all_dates)} vs today {today}")
        # 中間期間の欠落 (gap) 検知 (同 MAJOR-1): 実 API は CALENDAR_START から
        # today まで全暦日が連続する (実測890行) ため、全行の一意性と暦日連続性
        # を要求する。途中の月群が抜けたキャッシュ破損・部分欠損を fail-closed
        # にする。あわせて営業日同士の間隔が14日を超える場合も欠落とみなす。
        uniq = sorted(set(all_dates))
        if len(uniq) != len(all_dates):
            raise ValueError("calendar rows contain duplicate dates")
        # 先頭欠落の検知 (fix2-review MAJOR-3): 連続性は uniq[0] 起点のため、
        # CALENDAR_START 直後が欠けていても素通りしていた。取得範囲の
        # 開始側が CALENDAR_START 以前から始まっていることを要求する。
        if uniq[0] > CALENDAR_START:
            raise ValueError(
                f"calendar rows start after CALENDAR_START: {uniq[0]} > {CALENDAR_START}")
        first = date.fromisoformat(uniq[0])
        expected = (today - first).days + 1
        if len(uniq) != expected:
            raise ValueError(
                f"calendar rows have a gap: {len(uniq)} rows for {expected} calendar days")
        biz_sorted = sorted(set(days))
        for prev, cur in zip(biz_sorted, biz_sorted[1:]):
            if (date.fromisoformat(cur) - date.fromisoformat(prev)).days > 14:
                raise ValueError(
                    f"calendar business days have a gap: {prev} -> {cur}")
    era_start = f"{MINUTE_ERA_MONTH}-01"
    # before_era は返却範囲 (CALENDAR_START 以降) の中だけで数える
    # (fix2-review MAJOR-3): requested_from < CALENDAR_START の行で
    # 要件を満たし、スライス後の実効 warmup が不足する fail-open を遮断。
    before_era = [d for d in set(days) if CALENDAR_START <= d < era_start]
    if len(before_era) < WARMUP_LOOKBACK_DAYS:
        raise ValueError(
            f"insufficient business days before {MINUTE_ERA_MONTH}: "
            f"{len(before_era)} < {WARMUP_LOOKBACK_DAYS}")
    if max(days) < (today - timedelta(days=14)).isoformat():
        raise ValueError(
            f"calendar is stale: last business day {max(days)} vs today {today}")


def _load_calendar(fetcher: Fetcher, cal_path: Path,
                   *, today: date | None = None) -> list[str]:
    """営業日カレンダーを J-Quants 取引カレンダー API から返す。

    旧実装の単一参照銘柄 (トヨタ) 日足ベースは、参照銘柄の売買停止・欠損で
    ロール日/asof がずれるため廃止した (pit-fix-review2 BLOCKER-2)。
    キャッシュはメタデータ (requested_from/to, fetched_on) 付きで保存し、
    再利用は「CALENDAR_START 以前から当日分までを当日取得した」場合のみ
    (それ以外は再取得する。再取得は1コールで安価なため鮮度を優先する)。
    旧形式 (行リストのみ) のキャッシュは陳腐化として再取得する。
    """
    # 東証カレンダーは JST 基準。UTC 環境で date.today() を使うと
    # JST 00:00-08:59 に前日扱いになるため既定は JST で取る
    # (pit-calendar-review Medium-4)。
    actual_today = datetime.now(ZoneInfo("Asia/Tokyo")).date()
    today = _check_today(today) if today is not None else actual_today
    # 未来日 today は未確定データ参照を許すため fail-closed で拒否する
    # (fix2-review MAJOR-1)。東証カレンダーは予定表のため未来日でも API が
    # 応答して検証を通過してしまう。過去日 today の再現実行は許可する。
    if today > actual_today:
        raise ValueError(
            f"today {today} is in the future (actual today {actual_today})")
    # today < CALENDAR_START では取得範囲が逆転し検証も成立しない
    # (fix2-review MAJOR-3)。
    if today.isoformat() < CALENDAR_START:
        raise ValueError(
            f"today {today} is before CALENDAR_START {CALENDAR_START}")
    if today != actual_today:
        # 過去日 today の再現実行 (pit-calendar-fix-review MAJOR-3): 引数の
        # today を fetched_on に記録して共有キャッシュを上書き破壊しない。
        # 既存キャッシュが対象期間を包含していれば today 以前にスライスして
        # 再利用し、包含していなければ取得だけして保存しない。
        if cal_path.exists():
            cached = _load_json(cal_path)
            if isinstance(cached, dict) and cached.get("rows") \
                    and _is_date_str(cached.get("requested_from")) \
                    and cached["requested_from"] <= CALENDAR_START \
                    and _is_date_str(cached.get("requested_to")) \
                    and cached["requested_to"] >= today.isoformat() \
                    and _is_date_str(cached.get("fetched_on")) \
                    and cached["fetched_on"] >= today.isoformat() \
                    and cached["fetched_on"] <= actual_today.isoformat():
                # fetched_on の上限 (実当日以下) も検証する (fix3-review
                # MINOR-2): 未来日メタデータは破損・改ざんの早期検知対象。
                # 破損行はサイレントに捨てず fail-closed で拒否する
                # (fix2-review MINOR-1)。today より後の行は包含キャッシュの
                # 正常な範囲なので切り捨てるが、形式不正は破損とみなす。
                for r in cached["rows"]:
                    if not isinstance(r, dict) or not _is_date_str(r.get("Date")):
                        raise ValueError(f"corrupt calendar cache row: {r!r}")
                rows = [r for r in cached["rows"]
                        if r["Date"] <= today.isoformat()]
                days = _business_days(rows)
                _validate_calendar(days, today,
                                   all_dates=[r["Date"] for r in rows])
                return sorted({d for d in days if d >= CALENDAR_START})
        rows = fetcher.fetch("/v2/markets/calendar",
                             {"from": CALENDAR_START, "to": today.isoformat()})
        if not rows:
            raise ValueError("empty calendar response; not cached")
        days = _business_days(rows)
        _validate_calendar(days, today, all_dates=[r["Date"] for r in rows])
        return sorted({d for d in days if d >= CALENDAR_START})
    if cal_path.exists():
        cached = _load_json(cal_path)
        if isinstance(cached, dict) and cached.get("rows"):
            # メタは厳密な日付文字列として検証してから比較する。
            # None/空文字を str() 化して比較すると ASCII 順で素通りする
            # fail-open があった (pit-calendar-review High-1)。
            meta_ok = (_is_date_str(cached.get("requested_from"))
                       and cached["requested_from"] <= CALENDAR_START
                       and _is_date_str(cached.get("requested_to"))
                       and cached["requested_to"] == today.isoformat()
                       and _is_date_str(cached.get("fetched_on"))
                       and cached["fetched_on"] == today.isoformat())
            if meta_ok:
                days = _business_days(cached["rows"])
                _validate_calendar(days, today,
                                   all_dates=[r["Date"] for r in cached["rows"]])
                # requested_from < CALENDAR_START の古いキャッシュでも返却範囲を
                # 新規取得時と一致させる (同 MINOR-4)
                return sorted({d for d in days if d >= CALENDAR_START})
    rows = fetcher.fetch("/v2/markets/calendar",
                         {"from": CALENDAR_START, "to": today.isoformat()})
    if not rows:
        raise ValueError("empty calendar response; not cached")
    days = _business_days(rows)
    _validate_calendar(days, today, all_dates=[r["Date"] for r in rows])
    _save_json(cal_path, {"requested_from": CALENDAR_START,
                          "requested_to": today.isoformat(),
                          "fetched_on": actual_today.isoformat(),
                          "rows": rows})
    return sorted({d for d in days if d >= CALENDAR_START})


def _select_specs(specs: list[RollSpec],
                  roll_months: list[str] | None) -> tuple[list[RollSpec], list[str]]:
    """対象ロールを選ぶ純粋関数。

    roll_months 指定時: 欠落月は ValueError (B-3)。MINUTE_ERA_MONTH より
    前の月の明示指定は「意図的なオーバーライド」として許容し (日足検証等の
    用途)、run_pit_rolls が explicit_pre_minute_era_months に記録する
    (pit-expand-review Medium-3 の仕様確定)。
    未指定時: 分足収録開始月 (MINUTE_ERA_MONTH) 以降のロールのみを対象とし、
    それより前の月は skipped として明示的に返す (黙って落とさない)。
    """
    if roll_months is not None:
        wanted = set(roll_months)
        selected = [s for s in specs if s.roll_date[:7] in wanted]
        missing = wanted - {s.roll_date[:7] for s in selected}
        if missing:
            raise ValueError(f"requested roll months not in calendar: {sorted(missing)}")
        return selected, []
    selected = [s for s in specs if s.roll_date[:7] >= MINUTE_ERA_MONTH]
    skipped = sorted({s.roll_date[:7] for s in specs if s.roll_date[:7] < MINUTE_ERA_MONTH})
    return selected, skipped


def _check_specs_not_future(specs: list[RollSpec], today: date) -> None:
    """asof が today 以上になるロールを未来参照として遮断する (MAJOR-2)。

    取引カレンダーは東証の予定表であり事前に確定しているため、today が
    営業日であること自体は未確定データの参照ではない。today はロール日
    (月初第一営業日) の判定にだけ使い、データ窓は必ず asof (=直前営業日)
    で終わる。したがって asof < today を構造条件として明示検証する。
    """
    _check_today(today)
    for s in specs:
        # 文字列比較の前に形式を検証する (fix2-review MINOR-2): '' 等の
        # 不正文字列が比較で素通りする fail-open を遮断する。あわせて
        # ロールの不変条件 asof < roll_date もここで保証する。
        if not _is_date_str(s.asof) or not _is_date_str(s.roll_date):
            raise ValueError(f"invalid roll spec dates: {s!r}")
        if s.asof >= s.roll_date:
            raise ValueError(
                f"roll asof {s.asof} must be before roll_date {s.roll_date}")
        if s.asof >= today.isoformat():
            raise ValueError(
                f"roll asof {s.asof} must be before today {today} (future reference)")
        if s.roll_date > today.isoformat():
            raise ValueError(
                f"roll_date {s.roll_date} must not be after today {today}")


def run_pit_rolls(root: Path | None = None,
                  roll_months: list[str] | None = None,
                  top_n: int = TOP_N,
                  pmax: float | None = None,
                  fetcher: Fetcher | None = None,
                  out_path: Path | None = None,
                  on_roll=None,
                  today: date | None = None) -> dict:
    """J-Quants から PiT ロールを生成し JSON へ保存する。

    roll_months: 'YYYY-MM' のリスト (None なら分足収録開始月以降の全月)。
    指定した月がカレンダーに1件も無い/一部欠ける場合は黙って落とさず
    ValueError (B-3)。未指定時に除外した開始月より前の月は
    result["skipped_months_before_minute_era"] に記録する。保存先: out_path 明示が最優先、部分実行
    (roll_months 指定) は pit_universe_partial.json、全期間は
    pit_universe.json (部分実行で全期間ファイルを上書きしない = m-3)。
    営業日カレンダーは J-Quants 取引カレンダー API (HolDiv) が正で、
    参照銘柄の日足には依存しない。on_roll はロール完了ごとの進捗コール
    バック (roll dict を受け取る。長時間実行の途中経過を外から観測するため)。
    """
    root = root or project_root()
    data_dir = root / "data"
    raw_dir = data_dir / "raw"
    fetcher = fetcher or Fetcher()

    cal_path = raw_dir / "markets_calendar.json"
    trading_days = _load_calendar(fetcher, cal_path, today=today)
    effective_today = _check_today(today) if today is not None else \
        datetime.now(ZoneInfo("Asia/Tokyo")).date()
    specs, skipped_months = _select_specs(month_roll_specs(trading_days), roll_months)
    _check_specs_not_future(specs, effective_today)
    if not specs:
        raise ValueError("no roll specs in range")

    rolls: list[dict] = []
    for spec in specs:
        idx = trading_days.index(spec.asof)
        if idx + 1 < WARMUP_LOOKBACK_DAYS:
            raise ValueError(
                f"insufficient calendar history before asof {spec.asof}: "
                f"{idx + 1} days < {WARMUP_LOOKBACK_DAYS}")
        window_dates = trading_days[idx - WARMUP_LOOKBACK_DAYS + 1: idx + 1]
        window: dict[str, list[dict]] = {}
        for d in window_dates:
            window[d] = _fetch_nonempty(
                fetcher, "/v2/equities/bars/daily", {"date": d},
                raw_dir / "daily_all" / f"{d}.json")
        master_rows = _fetch_nonempty(
            fetcher, "/v2/equities/master", {"date": spec.asof},
            raw_dir / f"master_{spec.asof}.json")
        roll = build_roll(master_rows, window, asof=spec.asof, top_n=top_n, pmax=pmax)
        roll = {"roll_date": spec.roll_date, **roll}
        rolls.append(roll)
        if on_roll is not None:
            # コールバック側の変更が保存結果を汚染しないようコピーを渡す
            # (pit-calendar-review Low-7)
            on_roll(copy.deepcopy(roll))

    result = {
        "generated_for_months": [s.roll_date[:7] for s in specs],
        "skipped_months_before_minute_era": skipped_months,
        "explicit_pre_minute_era_months": sorted(
            {s.roll_date[:7] for s in specs if s.roll_date[:7] < MINUTE_ERA_MONTH}
            if roll_months is not None else set()),
        "rolls": rolls,
        "union_codes": union_codes(rolls),
        "dataset_digest": rolls_digest(rolls),
    }
    target = out_path or (data_dir / ("pit_universe_partial.json"
                                      if roll_months is not None else "pit_universe.json"))
    _save_json(target, result)
    return result


def main(argv: list[str] | None = None) -> int:
    import sys
    months = (argv if argv is not None else sys.argv[1:]) or None
    result = run_pit_rolls(roll_months=months)
    print(f"rolls={len(result['rolls'])} union={len(result['union_codes'])} "
          f"digest={result['dataset_digest'][:12]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
