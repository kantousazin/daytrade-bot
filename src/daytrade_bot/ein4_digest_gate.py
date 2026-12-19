"""EIN-4: 分足・補助入力・PiTロールのdigest三つ組ゲート。

Locked OOS開封上限のキーは分足 ``dataset_digest`` 単独に維持する。
補助入力やロールのdigestを複合キーへ入れると、補助入力を変えるだけで
開封カウンタがリセットされる抜け道になるためである。一方、評価記録には
``(dataset_digest, aux_dataset_digest, rolls_digest)`` の三つ組を必須とし、
同一候補のISからLocked OOSへの昇格では三つ組の完全一致を強制する。

``EvaluationDigests`` とOOS開封数の集計規則は ``trial_ledger`` と
``g1_runner`` の金庫が使う単一の情報源である。本番のIS→OOS三つ組照合は台帳側の試行キー照合が担い、
2026-12-15裁定でOOS開封記録の試行キーは昇格元候補の
``(dataset_digest, evaluator_hash, rule_spec_hash)`` と確定し、本番の
受入条件は台帳 ``_validate_oos_unseal_admission`` へ一本化した。
``assert_is_to_oos_promotion``（candidate_id照合）は本番呼び出しの無い
補助関数のままで、本番経路として扱わない。
実データ実行・OOS開封・実口座接続・実発注のコードは含まない。
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable, Mapping

_SHA256_RE = re.compile(r"\A[0-9a-f]{64}\Z")
DIGEST_FIELDS = ("dataset_digest", "aux_dataset_digest", "rolls_digest")


def _validate_sha256(value, name: str) -> str:
    if not isinstance(value, str) or not _SHA256_RE.match(value):
        raise ValueError(f"{name} must be a lowercase sha256 hex digest: {value!r}")
    return value


@dataclass(frozen=True)
class EvaluationDigests:
    dataset_digest: str
    aux_dataset_digest: str
    rolls_digest: str

    def __post_init__(self) -> None:
        for name in DIGEST_FIELDS:
            _validate_sha256(getattr(self, name), name)

    def record_fields(self) -> dict[str, str]:
        """K-1台帳・評価記録へ必須記録する三つ組を返す。"""
        return {name: getattr(self, name) for name in DIGEST_FIELDS}

    @property
    def oos_counter_key(self) -> str:
        """OOS開封上限のキー。意図的に分足digest単独である。"""
        return self.dataset_digest


def digests_from_record(record: Mapping) -> EvaluationDigests:
    """記録から三つ組を取り出す。欠落・不正形式は補完せず拒否する。"""
    if not isinstance(record, Mapping):
        raise ValueError("record must be a Mapping")
    missing = [name for name in DIGEST_FIELDS if name not in record]
    if missing:
        raise ValueError(f"record is missing required digest fields: {missing}")
    return EvaluationDigests(**{name: record[name] for name in DIGEST_FIELDS})


def oos_open_count(records: Iterable[Mapping], digests: EvaluationDigests,
                   strategy_family: str | None = None) -> int:
    """同一分足digestのOOS開封数を数える。

    aux_dataset_digest／rolls_digest の値（旧記録での欠落を含む）は
    カウンタの絞り込みに使わない。補助入力を変えても上限はリセット
    されない。記録自体の三つ組完全性は ``digests_from_record`` 側で
    別途強制する。
    """
    if not isinstance(digests, EvaluationDigests):
        raise ValueError("digests must be EvaluationDigests")
    return count_oos_unseals(records, digests.oos_counter_key, strategy_family)


def count_oos_unseals(records: Iterable[Mapping], dataset_digest: str,
                      strategy_family: str | None = None) -> int:
    """OOS開封数の集計規則そのもの。ゲート・台帳・金庫がこれだけを使う。

    台帳の参照APIはsha256形式でないキーも「該当なし」として受ける既存契約の
    ため、ここでは形式を課さず、空・前後空白付きキーだけを拒否する。
    sha256検証は ``EvaluationDigests`` を通る経路で別途強制される。
    aux／rolls（旧記録での欠落を含む）と counted は絞り込みに使わない。
    """
    for name, value in (("dataset_digest", dataset_digest),
                        ("strategy_family", strategy_family)):
        if value is None and name == "strategy_family":
            continue
        if (not isinstance(value, str) or not value
                or value != value.strip()):
            raise ValueError(f"{name} must be a non-empty trimmed string")
    count = 0
    for record in records:
        if not isinstance(record, Mapping):
            raise ValueError("each record must be a Mapping")
        if record.get("kind") != "oos_unseal":
            continue
        if record.get("dataset_digest") != dataset_digest:
            continue
        if strategy_family is not None and record.get("strategy_family") != strategy_family:
            continue
        count += 1
    return count


def assert_is_to_oos_promotion(is_record: Mapping, current: EvaluationDigests,
                               *, candidate_id: str) -> EvaluationDigests:
    """IS記録とOOS実行直前の三つ組・候補IDの完全一致を強制する。

    1項目でも異なれば ValueError で開封前に止める。一致した三つ組を返す。
    """
    if not isinstance(current, EvaluationDigests):
        raise ValueError("current must be EvaluationDigests")
    if (not isinstance(candidate_id, str) or not candidate_id
            or candidate_id != candidate_id.strip()):
        raise ValueError("candidate_id must be a non-empty trimmed string")
    recorded = digests_from_record(is_record)
    if is_record.get("candidate_id") != candidate_id:
        raise ValueError(
            f"candidate_id mismatch: IS={is_record.get('candidate_id')!r} "
            f"OOS={candidate_id!r}; refusing OOS promotion")
    mismatched = [name for name in DIGEST_FIELDS
                  if getattr(recorded, name) != getattr(current, name)]
    if mismatched:
        raise ValueError(
            f"digest mismatch on IS->OOS promotion: {mismatched}; "
            "refusing OOS promotion")
    return recorded
