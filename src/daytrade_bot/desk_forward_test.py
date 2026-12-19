"""机上フォワードテスト (ゲート外・暫定) の固定設定と集計。

2026-12-11 ユーザー指示「机上で30万円渡した想定で来週1週間テスト」の
実行用。詳細な事前固定と規律は
hidden_files/desk_test_20261214_18/PROTOCOL.md が正。

境界 (重要):
  - これは G1/G2 ゲート判定ではない。候補選択・パラメータ調整に結果を
    使わず、trial_ledger / OOS 台帳にも計上しない運用・体感テスト。
  - G1 本線の未裁定事項 (最古日欠落、IS での alpha_stop ロック、
    RVOL 閾値の IS 検証) を先取りしない。alpha_stop_p75 には IS 実測値
    ではなく、Pmax 上限と同値になる導出値だけを入れる (replay はこの
    フィールドを判定に使わない)。
  - 実口座接続・実発注の経路を持たない。ネットワーク取得は呼び出し側
    スクリプト (J-Quants 読み取りのみ) の責務で、本モジュールは
    既存 replay の因果性 (バー確定後のみ約定判定・前営業日終値のみで
    サブユニバース判定) をそのまま使う。
"""
from __future__ import annotations

import fcntl
import json
import re
import math
import os
from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo

from .blacklist import load_blacklist
from .config import CostConfig, RiskConfig
# minute_pipeline は本モジュールを import しない (循環なし)。1日の分足本数の
# 上限 (前場151＋後場176＝327) を記録本数の範囲検証に使う
from .minute_pipeline import (EXPECTED_BARS_PER_DAY, SchemaError,
                              expected_bar_times, record_to_bar)

_DESK_BAR_TIMES = frozenset(expected_bar_times())
from .replay import (DayInput, EngineConfig, G1MathConfig, LockedSizingParams,
                     ReplayResult, run_historical_replay)
from .range_window import extract_opening_window
from .strategy_orb import OrbParams

DESK_DATES: tuple[date, ...] = tuple(date(2026, 12, d) for d in (14, 15, 16, 17, 18))
DESK_CAPITAL = Decimal("300000")
DESK_NPOS = 2
DESK_K = 6
# R_trade = min(0.005*300,000, 15,000/6) = 1,500円 (PLAN 連立条件1・2)
DESK_R_TRADE = Decimal("1500")
# Pmax 上限 = 300,000 / (100株 * Npos2) = 1,500円 (PLAN 連立条件5)。
# alpha_stop 未ロックのため条件4側の更なる引き下げは未反映 (暫定・ゲート外)。
DESK_P_MAX = Decimal("1500")
# 取引カレンダーの要求範囲。初日 12-14 の前営業日を範囲内に含めるため
# 月初から取る (実行スクリプトの要求と検証で同じ定数を使い、ずれを防ぐ)。
DESK_CALENDAR_FROM = date(2026, 12, 1)
DESK_CALENDAR_TO = DESK_DATES[-1]
# PROTOCOL 固定のユニバース (2026-12ロール・asof 2026-11-30・100銘柄)
DESK_ROLL_DATE = date(2026, 12, 1)
DESK_ROLL_ASOF = date(2026, 11, 30)
DESK_UNIVERSE_SIZE = 100
# 2026年の上場株式等の譲渡所得等（復興特別所得税込み）。机上テストの
# 週間税引後表示だけに使い、戦略・約定・ゲート判定へは接続しない
DESK_TAX_RATE = Decimal("0.20315")


def desk_premature_run(target: date, now: datetime, state_exists: bool) -> bool:
    """状態未作成日の未公開時刻ゲート (未来日／当日17:00 JST前)。

    呼び出し側はユニバース凍結などの書き込み・取得より前にこれを
    判定すること。早すぎる実行がその時点のユニバースを不可逆に
    凍結すると、本実行前に pit_universe.json が修正された場合に
    本実行が不一致で止まりうる。状態がある日は完了済みとして
    時刻によらず読めるよう常に False。
    """
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    if state_exists:
        return False
    jst_now = now.astimezone(ZoneInfo("Asia/Tokyo"))
    return target > jst_now.date() or (
        target == jst_now.date() and jst_now.time() < time(17, 0))


def write_json_atomic(path: Path, payload, *, indent: int | None = None) -> None:
    """JSON を一時ファイル経由で書き、途中終了で不正 JSON を残さない。

    分足 (write_day) と同じ規律。日次状態ファイルは存在するだけで
    再取得経路に入らないため、直接書きの途中終了で切り詰められた
    状態が残るとその日が破損したまま止まる。直列化を先に済ませ、
    失敗時は既存ファイルをそのまま残して一時ファイルを片付ける。
    os.replace の原子性だけでは電源断後の耐久性は保証されないため、
    一時ファイルの中身を fsync してから置換し、置換後は親ディレクトリも
    fsync する (完了印の状態ファイルが空・旧内容で復活しないように)。
    """
    text = json.dumps(payload, ensure_ascii=False, indent=indent)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
        dir_fd = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


