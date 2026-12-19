"""Pre-G2: 起動時銘柄登録手順の純粋コア。

PLAN「Pre-G2」の「サブユニバース上限を45銘柄以下に明文化（kabu
ステーションAPIの登録上限50銘柄への安全マージン）。起動時は
unregister/all → 対象銘柄のみ登録」の手順判定だけを担う。

- 対象は開始前に検証する: 1〜45件・重複なし・英数字4文字コード・
  ブラックリスト含有なし。ブラックリストは注入必須とし、渡し忘れを
  fail-closed にする (本モジュールはファイルを読まない)。
- 順序は unregister/all 成功確認 → 対象銘柄のみ登録 → 登録済み集合の
  観測が対象と完全一致、の直列のみ。順序外の呼び出しは例外。
- 観測が欠落 (None)・不足・余分のいずれでも ready にしない。空観測を
  「登録なしで正常」とは読まない。
- どの段階の失敗でも FAILED となり、登録だけの再試行は許さない。
  再開は restart() のうえ unregister/all からやり直す。
- 注入された確認・観測のみで決定的に判定する。実口座・実発注・
  ネットワーク・壁時計には接続しない。HTTP配線はフェーズ1。
- targets は入力順序を保持する (再ソートしない)。観測 verify は集合一致で
  判定し、missing/extra の表示だけを sorted にする。

UCAP-1 の主張範囲: 寄付き前決定論サブユニバース (subuniverse_selector) の
登録順・枠消費が実運用登録入力へ保存されることを主張するのは
``startup_registration_from_selection`` 経由の構築だけである。素の
``StartupRegistration`` 直接構築は互換のため残すが、渡された4文字列を
検証して順序どおり保持するだけで、選択規則との整合は主張しない。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from enum import Enum
from typing import Iterable, Optional

from .blacklist import Blacklist
from .subuniverse_selector import SubuniverseSelection

MAX_REGISTERED_SYMBOLS = 45  # 公式上限50への安全マージン (PLAN Pre-G2)
_CODE_RE = re.compile(r"^[0-9A-Z]{4}$")
_EVAL_CODE_RE = re.compile(r"\A[0-9A-Z]{4}0\Z")  # J-Quants 5文字 (末尾0)
_SELECTION_FIELDS = ("close_only", "new_codes", "eligible_before_cap",
                     "capped_out", "pmax_missing_close", "pmax_excluded")

REASON_UNREGISTER_FAILED = "unregister_all_failed"
REASON_REGISTER_FAILED = "register_failed"
REASON_OBSERVATION_MISSING = "registration_observation_missing"
REASON_SYMBOLS_MISSING = "registered_symbols_missing"
REASON_SYMBOLS_EXTRA = "registered_symbols_extra"


class RegistrationState(str, Enum):
    INITIAL = "initial"
    UNREGISTERED = "unregistered"
    REGISTERED_UNVERIFIED = "registered_unverified"
    READY = "ready"
    FAILED = "failed"


@dataclass(frozen=True)
class RegistrationResult:
    state: RegistrationState
    targets: tuple[str, ...]
    reasons: tuple[str, ...] = ()
    missing: tuple[str, ...] = ()
    extra: tuple[str, ...] = ()

    @property
    def ready(self) -> bool:
        return self.state is RegistrationState.READY


def _require_bool(value: object, name: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{name} must be a bool")
    return value


class StartupRegistration:
    """unregister/all → 対象のみ登録 → 完全一致確認 の状態機械。

    targets は入力順序のまま保持する。UCAP-1 の選択結果から作る場合は
    ``startup_registration_from_selection`` を使うこと。
    """

    def __init__(self, targets: Iterable[str], blacklist: Blacklist) -> None:
        if not isinstance(blacklist, Blacklist):
            raise ValueError("blacklist must be injected")
        if isinstance(targets, (str, bytes)):
            raise ValueError("targets must be an iterable of codes, not a string")
        codes = tuple(targets)
        if not codes:
            raise ValueError("targets must not be empty")
        if len(codes) > MAX_REGISTERED_SYMBOLS:
            raise ValueError(f"targets exceed {MAX_REGISTERED_SYMBOLS} symbols")
        if len(set(codes)) != len(codes):
            raise ValueError("targets contain duplicates")
        for code in codes:
            if not isinstance(code, str) or not _CODE_RE.match(code):
                raise ValueError(f"invalid symbol code: {code!r}")
            if blacklist.contains(code):
                raise ValueError(f"blacklisted symbol in targets: {code}")
        self._targets = codes
        self._state = RegistrationState.INITIAL
        self._result = RegistrationResult(self._state, self._targets)

    @property
    def targets(self) -> tuple[str, ...]:
        return self._targets

    @property
    def result(self) -> RegistrationResult:
        return self._result

    def _set(self, state: RegistrationState, **kw) -> RegistrationResult:
        self._state = state
        self._result = RegistrationResult(state, self._targets, **kw)
        return self._result

    def _require(self, expected: RegistrationState, action: str) -> None:
        if self._state is not expected:
            raise ValueError(
                f"{action} requires state {expected.value}, got {self._state.value}"
            )

    def mark_unregister_all(self, ok: bool) -> RegistrationResult:
        self._require(RegistrationState.INITIAL, "unregister/all")
        if not _require_bool(ok, "ok"):
            return self._set(RegistrationState.FAILED,
                             reasons=(REASON_UNREGISTER_FAILED,))
        return self._set(RegistrationState.UNREGISTERED)

    def mark_register(self, ok: bool) -> RegistrationResult:
        """対象銘柄のみの登録結果。登録対象は targets で固定され、ここで変えられない。"""
        self._require(RegistrationState.UNREGISTERED, "register")
        if not _require_bool(ok, "ok"):
            return self._set(RegistrationState.FAILED,
                             reasons=(REASON_REGISTER_FAILED,))
        return self._set(RegistrationState.REGISTERED_UNVERIFIED)

    def verify(self, observed: Optional[Iterable[str]]) -> RegistrationResult:
        self._require(RegistrationState.REGISTERED_UNVERIFIED, "verify")
        if observed is None or isinstance(observed, (str, bytes)):
            return self._set(RegistrationState.FAILED,
                             reasons=(REASON_OBSERVATION_MISSING,))
        seen = tuple(observed)
        if any(not isinstance(c, str) or not _CODE_RE.match(c) for c in seen):
            raise ValueError("observed contains an invalid symbol code")
        if len(set(seen)) != len(seen):
            raise ValueError("observed contains duplicates")
        missing = tuple(sorted(set(self._targets) - set(seen)))
        extra = tuple(sorted(set(seen) - set(self._targets)))
        reasons = tuple(
            r for r, present in ((REASON_SYMBOLS_MISSING, missing),
                                 (REASON_SYMBOLS_EXTRA, extra)) if present
        )
        if reasons:
            return self._set(RegistrationState.FAILED, reasons=reasons,
                             missing=missing, extra=extra)
        return self._set(RegistrationState.READY)

    def restart(self) -> RegistrationResult:
        """失敗後の再開。登録だけの再試行はなく、unregister/all からやり直す。"""
        self._require(RegistrationState.FAILED, "restart")
        return self._set(RegistrationState.INITIAL)


def _selection_field(selection: SubuniverseSelection, name: str) -> tuple[str, ...]:
    value = getattr(selection, name)
    if type(value) is not tuple:
        raise ValueError(f"selection.{name} must be a tuple")
    for code in value:
        if not isinstance(code, str) or not _EVAL_CODE_RE.match(code):
            raise ValueError(
                f"selection.{name} has a non J-Quants 5-char code: {code!r}")
    if len(set(value)) != len(value):
        raise ValueError(f"selection.{name} contains duplicates")
    return value


def startup_registration_from_selection(
        selection: SubuniverseSelection, blacklist: Blacklist,
) -> StartupRegistration:
    """UCAP-1 選択結果から起動時登録を作る、5文字→4文字の単一境界。

    - 入力は正式評価側の J-Quants 5文字コード (末尾0) で構成された
      ``SubuniverseSelection`` 専用。PiT 月初スナップショットの4文字リストを
      固定流用する入口ではない (4文字を渡すと拒否する)。4文字への変換は
      ここだけで行い、4文字から5文字へ戻す経路は持たない。
    - 全6欄の型・コード形式・欄内重複・欄間の互いに素・
      ``eligible_before_cap == new_codes + capped_out`` (順序込み)・
      登録数 45 以下・capped_out があれば登録数ちょうど 45、を fail-closed で
      検証し、手作りの不整合 selection を通さない。
    - 登録対象は ``selection.registered`` (close_only 先頭＋PiT 順) の先頭4文字を
      順序そのままで渡す。空・ブラックリスト・重複は StartupRegistration 側の
      既存検証で拒否される。
    - 当日バー・当日価格・ランキング再計算を受け取る引数は持たない。
      ネットワーク・実口座・ファイル読み取りは行わない。
    - UCAP-3 (P-5 接続・info 系ガード) は対象外。
    """
    if type(selection) is not SubuniverseSelection:
        raise ValueError("selection must be a SubuniverseSelection")
    fields = {name: _selection_field(selection, name) for name in _SELECTION_FIELDS}
    disjoint = ("close_only", "eligible_before_cap",
                "pmax_missing_close", "pmax_excluded")
    seen: set[str] = set()
    for name in disjoint:
        overlap = seen & set(fields[name])
        if overlap:
            raise ValueError(
                f"selection.{name} overlaps other fields: {sorted(overlap)}")
        seen |= set(fields[name])
    if fields["eligible_before_cap"] != fields["new_codes"] + fields["capped_out"]:
        raise ValueError("selection.eligible_before_cap != new_codes + capped_out")
    registered = fields["close_only"] + fields["new_codes"]
    if len(registered) > MAX_REGISTERED_SYMBOLS:
        raise ValueError(
            f"selection registers more than {MAX_REGISTERED_SYMBOLS} symbols")
    if fields["capped_out"] and len(registered) != MAX_REGISTERED_SYMBOLS:
        raise ValueError(
            "selection has capped_out codes while registration slots remain")
    if registered != selection.registered:
        raise ValueError("selection.registered is inconsistent with its fields")
    return StartupRegistration(tuple(code[:4] for code in registered), blacklist)
