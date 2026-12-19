"""G3 総合判定（フェーズ2出口条件）の純粋コア。

PLAN.md：フェーズ2出口条件（G3）は「チェックリスト（A〜C）全項目の達成
（障害発生時は障害時規定を充足）かつ早期撤退条件に非抵触」。フェーズ3の
資金額はここで初めて判断する未決定事項のため、本モジュールは資金額も
段階枠も決めず出力しない。

実装選択（未明文化点）：日次／月次損失上限到達による当該期間の新規発注
停止が、それだけで G3 不合格になるかは PLAN に明記がない。寛容な規則を
発明せず fail-closed とし、専用の理由コードで不合格にする。明文化されたら
その規則へ差し替えること。

早期撤退判定列が評価期間全体を覆うことは呼び出し側の責務。注入データ
のみで、実口座・ネットワーク・壁時計・ファイルI/O は持たない。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Tuple

from .g3_early_withdrawal import G3EarlyWithdrawalVerdict
from .g3_section_a import G3SectionAVerdict
from .g3_section_b import G3SectionBVerdict
from .g3_section_c import G3SectionCVerdict

_KNOWN_ACTIONS = ("continue", "stop_new_entries_day",
                  "stop_new_entries_month", "stop_phase2")


@dataclass(frozen=True)
class G3OverallVerdict:
    passed: bool
    reasons: Tuple[str, ...]
    section_a_reasons: Tuple[str, ...]
    section_b_reasons: Tuple[str, ...]
    section_c_reasons: Tuple[str, ...]
    early_withdrawal_reasons: Tuple[str, ...]
    operating_days: int
    round_trips: int
    early_verdict_count: int
    terminal: bool  # 早期撤退の stop_phase2 が1回でもあれば True


def evaluate_g3_overall(section_a: G3SectionAVerdict,
                        section_b: G3SectionBVerdict,
                        section_c: G3SectionCVerdict,
                        early_verdicts: Iterable[G3EarlyWithdrawalVerdict]
                        ) -> G3OverallVerdict:
    for name, value, kind in (("section_a", section_a, G3SectionAVerdict),
                              ("section_b", section_b, G3SectionBVerdict),
                              ("section_c", section_c, G3SectionCVerdict)):
        if not isinstance(value, kind):
            raise ValueError(f"{name} must be a {kind.__name__}")
        if not isinstance(value.passed, bool):
            raise ValueError(f"{name}.passed must be a bool")
    early = tuple(early_verdicts)
    if not early:
        raise ValueError("early_verdicts must not be empty")
    for v in early:
        if not isinstance(v, G3EarlyWithdrawalVerdict):
            raise ValueError("early_verdicts must contain G3EarlyWithdrawalVerdict")
        if v.action not in _KNOWN_ACTIONS:
            raise ValueError(f"unknown early withdrawal action: {v.action!r}")
    # 証拠の不整合は合格にしない（別期間の判定の取り違えを遮断）
    if not (section_a.round_trips == section_b.round_trips
            == section_c.cumulative_round_trips):
        raise ValueError("round trip counts disagree across sections")
    if section_a.operating_days != section_c.cumulative_operating_days:
        raise ValueError("operating day counts disagree across sections")

    reasons = []
    if not section_a.passed:
        reasons.append("section_a_not_passed")
    if not section_b.passed:
        reasons.append("section_b_not_passed")
    if not section_c.passed:
        reasons.append("section_c_not_passed")
    terminal = any(v.action == "stop_phase2" for v in early)
    if terminal:
        reasons.append("early_withdrawal_stop_phase2")
    if any(v.action in ("stop_new_entries_day", "stop_new_entries_month")
           for v in early):
        reasons.append("early_withdrawal_period_stop_unresolved")
    early_reasons = tuple(dict.fromkeys(
        r for v in early for r in v.reasons))
    return G3OverallVerdict(
        passed=not reasons,
        reasons=tuple(reasons),
        section_a_reasons=tuple(section_a.reasons),
        section_b_reasons=tuple(section_b.reasons),
        section_c_reasons=tuple(section_c.reasons),
        early_withdrawal_reasons=early_reasons,
        operating_days=section_a.operating_days,
        round_trips=section_a.round_trips,
        early_verdict_count=len(early),
        terminal=terminal,
    )