@contextmanager
def desk_run_lock(path: Path):
    """机上テスト実行の非ブロッキング排他ロック。

    退行チェックを2プロセスが両方通過してから取得・書き込みが競合する
    確認と使用の間の競合を防ぐ。既存の fcntl.flock 作法に沿い、残った
    ロックファイル自体は障害にしない。解放時に削除すると別inodeの
    保持者同士の競合が戻るため、ファイルは残す。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    handle = path.open("a+")
    try:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ValueError(
                f"another desk test run holds the lock: {path}") from None
        yield
    finally:
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        finally:
            handle.close()


def desk_configs():
    """事前固定した設定一式。事前登録 ORB-E0 (candidate_registry.json:
    range 15 / volume_multiplier 1.5 / stop_fraction 0.5 / E0) をそのまま使い、
    IMP-1 RVOL フィルターは閾値の IS 検証が未了のため入れない。"""
    # PROTOCOL固定値を本線クラスデフォルトに依存させない。机上テスト期間中
    # にコスト・リスク・エンジンの既定値が変わっても、完了日分の一括
    # リプレイ結果が黙って作り替わらないよう全フィールドを明示する
    # (値自体は2026-12-12時点の現行値そのままで、ルール変更ではない)。
    math_cfg = G1MathConfig(capital_c2=DESK_CAPITAL, loss_streak_k=DESK_K,
                            max_positions_npos=DESK_NPOS,
                            min_subuniverse_size=20)
    if math_cfg.r_trade != DESK_R_TRADE:
        raise ValueError("desk R_trade drifted from pre-fixed value")
    locked = LockedSizingParams(
        r_trade=DESK_R_TRADE,
        alpha_stop_p75=DESK_R_TRADE / (Decimal(100) * DESK_P_MAX),  # 導出値・非IS
        p_max=DESK_P_MAX)
    return {
        "orb_params": OrbParams(range_minutes=15,
                                volume_multiplier=Decimal("1.5"),
                                stop_fraction=Decimal("0.5")),
        "cost_cfg": CostConfig(  # 通常コスト (片道2呼値・5bpsフロア・手数料0)
            slippage_ticks=2, commission_per_order_yen=Decimal("0"),
            cost_multiplier=Decimal("1"),
            one_way_cost_floor_rate=Decimal("0.0005")),
        "risk_cfg": RiskConfig(
            cash_only=True, equity=DESK_CAPITAL,
            per_trade_risk_rate=Decimal("0.005"),
            daily_loss_rate=Decimal("0.015"),
            monthly_loss_rate=Decimal("0.05"),
            max_single_order_rate=Decimal("0.5"),
            max_gross_rate=Decimal("1.0"), max_consecutive_losses=5,
            max_consecutive_api_errors=3, no_new_orders_after=time(15, 18),
            force_close_at=time(15, 20), flat_confirm_at=time(15, 23),
            kill_file=None, max_positions_npos=DESK_NPOS),
        "math_cfg": math_cfg,
        "locked": locked,
        "engine_cfg": EngineConfig(
            min_or_bars=10, require_open_bar=True, take_profit_rr=None,
            volume_participation_rate=Decimal("0.10"), exit_variant="E0",
            apply_topix500_ticks=False, apply_imp1_filter=False,
            imp1_rvol_threshold=Decimal("1.5"), apply_ev1_guards=False,
            collect_rejection_records=False),
    }


def _completed_prefix(dates: Sequence[date]) -> tuple[date, ...]:
    """完了日は初日からの連続した先頭区間だけを許す。

    PROTOCOL の「完了日分を毎回一括リプレイし残高を日跨ぎで引き継ぐ」
    を配管側でも固定し、途中の日を飛ばす・重複させる・順序を入れ替える
    ことで累積損益を作り替えられないようにする。
    """
    dates = tuple(dates)
    if not dates or dates != DESK_DATES[:len(dates)]:
        raise ValueError(
            "desk test dates must be a non-empty prefix of DESK_DATES")
    return dates


def _reject_blacklisted(codes) -> None:
    """ユニバース選定とは独立の二重防御。黙って落とさず fail-closed。

    呼び出し側は4文字の code_local を渡す前提だが、J-Quants の
    5桁表記 (末尾0) が混入しても同一銘柄として弾く。
    """
    blacklist = load_blacklist()
    for raw in codes:
        if raw is None:
            continue
        code = str(raw).strip()
        local = code[:4] if len(code) == 5 and code.endswith("0") else code
        if blacklist.contains(code) or blacklist.contains(local):
            raise ValueError(f"blacklisted symbol in desk test: {raw}")


def _iso_date(value, field: str) -> date:
    """正規の ISO 表記 (YYYY-MM-DD) の文字列だけを日付として受け付ける。"""
    if not isinstance(value, str):
        raise ValueError(f"desk state {field} must be an ISO date string: {value!r}")
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        raise ValueError(f"desk state {field} is not an ISO date: {value!r}") from None
    if parsed.isoformat() != value:
        raise ValueError(f"desk state {field} is not canonical ISO: {value!r}")
    return parsed


# 実行スクリプトの状態ファイル作成ゲート (対象日 17:00 JST 以降のみ作成)
_DESK_STATE_GATE = time(17, 0)
_JST_OFFSET = timedelta(hours=9)


def _check_fetched_at(value, expected_date: date) -> None:
    """fetched_at が実行スクリプトの書式かつ公開ゲート以降であることを検証する。

    実行スクリプトは datetime.now(JST).isoformat(timespec="seconds") で
    書く (例 2026-12-14T17:30:00+09:00)。その書式 (JST +09:00・秒精度・
    正規の往復表記) 以外と、対象日 17:00:00 JST より前の時刻は拒否する。
    後日の補完取得はありうるので翌日以降は許可する。現在時刻とは比べない
    (純粋なオフライン検証のまま)。
    """
    if not isinstance(value, str):
        raise ValueError(f"desk state fetched_at must be an ISO datetime string: {value!r}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"desk state fetched_at is not an ISO datetime: {value!r}") from None
    if parsed.utcoffset() != _JST_OFFSET:
        raise ValueError(f"desk state fetched_at must be JST (+09:00): {value!r}")
    if parsed.isoformat(timespec="seconds") != value:
        raise ValueError(f"desk state fetched_at is not canonical: {value!r}")
    if parsed.replace(tzinfo=None) < datetime.combine(expected_date, _DESK_STATE_GATE):
        raise ValueError(
            f"desk state fetched_at before {_DESK_STATE_GATE:%H:%M} JST gate "
            f"on {expected_date}: {value!r}")


def extract_desk_universe(document) -> list[dict]:
    """pit_universe.json から PROTOCOL 固定ロールだけを検証して取り出す。

    実行スクリプトが rolls[-1] を信用すると、後続ロールの追加や
    ファイル再生成で対象ユニバースが黙って変わりうる (assert は
    -O 実行でも消える)。roll_date が固定値のロールがちょうど1件
    あること、asof が固定値であること、selected が100銘柄で
    code/code_local の重複がなく5文字・末尾0・先頭4文字一致で
    あること、名前が空でないこと、ブラックリストを含まないことを
    fail-closed で検証する。問題がなければ selected の浅いコピーを
    順序どおり返す。
    """
    if not isinstance(document, Mapping):
        raise ValueError("desk universe document must be a mapping")
    rolls = document.get("rolls")
    if not isinstance(rolls, list):
        raise ValueError("desk universe rolls must be a list")
    matches = []
    for roll in rolls:
        if not isinstance(roll, Mapping):
            raise ValueError("desk universe roll must be a mapping")
        if roll.get("roll_date") == DESK_ROLL_DATE.isoformat():
            matches.append(roll)
    if len(matches) != 1:
        raise ValueError(
            f"desk universe needs exactly one {DESK_ROLL_DATE} roll, "
            f"found {len(matches)}")
    roll = matches[0]
    if roll.get("asof") != DESK_ROLL_ASOF.isoformat():
        raise ValueError(f"desk universe asof mismatch: {roll.get('asof')!r}")
    return _validated_desk_selected(roll.get("selected"), "desk universe")


def _validated_desk_selected(selected, label: str) -> list[dict]:
    """固定ロールの selected 相当 (銘柄 mapping のリスト) を検証する共通規則。

    extract_desk_universe と check_desk_universe_unchanged の saved・fresh
    の両方で同じ規則を使い、片側だけ緩い検証にならないようにする:
    ちょうど DESK_UNIVERSE_SIZE 件、code/code_local の重複なし、5文字・
    末尾0・先頭4文字一致、名前が空でない、ブラックリストを含まない。
    問題がなければ各 entry の浅いコピーを順序どおり返す (余分な
    フィールドは保持する)。不整合はすべて ValueError (fail-closed)。
    """
    if not isinstance(selected, list) or len(selected) != DESK_UNIVERSE_SIZE:
        raise ValueError(
            f"{label} must have {DESK_UNIVERSE_SIZE} selected symbols")
    codes, locals_ = set(), set()
    result = []
    for entry in selected:
        if not isinstance(entry, Mapping):
            raise ValueError(f"{label} entry must be a mapping")
        code, local, name = (entry.get("code"), entry.get("code_local"),
                             entry.get("name"))
        if not all(isinstance(v, str) for v in (code, local, name)) or not name.strip():
            raise ValueError(f"{label} code/code_local/name invalid: {entry!r}")
        if not (len(code) == 5 and code.endswith("0") and code[:4] == local):
            raise ValueError(f"{label} code/code_local mismatch: {code!r}/{local!r}")
        if code in codes or local in locals_:
            raise ValueError(f"{label} duplicate symbol: {code!r}/{local!r}")
        codes.add(code)
        locals_.add(local)
        result.append(dict(entry))
    _reject_blacklisted([*codes, *locals_])
    return result


def desk_universe_snapshot(universe) -> list[dict]:
    """universe.json へ凍結する形 (順序どおりの code/code_local/name のみ)。

    実行スクリプトが実際に使う識別情報だけを残し、売買代金・終値などの
    選定時の付随フィールドの再生成差で不一致にならないようにする。
    書き込み前に共通規則で検証する (不正な凍結を作らない)。
    """
    return [{"code": e["code"], "code_local": e["code_local"], "name": e["name"]}
            for e in _validated_desk_selected(universe, "desk universe snapshot")]


def parse_saved_desk_universe(text: str | None):
    """保存済み universe.json の本文を check_desk_universe_unchanged の
    saved へ変換する純粋関数。text が None (ファイルなし・初回) だけが
    None を返す。ファイルが存在し中身が JSON null なら「保存済みなし」と
    取り違えて上書きしないよう ValueError (fail-closed)。
    """
    if text is None:
        return None
    parsed = json.loads(text)
    if parsed is None:
        raise ValueError("saved desk universe.json exists but contains JSON null")
    return parsed


def check_desk_universe_unchanged(saved, fresh) -> list[dict]:
    """新しく取り出した固定ロールが保存済み universe.json と同一かの
    純粋なオフライン検証。検証済みの fresh (extract_desk_universe と同じ
    形・余分なフィールド込みの浅いコピー) を順序どおり返す。

    extract_desk_universe はロール日・asof・件数・書式までしか見ないため、
    テスト期間中に pit_universe.json が別の (書式上は正しい) 100銘柄で
    再生成されると、既存日の状態照合を通り抜けたまま新しい日だけ別の
    ユニバースで走りうる。初回使用時の銘柄列を凍結し、毎回照合する:

    - saved が None (universe.json なし・初回) → fresh だけ検証して許可
    - saved・fresh とも _validated_desk_selected の共通規則を通すこと。
      読めない保存済みスナップショットを黙って置き換えないよう、不整合は
      すべて ValueError (fail-closed)
    - 照合対象は順序どおりの (code, code_local, name) の組だけ。銘柄の
      差し替え・並び替え・名称変更は1件でも ValueError (付随フィールド
      の差は無視する)
    """
    fresh_v = _validated_desk_selected(fresh, "fresh desk universe")
    if saved is None:
        return fresh_v
    saved_v = _validated_desk_selected(saved, "saved desk universe")

    def triples(entries):
        return [(e["code"], e["code_local"], e["name"]) for e in entries]

    old, new = triples(saved_v), triples(fresh_v)
    if old != new:
        diff = [f"#{i}: {a} -> {b}" for i, (a, b) in enumerate(zip(old, new))
                if a != b]
        raise ValueError(
            "refusing to use changed desk universe (symbol/name/order differs "
            "from saved universe.json): " + "; ".join(diff[:5]))
    return fresh_v


def desk_trading_days(rows: Sequence[Mapping]) -> list[date]:
    """J-Quants 取引カレンダー応答を検証して営業日 (HolDiv='1') を返す。

    実行スクリプトは前営業日を「対象日より前の最大の営業日」で決めるため、
    前営業日の行が欠けた一部応答を無検証で信用すると、前営業日が更に
    古い日へ黙ってずれ、前日終値の対象日が変わったまま状態ファイルへ
    凍結される。pit_universe のカレンダー検証と同じ規律に揃える:

    - 要求範囲 DESK_CALENDAR_FROM〜TO の暦日が週末行込みで連続して
      ちょうど揃うこと (実キャッシュ data/raw/markets_calendar.json で
      週末行込みの暦日連続を実測済み。欠落・範囲外の混入は拒否)
    - Date は正規 ISO・重複なし、HolDiv は既知集合 {0,1,2,3} のみ
      (0=非営業日、1=営業日、2=半日立会日、3=祝日取引。'1' 以外は
      営業日に含めない保守側)
    - DESK_DATES の5日とも営業日であること (PROTOCOL の前提。崩れたら
      その日を黙って飛ばさず止める)
    不整合はすべて ValueError (fail-closed)。
    """
    divs: dict[date, str] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            raise ValueError(f"desk calendar row must be a mapping: {row!r}")
        day = _iso_date(row.get("Date"), "calendar Date")
        if day in divs:
            raise ValueError(f"duplicate desk calendar date: {day}")
        div = str(row.get("HolDiv"))
        if div not in {"0", "1", "2", "3"}:
            raise ValueError(f"unknown HolDiv for {day}: {row.get('HolDiv')!r}")
        divs[day] = div
    expected = {DESK_CALENDAR_FROM + timedelta(days=i) for i in range(
        (DESK_CALENDAR_TO - DESK_CALENDAR_FROM).days + 1)}
    if set(divs) != expected:
        raise ValueError(
            "desk calendar must cover "
            f"{DESK_CALENDAR_FROM}..{DESK_CALENDAR_TO} exactly; "
            f"missing={sorted(expected - set(divs))[:5]} "
            f"extra={sorted(set(divs) - expected)[:5]}")
    days = sorted(d for d, div in divs.items() if div == "1")
    if not set(DESK_DATES) <= set(days):
        raise ValueError("desk test dates are not all trading days")
    return days


def _calendar_rows(rows, label: str):
    # dict・文字列を行の列として読むと検証が素通り・誤読になるため list に限る
    if not isinstance(rows, list):
        raise ValueError(f"{label} desk calendar must be a list of rows")
    return rows


def parse_saved_desk_calendar(text: str | None):
    """保存済み calendar.json の本文を check_desk_calendar_unchanged の
    saved_rows へ変換する純粋関数。text が None (ファイルなし・初回) だけが
    None を返す。ファイルが存在し中身が JSON null なら「保存済みなし」と
    取り違えて上書きしないよう ValueError (fail-closed)。
    """
    if text is None:
        return None
    parsed = json.loads(text)
    if parsed is None:
        raise ValueError("saved desk calendar.json exists but contains JSON null")
    return parsed


def check_desk_calendar_unchanged(saved_rows, fresh_rows) -> list[date]:
    """新しく取得したカレンダーで保存済み calendar.json を置き換えてよいかの
    純粋なオフライン検証。fresh の営業日リストを返す (呼び出し側の再検証不要)。

    実行スクリプトは毎回カレンダーを取り直して calendar.json を上書きするため、
    後の取得で営業日が変わると (例: 12-11 が非営業日へ反転し 12-14 の
    前営業日が 12-10 へ動く)、完了済みの状態ファイルを再利用時に保存済み
    カレンダーから導く前営業日が変わり、日足キャッシュと噛み合わず止まる。
    検証済みの営業日リスト全体を凍結する保守側の規律で、書き込みより前に止める:

    - saved_rows が None (calendar.json なし・初回) → fresh だけ検証して許可
    - saved・fresh とも list であり、desk_trading_days の検証を通すこと。
      読めない保存済みカレンダーを黙って置き換えないよう、不整合は
      すべて ValueError (fail-closed)
    - 両者の営業日リストが1日でも異なる → 差分の日付を挙げて ValueError
    """
    fresh = desk_trading_days(_calendar_rows(fresh_rows, "fresh"))
    if saved_rows is None:
        return fresh
    saved = desk_trading_days(_calendar_rows(saved_rows, "saved"))
    if saved != fresh:
        raise ValueError(
            "refusing to replace saved desk calendar: trading days changed; "
            f"only_saved={[d.isoformat() for d in sorted(set(saved) - set(fresh))]} "
            f"only_fresh={[d.isoformat() for d in sorted(set(fresh) - set(saved))]}")
    return fresh


def load_or_freeze_desk_calendar(fresh_rows, calendar_path: Path) -> list[date]:
    """新規取得カレンダーを検証し、calendar.json が無い初回だけ凍結する。

    保存済みファイルがある場合は営業日リストの一致まで検証するだけで
    一切書き直さない。営業日が同じでも非営業日行や追加フィールドが
    異なる後の取得で凍結済みファイルのバイト列が変わること、また
    不要な書き込みの失敗で有効な日が止まることを防ぐ。営業日の変更・
    不整合な保存済み／新規行・存在する JSON null はすべて ValueError
    (fail-closed) で、既存のバイト列には触れない。
    """
    saved = parse_saved_desk_calendar(
        calendar_path.read_text(encoding="utf-8")
        if calendar_path.exists() else None)
    days = check_desk_calendar_unchanged(saved, fresh_rows)
    if saved is None:
        write_json_atomic(calendar_path, fresh_rows, indent=1)
    return days


def load_saved_desk_calendar(calendar_path: Path) -> list[date]:
    """状態再利用時に必須の保存済み calendar.json をオフラインで読む。

    状態ファイルより先に書かれるため、無いのは異常として ValueError で
    止める。存在する JSON null・list 以外・不整合な行も、新規経路と
    同じ parse_saved_desk_calendar／_calendar_rows／desk_trading_days の
    規則で ValueError (fail-closed) にし、取得も書き込みもしない。
    """
    if not calendar_path.exists():
        raise ValueError(f"{calendar_path} missing next to existing desk state")
    saved = parse_saved_desk_calendar(calendar_path.read_text(encoding="utf-8"))
    return desk_trading_days(_calendar_rows(saved, "saved"))


def _check_prev_trading_day(prev_day: date, expected_date: date,
                            trading_days) -> None:
    """prev_trading_day が expected_date の直前の営業日そのものかを検証する。

    trading_days は desk_trading_days の戻り値 (素の date の昇順・重複なし)
    を前提とし、その形が崩れていれば前営業日を正しく決められないので止める。
    """
    if (not isinstance(trading_days, Sequence)
            or isinstance(trading_days, (str, bytes)) or not trading_days):
        raise ValueError("desk trading_days must be a non-empty sequence")
    # datetime は date の派生型なので type で厳密に判定する
    if any(type(d) is not date for d in trading_days):
        raise ValueError("desk trading_days must contain plain date objects only")
    if any(a >= b for a, b in zip(trading_days, trading_days[1:])):
        raise ValueError("desk trading_days must be strictly increasing (no duplicates)")
    if expected_date not in trading_days:
        raise ValueError(f"desk state date is not a trading day: {expected_date}")
    earlier = [d for d in trading_days if d < expected_date]
    if not earlier:
        raise ValueError(f"no trading day before {expected_date} in desk calendar")
    if prev_day != earlier[-1]:
        raise ValueError(
            f"desk state prev_trading_day {prev_day} is not the previous "
            f"trading day {earlier[-1]} of {expected_date}")


def _check_eligible_matches_prev_closes(eligible, universe_codes, prev_closes) -> None:
    """eligible が固定ユニバースと前営業日終値から導いた集合そのものかを検証する。

    prev_closes は extract_prev_closes の戻り値 (5文字 code → Decimal、
    終値の無い銘柄はキー自体が無い) を前提とし、その形が崩れていれば
    対象を正しく導けないので止める: mapping であること、キーは固定
    ユニバースの code 文字列だけ (余分な銘柄は拒否)、値は有限・正の
    Decimal だけ (bool／int／float／str・NaN／Infinity・0以下は拒否)。
    その上で eligible が「ユニバース順に、prev_closes にあり終値 ≦
    DESK_P_MAX の銘柄」とちょうど一致し、各 prev_close が prev_closes
    の値と数値として等しいことを確かめる。部分集合の検証だけでは、
    対象銘柄の欠落・Pmax 超／終値なし銘柄の混入・範囲内の別の終値が
    再利用状態ファイルで黙って通る。
    """
    if not isinstance(prev_closes, Mapping):
        raise ValueError("desk prev_closes must be a mapping")
    allowed = set(universe_codes)
    for code, close in prev_closes.items():
        if not isinstance(code, str) or code not in allowed:
            raise ValueError(f"desk prev_closes code outside fixed universe: {code!r}")
        if (not isinstance(close, Decimal) or not close.is_finite()
                or close <= 0):
            raise ValueError(f"desk prev_closes value invalid for {code}: {close!r}")
    expected = [c for c in universe_codes
                if c in prev_closes and prev_closes[c] <= DESK_P_MAX]
    actual = [e["code"] for e in eligible]
    if actual != expected:
        raise ValueError(
            "desk state eligible does not match fixed universe and previous "
            f"closes: missing={sorted(set(expected) - set(actual))[:5]} "
            f"extra={sorted(set(actual) - set(expected))[:5]}")
    for e in eligible:
        if Decimal(e["prev_close"]) != prev_closes[e["code"]]:
            raise ValueError(
                f"desk state prev_close differs from previous close: {e['code']}")


def validate_desk_state(state, expected_date: date, universe=None,
                        trading_days=None, prev_closes=None):
    """日次状態ファイル (state/<日付>.json) を信用する前の純粋なオフライン検証。

    実行スクリプトは状態ファイルの eligible を code_local キーの dict へ
    詰め替えるため、日付違い・code/code_local の重複 (無言の上書き)・
    両者の不一致・前日終値の異常・前営業日の逆転があると、検証対象の
    ユニバースが黙って変わるか、分かりにくい箇所で落ちる。読み込み時と
    新規作成の書き込み前の両方で通し、不整合は ValueError で止める
    (fail-closed)。

    code/code_local の対応は data/pit_universe.json の実データ
    (2026-12-01 ロール100銘柄すべてが「5文字・末尾0・先頭4文字＝
    code_local」、例 285A0/285A) に合わせ、それ以外の形は拒否する。

    eligible が空の日も拒否する。PROTOCOL は対象0銘柄の日を定めておらず、
    100銘柄ユニバース・Pmax 1,500円で前日終値が全銘柄 Pmax 超／欠落と
    なるのは現実より取得失敗の可能性がはるかに高い。空のまま凍結すると
    その日が「取引なし」として確定してしまうため止める。

    universe (extract_desk_universe 済みの固定100銘柄) を渡した場合は、
    eligible がその部分集合で code_local・name まで一致し、ユニバース
    順序どおりであることも検証する。状態ファイル再利用経路はユニバース
    選定を通らないため、これが無いと形式だけ正しいユニバース外銘柄や
    名前違いが日次対象として凍結されたまま使われうる。実行スクリプトは
    読み込み時・書き込み前とも必ず渡す。

    fetched_at も検証する (_check_fetched_at)。実行スクリプトは対象日
    17:00 JST 前には状態を作らないため、それより前の取得時刻や書式違い・
    欠落を持つ再利用状態ファイルを完了日として通さない。

    trading_days (desk_trading_days 済みの営業日リスト) を渡した場合は、
    prev_trading_day が「expected_date より前の最大の営業日」と一致する
    ことも検証する。日付の前後だけでは、より古い営業日や非営業日を
    前営業日とする再利用状態ファイルが通り、古い前日終値がその日の
    対象判定の根拠として凍結されたまま使われうる。trading_days 自体も
    空でない・素の date だけ (datetime・文字列は拒否)・重複なし・昇順で
    あること、expected_date を含み、それより前の営業日があることを
    fail-closed で検証する。実行スクリプトは新規作成時・再利用時とも
    必ず渡す (再利用時は保存済み calendar.json をオフラインで再検証して渡す)。

    prev_closes (extract_prev_closes の戻り値) を渡した場合は universe も
    必須とし (無ければ ValueError)、eligible が固定ユニバースと前営業日
    終値から導いた集合とちょうど一致することも検証する
    (_check_eligible_matches_prev_closes)。部分集合・範囲の検証だけでは、
    終値 ≦ Pmax の銘柄の欠落、Pmax 超や終値なし銘柄の混入、範囲内の
    別の終値を持つ再利用状態ファイルが通る。実行スクリプトは新規作成時・
    再利用時とも必ず渡す (再利用時は保存済みの前営業日日足キャッシュを
    オフラインで読み直して渡す)。渡さない場合の挙動は従来どおり。

    問題がなければ state をそのまま返す (呼び出し側はそのまま使える)。
    """
    if not isinstance(expected_date, date) or expected_date not in DESK_DATES:
        raise ValueError(f"desk state expected date outside window: {expected_date!r}")
    if prev_closes is not None and universe is None:
        raise ValueError("desk prev_closes check requires the fixed universe")
    if not isinstance(state, Mapping):
        raise ValueError("desk state must be a mapping")
    if _iso_date(state.get("date"), "date") != expected_date:
        raise ValueError(f"desk state date mismatch: {state.get('date')!r} != {expected_date}")
    prev_day = _iso_date(state.get("prev_trading_day"), "prev_trading_day")
    if prev_day >= expected_date:
        raise ValueError("desk state prev_trading_day must be before date")
    if trading_days is not None:
        _check_prev_trading_day(prev_day, expected_date, trading_days)
    _check_fetched_at(state.get("fetched_at"), expected_date)
    eligible = state.get("eligible")
    if not isinstance(eligible, list):
        raise ValueError("desk state eligible must be a list")
    if not eligible:
        raise ValueError("desk state has no eligible symbols (likely fetch failure)")
    codes, locals_ = set(), set()
    for e in eligible:
        if not isinstance(e, Mapping):
            raise ValueError("desk state eligible entry must be a mapping")
        code, local, name, prev = (e.get("code"), e.get("code_local"),
                                   e.get("name"), e.get("prev_close"))
        if not all(isinstance(v, str) for v in (code, local, name)):
            raise ValueError(f"desk state code/code_local/name must be strings: {e!r}")
        # J-Quants 5文字表記 (末尾0) の先頭4文字が code_local と一致すること
        if not (len(code) == 5 and code.endswith("0") and code[:4] == local):
            raise ValueError(f"desk state code/code_local mismatch: {code!r}/{local!r}")
        if code in codes or local in locals_:
            raise ValueError(f"desk state duplicate symbol: {code!r}/{local!r}")
        codes.add(code)
        locals_.add(local)
        # 実行スクリプトは str(Decimal) で書くため文字列だけを受け付ける
        if not isinstance(prev, str):
            raise ValueError(f"desk state prev_close must be a string: {code}")
        try:
            prev_dec = Decimal(prev)
        except ArithmeticError:
            raise ValueError(f"desk state prev_close malformed: {code}") from None
        if not prev_dec.is_finite() or prev_dec <= 0 or prev_dec > DESK_P_MAX:
            raise ValueError(f"desk state prev_close outside fixed range: {code}")
    _reject_blacklisted([*codes, *locals_])
    if universe is not None:
        by_code = {}
        for i, u in enumerate(universe):
            if not isinstance(u, Mapping) or u.get("code") in by_code:
                raise ValueError("desk universe for state check is malformed")
            by_code[u.get("code")] = (i, u)
        positions = []
        for e in eligible:
            hit = by_code.get(e["code"])
            if hit is None:
                raise ValueError(
                    f"desk state symbol outside fixed universe: {e['code']}")
            i, u = hit
            if u.get("code_local") != e["code_local"] or u.get("name") != e["name"]:
                raise ValueError(
                    f"desk state symbol does not match fixed universe: {e['code']}")
            positions.append(i)
        if positions != sorted(positions):
            raise ValueError("desk state eligible is not in fixed universe order")
        if prev_closes is not None:
            # by_code は検証済みユニバースの code をユニバース順に持つ
            _check_eligible_matches_prev_closes(eligible, list(by_code), prev_closes)
    return state


def _validate_day_input(day: DayInput) -> None:
    """replay 側で無言に外れる入力欠落を、机上テスト入口で顕在化させる。

    replay は汎用基盤として前営業日終値の無い銘柄・Pmax 超過・当日外
    バーを対象外にするが、本テストの入力は呼び出し側が日次対象として
    確定した集合なので、対応の欠けや混入はデータ取得・状態ファイルの
    不整合であり、対象を黙って変えて実行しない。0バー銘柄自体は
    終日売買停止等がありうるため、ここでは拒否しない。
    """
    if set(day.bars_by_code) != set(day.prev_closes):
        raise ValueError("desk test bars and prev_closes must cover same symbols")
    for code, prev in day.prev_closes.items():
        if (not isinstance(prev, Decimal) or not prev.is_finite()
                or prev <= 0 or prev > DESK_P_MAX):
            raise ValueError(f"desk test prev_close outside fixed range: {code}")
    jst = ZoneInfo("Asia/Tokyo")
    for code, bars in day.bars_by_code.items():
        for bar in bars:
            if bar.ts.utcoffset() is None or bar.ts.astimezone(jst).date() != day.trading_date:
                raise ValueError(f"desk test bar outside trading date: {code}")


class DeskDataNotPublished(Exception):
    """当日分の分足／日足がまだ出揃っていない見込み (後で再実行すれば解消しうる)。

    データ不整合 (ValueError) とは別型にし、呼び出し側が「再試行待ち」と
    「fail-closed で止める」を取り違えないようにする。
    """


def _nonneg_integral(value, field: str, code: str) -> int:
    """bool・非有限・非整数・負値を拒否して非負整数へ。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{field} must be a number for {code}: {value!r}")
    if not math.isfinite(value) or value != int(value) or value < 0:
        raise ValueError(f"{field} must be a non-negative integer for {code}: {value!r}")
    return int(value)


