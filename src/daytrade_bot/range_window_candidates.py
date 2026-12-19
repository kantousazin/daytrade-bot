"""RW-3: 離散レンジ窓候補 ORB-W05 / ORB-W30 の別ID事前登録 (凍結)。

規約 (PLAN RW-3):
  - 既定のレンジ窓 W15 (range_minutes=15) は維持し、差し替えない。ベースライン
    ORB 台帳 (preregistry.py / candidate_registry.json) は無変更で、5分／30分は
    別ID候補 (ORB-W05-E0/E4, ORB-W30-E0/E4) として本モジュールと
    range_window_candidate_registry.json に分離凍結する。
  - 本台帳の 5/30 は「離散窓候補」であり、G1 の ±20% 局所感度
    (range_window.perturbed_range_minutes による整数丸め 15→12/18 等) とは別物。
    感度水準を候補として登録したり、候補を感度として扱ったりしてはならない。
  - 連続パラメータは range_minutes / volume_multiplier / stop_fraction の3個で、
    range_minutes 以外はベースライン ORB と同一値 (1.5 / 0.5) に固定する。
    識別子 (exit_variant) 込みで候補あたり4個以内 (既存規約どおり)。
  - DSR 予定計上は +2窓 x E0/E4 = +4試行 (planned_dsr_trials() == 4)。
    本モジュールは trial_ledger へ書かない。未実行分を台帳へ実記録してはならず、
    予定計上は台帳JSONと本モジュールの明記のみとする (実行時に candidate_eval
    として記録する)。他台帳 (ベースライン / NATR) との合算はここで持たない。
  - Locked OOS は消費しない。Stage1/2 の比較は IS のみで行い、全ゲート通過時に
    上位最大2候補までが OOS 投入対象となる。
  - 他の派生条件 (NATR14 等) と直積する場合は、その組合せ分も全て別IDで
    追加計上が必要 (本台帳の4試行には含まれない)。

本モジュールは台帳の検証のみを持ち、売買ロジック・実発注には接続しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from .strategy_orb import OrbParams
from .trial_ledger import compute_rule_spec_hash

EXIT_VARIANTS: tuple[str, str] = ("E0", "E4")
MAX_PARAMS_INCLUDING_IDENTIFIER = 4
STRATEGY_FAMILY = "ORB-RANGE-WINDOW"
BASELINE_RANGE_MINUTES = 15  # ベースライン側。本台帳への混入は禁止
WINDOW_MINUTES: tuple[int, int] = (5, 30)
CONTINUOUS_PARAM_NAMES: tuple[str, str, str] = (
    "range_minutes", "volume_multiplier", "stop_fraction")

_BASELINE = OrbParams()
BASELINE_VOLUME_MULTIPLIER: Decimal = _BASELINE.volume_multiplier
BASELINE_STOP_FRACTION: Decimal = _BASELINE.stop_fraction


def entry_system_for(range_minutes: int) -> str:
    return f"ORB-W{range_minutes:02d}"


@dataclass(frozen=True)
class RangeWindowCandidateSpec:
    candidate_id: str
    entry_system: str
    exit_variant: str
    continuous_params: tuple[tuple[str, str], ...]  # (name, str(value)) 決定的順序
    dsr_counted: bool = True

    @property
    def param_count_including_identifier(self) -> int:
        return len(self.continuous_params) + 1

    def orb_params(self) -> OrbParams:
        d = dict(self.continuous_params)
        return OrbParams(
            range_minutes=int(d["range_minutes"]),
            volume_multiplier=Decimal(d["volume_multiplier"]),
            stop_fraction=Decimal(d["stop_fraction"]),
        )

    def rule_spec(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "entry_system": self.entry_system,
            "exit_variant": self.exit_variant,
            "continuous_params": dict(self.continuous_params),
        }

    def rule_spec_hash(self) -> str:
        return compute_rule_spec_hash(self.rule_spec())

    def as_dict(self) -> dict:
        return {
            **self.rule_spec(),
            "param_count_including_identifier":
                self.param_count_including_identifier,
            "dsr_counted": self.dsr_counted,
            "rule_spec_hash": self.rule_spec_hash(),
        }


def _spec(range_minutes: int, exit_variant: str) -> RangeWindowCandidateSpec:
    system = entry_system_for(range_minutes)
    return RangeWindowCandidateSpec(
        candidate_id=f"{system}-{exit_variant}",
        entry_system=system,
        exit_variant=exit_variant,
        continuous_params=(
            ("range_minutes", str(range_minutes)),
            ("volume_multiplier", str(BASELINE_VOLUME_MULTIPLIER)),
            ("stop_fraction", str(BASELINE_STOP_FRACTION)),
        ),
    )


# 事前登録台帳 (凍結)。窓を追加する場合は E0/E4 をセットで別IDとして追加し、
# DSR 予定計上も同数増やすこと。
REGISTRY: tuple[RangeWindowCandidateSpec, ...] = tuple(
    _spec(m, v) for m in WINDOW_MINUTES for v in EXIT_VARIANTS)


def planned_dsr_trials(
        registry: tuple[RangeWindowCandidateSpec, ...] = REGISTRY) -> int:
    """実行時に trial_ledger へ計上する予定試行数 (2窓 x E0/E4 = 4)。"""
    return sum(1 for c in registry if c.dsr_counted)


def validate_registry(
        registry: tuple[RangeWindowCandidateSpec, ...] = REGISTRY) -> None:
    """台帳の不変条件を fail-closed で検証する。不正は ValueError。"""
    ids = [c.candidate_id for c in registry]
    if len(ids) != len(set(ids)):
        raise ValueError("duplicate candidate_id in range-window registry")
    by_system: dict[str, set[str]] = {}
    for c in registry:
        if not c.dsr_counted:
            raise ValueError(f"candidate must be dsr_counted: {c.candidate_id}")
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
        names = [n for n, _ in c.continuous_params]
        if tuple(names) != CONTINUOUS_PARAM_NAMES:
            raise ValueError(
                f"continuous params must be exactly "
                f"{CONTINUOUS_PARAM_NAMES}: {c.candidate_id}")
        p = c.orb_params()  # OrbParams の範囲検証も通す
        if str(p.range_minutes) != dict(c.continuous_params)["range_minutes"]:
            raise ValueError(f"range_minutes must be an integer: {c.candidate_id}")
        if p.range_minutes == BASELINE_RANGE_MINUTES:
            raise ValueError(
                "range_minutes=15 belongs to the baseline ORB registry")
        if p.range_minutes not in WINDOW_MINUTES:
            raise ValueError(
                f"range_minutes must be one of {WINDOW_MINUTES}: "
                f"{c.candidate_id}")
        if c.entry_system != entry_system_for(p.range_minutes):
            raise ValueError(
                f"entry_system does not match range_minutes: {c.candidate_id}")
        if p.volume_multiplier != BASELINE_VOLUME_MULTIPLIER:
            raise ValueError("volume_multiplier must equal the baseline value")
        if p.stop_fraction != BASELINE_STOP_FRACTION:
            raise ValueError("stop_fraction must equal the baseline value")
        by_system.setdefault(c.entry_system, set()).add(c.exit_variant)
    expected_systems = {entry_system_for(m) for m in WINDOW_MINUTES}
    if set(by_system) != expected_systems:
        raise ValueError(
            f"registry must cover windows {sorted(expected_systems)}, "
            f"got {sorted(by_system)}")
    for system, variants in by_system.items():
        if variants != set(EXIT_VARIANTS):
            raise ValueError(
                f"entry system {system} must register both E0 and E4, "
                f"got {sorted(variants)}")


def registry_as_dicts(
        registry: tuple[RangeWindowCandidateSpec, ...] = REGISTRY) -> list[dict]:
    validate_registry(registry)
    return [c.as_dict() for c in registry]


validate_registry()
