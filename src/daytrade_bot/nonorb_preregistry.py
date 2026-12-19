"""非ORB候補の事前登録台帳 (P0-NONORB-01): 単一真実源。

出典: ~/workspace/daytrade-bot-improve/2026-12-08-candidates.md の横断判定 (確定、変更不可)。
  - 候補1 RVOL x VWAP押し目ロング: CAND1-E0 / CAND1-E4 を採用。
      固定2個 (L_rvol=20営業日, N_warm=15バー) + IS探索2個
      (theta_rvol in {2.0,3.0,4.0}, m_stop in {1.0,1.5,2.0}) = 3x3=9通り/ID。
      DSR planned trials = 2ID x 9 = 18 を全数計上。
  - 候補3 前場→後場セッション継続モメンタム: CAND3-E0 のみ採用。
      固定4個 (theta_min=0.015, theta_max=0.060, W_PM=30分, k_stop=0.50)。
      グリッドなし。DSR planned trials = 1。
  - 候補3-E4 は構造的不両立で事前除外 (DSR計上0)。候補2 (パニックリバーサル)
    と候補4 (ギャップ後初押し) は不採用。これらは台帳の候補に入れてはならず、
    混入したら fail-closed で ValueError とする (除外記録は別セクション)。
  - 新規 DSR planned 合計 = +19。
  - Stage1 優先順位: 1=CAND3-E0, 2=CAND1-E4, 3=CAND1-E0。
    全ID仕様凍結後に限り一括実行可。
  - ORB重複ルール: overlap_decision() と OVERLAP_RULE を参照。

パラメータ数は fixed + grid で数え (識別子 exit_variant は数えない)、上限4。
既存 ORB 台帳 (preregistry.py / candidate_registry.json) とは独立であり、
それらを変更しない。台帳ファイル nonorb_candidate_registry.json は
registry_document() の出力と一致しなければならない (テストで保証)。
本モジュールは売買ロジックには接続しない。
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from math import prod

EXIT_VARIANTS: tuple[str, str] = ("E0", "E4")
MAX_PARAMS = 4  # fixed + grid (識別子は数えない)
EXPECTED_DSR_PLANNED_TOTAL = 19
EXPECTED_DSR_BY_SYSTEM: dict[str, int] = {"CAND1": 18, "CAND3": 1}

# 系統プレフィックス -> エントリー系統名 / 許可するエグジット変種
ENTRY_SYSTEMS: dict[str, str] = {
    "CAND1": "RVOL_VWAP_PULLBACK_LONG",
    "CAND3": "AM_PM_SESSION_CONTINUATION_MOMENTUM",
}
ALLOWED_EXITS: dict[str, tuple[str, ...]] = {
    "CAND1": ("E0", "E4"),
    "CAND3": ("E0",),
}

# 不採用系統の混入検知用トークン (candidate_id / entry_system に含まれたら拒否)
FORBIDDEN_TOKENS: tuple[str, ...] = ("CAND2", "CAND4", "PANIC", "GAP")

OVERLAP_THRESHOLD = Decimal("0.5")

OVERLAP_RULE = (
    "検証時は ORB と独立評価する。Stage3開封判定時に "
    "Overlap=|候補∩ORB|/|候補| (同日・同銘柄) を算出し、Overlap>0.5 かつ "
    "非重複サブセットのコスト控除後純損益<=0 なら Stage3開封を見送る "
    "(0.5ちょうどは見送らない)。統合時は先着優先+同日再エントリー禁止、"
    "同一バー同時刻衝突は ORB優先。"
)
STAGE1_RULE = "Stage1 は stage1_priority 昇順。全ID仕様凍結後に限り一括実行可。"

# 除外記録 (台帳の候補ではない。candidates には含めない)
EXCLUDED_NOT_REGISTERED: tuple[dict, ...] = (
    {
        "id": "CAND2",
        "name": "パニックリバーサル",
        "reason": "横断判定で不採用",
        "fm_tags": {"primary": "FM-6", "secondary": "FM-5"},
        "dsr_counted": 0,
    },
    {
        "id": "CAND3-E4",
        "name": "前場→後場セッション継続モメンタム x E4",
        "reason": "構造的不両立 (E4 は前場強制決済のため後場エントリーと両立しない) で事前除外",
        "fm_tags": {},
        "dsr_counted": 0,
    },
    {
        "id": "CAND4",
        "name": "ギャップ後初押し",
        "reason": "横断判定で不採用",
        "fm_tags": {"primary": "FM-6", "secondary": "FM-4"},
        "dsr_counted": 0,
    },
)


@dataclass(frozen=True)
class NonOrbCandidateSpec:
    candidate_id: str
    entry_system: str
    exit_variant: str
    fixed_params: tuple[tuple[str, str], ...]  # (name, str(value)) 決定的順序
    grid_params: tuple[tuple[str, tuple[str, ...]], ...]  # (name, 値候補)
    stage1_priority: int
    dsr_planned_trials: int

    @property
    def param_count(self) -> int:
        # 固定 + IS探索 (識別子 exit_variant は数えない)
        return len(self.fixed_params) + len(self.grid_params)

    @property
    def grid_size(self) -> int:
        return prod(len(vals) for _, vals in self.grid_params)

    @property
    def system_prefix(self) -> str:
        return self.candidate_id.split("-", 1)[0]

    def as_dict(self) -> dict:
        return {
            "candidate_id": self.candidate_id,
            "entry_system": self.entry_system,
            "exit_variant": self.exit_variant,
            "fixed_params": dict(self.fixed_params),
            "grid_params": {name: list(vals) for name, vals in self.grid_params},
            "param_count": self.param_count,
            "grid_size": self.grid_size,
            "stage1_priority": self.stage1_priority,
            "dsr_planned_trials": self.dsr_planned_trials,
        }


_CAND1_FIXED: tuple[tuple[str, str], ...] = (
    ("L_rvol", "20"),   # 営業日
    ("N_warm", "15"),   # バー
)
_CAND1_GRID: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("theta_rvol", ("2.0", "3.0", "4.0")),
    ("m_stop", ("1.0", "1.5", "2.0")),
)

NONORB_REGISTRY: tuple[NonOrbCandidateSpec, ...] = (
    NonOrbCandidateSpec(
        candidate_id="CAND1-E0",
        entry_system=ENTRY_SYSTEMS["CAND1"],
        exit_variant="E0",
        fixed_params=_CAND1_FIXED,
        grid_params=_CAND1_GRID,
        stage1_priority=3,
        dsr_planned_trials=9,
    ),
    NonOrbCandidateSpec(
        candidate_id="CAND1-E4",
        entry_system=ENTRY_SYSTEMS["CAND1"],
        exit_variant="E4",
        fixed_params=_CAND1_FIXED,
        grid_params=_CAND1_GRID,
        stage1_priority=2,
        dsr_planned_trials=9,
    ),
    NonOrbCandidateSpec(
        candidate_id="CAND3-E0",
        entry_system=ENTRY_SYSTEMS["CAND3"],
        exit_variant="E0",
        fixed_params=(
            ("theta_min", "0.015"),
            ("theta_max", "0.060"),
            ("W_PM", "30"),     # 分
            ("k_stop", "0.50"),
        ),
        grid_params=(),
        stage1_priority=1,
        dsr_planned_trials=1,
    ),
)


def _positive_decimal(name: str, raw: str) -> Decimal:
    try:
        v = Decimal(raw)
    except (InvalidOperation, TypeError) as e:
        raise ValueError(f"param {name}: not a number: {raw!r}") from e
    if not v.is_finite() or v <= 0:
        raise ValueError(f"param {name}: must be finite positive: {raw!r}")
    return v


def _check_forbidden(spec: NonOrbCandidateSpec) -> None:
    hay = f"{spec.candidate_id} {spec.entry_system}".upper()
    for tok in FORBIDDEN_TOKENS:
        if tok in hay:
            raise ValueError(
                f"{spec.candidate_id}: rejected system (token {tok}); "
                "候補2/候補4 は不採用で台帳に記録しない")


def validate_nonorb_registry(
        registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY) -> None:
    """台帳の全規約を検証する。違反は ValueError (fail-closed)。"""
    if not registry:
        raise ValueError("registry is empty")
    ids = [s.candidate_id for s in registry]
    if len(set(ids)) != len(ids):
        raise ValueError(f"duplicate candidate_id: {ids}")
    prios = [s.stage1_priority for s in registry]
    if len(set(prios)) != len(prios):
        raise ValueError(f"duplicate stage1_priority: {prios}")

    by_system: dict[str, int] = {}
    for s in registry:
        _check_forbidden(s)
        if s.exit_variant not in EXIT_VARIANTS:
            raise ValueError(f"{s.candidate_id}: exit_variant {s.exit_variant!r} "
                             f"not in {EXIT_VARIANTS}")
        prefix = s.system_prefix
        if prefix not in ENTRY_SYSTEMS:
            raise ValueError(f"{s.candidate_id}: unknown system prefix {prefix!r}")
        if s.entry_system != ENTRY_SYSTEMS[prefix]:
            raise ValueError(f"{s.candidate_id}: entry_system mismatch "
                             f"{s.entry_system!r} != {ENTRY_SYSTEMS[prefix]!r}")
        if s.exit_variant not in ALLOWED_EXITS[prefix]:
            raise ValueError(f"{s.candidate_id}: exit {s.exit_variant} not allowed "
                             f"for {prefix} (allowed {ALLOWED_EXITS[prefix]}); "
                             "CAND3-E4 は構造的不両立で事前除外")
        if s.candidate_id != f"{prefix}-{s.exit_variant}":
            raise ValueError(f"{s.candidate_id}: id must be '{prefix}-{s.exit_variant}'")
        if not isinstance(s.stage1_priority, int) or s.stage1_priority < 1:
            raise ValueError(f"{s.candidate_id}: stage1_priority must be int >=1")
        if s.param_count > MAX_PARAMS:
            raise ValueError(f"{s.candidate_id}: param_count {s.param_count} "
                             f"> {MAX_PARAMS}")
        names = [n for n, _ in s.fixed_params] + [n for n, _ in s.grid_params]
        if len(set(names)) != len(names):
            raise ValueError(f"{s.candidate_id}: duplicate param names {names}")
        for name, raw in s.fixed_params:
            _positive_decimal(name, raw)
        for name, vals in s.grid_params:
            if not vals:
                raise ValueError(f"{s.candidate_id}: grid {name} is empty")
            decs = [_positive_decimal(name, v) for v in vals]
            if len(set(decs)) != len(decs):
                raise ValueError(f"{s.candidate_id}: grid {name} has duplicates {vals}")
        if s.dsr_planned_trials != s.grid_size:
            raise ValueError(f"{s.candidate_id}: dsr_planned_trials "
                             f"{s.dsr_planned_trials} != grid product {s.grid_size}")
        by_system[prefix] = by_system.get(prefix, 0) + s.dsr_planned_trials

    if by_system != EXPECTED_DSR_BY_SYSTEM:
        raise ValueError(f"DSR breakdown {by_system} != {EXPECTED_DSR_BY_SYSTEM}")
    total = sum(by_system.values())
    if total != EXPECTED_DSR_PLANNED_TOTAL:
        raise ValueError(f"DSR planned total {total} != {EXPECTED_DSR_PLANNED_TOTAL}")


def total_dsr_planned_trials(
        registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY) -> int:
    """検証済み台帳の DSR planned trials 合計 (= 19)。"""
    validate_nonorb_registry(registry)
    return sum(s.dsr_planned_trials for s in registry)


def stage1_order(
        registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY) -> list[str]:
    """stage1_priority 昇順の candidate_id リスト。"""
    validate_nonorb_registry(registry)
    return [s.candidate_id
            for s in sorted(registry, key=lambda s: s.stage1_priority)]


def _to_decimal(name: str, x) -> Decimal:
    if isinstance(x, bool):
        raise ValueError(f"{name}: bool is not a number")
    if isinstance(x, Decimal):
        d = x
    elif isinstance(x, (int, float, str)):
        try:
            d = Decimal(str(x))
        except InvalidOperation as e:
            raise ValueError(f"{name}: not a number: {x!r}") from e
    else:
        raise ValueError(f"{name}: unsupported type {type(x).__name__}")
    if not d.is_finite():
        raise ValueError(f"{name}: must be finite: {x!r}")
    return d


def overlap_decision(overlap_ratio, nonoverlap_net_pnl) -> bool:
    """Stage3開封見送り判定。True = 見送り。

    overlap_ratio > 0.5 かつ 非重複サブセットのコスト控除後純損益 <= 0 で見送り。
    ratio が [0,1] 外・非有限、pnl が非有限なら ValueError。
    """
    r = _to_decimal("overlap_ratio", overlap_ratio)
    if r < 0 or r > 1:
        raise ValueError(f"overlap_ratio out of [0,1]: {overlap_ratio!r}")
    pnl = _to_decimal("nonoverlap_net_pnl", nonoverlap_net_pnl)
    return r > OVERLAP_THRESHOLD and pnl <= 0


def registry_as_dicts(
        registry: tuple[NonOrbCandidateSpec, ...] = NONORB_REGISTRY) -> list[dict]:
    return [s.as_dict() for s in registry]


def registry_document() -> dict:
    """nonorb_candidate_registry.json と一致すべき台帳ドキュメント。"""
    validate_nonorb_registry(NONORB_REGISTRY)
    return {
        "task": "P0-NONORB-01",
        "source": "daytrade-bot-improve/2026-12-08-candidates.md",
        "dsr_planned_total": total_dsr_planned_trials(),
        "dsr_planned_breakdown": dict(EXPECTED_DSR_BY_SYSTEM),
        "param_count_rule": "fixed + grid (identifier not counted) <= 4",
        "stage1_order": stage1_order(),
        "stage1_rule": STAGE1_RULE,
        "overlap_rule": OVERLAP_RULE,
        "candidates": registry_as_dicts(),
        "excluded_not_registered": [dict(e) for e in EXCLUDED_NOT_REGISTERED],
    }