def _check_daily_row_date(row: Mapping, expected_date: date, code: str) -> None:
    """対象銘柄の日足行が想定した日のものかを検証する。

    要求パラメータやキャッシュのファイル名だけを信用すると、別日の
    応答・取り違えたキャッシュを前営業日終値や当日出来高として
    凍結しうる。実データの Date は正規 ISO (例 2026-11-12) なので、
    欠落・非正規・別日はすべて ValueError (fail-closed)。行自体が
    無い場合の未公開判定 (DeskDataNotPublished) とは区別する。
    """
    if not isinstance(expected_date, date):
        raise ValueError(f"desk daily expected date invalid: {expected_date!r}")
    if _iso_date(row.get("Date"), "daily Date") != expected_date:
        raise ValueError(
            f"desk daily row date mismatch for {code}: "
            f"{row.get('Date')!r} != {expected_date}")


def fetch_fresh_desk_minutes(codes: Sequence[str], fetch_one,
                             expected_date: date) -> dict[str, list]:
    """状態未作成日の対象全銘柄を、その試行で必ず取り直す。

    状態ファイルが無い時点の分足キャッシュには由来の記録が無く、
    途中終了した前回試行の古い／部分的なバー列でも形式検証と
    0／非0の公開照合を通りうる。ここではキャッシュを一切見ず、
    対象ちょうどを順序どおり1回ずつ fetch_one へ渡す。重複コードや
    リストでない応答は ValueError (fail-closed)。レコードの形
    (Mapping で文字列の ts を持つ)、要求した銘柄コードとの一致、
    ts が対象日の正規 JST 表記 (convert_row の isoformat) で立会時刻
    (前場／後場／15:30、秒なし) であること、ts の重複もここで弾く:
    write_day でも銘柄・日付不一致・重複は拒否されるが、書き込みは銘柄ごとの逐次処理
    のため、後続銘柄の不整合をそこで初めて知ると先行銘柄だけ
    上書き済みの状態で落ちる。本数照合・書き込みより前に全銘柄分を
    検証しきる。立会外・秒付き ts や価格欠落・OHLC不整合・出来高異常も
    write_day を通って凍結され load_day で初めて落ちるため、読込側と
    同じ record_to_bar でここでも弾く (スキーマ定義は複製しない)。
    """
    if type(expected_date) is not date:
        raise ValueError(f"desk minute expected date invalid: {expected_date!r}")
    codes = list(codes)
    if len(set(codes)) != len(codes):
        raise ValueError("duplicate eligible codes")
    fetched = {}
    for code in codes:
        records = fetch_one(code)
        if not isinstance(records, list):
            raise ValueError(f"fresh minute records must be a list: {code}")
        seen_ts = set()
        for record in records:
            if not isinstance(record, Mapping) or not isinstance(
                    record.get("ts"), str):
                raise ValueError(
                    f"fresh minute record malformed: {code}: {record!r}")
            if record.get("code") != code:
                raise ValueError(
                    f"fresh minute record code mismatch: requested {code}: {record!r}")
            # startswith だけでは "2026-12-14garbage" や naive／別TZ表記が
            # write_day も通って凍結され、load_day で初めて落ちる
            try:
                parsed_ts = datetime.fromisoformat(record["ts"])
            except ValueError:
                parsed_ts = None
            if (parsed_ts is None or parsed_ts.date() != expected_date
                    or parsed_ts.utcoffset() != _JST_OFFSET
                    or parsed_ts.isoformat() != record["ts"]
                    or parsed_ts.time() not in _DESK_BAR_TIMES):
                raise ValueError(
                    f"fresh minute record ts invalid for {code}: "
                    f"{record['ts']!r} != canonical JST on {expected_date}")
            try:
                record_to_bar(dict(record))
            except SchemaError as e:
                raise ValueError(
                    f"fresh minute record schema invalid: {code}: {e}") from e
            if record["ts"] in seen_ts:
                raise ValueError(
                    f"duplicate fresh minute timestamp: {code}: {record['ts']}")
            seen_ts.add(record["ts"])
        fetched[code] = records
    return fetched


