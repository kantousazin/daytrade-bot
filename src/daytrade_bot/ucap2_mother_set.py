"""UCAP-2 第一歩: 対照・補助基準線・層別診断の母集合ガード（純粋関数のみ）。

出典: PLAN.md UCAP-2 節。UCAP-1 で確定した当日の新規取引対象サブユニバース
（``SubuniverseSelection.new_codes``＝切り詰め後の最大45銘柄から close_only を
除いたもの）を、V-1 対照・均等基準線・層別診断が共通に使う「母集合」とする
ための独立したガード部品である。

主張範囲（本ステップ）:
  - 本モジュールは母集合の取り出し・指紋化・包含検証だけを担う。
  - 既存の V-1（v1_control）／V-2（v2_stratification）／均等基準線
    （s1_supplement）／UC-1／replay／desk_forward_test への配線は行っていない。
    これらの母集合が実際に統一されたとは、本モジュール単体では主張しない。
  - 実データ・台帳・実口座・発注には一切触れない。

母集合の定義:
  - mother = ``selection.new_codes`` そのもの（PiT 順を保持し、再ソートしない）。
  - close_only（異常持ち越し）・capped_out（46位以降）・pmax_missing_close・
    pmax_excluded は母集合外である。
  - 母集合は単一営業日の selection であり、複数営業日にまたがる検証は
    日別に分けて呼ぶ前提とする。

全ての検証は fail-closed（不正・不整合は ValueError）である。
"""
from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Set

from .subuniverse_selector import SubuniverseSelection

# UCAP-1 の既存確定値（subuniverse_selector.MAX_SUBUNIVERSE_SYMBOLS と同値）。
# import 制約（SubuniverseSelection と標準ライブラリのみ）のため値を複製し、
# 一致はテストで固定する。新しい閾値ではない。
_REGISTRATION_CAP = 45

_CODE_RE = re.compile(r"\A[0-9A-Z]{4}0\Z")

_FIELDS = (
    "close_only",
    "new_codes",
    "eligible_before_cap",
    "capped_out",
    "pmax_missing_close",
    "pmax_excluded",
)


def _check_code(code: object, where: str) -> str:
    if not isinstance(code, str) or _CODE_RE.match(code) is None:
        raise ValueError(f"{where}: invalid code {code!r}")
    return code


def _as_code_tuple(values: object, where: str) -> tuple[str, ...]:
    """順序付きのコード列として取り込み、各要素の形式だけを検証する（重複は許す）。"""
    if isinstance(values, (str, bytes, bytearray)):
        raise ValueError(f"{where}: a bare string/bytes is not a code sequence")
    if isinstance(values, (Mapping, Set)):
        raise ValueError(f"{where}: unordered container is not a code sequence")
    try:
        items = tuple(values)  # type: ignore[arg-type]
    except TypeError as exc:
        raise ValueError(f"{where}: not iterable: {values!r}") from exc
    for code in items:
        _check_code(code, where)
    return items


def _validated_selection(selection: object) -> SubuniverseSelection:
    if type(selection) is not SubuniverseSelection:
        raise ValueError(
            f"selection must be exactly SubuniverseSelection, got {type(selection).__name__}")
    for name in _FIELDS:
        value = getattr(selection, name)
        if type(value) is not tuple:
            raise ValueError(f"selection.{name} must be a tuple, got {type(value).__name__}")
        for code in value:
            _check_code(code, f"selection.{name}")
        if len(set(value)) != len(value):
            raise ValueError(f"selection.{name} contains duplicates")

    close_only = selection.close_only
    new_codes = selection.new_codes
    capped_out = selection.capped_out
    overlap = set(close_only) & set(new_codes)
    if overlap:
        raise ValueError(f"close_only and new_codes overlap: {sorted(overlap)}")
    if selection.eligible_before_cap != new_codes + capped_out:
        raise ValueError("eligible_before_cap must equal new_codes + capped_out (order included)")
    registered = len(close_only) + len(new_codes)
    if registered > _REGISTRATION_CAP:
        raise ValueError(
            f"registered total {registered} exceeds the {_REGISTRATION_CAP}-symbol cap")
    if capped_out and registered != _REGISTRATION_CAP:
        raise ValueError(
            f"capped_out is non-empty but registered total is {registered}, "
            f"not {_REGISTRATION_CAP}")
    return selection


