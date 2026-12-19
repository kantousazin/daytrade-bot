"""SP-19 N1: NONORB rule_spec_hash -> パラメータの純粋バインディング。

SP-19 技術裁定 N1 だけを実装する。NONORB 候補 (nonorb_preregistry) の
試行仕様ハッシュ rule_spec_hash を、そのハッシュが表すグリッド点の
パラメータオブジェクトへ一意に対応付ける。

  - CAND1-E0 / CAND1-E4: 候補IDごとに 3x3=9 グリッド点。
    params = vwap_pullback.VwapPullbackParams。
  - CAND3-E0: グリッドなし (固定のみ) の 1 点。
    params = session_momentum.SessionMomentumParams.from_registry()。

ハッシュは sp15_candidate_classes._nonorb_hashes と完全に同じ仕様
{candidate_id, entry_system, exit_variant, fixed_params, grid_params}
を trial_ledger.compute_rule_spec_hash に通して求める (ハッシュ計算・台帳は
変更しない)。既定台帳 NONORB_REGISTRY の場合は SP-15 凍結分類表
candidate_class_table() の許容ハッシュ (同順) と突き合わせ、不一致は
ValueError (fail-closed)。

照合は完全一致のみ: 大文字小文字の畳み込み・前後空白の除去などの正規化は
一切しない。未知の候補ID・非文字列・空文字・前後空白付き・改ざんハッシュ・
他候補のハッシュはすべて ValueError。

本モジュールは純粋関数のみで、リプレイ・市場データ・試行台帳 (ledger)・
ファイル・ネットワークに一切触れない。リプレイへの配線 (N6) やその他の
SP-19 論点は範囲外であり、本モジュールでは扱わない。
"""
from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from itertools import product

from .nonorb_preregistry import (NONORB_REGISTRY, NonOrbCandidateSpec,
                                 validate_nonorb_registry)
from .session_momentum import SessionMomentumParams
from .trial_ledger import compute_rule_spec_hash
from .vwap_pullback import VwapPullbackParams

_CAND1 = "CAND1"
_CAND3 = "CAND3"
_CAND1_GRID_NAMES: tuple[str, str] = ("theta_rvol", "m_stop")


@dataclass(frozen=True)
class NonOrbBinding:
    candidate_id: str
    spec: NonOrbCandidateSpec
    rule_spec_hash: str
    grid_selection: tuple[tuple[str, str], ...]   # CAND3 は ()
    params: VwapPullbackParams | SessionMomentumParams


def _check_key(name: str, value) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{name} must be str, not {type(value).__name__}")
    if not value:
        raise ValueError(f"{name} must be non-empty")
    if value != value.strip():
        raise ValueError(f"{name} must not have surrounding whitespace: {value!r}")
    return value


def _find_spec(candidate_id: str,
               registry: tuple[NonOrbCandidateSpec, ...]) -> NonOrbCandidateSpec:
    specs = [s for s in registry if s.candidate_id == candidate_id]
    if len(specs) != 1:
        raise ValueError(f"candidate_id {candidate_id!r} must appear exactly once "
                         "in the NONORB registry")
    return specs[0]


def _spec_hash(spec: NonOrbCandidateSpec, names, combo) -> str:
    # sp15_candidate_classes._nonorb_hashes と同一の仕様辞書
    return compute_rule_spec_hash({
        "candidate_id": spec.candidate_id,
        "entry_system": spec.entry_system,
        "exit_variant": spec.exit_variant,
        "fixed_params": dict(spec.fixed_params),
        "grid_params": dict(zip(names, combo)),
    })


def _build_params(spec: NonOrbCandidateSpec, selection: dict[str, str],
                  registry: tuple[NonOrbCandidateSpec, ...]):
    prefix = spec.system_prefix
    if prefix == _CAND1:
        if tuple(selection) != _CAND1_GRID_NAMES:
            raise ValueError(f"{spec.candidate_id}: grid names {tuple(selection)} "
                             f"!= {_CAND1_GRID_NAMES}")
        return VwapPullbackParams.from_registry(
            spec.candidate_id, Decimal(selection["theta_rvol"]),
            Decimal(selection["m_stop"]), registry)
    if prefix == _CAND3:
        if selection:
            raise ValueError(f"{spec.candidate_id}: must have no grid selection")
        return SessionMomentumParams.from_registry(registry)
    raise ValueError(f"{spec.candidate_id}: no parameter binding for system {prefix!r}")