def check_minute_publication(eligible_codes: Sequence[str],
                             daily_rows: Sequence[Mapping],
                             minute_counts: Mapping[str, int],
                             expected_date: date) -> None:
    """対象銘柄ごとに、当日の分足本数と同日の日足出来高 (Vo) を突き合わせる。

    分足の公開が一部銘柄だけ遅れていると、未公開銘柄は0バーで取得され、
    そのまま書くと「終日売買停止」と区別できない0バー日として凍結される。
    日足出来高の 0／非0 とだけ照合して両者を分ける (本数の下限や出来高
    合計の一致は公式定義が異なりうるため見ない)。

    - 日足行が無い、または出来高>0 なのに0バー → DeskDataNotPublished
    - 出来高 0／欠損で0バー → 許可 (終日停止・約定なし)
    - 出来高 0／欠損なのにバーあり、数値異常、対象の重複、本数の対象と
      の不一致、対象銘柄の日足行の重複・Date の欠落／別日 → ValueError (fail-closed)
    daily_rows は当日の全銘柄行を渡してよい (対象外の行は見ない)。
    不整合は未公開より優先して報告する。
    """
    if not isinstance(daily_rows, list) or not all(
            isinstance(row, Mapping) for row in daily_rows):
        raise ValueError("daily rows must be a list of mappings")
    codes = list(eligible_codes)
    if len(set(codes)) != len(codes):
        raise ValueError("duplicate eligible codes")
    if set(minute_counts) != set(codes):
        raise ValueError("minute counts must cover exactly the eligible codes")
    counts = {c: _nonneg_integral(minute_counts[c], "minute bar count", c)
              for c in codes}
    volumes: dict[str, int | None] = {}
    for row in daily_rows:
        code = row.get("Code")
        if code not in counts:
            continue
        if code in volumes:
            raise ValueError(f"duplicate daily row for {code}")
        _check_daily_row_date(row, expected_date, code)
        vo = row.get("Vo")
        volumes[code] = None if vo is None else _nonneg_integral(vo, "Vo", code)
    pending = []
    for code in codes:
        if code not in volumes:
            pending.append(code)
        elif not volumes[code]:
            if counts[code] > 0:
                raise ValueError(f"minute bars present but daily volume is 0/missing: {code}")
        elif counts[code] == 0:
            pending.append(code)
    if pending:
        raise DeskDataNotPublished(
            f"minute/daily data not complete yet for {len(pending)} symbols: "
            + ", ".join(pending[:10]))