def mother_codes(selection: SubuniverseSelection) -> tuple[str, ...]:
    """検証済み selection から母集合（``new_codes`` そのもの、PiT 順）を返す。

    close_only は含めない。順序は保持し再ソートしない。
    """
    return _validated_selection(selection).new_codes


def mother_digest(selection: SubuniverseSelection) -> str:
    """母集合コード列を改行区切りで連結した UTF-8 の sha256 hex（64文字小文字）。

    順序込みの指紋であり、並びが変われば値も変わる。
    """
    codes = mother_codes(selection)
    return hashlib.sha256("\n".join(codes).encode("utf-8")).hexdigest()


def _outside(codes: tuple[str, ...], mother: tuple[str, ...]) -> list[str]:
    mother_set = set(mother)
    return [code for code in codes if code not in mother_set]


def assert_within_mother(
    codes: Iterable[str],
    selection: SubuniverseSelection,
    *,
    purpose: str,
) -> tuple[str, ...]:
    """``codes`` が全て母集合内であることを検証し、入力順のまま tuple で返す。

    codes 内の重複は拒否する。空列は通過するが、母集合（selection）の検証は
    必ず行う。母集合外（close_only・capped_out・欠落欄を含む）が1件でもあれば
    ValueError（メッセージに purpose と外れたコードを含める）。
    """
    if not isinstance(purpose, str) or not purpose:
        raise ValueError("purpose must be a non-empty str")
    mother = mother_codes(selection)
    items = _as_code_tuple(codes, f"codes[{purpose}]")
    if len(set(items)) != len(items):
        raise ValueError(f"codes[{purpose}] contains duplicates")
    outside = _outside(items, mother)
    if outside:
        raise ValueError(f"[{purpose}] codes outside the UCAP-2 mother set: {outside}")
    return items


def validate_control_picks(
    picks: Iterable[Iterable[str]],
    selection: SubuniverseSelection,
) -> int:
    """V-1 対照の反復ごとの置換先コード列が全て母集合内であることを検証する。

    ``picks`` は「反復ごとの置換先コード列」の列。全置換先が母集合内なら
    置換先の総件数を返す。1件でも母集合外（46位以降の capped_out を含む）が
    あれば全体を ValueError で拒否する。反復が空・置換先が空なら 0 を返す。

    置換先の重複は拒否しない: V-1 の非復元抽出は同日・同一発火時刻の単位内
    だけであり、異なる時刻・営業日では同じ置換先が正当に再出現するため。

    母集合は単一営業日の selection である。複数営業日にまたがる picks は
    日別に分けて、その日の selection とともに呼ぶ前提とする。
    """
    mother = mother_codes(selection)
    if isinstance(picks, (str, bytes, bytearray)):
        raise ValueError("picks: a bare string/bytes is not a sequence of iterations")
    if isinstance(picks, (Mapping, Set)):
        raise ValueError("picks: unordered container is not a sequence of iterations")
    try:
        iterations = tuple(picks)  # type: ignore[arg-type]
    except TypeError as exc:
        raise ValueError(f"picks: not iterable: {picks!r}") from exc

    total = 0
    for index, iteration in enumerate(iterations):
        items = _as_code_tuple(iteration, f"picks[{index}]")
        outside = _outside(items, mother)
        if outside:
            raise ValueError(
                f"[V-1 control picks] iteration {index} has replacements outside "
                f"the UCAP-2 mother set: {outside}")
        total += len(items)
    return total
