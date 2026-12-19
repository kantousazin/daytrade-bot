"""事前登録台帳 (E-1): エグジット変種 E0/E4 の凍結と DSR 試行回数の単一真実源。

規約 (2026-12-07 agy Carbon High 判定で確定、PLAN.md タスク E-1):
  - エグジット変種は E0 (ストップ+15:20強制決済のみ) と E4 (11:20新規停止・
    前場強制決済) の2種に固定する。E1固定R利確・E2建値移動・E3トレーリングは
    不採用であり、ここへ追加してはならない。
  - エントリー候補 x 2変種は別候補として採番し、DSR 試行回数は N = 2 * M
    (M = エントリー候補系統数) で数える。
  - 連続パラメータは現行3個 (range_minutes / volume_multiplier /
    stop_fraction) のまま。決済時刻 (15:20 / 11:20) は東証取引時間境界に
    基づく固定定数であり、パラメータではない。
  - パラメータ数は識別子 (exit_variant) 込みで候補あたり4個以内。

本モジュールは台帳の検証と DSR 式だけを持ち、売買ロジックには接続しない。
台帳ファイル candidate_registry.json は registry_as_dicts() の出力と
一致しなければならない (テストで保証)。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .strategy_orb import OrbParams

EXIT_VARIANTS: tuple[str, str] = ("E0", "E4")
MAX_PARAMS_INCLUDING_IDENTIFIER = 4


@dataclass(frozen=True)
class CandidateSpec:
    candidate_id: str
    entry_system: str
    exit_variant: str
    continuous_params: tuple[tuple[str, str], ...]  # (name, str(value)) 決定的順序
    dsr_counted: bool = True

    @property
    def param_count_including_identifier(self) -> int:
        # 連続パラメータ数 + 識別子 (exit_variant) 1個
        return len(self.continuous_params) + 1

    def orb_params(self) -> OrbParams:
        d = dict(self.continuous_params)
        return OrbParams(
            range_minutes=int(d["range_minutes"]),
            volume_multiplier=Decimal(d["volume_multiplier"]),
            stop_fraction=Decimal(d["stop_fraction"]),
        )

    def as_dict(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "entry_system": self.entry_system,
            "exit_variant": self.exit_variant,
            "continuous_params": dict(self.continuous_params),
            "param_count_including_identifier":
                self.param_count_including_identifier,
            "dsr_counted": self.dsr_counted,
        }


def _orb_spec(exit_variant: str) -> CandidateSpec:
    p = OrbParams()
    return CandidateSpec(
        candidate_id=f"ORB-{exit_variant}",
        entry_system="ORB",
        exit_variant=exit_variant,
        continuous_params=(
            ("range_minutes", str(p.range_minutes)),
            ("volume_multiplier", str(p.volume_multiplier)),
            ("stop_fraction", str(p.stop_fraction)),
        ),
    )


# 事前登録台帳 (凍結)。エントリー系統を追加する場合は E0/E4 の両変種を
# セットで追加し、DSR は dsr_trial_count() で再計算すること。
REGISTRY: tuple[CandidateSpec, ...] = tuple(
    _orb_spec(v) for v in EXIT_VARIANTS)


def entry_systems(registry: tuple[CandidateSpec, ...] = REGISTRY) -> int:
    return len({c.entry_system for c in registry})


def dsr_trial_count(systems: int) -> int:
    """DSR 試行回数 N = 2 * M (M = エントリー候補系統数)。"""
    if systems <= 0:
        raise ValueError("entry systems must be positive")
    return 2 * systems


def validate_registry(
        registry: tuple[CandidateSpec, ...] = REGISTRY) -> None:
    """台帳の不変条件を fail-closed で検証する。不正は ValueError。"""
    ids = [c.candidate_id for c in registry]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate candidate_id in registry")
    by_system: dict[str, set[str]] = {}
    for c in registry:
        if c.exit_variant not in EXIT_VARIANTS:
            raise ValueError(f"unknown exit_variant: {c.exit_variant}")
        if c.candidate_id != f"{c.entry_system}-{c.exit_variant}":
            raise ValueError(
                f"candidate_id must be <entry_system>-<exit_variant>: "
                f"{c.candidate_id}")
        if c.param_count_including_identifier > \
                MAX_PARAMS_INCLUDING_IDENTIFIER:
            raise ValueError(
                f"param count exceeds {MAX_PARAMS_INCLUDING_IDENTIFIER}: "
                f"{c.candidate_id}")
        c.orb_params()  # OrbParams の範囲検証を通す (不正値は ValueError)
        by_system.setdefault(c.entry_system, set()).add(c.exit_variant)
    for system, variants in by_system.items():
        if variants != set(EXIT_VARIANTS):
            raise ValueError(
                f"entry system {system} must register both E0 and E4, "
                f"got {sorted(variants)}")


def registry_as_dicts(
        registry: tuple[CandidateSpec, ...] = REGISTRY) -> list[dict]:
    validate_registry(registry)
    return [c.as_dict() for c in registry]


validate_registry()