def extract_prev_closes(codes: Sequence[str],
                        daily_rows: Sequence[Mapping],
                        expected_date: date) -> dict[str, Decimal]:
    """前営業日の日足行から対象銘柄の終値を取り出す (一部公開の凍結防止)。

    前営業日の日足公開が一部銘柄だけ遅れていると、欠けた銘柄を黙って
    落とす形ではその日の対象が縮んだままキャッシュへ凍結される。当日
    分足の check_minute_publication と同じ規律に揃える:

    - 対象銘柄の行が無い → DeskDataNotPublished (再試行待ち)
    - 行はあるが C が None → 終値なし (終日停止等) として結果から除く。
      PROTOCOL の日次対象は「前営業日終値 ≦ Pmax」だけなので、終値の
      無い銘柄は対象外であり、日自体は止めない
    - 重複行・対象の重複・Date の欠落／別日・数値異常 (bool／非数値／非有限／0以下)
      → ValueError (fail-closed)。Pmax 超の終値はここでは弾かない
      (対象の絞り込みは呼び出し側)
    daily_rows は当日の全銘柄行を渡してよい (対象外の行は見ない)。
    不整合は未公開より優先して報告する。
    """
    if not isinstance(daily_rows, list) or not all(
            isinstance(row, Mapping) for row in daily_rows):
        raise ValueError("daily rows must be a list of mappings")
    codes = list(codes)
    if len(set(codes)) != len(codes):
        raise ValueError("duplicate universe codes")
    wanted = set(codes)
    closes: dict[str, Decimal | None] = {}
    for row in daily_rows:
        code = row.get("Code")
        if code not in wanted:
            continue
        if code in closes:
            raise ValueError(f"duplicate daily row for {code}")
        _check_daily_row_date(row, expected_date, code)
        c = row.get("C")
        if c is None:
            closes[code] = None
            continue
        if isinstance(c, bool) or not isinstance(c, (int, float, str)):
            raise ValueError(f"prev close must be numeric for {code}: {c!r}")
        try:
            value = Decimal(str(c))
        except ArithmeticError:
            raise ValueError(f"prev close malformed for {code}: {c!r}") from None
        if not value.is_finite() or value <= 0:
            raise ValueError(f"prev close outside valid range for {code}: {c!r}")
        closes[code] = value
    pending = [c for c in codes if c not in closes]
    if pending:
        raise DeskDataNotPublished(
            f"prev-day daily data not complete yet for {len(pending)} symbols: "
            + ", ".join(pending[:10]))
    return {c: v for c, v in closes.items() if v is not None}