def _cross_check_default(candidate_id: str, hashes: tuple[str, ...]) -> None:
    # 遅延 import: 循環 import を確実に避ける
    from .sp15_candidate_classes import candidate_class_table
    table = candidate_class_table()
    if candidate_id not in table:
        raise ValueError(f"{candidate_id}: missing from SP-15 class table")
    if tuple(table[candidate_id].rule_spec_hashes) != hashes:
        raise ValueError(f"{candidate_id}: computed rule_spec_hashes do not match "
                         "the SP-15 frozen class table")


def all_bindings(candidate_id,
                 registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY,
                 ) -> tuple[NonOrbBinding, ...]:
    """候補IDの全グリッド点を台帳順 (grid 順の itertools.product) で返す。"""
    _check_key("candidate_id", candidate_id)
    validate_nonorb_registry(registry)
    spec = _find_spec(candidate_id, registry)
    names = [name for name, _ in spec.grid_params]
    choices = [vals for _, vals in spec.grid_params]
    out = []
    for combo in product(*choices) if choices else [()]:
        selection = dict(zip(names, combo))
        out.append(NonOrbBinding(
            candidate_id=spec.candidate_id,
            spec=spec,
            rule_spec_hash=_spec_hash(spec, names, combo),
            grid_selection=tuple(zip(names, combo)),
            params=_build_params(spec, selection, registry),
        ))
    bindings = tuple(out)
    hashes = tuple(b.rule_spec_hash for b in bindings)
    if len(set(hashes)) != len(hashes):
        raise ValueError(f"{candidate_id}: duplicate rule_spec_hash in grid")
    if registry == NONORB_REGISTRY:
        _cross_check_default(spec.candidate_id, hashes)
    return bindings


def binding_for_hash(candidate_id, rule_spec_hash,
                     registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY,
                     ) -> NonOrbBinding:
    """rule_spec_hash に完全一致するバインディングを返す。無ければ ValueError。"""
    _check_key("candidate_id", candidate_id)
    _check_key("rule_spec_hash", rule_spec_hash)
    matches = [b for b in all_bindings(candidate_id, registry)
               if b.rule_spec_hash == rule_spec_hash]
    if len(matches) != 1:
        raise ValueError(f"{candidate_id}: rule_spec_hash does not bind to any "
                         "registered grid point")
    return matches[0]


def _selection_value(name: str, value) -> Decimal | str:
    if isinstance(value, str):
        return value
    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError(f"{name} must be finite: {value!r}")
        return value
    raise ValueError(f"{name} must be str or Decimal, not {type(value).__name__}")


def binding_for_selection(candidate_id, grid_selection,
                          registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY,
                          ) -> NonOrbBinding:
    """グリッド選択値からバインディングを返す (fail-closed)。

    CAND3 は None または空 Mapping のみ。CAND1 は theta_rvol と m_stop の
    ちょうど2キーで、値は登録文字列と完全一致する str か、登録値と数値一致する
    Decimal。float/int/bool・余分/不足キーは ValueError。
    """
    _check_key("candidate_id", candidate_id)
    bindings = all_bindings(candidate_id, registry)
    if grid_selection is None:
        grid_selection = {}
    if not isinstance(grid_selection, Mapping):
        raise ValueError("grid_selection must be a Mapping or None")
    expected_names = {name for name, _ in bindings[0].grid_selection}
    keys = set(grid_selection)
    if keys != expected_names:
        raise ValueError(f"{candidate_id}: grid_selection keys {sorted(map(str, keys))} "
                         f"!= {sorted(expected_names)}")
    wanted = {name: _selection_value(name, grid_selection[name])
              for name in expected_names}
    matches = []
    for b in bindings:
        ok = True
        for name, raw in b.grid_selection:
            want = wanted[name]
            if isinstance(want, str):
                if want != raw:
                    ok = False
                    break
            else:
                try:
                    if Decimal(raw) != want:
                        ok = False
                        break
                except InvalidOperation:  # pragma: no cover - 台帳検証済み
                    ok = False
                    break
        if ok:
            matches.append(b)
    if len(matches) != 1:
        raise ValueError(f"{candidate_id}: grid_selection does not match exactly one "
                         "registered grid point")
    return matches[0]
