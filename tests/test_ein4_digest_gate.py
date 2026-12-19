import unittest

from daytrade_bot.ein4_digest_gate import (
    EvaluationDigests, assert_is_to_oos_promotion, digests_from_record,
    oos_open_count,
)

D = "a" * 64
A = "b" * 64
R = "c" * 64


def digests(**kw):
    base = dict(dataset_digest=D, aux_dataset_digest=A, rolls_digest=R)
    base.update(kw)
    return EvaluationDigests(**base)


class TestEin4DigestGate(unittest.TestCase):
    def test_aux_or_rolls_change_does_not_reset_counter(self):
        # 退行: 複合digestをカウンタキーにすると補助入力変更で上限が復活する。
        records = [
            {"kind": "oos_unseal", "dataset_digest": D,
             "aux_dataset_digest": x * 64, "rolls_digest": y * 64,
             "strategy_family": "orb"}
            for x, y in (("b", "c"), ("d", "c"), ("b", "e"), ("f", "0"))
        ] + [
            {"kind": "oos_unseal", "dataset_digest": "9" * 64,
             "strategy_family": "orb"},
            {"kind": "candidate_eval", "dataset_digest": D},
        ]
        self.assertEqual(oos_open_count(records, digests()), 4)
        self.assertEqual(
            oos_open_count(records, digests(aux_dataset_digest="1" * 64,
                                            rolls_digest="2" * 64)), 4)
        self.assertEqual(oos_open_count(records, digests(), "orb"), 4)
        self.assertEqual(oos_open_count(records, digests(), "other"), 0)

    def test_legacy_record_without_aux_still_counts(self):
        # 退行: 三つ組欠落の旧開封記録を数えないと上限回避になる。
        records = [{"kind": "oos_unseal", "dataset_digest": D}]
        self.assertEqual(oos_open_count(records, digests()), 1)

    def test_promotion_requires_all_three_digests(self):
        # 退行: 分足だけ照合するとISと違う補助入力でOOSが開く。
        is_record = {"candidate_id": "cand-1", **digests().record_fields()}
        self.assertEqual(
            assert_is_to_oos_promotion(is_record, digests(),
                                       candidate_id="cand-1"), digests())
        for field in ("dataset_digest", "aux_dataset_digest", "rolls_digest"):
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, field):
                assert_is_to_oos_promotion(
                    is_record, digests(**{field: "3" * 64}),
                    candidate_id="cand-1")

    def test_promotion_rejects_other_candidate(self):
        # 退行: 別候補のIS記録を流用して昇格できてしまう。
        is_record = {"candidate_id": "cand-1", **digests().record_fields()}
        with self.assertRaisesRegex(ValueError, "candidate_id"):
            assert_is_to_oos_promotion(is_record, digests(),
                                       candidate_id="cand-2")

    def test_missing_or_malformed_digest_is_fail_closed(self):
        # 退行: 欠落を既定値で埋めたり短縮digestを受けたりする。
        for record in (
                {"dataset_digest": D, "rolls_digest": R},
                {"dataset_digest": D, "aux_dataset_digest": A},
                {"dataset_digest": D[:12], "aux_dataset_digest": A,
                 "rolls_digest": R},
                {"dataset_digest": D.upper(), "aux_dataset_digest": A,
                 "rolls_digest": R},
                {"dataset_digest": D, "aux_dataset_digest": None,
                 "rolls_digest": R},
        ):
            with self.subTest(record=record), self.assertRaises(ValueError):
                digests_from_record(record)

    def test_record_fields_round_trip(self):
        self.assertEqual(digests_from_record(
            {"kind": "candidate_eval", **digests().record_fields()}), digests())
        self.assertEqual(digests().oos_counter_key, D)


if __name__ == "__main__":
    unittest.main()