def fetch_fresh_prev_closes(codes: Sequence[str], expected_date: date,
                            fetch_rows, cache_path: Path) -> dict[str, Decimal]:
    """状態未作成日の前営業日日足を、その試行で必ず取り直す。

    状態ファイルが無い時点の日足キャッシュには由来の記録が無く、
    途中終了した前回試行の古い行集合でも形式検証を通りうる。
    ここでは既存キャッシュを一切読まず、新規応答を固定ユニバースへ
    絞って extract_prev_closes で検証してから初めてアトミックに
    上書きする。未公開 (DeskDataNotPublished) や不整合 (ValueError)
    では既存キャッシュのバイト列にも触れない。状態がある日の
    オフライン照合は呼び出し側の別経路であり、ここは通らない。
    """
    codes = list(codes)
    all_rows = fetch_rows()
    if not isinstance(all_rows, list) or not all(
            isinstance(r, Mapping) for r in all_rows):
        raise ValueError("fresh daily rows must be a list of mappings")
    wanted = set(codes)
    rows = [dict(r) for r in all_rows if r.get("Code") in wanted]
    closes = extract_prev_closes(codes, rows, expected_date)
    write_json_atomic(cache_path, rows)
    return closes


def _checked_minute_counts(counts, eligible_codes: Sequence[str],
                           field: str) -> dict[str, int]:
    """分足本数の mapping が対象銘柄ちょうどを覆い、値が 0..327 の素の int かを検証する。"""
    if not isinstance(counts, Mapping):
        raise ValueError(f"desk {field} must be a mapping")
    wanted = set(eligible_codes)
    missing = sorted(wanted - set(counts))
    extra = sorted(map(repr, set(counts) - wanted))
    if missing or extra:
        raise ValueError(
            f"desk {field} must cover exactly the eligible codes: "
            f"missing={missing[:10]} extra={extra[:10]}")
    for code in eligible_codes:
        n = counts[code]
        # bool は int の派生型なので type で厳密に判定する (float・str も拒否)
        if type(n) is not int or not 0 <= n <= EXPECTED_BARS_PER_DAY:
            raise ValueError(
                f"desk {field} for {code} must be an int in "
                f"0..{EXPECTED_BARS_PER_DAY}: {n!r}")
    return {code: counts[code] for code in eligible_codes}


def check_desk_minute_counts(state, actual_counts) -> None:
    """完了日の分足本数が、状態ファイル作成時に公開検証を通った本数と一致するかの純粋なオフライン検証。

    実行スクリプトは状態ファイル作成時に check_minute_publication で
    対象銘柄ごとの分足本数を日足出来高と照合するが、再利用時は分足
    キャッシュを load_day で読み直すだけで、load_day は銘柄・日付・
    立会時間・重複・出来高の形式しか見ない。作成後にキャッシュが
    少ない本数へ切り詰められた・0バーへ空にされた・本数の違う別の
    正当なバー列へ差し替えられた場合、完了日のリプレイ結果が黙って
    変わる。作成時の本数 (公開検証に渡したのと同じ dict) を状態の
    "minute_counts" に記録し、作成時 (書き込み前) と毎回の再利用時に
    実本数と突き合わせて止める:

    - state は validate_desk_state 済みを前提とするが、読む部分は
      fail-closed で検証する: mapping であること、eligible がリストで
      各要素の code が文字列であること、"minute_counts" が mapping で
      キーが eligible の5文字 code ちょうど (code_local ではない)、値が
      素の int (bool／float／str は拒否) で 0..EXPECTED_BARS_PER_DAY
    - actual_counts も同じ形 (eligible の code ちょうど・素の int・範囲内)
    - 記録本数と実本数が銘柄ごとに完全一致すること。不一致は銘柄名を
      挙げて ValueError
    記録0・実0 は許可する (終日停止として公開検証を通過済み)。
    問題がなければ None を返す。
    """
    if not isinstance(state, Mapping):
        raise ValueError("desk state must be a mapping")
    eligible = state.get("eligible")
    if not isinstance(eligible, list):
        raise ValueError("desk state eligible must be a list")
    codes = []
    for e in eligible:
        if not isinstance(e, Mapping) or not isinstance(e.get("code"), str):
            raise ValueError(f"desk state eligible entry malformed: {e!r}")
        codes.append(e["code"])
    if len(set(codes)) != len(codes):
        raise ValueError("desk state eligible has duplicate codes")
    if "minute_counts" not in state:
        raise ValueError("desk state minute_counts missing")
    recorded = _checked_minute_counts(state["minute_counts"], codes,
                                      "state minute_counts")
    actual = _checked_minute_counts(actual_counts, codes, "actual minute counts")
    diff = [c for c in codes if recorded[c] != actual[c]]
    if diff:
        raise ValueError(
            "desk minute bar counts differ from publication-time record: "
            + ", ".join(f"{c} recorded={recorded[c]} actual={actual[c]}"
                        for c in diff[:10]))



_SHA256_HEX = re.compile(r"[0-9a-f]{64}")


def _checked_minute_digests(digests, eligible_codes, field):
    """分足sha256の mapping が対象銘柄ちょうどを覆い、正規の小文字64桁hexかを検証する。"""
    if not isinstance(digests, Mapping):
        raise ValueError(f"desk {field} must be a mapping")
    wanted=set(eligible_codes)
    missing=sorted(wanted-set(digests)); extra=sorted(map(repr,set(digests)-wanted))
    if missing or extra:
        raise ValueError(f"desk {field} must cover exactly the eligible codes: missing={missing[:10]} extra={extra[:10]}")
    for code in eligible_codes:
        v=digests[code]
        if not isinstance(v,str) or not _SHA256_HEX.fullmatch(v):
            raise ValueError(f"desk {field} for {code} must be lowercase 64-hex sha256: {v!r}")
    return {c:digests[c] for c in eligible_codes}


def check_desk_minute_digests(state, actual_digests) -> None:
    """完了日の分足ファイルが作成時のsha256と一致するかの純粋なオフライン検証。

    本数照合だけでは、同本数の別の正当なバー列への差し替えで完了日の
    リプレイ結果が黙って変わる。作成時に全対象ファイルのsha256を状態の
    "minute_sha256" へ記録し、毎回の再利用時に実ファイルと突き合わせる。
    欠落・余分・不正書式・不一致はすべて ValueError (fail-closed)。
    """
    if not isinstance(state, Mapping):
        raise ValueError("desk state must be a mapping")
    eligible=state.get("eligible")
    if not isinstance(eligible,list):
        raise ValueError("desk state eligible must be a list")
    codes=[]
    for e in eligible:
        if not isinstance(e,Mapping) or not isinstance(e.get("code"),str):
            raise ValueError(f"desk state eligible entry malformed: {e!r}")
        codes.append(e["code"])
    if len(set(codes))!=len(codes):
        raise ValueError("desk state eligible has duplicate codes")
    if "minute_sha256" not in state:
        raise ValueError("desk state minute_sha256 missing")
    recorded=_checked_minute_digests(state["minute_sha256"],codes,"state minute_sha256")
    actual=_checked_minute_digests(actual_digests,codes,"actual minute sha256")
    diff=[c for c in codes if recorded[c]!=actual[c]]
    if diff:
        raise ValueError("desk minute file sha256 differs from creation-time record: "+", ".join(diff[:10]))

def run_desk_replay(days: Sequence[DayInput], *,
                    collect_rejection_records: bool = False) -> ReplayResult:
    _completed_prefix([day.trading_date for day in days])
    for day in days:
        _reject_blacklisted([*day.bars_by_code, *day.prev_closes])
        _validate_day_input(day)
    cfg = desk_configs()
    if collect_rejection_records:
        # 観測記録だけを増やす。凍結した判定設定は1項目も変えない
        cfg["engine_cfg"] = replace(cfg["engine_cfg"],
                                    collect_rejection_records=True)
    return run_historical_replay(list(days), **cfg)


def rejection_diagnostics(records, trading_date: date, code: str) -> dict:
    """replay が実際に記録した棄却だけを銘柄別JSONへ変換する。

    日次集計から銘柄を推測せず、ストップ幅は参照価格とストップ価格の
    両方が記録にある場合だけ出す。想定1単元損失とR上限も判定時に
    計算されていた棄却だけに付く。
    """
    selected = [r for r in records
                if r.trading_date == trading_date and r.code == code]
    counts: dict[str, int] = {}
    details = []
    for r in selected:
        reason = str(r.reason)
        counts[reason] = counts.get(reason, 0) + 1
        details.append({
            "reason": reason,
            "at": r.at.isoformat(),
            "signal_bar_time": (r.signal_bar_time.isoformat()
                                if r.signal_bar_time is not None else None),
            "reference_price": (str(r.reference_price)
                                if r.reference_price is not None else None),
            "stop_price": (str(r.stop_price)
                           if r.stop_price is not None else None),
            "stop_width_per_share_yen": (
                str(r.reference_price - r.stop_price)
                if r.reference_price is not None and r.stop_price is not None
                else None),
            "estimated_lot_loss_yen": (
                str(r.estimated_lot_loss_yen)
                if r.estimated_lot_loss_yen is not None else None),
            "r_trade_yen": (str(r.r_trade_yen)
                            if r.r_trade_yen is not None else None),
        })
    return {"rejected_counts": dict(sorted(counts.items())),
            "rejections": details}


def check_rejection_records_match_counts(records, trading_date: date,
                                         day_rejected: Mapping[str, int]) -> None:
    """銘柄別記録の合計が既存の日次集計と一致しない診断を出さない。"""
    counts: dict[str, int] = {}
    for r in records:
        if r.trading_date == trading_date:
            counts[str(r.reason)] = counts.get(str(r.reason), 0) + 1
    if counts != dict(day_rejected):
        raise ValueError(
            f"rejection records do not match day counts for {trading_date}: "
            f"{counts} != {dict(day_rejected)}")


def diagnose_desk_days(days: Sequence[DayInput],
                       names: Mapping[str, str] | None = None) -> list[dict]:
    """取引なしの理由を銘柄ごとに出す読み取り専用診断 (2026-12-14追加)。

    初日は対象7銘柄・取引なし・rejected_counts 空で、シグナル成立前の
    「ブレイクなし／出来高未達」が一切記録されない穴があった。本関数は
    凍結ルール (ORB-E0・レンジ15分・出来高1.5倍・15:18打切り) の判定窓を
    replay と同じ定義でなぞって分類だけを行い、戦略・約定・損益・対象・
    閾値には一切接続しない (結果を見たパラメータ調整の材料にもしない)。

    分類: traded / signal_no_trade (シグナル成立したが約定なし。replay の
    診断専用棄却記録から銘柄別の理由・時刻・判定時金額を付け、日次集計
    との一致も検証する)
    / breakout_volume_below (最大出来高倍率つき) / no_breakout /
    range_unavailable。対象集合は replay 自身の寄付き前選択
    (subuniverse_diagnostics の new_codes) を正とし、rejected の日次差分は
    完了区間の先頭からの prefix 再実行で取る (残高引き継ぎは本実行と同一)。
    """
    days = list(days)
    _completed_prefix([day.trading_date for day in days])
    cfg = desk_configs()
    params, engine, risk = cfg["orb_params"], cfg["engine_cfg"], cfg["risk_cfg"]
    jst = ZoneInfo("Asia/Tokyo")
    names = names or {}
    out, prev_rejected = [], {}
    for i, day in enumerate(days):
        result = run_desk_replay(days[:i + 1],
                                 collect_rejection_records=True)
        day_rejected = {}
        for key in sorted(set(result.rejected_counts) | set(prev_rejected)):
            delta = result.rejected_counts.get(key, 0) - prev_rejected.get(key, 0)
            if delta < 0:
                raise ValueError("desk rejected_counts regressed between prefixes")
            if delta:
                day_rejected[key] = delta
        prev_rejected = dict(result.rejected_counts)
        check_rejection_records_match_counts(
            result.rejection_records, day.trading_date, day_rejected)
        diag = next(d for d in result.subuniverse_diagnostics
                    if d.trading_date == day.trading_date)
        traded = {t.code for t in result.trades
                  if t.trading_date == day.trading_date}
        gate = datetime.combine(day.trading_date, risk.no_new_orders_after,
                                tzinfo=jst)
        symbols = []
        for code in diag.selection.new_codes:
            bars = sorted(day.bars_by_code.get(code, ()), key=lambda b: b.ts)
            entry = {"code": code, "name": names.get(code),
                     **rejection_diagnostics(result.rejection_records,
                                             day.trading_date, code)}
            window = extract_opening_window(bars, params.range_minutes)
            avg = (Decimal(window.cumulative_volume) / Decimal(params.range_minutes)
                   if window is not None else Decimal("0"))
            if (window is None or len(window.bars) < engine.min_or_bars
                    or window.width <= 0 or avg <= 0):
                entry.update(status="range_unavailable",
                             bars=len(bars),
                             range_bars=0 if window is None else len(window.bars))
                symbols.append(entry)
                continue
            breakouts = []
            for bar in bars:
                # replay と同じ窓: 確定時刻 (ts+1分) が立会クロック内・
                # レンジ終端より後・15:18未満のバーだけがシグナル判定対象
                t_now = bar.ts.astimezone(jst) + timedelta(minutes=1)
                tod = t_now.time()
                if not (time(9, 1) <= tod <= time(11, 31)
                        or time(12, 31) <= tod <= time(15, 31)):
                    continue
                if t_now <= window.t_end or t_now >= gate:
                    continue
                if bar.close > window.high:
                    breakouts.append((bar, Decimal(bar.volume) / avg))
            signals = [(b, r) for b, r in breakouts
                       if Decimal(b.volume) >= avg * params.volume_multiplier]
            entry.update(
                range_high=str(window.high),
                range_avg_volume=str(avg),
                volume_threshold_ratio=str(params.volume_multiplier),
                breakout_bars=len(breakouts),
                signal_bars=len(signals),
                max_breakout_volume_ratio=(
                    f"{max(r for _, r in breakouts):.4f}" if breakouts else None),
                first_signal_time=(signals[0][0].ts.astimezone(jst).isoformat()
                                   if signals else None),
                events=[e.kind for e in result.events
                        if e.trading_date == day.trading_date and e.code == code])
            entry["status"] = (
                "traded" if code in traded else
                "signal_no_trade" if signals else
                "breakout_volume_below" if breakouts else "no_breakout")
            symbols.append(entry)
        out.append({"date": day.trading_date.isoformat(),
                    "day_rejected_counts": day_rejected,
                    "rejected_counts_scope": "day_aggregate",
                    "symbols": symbols})
    return out


def parse_saved_desk_results(text: str | None):
    """保存済み results.json の本文を check_desk_results_overwrite の
    existing へ変換する純粋関数。text が None (ファイルなし・初回) だけが
    None を返す。ファイルが存在し中身が JSON null なら「結果なし」と
    取り違えて退行チェックを素通りさせないよう ValueError (fail-closed)。
    それ以外の JSON 値は変えずに返し、形・kind・退行の判定は
    check_desk_results_overwrite に任せる。
    """
    if text is None:
        return None
    parsed = json.loads(text)
    if parsed is None:
        raise ValueError("saved desk results.json exists but contains JSON null")
    return parsed


def check_desk_results_overwrite(existing, completed: Sequence[date]) -> None:
    """既存 results.json を新しい完了区間で上書きしてよいかの純粋なオフライン検証。

    実行スクリプトは対象日までの完了区間で毎回 results.json を書き直すため、
    週後半まで完了した後に前の日付で再実行すると、全期間の結果が短い
    区間の結果へ黙って置き換わる。これを書き込み (と取得) より前に止める:

    - existing が None (結果ファイルなし) → 許可
    - completed は _completed_prefix の検証を通すこと
    - existing は kind が "desk_forward_test_gate_excluded" の mapping で、
      completed_dates が正規 ISO 文字列のリストかつ DESK_DATES の空でない
      先頭区間であること。読めない結果ファイルを黙って上書きしないよう、
      それ以外はすべて ValueError (fail-closed)
    - 既存の完了日数が新しい完了区間より長い → ValueError (退行の拒否)。
      同じ長さ (冪等な再実行)・短い (通常の日次前進) は許可
    """
    completed = _completed_prefix(completed)
    if existing is None:
        return
    if not isinstance(existing, Mapping):
        raise ValueError("existing desk results must be a mapping")
    if existing.get("kind") != "desk_forward_test_gate_excluded":
        raise ValueError(
            f"existing desk results kind mismatch: {existing.get('kind')!r}")
    raw = existing.get("completed_dates")
    if not isinstance(raw, list):
        raise ValueError("existing desk results completed_dates must be a list")
    done = _completed_prefix(
        [_iso_date(v, "results completed_dates") for v in raw])
    if len(done) > len(completed):
        raise ValueError(
            f"refusing to regress desk results: existing covers through "
            f"{done[-1]}, re-run covers only through {completed[-1]}")


def desk_weekly_goal(completed: Sequence[date], pre_tax_pnl: Decimal) -> dict:
    """2026-12-14ユーザー指示の週間目標を、取引ルールと切り離して集計する。

    目標は各日のプラスではなく、12/14〜18の累積税引後損益が0円を
    上回ること。プラス金額は未確定。税額は週間累積の税引前損益が
    プラスの場合だけ20.315%を掛ける近似で、他口座・繰越・年内の
    他の損益は0固定。取引コストは損益に含まれ、J-Quants等の固定費は
    含めない。途中日は達成・未達成を確定せず in_progress とする。
    """
    completed = _completed_prefix(completed)
    if not isinstance(pre_tax_pnl, Decimal) or not pre_tax_pnl.is_finite():
        raise ValueError("pre_tax_pnl must be a finite Decimal")
    estimated_tax = max(pre_tax_pnl, Decimal("0")) * DESK_TAX_RATE
    after_tax = pre_tax_pnl - estimated_tax
    final = len(completed) == len(DESK_DATES)
    return {
        "scope": "2026-12-14..2026-12-18",
        "target": "cumulative_after_tax_pnl_gt_0",
        "target_amount_yen": None,
        "status": ("achieved" if after_tax > 0 else "not_achieved") if final
                  else "in_progress",
        "currently_positive": after_tax > 0,
        "completed_trading_days": len(completed),
        "remaining_trading_days": len(DESK_DATES) - len(completed),
        "pre_tax_pnl_yen": str(pre_tax_pnl),
        "tax_rate": str(DESK_TAX_RATE),
        "estimated_tax_yen": str(estimated_tax),
        "after_tax_pnl_yen": str(after_tax),
        "fixed_data_cost_included": False,
        "basis": "週間累積税引前損益がプラスの場合のみ20.315%課税する近似。他口座・繰越・年内の他の損益は0固定。取引コスト込み、J-Quants等の固定費は含めない。",
    }


def summarize(result: ReplayResult, completed: Sequence[date],
              names: Mapping[str, str] | None = None) -> dict:
    completed = _completed_prefix(completed)
    stray = {t.trading_date for t in result.trades} | {
        e.trading_date for e in result.events}
    if not stray <= set(completed):
        raise ValueError("replay result contains dates outside completed prefix")
    _reject_blacklisted([t.code for t in result.trades]
                        + [e.code for e in result.events])
    # replay は決済不能ポジションを OVERNIGHT_ANOMALY として統計から
    # 隔離する。その建玉の取得原価も未確定損益も trades に入らないため、
    # 初期資金＋決済済み損益を「残高」として出すと実態より良く見える。
    # 異常を結果JSONの片隅に残すだけにせず、集計自体を止めて顕在化させる。
    if result.eod_leak_days or any(
            e.kind == "OVERNIGHT_ANOMALY" for e in result.events):
        raise ValueError(
            "desk test balance undefined: overnight anomaly position")
    if result.net_profit != sum(
            (t.net_pnl for t in result.trades), Decimal("0")):
        raise ValueError("desk test net_profit does not match trades")
    names = names or {}
    by_day = []
    balance = DESK_CAPITAL
    for d in completed:
        trades = [t for t in result.trades if t.trading_date == d]
        pnl = sum((t.net_pnl for t in trades), Decimal("0"))
        balance += pnl
        by_day.append({
            "date": d.isoformat(),
            "trades": [{
                "code": t.code, "name": names.get(t.code),
                "qty": t.qty,
                "entry_time": t.entry_time.isoformat(),
                "exit_time": t.exit_time.isoformat(),
                "entry_exec_price": str(t.entry_exec_price),
                "exit_exec_price": str(t.exit_exec_price),
                "net_pnl_yen": str(t.net_pnl),
                "exit_reason": str(t.exit_reason),
            } for t in trades],
            "day_pnl_yen": str(pnl),
            "balance_yen": str(balance),
        })
    return {
        "kind": "desk_forward_test_gate_excluded",
        "initial_capital_yen": str(DESK_CAPITAL),
        "completed_dates": [d.isoformat() for d in completed],
        "by_day": by_day,
        "cumulative_pnl_yen": str(balance - DESK_CAPITAL),
        "weekly_goal": desk_weekly_goal(completed, balance - DESK_CAPITAL),
        "balance_yen": str(balance),
        "rejected_counts": dict(sorted(result.rejected_counts.items())),
        "events": [{"kind": e.kind, "date": e.trading_date.isoformat(),
                    "code": e.code} for e in result.events],
        "note": "G1/G2判定・候補選択・パラメータ調整には使わない。1週間で優位性は証明できない。",
    }
